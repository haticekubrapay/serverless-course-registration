"""FinalizeRegistration Lambda entry point."""

from functools import cache

import boto3

from src.handlers.aws_errors import classify_aws_errors
from src.repositories.registration import RegistrationRepository
from src.services.finalize_registration import finalize_registration, parse_event


@cache
def _repository() -> RegistrationRepository:
    return RegistrationRepository(boto3.client("dynamodb"))


@classify_aws_errors
def lambda_handler(event, context):
    request = parse_event(event)
    return finalize_registration(request, _repository())
