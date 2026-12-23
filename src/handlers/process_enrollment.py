"""ProcessEnrollment Lambda entry point."""

import os

from src.handlers.aws_errors import classify_aws_errors
from src.repositories.enrollment import enrollment_repository
from src.services.process_enrollment import parse_event, process_enrollment


@classify_aws_errors
def lambda_handler(event, context):
    req, validations, fault = parse_event(
        event, faults_enabled=os.getenv("ENABLE_ENROLLMENT_TEST_FAULTS") == "true"
    )
    return process_enrollment(req, validations, enrollment_repository(), fault)
