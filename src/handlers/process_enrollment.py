"""ProcessEnrollment Lambda entry point."""

import os

from src.repositories.enrollment import enrollment_repository
from src.services.process_enrollment import parse_event, process_enrollment


def lambda_handler(event, context):
    req, validations, fault = parse_event(
        event, faults_enabled=os.getenv("ENABLE_ENROLLMENT_TEST_FAULTS") == "true"
    )
    return process_enrollment(req, validations, enrollment_repository(), fault)
