"""Finalize a registration from its persisted course decisions."""

import random
import time
from datetime import UTC, datetime

from botocore.exceptions import ConnectionClosedError, ReadTimeoutError

from src.models.registration import FinalizationRequest
from src.repositories.registration import RegistrationRepository, TransactionConflict
from src.services.registration_outcomes import (
    FINAL_STATUSES,
    UnresolvedItemsError,
    course_outcomes,
    final_status,
)

STUDENT_REASONS = ("STUDENT_NOT_FOUND", "STUDENT_NOT_ACTIVE", "OUTSTANDING_TUITION")
MAX_ATTEMPTS = 3


class OwnershipError(RuntimeError):
    """The calling execution cannot finalize this registration."""


def parse_event(event: dict) -> FinalizationRequest:
    if not isinstance(event, dict):
        raise ValueError("Expected a finalization event")
    for field in ("registrationId", "executionId"):
        value = event.get(field)
        if not isinstance(value, str) or not value or value.strip() != value:
            raise ValueError(f"Invalid {field}")
    reason = event.get("rejectionReason")
    if reason is not None and reason not in STUDENT_REASONS:
        raise ValueError("Expected a student-level rejectionReason")
    return FinalizationRequest(event["registrationId"], event["executionId"], reason)


def _finalize_once(request: FinalizationRequest, repo: RegistrationRepository) -> dict:
    header = repo.get_request(request.registration_id)
    if header.get("processingExecutionId") != request.execution_id:
        raise OwnershipError("Execution does not own this registration")
    completed = header.get("status") in FINAL_STATUSES
    if not completed and header.get("status") != "PROCESSING":
        raise OwnershipError("Registration is not processing")
    if not header.get("studentId") or not header.get("semester"):
        raise RuntimeError("Registration is missing its student or semester")

    items = repo.list_items(request.registration_id)
    # A replay must reflect the committed outcome, even if the caller changes paths.
    outcomes = course_outcomes(items, None if completed else request.rejection_reason)
    status = final_status(outcomes)
    if completed:
        if header["status"] != status or not header.get("processedAt"):
            raise RuntimeError("Inconsistent completed registration")
        processed_at = header["processedAt"]
    else:
        processed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        repo.finalize(request, items, status, processed_at)

    return {
        "registrationId": request.registration_id,
        "studentId": header["studentId"],
        "semester": header["semester"],
        "status": status,
        "processedAt": processed_at,
        "items": outcomes,
    }


def finalize_registration(request: FinalizationRequest, repo: RegistrationRepository) -> dict:
    for attempt in range(MAX_ATTEMPTS):
        try:
            return _finalize_once(request, repo)
        except (TransactionConflict, ReadTimeoutError, ConnectionClosedError):
            if attempt == MAX_ATTEMPTS - 1:
                raise
            # Re-read ownership and all decisions, including any winning commit.
            time.sleep(random.uniform(0, 0.025 * 2 ** attempt))
