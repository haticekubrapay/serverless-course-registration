"""Expose a stable Lambda error name for retryable AWS service responses."""

from functools import wraps

from botocore.exceptions import ClientError


class TransientAwsError(ClientError):
    """An AWS service failure eligible for workflow retry after SDK retries."""


_TRANSIENT_CODES = {
    "InternalError", "InternalServerError", "ProvisionedThroughputExceededException",
    "RequestLimitExceeded", "RequestTimeout", "RequestTimeoutException",
    "ServiceUnavailable", "SlowDown", "Throttling", "ThrottlingException",
    "TransactionInProgressException",
}


def classify_aws_errors(handler):
    # Classify only exceptions escaping the handler, after repository conflict handling.
    @wraps(handler)
    def invoke(event, context):
        try:
            return handler(event, context)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in _TRANSIENT_CODES or status in (408, 429, 500, 502, 503, 504):
                raise TransientAwsError(exc.response, exc.operation_name) from exc
            raise

    return invoke
