"""HandleFailure Lambda entry point."""

from src.repositories.registration import registration_repository
from src.services.handle_failure import handle_failure, parse_event


def lambda_handler(event, context):
    request = parse_event(event)
    return handle_failure(request, registration_repository())
