# Default Lambda image: PyMuPDF for text-layer PDFs and RapidOCR for scans.
# Dockerfile.mineru builds the larger image with MinerU, for TEXT_ENGINE=mineru
# or OCR_ENGINE=mineru.
FROM public.ecr.aws/lambda/python:3.12

ENV PYTHONUNBUFFERED=1

# OpenCV, which RapidOCR uses, needs libGL and glib at runtime
RUN dnf install -y mesa-libGL glib2 && dnf clean all && rm -rf /var/cache/dnf

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

# RapidOCR's models ship inside its package. Fail the build if it cannot load.
RUN python -c "import fitz, cv2; from rapidocr_onnxruntime import RapidOCR; RapidOCR()"

# Copy function code last
COPY . ${LAMBDA_TASK_ROOT}/

CMD [ "lambda_handler.lambda_handler" ]
