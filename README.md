# PDF Processor Application

[![CI](https://github.com/daodaojiang622/pdf-llm-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/daodaojiang622/pdf-llm-pipeline/actions/workflows/ci.yml)

This application allows users to upload PDF documents, extract text using OCR, and generate summaries using an LLM (Google Gemini by default, or xAI Grok).

## Features

- PDF document upload
- Text extraction using OCR (Magic_pdf / MinerU)
- Text summarization using Google Gemini or xAI Grok, chosen with `LLM_PROVIDER`
- Simple web interface for uploading and viewing results
- Asynchronous processing with a message queue system
- Amazon S3 storage for documents, extracted text, and summaries
- Docker support for easy deployment
- DynamoDB for storing metadata and processing status
- Amazon SQS for message queuing
- AWS Lambda for serverless processing
- HMAC-signed webhook notifications with automatic retries

## Project Structure

```plaintext
PDF-PROCESSOR
├── README.md                # Project documentation
├── Dockerfile                # Default Lambda image (PyMuPDF and RapidOCR)
├── Dockerfile.mineru         # Larger image with MinerU
├── requirements.txt          # Python dependencies for the default image
├── requirements-mineru.txt   # Python dependencies for the MinerU image
├── deploy.sh                 # Deployment script
├── lambda_handler.py          # AWS Lambda function handler
├── template.yml             # AWS SAM template for Lambda deployment
├── update_templates.py       # Script to update HTML templates
├── update_static_to_s3.py    # Script to update static files to S3
├── mineru/                   # MinerU config and build-time model download
├── pdf-processor/
   ├── __init__.py
   ├── app.py                 # Main application file
   ├── config.py              # Configuration settings
   ├── static/
   │   ├── css/
   │   │   └── style.css      # CSS styles for the web interface
   │   └── js/
   │       └── main.js        # JavaScript for the web interface
   ├── templates/
   │   ├── index.html         # HTML template for the upload page
   │   └── results.html       # HTML template for displaying results
   ├── services/
   │   ├── __init__.py
   │   ├── ocr_service.py     # OCR service for text extraction
   │   ├── summary_service.py # Summary service for text summarization
   │   ├── storage_service.py # Storage service for file handling
   │   ├── message_service.py # Message service for queue handling
   │   └── webhook_dispatcher.py # Signed webhook delivery

```

## Installation

1. Install AWS SAM CLI and configure your AWS credentials:
```
pip install aws-sam-cli
aws configure
```

2. Execute the deployment script to set up the AWS resources:
```
chmod +x deploy.sh
./deploy.sh
```

## API

The deployed stack serves these routes from API Gateway. `API` below is the `ApiEndpoint` output that `deploy.sh` prints.

| Route | Purpose |
| --- | --- |
| `POST /uploads` | Create a job and get a presigned S3 upload for its PDF (up to `MAX_UPLOAD_MB`, default 50 MB) |
| `POST /upload` | Send a small PDF as the request body (about 4.5 MB at most) |
| `GET /status/{id}` | Job status: `awaiting_upload`, `uploaded`, `ocr_processing`, `ocr_completed`, `completed` or `failed` |
| `GET /summary/{id}` | The summary, once the job is `completed` |

### Uploading a PDF

Lambda accepts requests of up to 6 MB, and API Gateway base64-encodes binary bodies, so `POST /upload` only fits PDFs of about 4.5 MB. `POST /uploads` avoids the limit: the API returns a presigned S3 POST, and the PDF goes straight to S3. S3 rejects files that are larger than the limit or not `application/pdf`. The upload form is valid for 15 minutes, and DynamoDB deletes the job a day later if no PDF arrives.

```
# 1. Create the job. The webhook header is optional.
curl -s -X POST "$API/uploads" -H "X-Webhook-Url: https://example.com/hooks/pdf" > job.json

# 2. Upload the PDF to S3: every field from upload.fields, then the file last
python3 - job.json document.pdf <<'PY'
import json, subprocess, sys
job = json.load(open(sys.argv[1]))
fields = [arg for name, value in job["upload"]["fields"].items()
          for arg in ("--form-string", f"{name}={value}")]
subprocess.run(["curl", "-s", "-f", *fields, "-F", f"file=@{sys.argv[2]}",
                job["upload"]["url"]], check=True)
print(job["job_id"])
PY

# 3. Poll, then fetch the summary
curl -s "$API/status/<job_id>"
curl -s "$API/summary/<job_id>"
```

Processing is limited by Lambda's 900-second timeout. Text-layer PDFs take seconds. Scanned PDFs take about 20 seconds a page, so a scan of more than about 35 pages times out and the job is marked `failed`.

## Text extraction

A PDF counts as scanned when its text layer averages under 50 characters a page. Two settings choose the engine for each kind, and a job fails when no usable text comes back:

| Setting | Engine | How it works | Measured on Lambda at 3008 MB | Output |
| --- | --- | --- | --- | --- |
| `TEXT_ENGINE` | `pymupdf` (default) | Reads the embedded text layer | Seconds, low memory | Plain text |
| `TEXT_ENGINE` | `mineru` | MinerU (`magic-pdf` 1.2.2) layout analysis | 6-page form: 405 s, 3000 MB | Markdown with headings and reading order |
| `OCR_ENGINE` | `rapidocr` (default) | PyMuPDF renders each page at 200 DPI, and RapidOCR (ONNX Runtime) reads it | 3-page scan: 93 s, 1344 MB | Lines of text |
| `OCR_ENGINE` | `mineru` | MinerU's OCR pipeline (PaddleOCR) | 3-page scan: out of memory (about 6.4 GB in a local test) | Markdown with layout |

The deployed stack uses the defaults. New AWS accounts are limited to 3008 MB of Lambda memory, and MinerU either ran out of memory or came within 8 MB of the limit. The defaults never load torch. The text goes to an LLM for summarizing, so losing the layout costs little. With a 10,240 MB limit, the `mineru` engines give better structured output, and documents that need more than Lambda offers could run as an ECS Fargate task instead. If MinerU fails, PyMuPDF reads the text layer instead.

If an invocation runs out of memory or time, Lambda sends it to an SQS queue (the function's on-failure destination). The function reads that queue, marks the job `failed`, and sends `document.failed`. Jobs that already finished are left unchanged.

### Images

The default [Dockerfile](Dockerfile) holds only what the default engines need: 0.39 GB compressed, and it builds in under a minute. [Dockerfile.mineru](Dockerfile.mineru) adds torch, detectron2 and the MinerU models: 4.3 GB compressed, with a much longer build. To use the `mineru` engines on Lambda, set `Dockerfile: Dockerfile.mineru` under the function's `Metadata` in [template.yaml](template.yaml), set `TEXT_ENGINE` or `OCR_ENGINE` to `mineru`, and raise `MemorySize` (MinerU OCR needs about 6.4 GB).

The MinerU image downloads its models into `/opt/mineru` at build time, because Lambda can only write to `/tmp`. Model revisions are pinned in [mineru/download_models.py](mineru/download_models.py), and the configuration is in [mineru/magic-pdf.json](mineru/magic-pdf.json). The build also runs OCR on a scanned sample, and fails if no text comes back. Formula recognition is slow on CPU, so it is off by default. Set `MINERU_FORMULA_ENABLE=true` to turn it on. Table recognition is disabled, and its models are not in the image.

Outside the MinerU image, MinerU is not installed or configured, so local runs with `mineru` engines fall back to PyMuPDF.

## Webhooks

The application can send a `POST` request when a document finishes processing.

Set `WEBHOOK_SECRET` to enable delivery. Choose the destination in one of these ways:

- Lambda API: send an `X-Webhook-Url` header with `POST /uploads` or `POST /upload`.
- Flask app: include a `webhookUrl` form field with the upload.
- Fallback: set `DEFAULT_WEBHOOK_URL`.

URLs must use HTTPS and resolve to a public address. Set `WEBHOOK_ALLOW_PRIVATE_URLS=true` only for local development.

### Payload

```json
{
  "eventId": "2f1c7f0e-7c55-5a26-a7f6-0b6f4f9d6f10",
  "eventType": "document.summarized",
  "documentId": "b7c9f8f2-1f3e-4f55-9f7a-2a8c6f1f0d11",
  "completedAt": "2026-01-15T12:30:45.123Z",
  "summaryUrl": "https://example-bucket.s3.amazonaws.com/summary.txt?X-Amz-Signature=..."
}
```

`eventType` is `document.summarized` or `document.failed`. Failed events contain `error` instead of `summaryUrl`. `summaryUrl` is a presigned S3 link that expires after one hour, and it is omitted for local files.

### Headers and verification

| Header | Value |
| --- | --- |
| `Content-Type` | `application/json` |
| `X-Webhook-Signature` | `t=<unix_seconds>,v1=<hex_hmac_sha256>` |
| `X-Idempotency-Key` | Same value as `eventId` |
| `X-Webhook-Event` | Same value as `eventType` |

The signature is an HMAC-SHA256 of `<t>.<raw_request_body>`. Verify the raw bytes before parsing the JSON, and reject timestamps more than 300 seconds from the current time:

```python
from services.webhook_dispatcher import verify_webhook_signature

is_valid = verify_webhook_signature(raw_body, signature_header, webhook_secret)
```

Use `X-Idempotency-Key` to ignore duplicates. It stays the same across retries of a document and event type.

### Retry policy

Each request times out after 5 seconds. Delivery makes up to 5 attempts (1 initial attempt and 4 retries), waiting a random time between 0 and `1000 * 2^attempt` ms between attempts.

Network errors, timeouts, and HTTP `408`, `429`, and `5xx` are retried. Other non-2xx responses, including redirects, fail immediately. Delivery failures are logged and never change the saved job or summary.

## Tests

```
python3 -m unittest discover -s tests
```

Tests that need PyMuPDF or RapidOCR are skipped when those packages are missing. [CI](.github/workflows/ci.yml) runs on every push to `main` and every pull request: it runs the tests on Python 3.12 with all dependencies installed, lints `template.yaml` with cfn-lint, and builds the Lambda image and runs the tests inside it.
