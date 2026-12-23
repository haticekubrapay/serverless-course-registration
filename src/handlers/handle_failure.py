"""HandleFailure Lambda entry point."""

from src.handlers.aws_errors import classify_aws_errors
from src.repositories.registration import registration_repository
from src.services.handle_failure import handle_failure, parse_event


@classify_aws_errors
def lambda_handler(event, context):
    request = parse_event(event)
    return handle_failure(request, registration_repository())
