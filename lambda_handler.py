import json
import os
import sys
import base64
from decimal import Decimal
from urllib.parse import unquote_plus

import boto3

# The services package lives in pdf_processor/, beside this handler
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pdf_processor'))

from services.summary_service import generate_summary
from services.storage_service import save_file
from services.webhook_dispatcher import (
    EVENT_FAILED,
    EVENT_SUMMARIZED,
    WebhookUrlError,
    notify_job_outcome,
    validate_webhook_url,
    without_webhook_url,
)

# Initialize S3 client
s3 = boto3.client('s3')

# Configure bucket names from environment variables
PDF_BUCKET = os.environ.get('PDF_BUCKET', 'pdf-processor-pdfs')
TEXT_BUCKET = os.environ.get('TEXT_BUCKET', 'pdf-processor-texts')
SUMMARY_BUCKET = os.environ.get('SUMMARY_BUCKET', 'pdf-processor-summaries')

# DynamoDB for job tracking
dynamodb = boto3.resource('dynamodb')
jobs_table = dynamodb.Table(os.environ.get('JOBS_TABLE', 'pdf-processor-jobs'))

# Time reserved after webhook retries so Lambda can exit cleanly
WEBHOOK_SHUTDOWN_RESERVE_MS = 5000

# Presigned uploads: how long the upload form is valid, and how long a job
# whose PDF never arrives is kept
UPLOAD_URL_EXPIRY_SECONDS = 900
UNUSED_UPLOAD_JOB_TTL_SECONDS = 24 * 60 * 60

def extract_text_from_pdf(pdf_path):
    """Import the OCR service only when a PDF is processed.

    Loading OCR libraries can take longer than Lambda's 10-second init limit, and
    API requests never need them.
    """
    from services.ocr_service import extract_text_from_pdf as extract

    return extract(pdf_path)

def json_default(value):
    """Serialize DynamoDB numbers, which boto3 returns as Decimal."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")

def redact_event_for_logging(event):
    """Copy an event without the webhook URL, which may embed a token."""
    headers = event.get('headers')
    if not isinstance(headers, dict):
        return event
    redacted = {
        name: '[REDACTED]' if name.lower() == 'x-webhook-url' else value
        for name, value in headers.items()
    }
    return {**event, 'headers': redacted}

def get_request_webhook_url(event):
    """Read the optional webhook URL; the request body is the raw PDF."""
    for name, value in (event.get('headers') or {}).items():
        if name.lower() == 'x-webhook-url':
            return value
    return None

def notify_job(job_id, event_type, context=None, summary_path=None, error=None):
    """Send a job webhook. Failures are logged and never affect the job."""
    try:
        job = jobs_table.get_item(Key={'job_id': job_id}).get('Item') or {}
        budget_ms = None
        if context is not None:
            budget_ms = context.get_remaining_time_in_millis() - WEBHOOK_SHUTDOWN_RESERVE_MS
        notify_job_outcome(
            job_id,
            event_type,
            webhook_url=job.get('webhook_url'),
            summary_path=summary_path,
            error=error,
            time_budget_ms=budget_ms,
        )
    except Exception as e:
        print(f"Webhook notification error for job {job_id}: {type(e).__name__}")

def lambda_handler(event, context):
    """AWS Lambda handler function for the PDF Processor application."""
    
    # Print the event for debugging
    print(f"Received event: {json.dumps(redact_event_for_logging(event))}")
    
    try:
        # Determine the event source and process accordingly
        if event.get('requestContext') and event.get('requestContext').get('http'):
            # API Gateway HTTP API event
            return handle_api_gateway_event(event)
        elif event.get('Records') and event.get('Records')[0].get('s3'):
            # S3 event (file uploaded)
            return handle_s3_event(event, context)
        elif event.get('Records') and event.get('Records')[0].get('eventSource') == 'aws:sqs':
            # Failed S3 invocations, sent to SQS by the function's on-failure destination
            return handle_failed_invocations(event, context)
        elif event.get('source') == 'aws.events':
            # CloudWatch scheduled event (for processing queues)
            return process_job_queues()
        else:
            # Direct Lambda invocation
            return handle_direct_invocation(event)
    except Exception as e:
        print(f"Error processing request: {str(e)}")
        import traceback
        traceback.print_exc()
        
        # Return error response
        return {
            'statusCode': 500,
            'headers': {
                'Content-Type': 'application/json'
            },
            'body': json.dumps({
                'error': str(e)
            })
        }

def handle_api_gateway_event(event):
    """Handle API Gateway HTTP API events"""
    
    # Get the route
    route_key = event.get('routeKey', '')
    
    # Handle different routes
    if route_key == 'POST /uploads':
        return handle_upload_request(event)
    elif route_key == 'POST /upload':
        return handle_pdf_upload(event)
    elif route_key.startswith('GET /status/'):
        job_id = event.get('pathParameters', {}).get('id')
        return get_job_status(job_id)
    elif route_key.startswith('GET /summary/'):
        job_id = event.get('pathParameters', {}).get('id')
        return get_job_summary(job_id)
    else:
        return {
            'statusCode': 404,
            'headers': {
                'Content-Type': 'application/json'
            },
            'body': json.dumps({
                'error': 'Route not found'
            })
        }

def json_response(status_code, body):
    return {
        'statusCode': status_code,
        'headers': {'Content-Type': 'application/json'},
        'body': json.dumps(body),
    }

def max_upload_bytes():
    """Largest PDF accepted by presigned uploads, from MAX_UPLOAD_MB (default 50)."""
    return int(float(os.environ.get('MAX_UPLOAD_MB', '50')) * 1024 * 1024)

def handle_upload_request(event):
    """Create a job and return a presigned S3 POST for uploading its PDF.

    The PDF goes straight to S3, so it is not limited by the 6 MB Lambda
    request limit. S3 enforces the size limit and content type, and the
    upload triggers processing like any other file under uploads/.
    """
    webhook_url = get_request_webhook_url(event)
    if webhook_url:
        try:
            validate_webhook_url(webhook_url)
        except WebhookUrlError as e:
            return json_response(400, {'error': f'Invalid webhook URL: {e}'})

    import uuid

    job_id = str(uuid.uuid4())
    pdf_key = f"uploads/{job_id}/{job_id}.pdf"
    max_bytes = max_upload_bytes()
    now = int(time.time())

    job_item = {
        'job_id': job_id,
        'status': 'awaiting_upload',
        'pdf_path': f"s3://{PDF_BUCKET}/{pdf_key}",
        'filename': f"{job_id}.pdf",
        'created_at': now,
        'updated_at': now,
        # DynamoDB deletes the job if the PDF never arrives; processing removes this
        'expires_at': now + UNUSED_UPLOAD_JOB_TTL_SECONDS,
    }
    if webhook_url:
        job_item['webhook_url'] = webhook_url
    jobs_table.put_item(Item=job_item)

    upload = s3.generate_presigned_post(
        Bucket=PDF_BUCKET,
        Key=pdf_key,
        Fields={'Content-Type': 'application/pdf'},
        Conditions=[
            {'Content-Type': 'application/pdf'},
            ['content-length-range', 1, max_bytes],
        ],
        ExpiresIn=UPLOAD_URL_EXPIRY_SECONDS,
    )

    return json_response(200, {
        'job_id': job_id,
        'status': 'awaiting_upload',
        'upload': {'url': upload['url'], 'fields': upload['fields']},
        'expires_in': UPLOAD_URL_EXPIRY_SECONDS,
        'max_bytes': max_bytes,
        'message': 'POST the PDF to upload.url as multipart/form-data: every field in '
                   'upload.fields, then the file as the last field, named "file".',
    })

def handle_pdf_upload(event):
    """Upload a small PDF in the request body (under about 4.5 MB after base64).

    Larger files use POST /uploads, which returns a presigned S3 upload.
    """

    # Check if we have a body
    if not event.get('body'):
        return {
            'statusCode': 400,
            'headers': {
                'Content-Type': 'application/json'
            },
            'body': json.dumps({
                'error': 'No body in request'
            })
        }
    
    webhook_url = get_request_webhook_url(event)
    if webhook_url:
        try:
            validate_webhook_url(webhook_url)
        except WebhookUrlError as e:
            return {
                'statusCode': 400,
                'headers': {
                    'Content-Type': 'application/json'
                },
                'body': json.dumps({
                    'error': f'Invalid webhook URL: {e}'
                })
            }

    # Determine if body is base64 encoded
    is_base64 = event.get('isBase64Encoded', False)
    body = event.get('body')
    
    if is_base64:
        body = base64.b64decode(body)
        
    # Parse multipart/form-data to extract file
    # This is simplified and would need a proper multipart parser in production
    import uuid
    
    # Generate a unique job ID
    job_id = str(uuid.uuid4())
    
    # For simplicity in this example, let's assume we have the file content
    # In a real implementation, you'd need to parse the multipart form data
    file_content = body
    filename = f"{job_id}.pdf"
    
    pdf_key = f"uploads/{job_id}/{filename}"
    
    # Create the job first because the S3 upload immediately triggers processing
    job_item = {
        'job_id': job_id,
        'status': 'uploaded',
        'pdf_path': f"s3://{PDF_BUCKET}/{pdf_key}",
        'filename': filename,
        'created_at': int(time.time()),
        'updated_at': int(time.time())
    }
    if webhook_url:
        job_item['webhook_url'] = webhook_url
    jobs_table.put_item(Item=job_item)
    
    # Save to S3
    try:
        s3.put_object(
            Bucket=PDF_BUCKET,
            Key=pdf_key,
            Body=file_content,
            ContentType='application/pdf'
        )
    except Exception:
        jobs_table.delete_item(Key={'job_id': job_id})
        raise
    
    # Trigger OCR processing (via separate Lambda or this same Lambda if it can complete in time)
    # For this example, we'll return the job ID and assume another process will pick it up
    
    return {
        'statusCode': 200,
        'headers': {
            'Content-Type': 'application/json'
        },
        'body': json.dumps({
            'job_id': job_id,
            'status': 'uploaded',
            'message': 'PDF uploaded successfully. Processing will begin shortly.'
        })
    }

def get_job_status(job_id):
    """Get the status of a job"""
    
    try:
        # Get job from DynamoDB
        response = jobs_table.get_item(
            Key={
                'job_id': job_id
            }
        )
        
        if 'Item' not in response:
            return {
                'statusCode': 404,
                'headers': {
                    'Content-Type': 'application/json'
                },
                'body': json.dumps({
                    'error': 'Job not found'
                })
            }
        
        job = without_webhook_url(response['Item'])
        
        return {
            'statusCode': 200,
            'headers': {
                'Content-Type': 'application/json'
            },
            'body': json.dumps(job, default=json_default)
        }
    except Exception as e:
        return {
            'statusCode': 500,
            'headers': {
                'Content-Type': 'application/json'
            },
            'body': json.dumps({
                'error': str(e)
            })
        }

def get_job_summary(job_id):
    """Get the summary for a completed job"""
    
    try:
        # Get job from DynamoDB
        response = jobs_table.get_item(
            Key={
                'job_id': job_id
            }
        )
        
        if 'Item' not in response:
            return {
                'statusCode': 404,
                'headers': {
                    'Content-Type': 'application/json'
                },
                'body': json.dumps({
                    'error': 'Job not found'
                })
            }
        
        job = response['Item']
        
        # Check if job is completed
        if job.get('status') != 'completed' or not job.get('summary_path'):
            return {
                'statusCode': 400,
                'headers': {
                    'Content-Type': 'application/json'
                },
                'body': json.dumps({
                    'error': 'Summary not available yet'
                })
            }
        
        # Get summary from S3
        summary_path = job.get('summary_path')
        
        # Parse S3 path (s3://bucket/key)
        import re
        match = re.match(r's3://([^/]+)/(.+)', summary_path)
        
        if not match:
            return {
                'statusCode': 500,
                'headers': {
                    'Content-Type': 'application/json'
                },
                'body': json.dumps({
                    'error': 'Invalid summary path'
                })
            }
        
        bucket = match.group(1)
        key = match.group(2)
        
        # Get summary from S3
        response = s3.get_object(
            Bucket=bucket,
            Key=key
        )
        
        summary = response['Body'].read().decode('utf-8')
        
        return {
            'statusCode': 200,
            'headers': {
                'Content-Type': 'application/json'
            },
            'body': json.dumps({
                'summary': summary
            })
        }
    except Exception as e:
        return {
            'statusCode': 500,
            'headers': {
                'Content-Type': 'application/json'
            },
            'body': json.dumps({
                'error': str(e)
            })
        }

def handle_s3_event(event, context=None):
    """Handle S3 events (file uploaded)"""
    
    # Get bucket and key from event
    record = event['Records'][0]['s3']
    bucket = record['bucket']['name']
    key = unquote_plus(record['object']['key'])
    
    # Only process if this is a PDF uploaded to the uploads folder
    if not key.startswith('uploads/') or not key.lower().endswith('.pdf'):
        print(f"Skipping non-PDF or non-upload file: {key}")
        return {
            'statusCode': 200,
            'body': json.dumps({
                'message': 'File skipped (not a PDF upload)'
            })
        }
    
    # Extract job ID from key path
    # uploads/job_id/filename.pdf
    parts = key.split('/')
    if len(parts) < 3:
        print(f"Invalid key format: {key}")
        return {
            'statusCode': 400,
            'body': json.dumps({
                'error': 'Invalid key format'
            })
        }
    
    job_id = parts[1]
    
    # Update job status
    jobs_table.update_item(
        Key={
            'job_id': job_id
        },
        # The PDF arrived, so the job no longer expires as an unused upload
        UpdateExpression="set #status = :status, updated_at = :updated_at remove expires_at",
        ExpressionAttributeNames={
            '#status': 'status'
        },
        ExpressionAttributeValues={
            ':status': 'ocr_processing',
            ':updated_at': int(time.time())
        }
    )
    
    try:
        # Download file from S3
        import tempfile
        with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as temp_file:
            temp_path = temp_file.name
            
        s3.download_file(bucket, key, temp_path)
        
        # Process the PDF
        extracted_text = extract_text_from_pdf(temp_path)
        
        # Clean up temp file
        os.unlink(temp_path)
        
        # Save text to S3
        text_key = f"text/{job_id}/{job_id}_extracted_text.txt"
        s3.put_object(
            Bucket=TEXT_BUCKET,
            Key=text_key,
            Body=extracted_text.encode('utf-8'),
            ContentType='text/plain'
        )
        
        # Update job status
        jobs_table.update_item(
            Key={
                'job_id': job_id
            },
            UpdateExpression="set #status = :status, text_path = :text_path, updated_at = :updated_at",
            ExpressionAttributeNames={
                '#status': 'status'
            },
            ExpressionAttributeValues={
                ':status': 'ocr_completed',
                ':text_path': f"s3://{TEXT_BUCKET}/{text_key}",
                ':updated_at': int(time.time())
            }
        )
        
        # Generate summary
        summary = generate_summary(extracted_text)
        
        # Save summary to S3
        summary_key = f"summary/{job_id}/{job_id}_summary.txt"
        s3.put_object(
            Bucket=SUMMARY_BUCKET,
            Key=summary_key,
            Body=summary.encode('utf-8'),
            ContentType='text/plain'
        )
        
        # Update job status
        jobs_table.update_item(
            Key={
                'job_id': job_id
            },
            UpdateExpression="set #status = :status, summary_path = :summary_path, updated_at = :updated_at",
            ExpressionAttributeNames={
                '#status': 'status'
            },
            ExpressionAttributeValues={
                ':status': 'completed',
                ':summary_path': f"s3://{SUMMARY_BUCKET}/{summary_key}",
                ':updated_at': int(time.time())
            }
        )
        
        # The summary is saved, so delivery problems cannot change the job
        notify_job(
            job_id,
            EVENT_SUMMARIZED,
            context=context,
            summary_path=f"s3://{SUMMARY_BUCKET}/{summary_key}"
        )
        
        return {
            'statusCode': 200,
            'body': json.dumps({
                'message': f'Successfully processed PDF for job {job_id}',
                'job_id': job_id,
                'status': 'completed'
            })
        }
    except Exception as e:
        print(f"Error processing PDF: {str(e)}")
        
        # Update job status to failed
        jobs_table.update_item(
            Key={
                'job_id': job_id
            },
            UpdateExpression="set #status = :status, error = :error, updated_at = :updated_at",
            ExpressionAttributeNames={
                '#status': 'status'
            },
            ExpressionAttributeValues={
                ':status': 'failed',
                ':error': str(e),
                ':updated_at': int(time.time())
            }
        )
        
        # Keep internal exception details out of the external payload
        notify_job(job_id, EVENT_FAILED, context=context, error='Document processing failed')

        raise e

def job_id_from_upload_key(key):
    """Return the job ID from uploads/{job_id}/{file}.pdf, or None for other keys."""
    parts = key.split('/')
    if len(parts) < 3 or parts[0] != 'uploads' or not parts[1]:
        return None
    return parts[1]

def failure_reason(invocation):
    """Describe why an async invocation failed, e.g. Runtime.OutOfMemory or a timeout."""
    response = invocation.get('responsePayload')
    if isinstance(response, dict) and response.get('errorType'):
        return response['errorType']
    condition = (invocation.get('requestContext') or {}).get('condition')
    return condition or 'Unknown failure'

def handle_failed_invocations(event, context=None):
    """Mark jobs failed when their S3 invocation ended without finishing.

    Running out of memory or time stops the function before its own error
    handling runs, so the job would stay in ocr_processing. Lambda sends those
    invocations to the on-failure queue, which invokes this handler. Jobs the
    S3 handler already finished or marked failed are left unchanged, so each
    job gets at most one failure webhook.
    """
    marked = []
    for message in event['Records']:
        try:
            invocation = json.loads(message['body'])
        except (KeyError, ValueError):
            print(f"Skipping unreadable failure message {message.get('messageId')}")
            continue

        reason = failure_reason(invocation)
        payload = invocation.get('requestPayload') or {}
        for record in payload.get('Records') or []:
            key = unquote_plus(((record.get('s3') or {}).get('object') or {}).get('key', ''))
            job_id = job_id_from_upload_key(key)
            if not job_id:
                continue
            try:
                jobs_table.update_item(
                    Key={'job_id': job_id},
                    UpdateExpression="set #status = :failed, #error = :error, updated_at = :updated_at",
                    ConditionExpression="attribute_exists(job_id) AND NOT #status IN (:failed, :completed)",
                    ExpressionAttributeNames={'#status': 'status', '#error': 'error'},
                    ExpressionAttributeValues={
                        ':failed': 'failed',
                        ':completed': 'completed',
                        ':error': f"Processing stopped: {reason}",
                        ':updated_at': int(time.time()),
                    },
                )
            except Exception as e:
                code = (getattr(e, 'response', None) or {}).get('Error', {}).get('Code')
                if code == 'ConditionalCheckFailedException':
                    print(f"Job {job_id} was already finished; no change")
                else:
                    print(f"Could not mark job {job_id} failed: {type(e).__name__}")
                continue

            print(f"Marked job {job_id} failed: {reason}")
            notify_job(job_id, EVENT_FAILED, context=context, error='Document processing failed')
            marked.append(job_id)

    return {'statusCode': 200, 'body': json.dumps({'failed_jobs': marked})}

def handle_direct_invocation(event):
    """Handle direct Lambda invocation"""
    
    # Check if we have a job ID
    job_id = event.get('job_id')
    
    if job_id:
        # Get job status
        return get_job_status(job_id)
    
    # If we have a PDF path, process it
    pdf_path = event.get('pdf_path')
    
    if pdf_path:
        # Processing logic similar to handle_s3_event but with the provided path
        # This is a simplified example
        pass
    
    return {
        'statusCode': 400,
        'headers': {
            'Content-Type': 'application/json'
        },
        'body': json.dumps({
            'error': 'Invalid request'
        })
    }

def process_job_queues():
    """Process any queued jobs
    
    This would be triggered by a CloudWatch scheduled event
    to handle any jobs that need processing
    """
    
    # In a real implementation, you would:
    # 1. Query DynamoDB for jobs with status 'uploaded'
    # 2. Process each job (similar to handle_s3_event)
    # 3. Update job status in DynamoDB
    
    return {
        'statusCode': 200,
        'body': json.dumps({
            'message': 'Job queue processing completed'
        })
    }

# Add missing imports
import time