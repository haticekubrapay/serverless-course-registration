"""Lambda entry point for one registration object."""

from functools import cache
from urllib.parse import unquote_plus

import boto3

from src.handlers.aws_errors import classify_aws_errors
from src.models.registration import LoadRegistrationInput
from src.repositories.registration import RegistrationRepository
from src.repositories.registration_source import read_registration
from src.services.load_registration import load_registration, parse_registration


@cache
def _client(service: str):
    return boto3.client(service)


def _parse_event(event: dict) -> LoadRegistrationInput:
    if not isinstance(event, dict):
        raise ValueError("Expected an S3 object location")
    execution_id = event.get("executionId")
    if not isinstance(execution_id, str) or not execution_id or execution_id.strip() != execution_id:
        raise ValueError("Expected a nonblank Step Functions executionId")
    if "Records" in event:
        records = event["Records"]
        if not isinstance(records, list) or len(records) != 1:
            raise ValueError("Expected exactly one S3 record per invocation")
        try:
            source = records[0]["s3"]
            bucket = source["bucket"]["name"]
            key = unquote_plus(source["object"]["key"])
            version = source["object"].get("versionId")
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError("Invalid S3 record") from exc
    else:
        bucket, key, version = event.get("bucket"), event.get("key"), event.get("versionId")
    if not all(isinstance(value, str) and value.strip() for value in (bucket, key)):
        raise ValueError("Expected nonempty S3 bucket and key")
    if not key.startswith("registrations/") or key.endswith("/"):
        raise ValueError("Expected an object under registrations/")
    if version is not None and (not isinstance(version, str) or not version.strip()):
        raise ValueError("Invalid S3 versionId")
    return LoadRegistrationInput(execution_id, bucket, key, version)


@classify_aws_errors
def lambda_handler(event, context):
    invocation = _parse_event(event)
    raw = read_registration(_client("s3"), invocation)
    request = parse_registration(raw)
    repo = RegistrationRepository(_client("dynamodb"))
    return load_registration(request, repo, invocation.execution_id)
