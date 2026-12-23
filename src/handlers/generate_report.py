"""GenerateReport Lambda entry point."""

import json
import logging
import os

from src.handlers.aws_errors import classify_aws_errors
from src.repositories.report import report_repository
from src.services.generate_report import generate_report

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


@classify_aws_errors
def lambda_handler(event, context):
    try:
        bucket = os.getenv("REPORT_BUCKET", "").strip()
        if not bucket:
            raise RuntimeError("REPORT_BUCKET is required")
        result = generate_report(report_repository(), bucket)
    except Exception as exc:
        logger.error(json.dumps({
            "event": "registration_report_failed",
            "errorType": type(exc).__name__,
            "requestId": getattr(context, "aws_request_id", None),
        }))
        raise
    logger.info(json.dumps({"event": "registration_report_stored", **result}))
    return result
