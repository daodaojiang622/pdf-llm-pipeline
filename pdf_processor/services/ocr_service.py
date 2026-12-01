"""Text extraction from PDFs.

PDFs with a text layer go through MinerU, which keeps the layout (headings,
lists, reading order). Scanned PDFs need OCR, and the engine is chosen with
OCR_ENGINE:

- rapidocr (default): renders each page with PyMuPDF and reads it with
  RapidOCR (ONNX Runtime). It peaks well under 1 GB, so it fits a 3008 MB
  Lambda, but the output is plain lines of text without layout.
- mineru: MinerU's own OCR pipeline (PaddleOCR). It keeps the layout but
  peaked near 6.4 GB on a 3-page scan, so it needs a larger memory limit.
"""

import os
import json
import tempfile
from services.storage_service import download_to_temp, write_file

# PaddleOCR reads its weights from ~/.paddleocr, so point HOME at the directory
# baked into the image. This must run before MinerU (and PaddleOCR) are imported.
if os.environ.get("MINERU_HOME"):
    os.environ["HOME"] = os.environ["MINERU_HOME"]

# Less text than this means nothing useful was extracted, e.g. a scan without OCR
MIN_EXTRACTED_CHARS = 20

# Pages averaging fewer text-layer characters than this are treated as scanned
SCANNED_MAX_CHARS_PER_PAGE = 50

# Render resolution for RapidOCR. 200 DPI reads small form text reliably.
RAPIDOCR_DPI = 200

OCR_ENGINES = ("rapidocr", "mineru")

_rapidocr_engine = None


class ExtractionError(Exception):
    """The PDF could not be read or contained no extractable text."""


def _formula_enabled():
    """Formula recognition is slow on CPU, so it is off unless MINERU_FORMULA_ENABLE=true."""
    return os.environ.get("MINERU_FORMULA_ENABLE", "false").lower() == "true"


def _ocr_engine():
    """The OCR engine for scanned PDFs, from OCR_ENGINE (default rapidocr)."""
    engine = os.environ.get("OCR_ENGINE", "rapidocr").strip().lower()
    if engine not in OCR_ENGINES:
        raise ValueError(f"OCR_ENGINE must be one of {', '.join(OCR_ENGINES)}, not {engine!r}")
    return engine


def _is_scanned(pdf_path):
    """True when the PDF opens but has almost no text layer.

    Unreadable files return False, so the normal path reports the error.
    """
    try:
        import fitz  # PyMuPDF

        with fitz.open(pdf_path) as doc:
            if doc.page_count == 0 or doc.needs_pass:
                return False
            chars = sum(len(page.get_text().strip()) for page in doc)
            return chars < SCANNED_MAX_CHARS_PER_PAGE * doc.page_count
    except Exception:
        return False


def _lines_from_boxes(results):
    """Join RapidOCR results into lines of text in reading order.

    Each result is (box, text, score), where box holds four (x, y) corners.
    Boxes whose vertical centers are within half a line height belong to the
    same line, and each line is read left to right.
    """
    items = []
    for box, text, _score in results or []:
        ys = [point[1] for point in box]
        xs = [point[0] for point in box]
        top, bottom = min(ys), max(ys)
        items.append({
            "center": (top + bottom) / 2,
            "height": max(bottom - top, 1),
            "left": min(xs),
            "text": text,
        })
    items.sort(key=lambda item: item["center"])

    lines = []
    for item in items:
        line = lines[-1] if lines else None
        if line is not None:
            height = sum(i["height"] for i in line) / len(line)
            center = sum(i["center"] for i in line) / len(line)
            if abs(item["center"] - center) <= height / 2:
                line.append(item)
                continue
        lines.append([item])

    return "\n".join(
        " ".join(i["text"] for i in sorted(line, key=lambda i: i["left"]))
        for line in lines
    )


def _get_rapidocr():
    """Load RapidOCR once per process. Its models ship inside the package."""
    global _rapidocr_engine
    if _rapidocr_engine is None:
        from rapidocr_onnxruntime import RapidOCR

        _rapidocr_engine = RapidOCR()
    return _rapidocr_engine


def _extract_with_rapidocr(pdf_path):
    """OCR a scanned PDF one page at a time, keeping one page image in memory."""
    import fitz  # PyMuPDF
    import numpy as np

    engine = _get_rapidocr()
    pages = []
    with fitz.open(pdf_path) as doc:
        for number, page in enumerate(doc, start=1):
            pixmap = page.get_pixmap(dpi=RAPIDOCR_DPI, colorspace=fitz.csRGB, alpha=False)
            image = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(
                pixmap.height, pixmap.width, 3
            )
            # RapidOCR follows OpenCV and expects BGR
            results, _elapsed = engine(np.ascontiguousarray(image[:, :, ::-1]))
            del pixmap, image
            pages.append(_lines_from_boxes(results))
            print(f"RapidOCR page {number}/{doc.page_count}: {len(pages[-1])} characters")
    return "\n\n".join(pages).strip()


def extract_text_from_pdf(pdf_path):
    """
    Extract text from a PDF, raising ExtractionError instead of returning
    empty or placeholder text, so the job is marked failed.
    """
    text = _extract_text(pdf_path)
    if len(text.strip()) < MIN_EXTRACTED_CHARS:
        raise ExtractionError(
            "No extractable text found. The PDF may be scanned and OCR is unavailable."
        )
    return text


def _extract_text(pdf_path):
    """
    Extract text from a PDF (local path or S3 URI).

    Scanned PDFs use RapidOCR unless OCR_ENGINE=mineru. Everything else goes
    through MinerU, with plain PyMuPDF extraction if MinerU fails.
    """
    print(f"Processing PDF: {pdf_path}")
    engine = _ocr_engine()

    # If PDF path is S3 URI, download to temp file
    local_pdf_path = download_to_temp(pdf_path)

    try:
        if engine == "rapidocr" and _is_scanned(local_pdf_path):
            print("Scanned PDF: using RapidOCR")
            return _extract_with_rapidocr(local_pdf_path)
        return _extract_with_mineru(pdf_path, local_pdf_path)
    finally:
        # Delete temporary file if we created one
        if local_pdf_path != pdf_path and os.path.exists(local_pdf_path):
            os.unlink(local_pdf_path)


def _extract_with_mineru(pdf_path, local_pdf_path):
    """Extract text with MinerU and store its markdown and JSON beside the PDF on S3."""
    try:
        # Imported here because torch and MinerU take seconds and over 1 GB to load,
        # which RapidOCR jobs never need
        from magic_pdf.data.data_reader_writer import FileBasedDataWriter, FileBasedDataReader
        from magic_pdf.data.dataset import PymuDocDataset
        from magic_pdf.model.doc_analyze_by_custom_model import doc_analyze
        from magic_pdf.config.enums import SupportedPdfParseMethod

        # Get the PDF filename without extension
        pdf_filename = os.path.basename(local_pdf_path)
        document_id = os.path.splitext(pdf_filename)[0]
        
        # Create temporary directories for processing
        with tempfile.TemporaryDirectory() as temp_dir:
            # Set up output directories with document_id
            output_base_dir = os.path.join(temp_dir, document_id)
            local_image_dir = os.path.join(output_base_dir, "images")
            local_md_dir = os.path.join(output_base_dir, "md")
            image_dir = "images"  # Relative path for markdown
            
            # Create directories
            os.makedirs(output_base_dir, exist_ok=True)
            os.makedirs(local_image_dir, exist_ok=True)
            os.makedirs(local_md_dir, exist_ok=True)
            
            # Create writers for saving output
            image_writer = FileBasedDataWriter(local_image_dir)
            md_writer = FileBasedDataWriter(local_md_dir)
            
            # Read PDF content
            reader = FileBasedDataReader("")
            pdf_bytes = reader.read(local_pdf_path)  # read the pdf content
            
            # Create Dataset Instance
            ds = PymuDocDataset(pdf_bytes)
            
            # Process based on PDF type
            formula_enable = _formula_enabled()
            if ds.classify() == SupportedPdfParseMethod.OCR:
                print("Using OCR mode for this PDF")
                infer_result = ds.apply(
                    doc_analyze, ocr=True, formula_enable=formula_enable
                )
                pipe_result = infer_result.pipe_ocr_mode(image_writer)
            else:
                print("Using text extraction mode for this PDF")
                infer_result = ds.apply(
                    doc_analyze, ocr=False, formula_enable=formula_enable
                )
                pipe_result = infer_result.pipe_txt_mode(image_writer)

            # Get markdown content
            md_content = pipe_result.get_markdown(image_dir)
            
            # Dump markdown to file
            md_file_path = f"{document_id}.md"
            pipe_result.dump_md(md_writer, md_file_path, image_dir)
            
            # Get content list and middle json
            content_list = pipe_result.get_content_list(image_dir)
            middle_json = pipe_result.get_middle_json()
            
            # Save processed files in temporary directory
            raw_json_path = os.path.join(output_base_dir, f"{document_id}_content.json")
            with open(raw_json_path, "w", encoding="utf-8") as f:
                json.dump(content_list, f, ensure_ascii=False, indent=2)
            
            middle_raw_path = os.path.join(output_base_dir, f"{document_id}_middle.json")
            if not isinstance(middle_json, str):
                with open(middle_raw_path, "w", encoding="utf-8") as f:
                    json.dump(middle_json, f, ensure_ascii=False, indent=2)
            else:
                with open(middle_raw_path, "w", encoding="utf-8") as f:
                    f.write(middle_json)
            
            # Read the full extracted text from the markdown file
            md_file_path = os.path.join(local_md_dir, md_file_path)
            with open(md_file_path, "r", encoding="utf-8") as f:
                extracted_text = f.read()
            
            # If running in Lambda, store important files to S3
            if 'AWS_LAMBDA_FUNCTION_NAME' in os.environ:
                # Determine S3 paths based on input path
                if pdf_path.startswith('s3://'):
                    # Extract bucket and document_id from the pdf_path
                    parts = pdf_path[5:].split('/', 1)
                    bucket = parts[0]
                    
                    # Determine output prefix based on document_id
                    output_prefix = f"output/{document_id}"
                    
                    # Upload important files to S3
                    s3_md_path = f"s3://{bucket}/{output_prefix}/{document_id}.md"
                    s3_content_path = f"s3://{bucket}/{output_prefix}/{document_id}_content.json"
                    
                    # Use storage_service to write files
                    write_file(s3_md_path, extracted_text, "text/markdown")
                    
                    # Read and upload content JSON
                    with open(raw_json_path, "r", encoding="utf-8") as f:
                        content_json = f.read()
                    write_file(s3_content_path, content_json, "application/json")
            
            return extracted_text
    except Exception as e:
        print(f"Error extracting text with MinerU: {e}")
        # Fall back to basic text extraction if MinerU fails
        return _fallback_text_extraction(local_pdf_path)

def _fallback_text_extraction(pdf_path):
    """
    Fallback method for text extraction if MinerU fails
    
    Args:
        pdf_path (str): Path to the PDF file
        
    Returns:
        str: Extracted text from the PDF using basic methods
    """
    try:
        import fitz  # PyMuPDF
        print("Using fallback text extraction with PyMuPDF")
        extracted_text = ""
        
        # Create fallback temporary directory
        with tempfile.TemporaryDirectory() as fallback_dir:
            document_id = os.path.splitext(os.path.basename(pdf_path))[0]
            
            # Open the PDF
            doc = fitz.open(pdf_path)
            
            # Process each page
            for page_num, page in enumerate(doc):
                print(f"Processing page {page_num + 1}/{len(doc)}")
                
                # Extract text directly
                text = page.get_text()
                extracted_text += text + "\n\n"
                
                # Save individual page text
                page_file = os.path.join(fallback_dir, f"page_{page_num+1}.txt")
                with open(page_file, "w", encoding="utf-8") as f:
                    f.write(text)
            
            # Close the document
            doc.close()
            
            # Save full text to fallback directory
            full_text_path = os.path.join(fallback_dir, f"{document_id}_full_text.txt")
            with open(full_text_path, "w", encoding="utf-8") as f:
                f.write(extracted_text)
                
            # If running in Lambda, store extracted text to S3
            if 'AWS_LAMBDA_FUNCTION_NAME' in os.environ and pdf_path.startswith('s3://'):
                parts = pdf_path[5:].split('/', 1)
                bucket = parts[0]
                output_prefix = f"output/{document_id}/fallback"
                s3_text_path = f"s3://{bucket}/{output_prefix}/{document_id}_full_text.txt"
                write_file(s3_text_path, extracted_text, "text/plain")
            
            print(f"Saved fallback extraction to temporary directory")
            return extracted_text.strip()
    except Exception as e:
        print(f"Fallback extraction also failed: {e}")
        raise ExtractionError(f"Could not read the PDF: {e}") from e