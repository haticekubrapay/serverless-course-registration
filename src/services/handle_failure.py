"""Record an exhausted technical failure without changing course decisions."""

from datetime import UTC, datetime

from src.models.registration import FailureRequest
from src.repositories.registration import RegistrationRepository, TransactionConflict


def parse_event(event: dict) -> FailureRequest:
    if not isinstance(event, dict):
        raise ValueError("Expected a failure event")
    for field in ("registrationId", "executionId"):
        value = event.get(field)
        if not isinstance(value, str) or not value or value.strip() != value:
            raise ValueError(f"Invalid {field}")
    error = event.get("error")
    if not isinstance(error, dict):
        raise ValueError("Expected a Step Functions error object")
    name, cause = error.get("Error"), error.get("Cause", "")
    if not isinstance(name, str) or not name.strip() or not isinstance(cause, str):
        raise ValueError("Expected a nonblank error.Error and optional string error.Cause")
    return FailureRequest(event["registrationId"], event["executionId"], name[:256], cause[:4096])


def _existing_result(request: FailureRequest, header: dict | None) -> dict | None:
    result = {"registrationId": request.registration_id, "action": "SKIPPED"}
    if header is None or header.get("processingExecutionId") != request.execution_id:
        return result
    if header["status"] == "PROCESSING":
        return None
    if header["status"] == "FAILED":
        return {**result, "action": "ALREADY_FAILED", "status": "FAILED",
                "processedAt": header["processedAt"]}
    return result


def handle_failure(request: FailureRequest, repo: RegistrationRepository) -> dict:
    existing = _existing_result(request, repo.find_request(request.registration_id))
    if existing:
        return existing

    processed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    if not repo.mark_failed(request, processed_at):
        # A competing finalizer, recovery or failure handler won the write.
        existing = _existing_result(request, repo.find_request(request.registration_id))
        if existing:
            return existing
        raise TransactionConflict("Registration changed while handling failure")
    return {
        "registrationId": request.registration_id,
        "action": "FAILED",
        "status": "FAILED",
        "processedAt": processed_at,
    }
