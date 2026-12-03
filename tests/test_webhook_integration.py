"""Runs the Lambda worker with AWS and the OCR/LLM services stubbed."""

import importlib
import json
import os
from decimal import Decimal
import sys
import types
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "pdf_processor"))

URL = "https://hooks.example.com/pdf?token=private"


def load_handler():
    stubs = {
        "boto3": mock.MagicMock(),
        "services.ocr_service": types.SimpleNamespace(
            extract_text_from_pdf=mock.Mock()
        ),
        "services.summary_service": types.SimpleNamespace(generate_summary=mock.Mock()),
        "services.storage_service": types.SimpleNamespace(save_file=mock.Mock()),
    }
    with mock.patch.dict(sys.modules, stubs):
        sys.modules.pop("lambda_handler", None)
        module = importlib.import_module("lambda_handler")
    sys.modules.pop("lambda_handler", None)
    return module


def s3_event(job_id="job-1"):
    key = f"uploads/{job_id}/{job_id}.pdf"
    return {"Records": [{"s3": {"bucket": {"name": "pdfs"}, "object": {"key": key}}}]}


class LambdaWorkerTests(unittest.TestCase):
    def setUp(self):
        self.handler = load_handler()
        self.handler.s3 = mock.MagicMock()
        self.handler.jobs_table = mock.MagicMock()
        self.handler.jobs_table.get_item.return_value = {
            "Item": {"job_id": "job-1", "status": "completed", "webhook_url": URL}
        }
        self.handler.extract_text_from_pdf = mock.Mock(return_value="text")
        self.handler.generate_summary = mock.Mock(return_value="summary")
        self.context = mock.Mock()
        self.context.get_remaining_time_in_millis.return_value = 60000

    def statuses(self):
        return [
            call.kwargs["ExpressionAttributeValues"][":status"]
            for call in self.handler.jobs_table.update_item.call_args_list
        ]

    def test_success_sends_summarized_event(self):
        with mock.patch.object(self.handler, "notify_job_outcome") as notify:
            response = self.handler.handle_s3_event(s3_event(), self.context)
        self.assertEqual(response["statusCode"], 200)
        args, kwargs = notify.call_args
        self.assertEqual(args, ("job-1", "document.summarized"))
        self.assertEqual(kwargs["webhook_url"], URL)
        self.assertEqual(kwargs["time_budget_ms"], 55000)
        self.assertTrue(kwargs["summary_path"].endswith("job-1_summary.txt"))

    def test_webhook_crash_does_not_fail_saved_job(self):
        with mock.patch.object(
            self.handler, "notify_job_outcome", side_effect=RuntimeError
        ):
            response = self.handler.handle_s3_event(s3_event(), self.context)
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(self.statuses()[-1], "completed")
        self.assertNotIn("failed", self.statuses())

    def test_failure_sends_sanitized_event_and_reraises(self):
        self.handler.generate_summary.side_effect = RuntimeError(
            "secret internal detail"
        )
        with mock.patch.object(self.handler, "notify_job_outcome") as notify:
            with self.assertRaises(RuntimeError):
                self.handler.handle_s3_event(s3_event(), self.context)
        self.assertEqual(self.statuses()[-1], "failed")
        self.assertEqual(notify.call_args.args[1], "document.failed")
        self.assertNotIn("secret", notify.call_args.kwargs["error"])

    def test_upload_persists_webhook_url(self):
        event = {"body": "pdf", "headers": {"x-webhook-url": URL}}
        response = self.handler.handle_pdf_upload(event)
        self.assertEqual(response["statusCode"], 200)
        item = self.handler.jobs_table.put_item.call_args.kwargs["Item"]
        self.assertEqual(item["webhook_url"], URL)

    def test_upload_rejects_unsafe_url_before_storing(self):
        event = {
            "body": "pdf",
            "headers": {"X-Webhook-Url": "https://169.254.169.254/"},
        }
        response = self.handler.handle_pdf_upload(event)
        self.assertEqual(response["statusCode"], 400)
        self.handler.s3.put_object.assert_not_called()
        self.handler.jobs_table.put_item.assert_not_called()

    def test_status_response_hides_webhook_url(self):
        response = self.handler.get_job_status("job-1")
        self.assertNotIn("webhook_url", json.loads(response["body"]))

    def test_event_log_redacts_webhook_url(self):
        event = {"headers": {"X-Webhook-Url": URL, "accept": "*/*"}}
        self.assertNotIn(
            "private", json.dumps(self.handler.redact_event_for_logging(event))
        )
        self.assertEqual(event["headers"]["X-Webhook-Url"], URL)

    def test_status_serializes_dynamodb_numbers(self):
        self.handler.jobs_table.get_item.return_value = {
            "Item": {
                "job_id": "job-1",
                "created_at": Decimal("1700000000"),
                "score": Decimal("1.5"),
            }
        }
        response = self.handler.get_job_status("job-1")
        self.assertEqual(response["statusCode"], 200)
        body = json.loads(response["body"])
        self.assertEqual(body["created_at"], 1700000000)
        self.assertEqual(body["score"], 1.5)

    def test_upload_creates_job_before_s3_object(self):
        order = mock.Mock()
        order.attach_mock(self.handler.jobs_table.put_item, "put_item")
        order.attach_mock(self.handler.s3.put_object, "put_object")
        self.handler.handle_pdf_upload({"body": "pdf", "headers": {}})
        self.assertEqual(
            [call[0] for call in order.mock_calls], ["put_item", "put_object"]
        )

    def test_failed_s3_upload_removes_job(self):
        self.handler.s3.put_object.side_effect = RuntimeError("s3 down")
        with self.assertRaises(RuntimeError):
            self.handler.handle_pdf_upload({"body": "pdf", "headers": {}})
        self.handler.jobs_table.delete_item.assert_called_once()

    def test_s3_key_is_url_decoded(self):
        event = s3_event()
        event["Records"][0]["s3"]["object"]["key"] = "uploads/job-1/my+file%281%29.pdf"
        with mock.patch.object(self.handler, "notify_job_outcome"):
            self.handler.handle_s3_event(event, self.context)
        self.handler.s3.download_file.assert_called_once()
        self.assertEqual(
            self.handler.s3.download_file.call_args.args[1],
            "uploads/job-1/my file(1).pdf",
        )


class PresignedUploadTests(unittest.TestCase):
    def setUp(self):
        self.handler = load_handler()
        self.handler.s3 = mock.MagicMock()
        self.handler.s3.generate_presigned_post.return_value = {
            "url": "https://pdfs.s3.amazonaws.com/",
            "fields": {"key": "uploads/x/x.pdf", "policy": "p", "Content-Type": "application/pdf"},
        }
        self.handler.jobs_table = mock.MagicMock()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MAX_UPLOAD_MB", None)

    def request(self, headers=None):
        return self.handler.lambda_handler(
            {
                "routeKey": "POST /uploads",
                "requestContext": {"http": {"method": "POST"}},
                "headers": headers or {},
            },
            None,
        )

    def test_returns_presigned_post_and_creates_job(self):
        response = self.request({"X-Webhook-Url": URL})
        self.assertEqual(response["statusCode"], 200)
        body = json.loads(response["body"])
        self.assertEqual(body["status"], "awaiting_upload")
        self.assertEqual(body["upload"]["url"], "https://pdfs.s3.amazonaws.com/")
        self.assertEqual(body["max_bytes"], 50 * 1024 * 1024)

        item = self.handler.jobs_table.put_item.call_args.kwargs["Item"]
        self.assertEqual(item["job_id"], body["job_id"])
        self.assertEqual(item["status"], "awaiting_upload")
        self.assertEqual(item["webhook_url"], URL)
        self.assertGreater(item["expires_at"], item["created_at"])

        presign = self.handler.s3.generate_presigned_post.call_args.kwargs
        job_id = body["job_id"]
        self.assertEqual(presign["Key"], f"uploads/{job_id}/{job_id}.pdf")
        self.assertIn(["content-length-range", 1, 50 * 1024 * 1024], presign["Conditions"])
        self.assertIn({"Content-Type": "application/pdf"}, presign["Conditions"])
        self.assertEqual(presign["ExpiresIn"], 900)

    def test_upload_limit_setting(self):
        os.environ["MAX_UPLOAD_MB"] = "5"
        self.request()
        conditions = self.handler.s3.generate_presigned_post.call_args.kwargs["Conditions"]
        self.assertIn(["content-length-range", 1, 5 * 1024 * 1024], conditions)

    def test_rejects_unsafe_webhook_url_before_creating_job(self):
        response = self.request({"x-webhook-url": "https://169.254.169.254/"})
        self.assertEqual(response["statusCode"], 400)
        self.handler.jobs_table.put_item.assert_not_called()
        self.handler.s3.generate_presigned_post.assert_not_called()

    def test_processing_clears_expiry(self):
        handler = load_handler()
        handler.s3 = mock.MagicMock()
        handler.jobs_table = mock.MagicMock()
        handler.jobs_table.get_item.return_value = {"Item": {"job_id": "job-1"}}
        handler.extract_text_from_pdf = mock.Mock(return_value="text")
        handler.generate_summary = mock.Mock(return_value="summary")
        with mock.patch.object(handler, "notify_job_outcome"):
            handler.handle_s3_event(s3_event(), None)
        first_update = handler.jobs_table.update_item.call_args_list[0].kwargs
        self.assertEqual(first_update["ExpressionAttributeValues"][":status"], "ocr_processing")
        self.assertIn("remove expires_at", first_update["UpdateExpression"])


def failed_invocation_event(job_id="job-1", error_type="Runtime.OutOfMemory"):
    """An SQS event carrying Lambda's record of a failed async S3 invocation."""
    record = {
        "version": "1.0",
        "requestContext": {"condition": "RetriesExhausted", "approximateInvokeCount": 1},
        "requestPayload": s3_event(job_id),
        "responseContext": {"statusCode": 200, "functionError": "Unhandled"},
        "responsePayload": {"errorType": error_type, "errorMessage": "detail"},
    }
    return {
        "Records": [
            {"messageId": "m-1", "eventSource": "aws:sqs", "body": json.dumps(record)}
        ]
    }


class ConditionalCheckFailed(Exception):
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class FailedInvocationTests(unittest.TestCase):
    def setUp(self):
        self.handler = load_handler()
        self.handler.jobs_table = mock.MagicMock()
        self.handler.jobs_table.get_item.return_value = {
            "Item": {"job_id": "job-1", "status": "failed", "webhook_url": URL}
        }
        quiet = mock.patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)

    def test_out_of_memory_marks_job_failed_and_notifies(self):
        with mock.patch.object(self.handler, "notify_job_outcome") as notify:
            response = self.handler.lambda_handler(failed_invocation_event(), None)
        self.assertEqual(json.loads(response["body"]), {"failed_jobs": ["job-1"]})
        update = self.handler.jobs_table.update_item.call_args.kwargs
        self.assertEqual(update["Key"], {"job_id": "job-1"})
        self.assertEqual(update["ExpressionAttributeValues"][":failed"], "failed")
        self.assertIn("Runtime.OutOfMemory", update["ExpressionAttributeValues"][":error"])
        self.assertIn("NOT #status IN", update["ConditionExpression"])
        args, kwargs = notify.call_args
        self.assertEqual(args, ("job-1", "document.failed"))
        self.assertEqual(kwargs["error"], "Document processing failed")

    def test_finished_job_is_not_notified_again(self):
        self.handler.jobs_table.update_item.side_effect = ConditionalCheckFailed()
        with mock.patch.object(self.handler, "notify_job_outcome") as notify:
            response = self.handler.lambda_handler(failed_invocation_event(), None)
        self.assertEqual(json.loads(response["body"]), {"failed_jobs": []})
        notify.assert_not_called()

    def test_timeout_without_error_type_uses_condition(self):
        event = failed_invocation_event()
        body = json.loads(event["Records"][0]["body"])
        body["responsePayload"] = None
        event["Records"][0]["body"] = json.dumps(body)
        with mock.patch.object(self.handler, "notify_job_outcome"):
            self.handler.lambda_handler(event, None)
        error = self.handler.jobs_table.update_item.call_args.kwargs[
            "ExpressionAttributeValues"
        ][":error"]
        self.assertIn("RetriesExhausted", error)

    def test_unreadable_message_and_other_keys_are_skipped(self):
        event = failed_invocation_event()
        event["Records"].append({"messageId": "m-2", "eventSource": "aws:sqs", "body": "not json"})
        body = json.loads(event["Records"][0]["body"])
        body["requestPayload"]["Records"][0]["s3"]["object"]["key"] = "output/job-1/x.md"
        event["Records"][0]["body"] = json.dumps(body)
        with mock.patch.object(self.handler, "notify_job_outcome") as notify:
            response = self.handler.lambda_handler(event, None)
        self.assertEqual(response["statusCode"], 200)
        self.handler.jobs_table.update_item.assert_not_called()
        notify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
