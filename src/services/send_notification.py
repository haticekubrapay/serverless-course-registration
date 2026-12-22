"""Simulate delivery of a finalized registration through one structured log."""

import json
import logging
import time

from src.repositories.registration import RegistrationRepository
from src.services.registration_outcomes import FINAL_STATUSES, course_outcomes, final_status

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
LEASE_SECONDS = 60


class NotificationBusy(RuntimeError):
    """A concurrent attempt owns delivery. The caller may retry later."""


def parse_event(event: dict) -> str:
    key = event.get("registrationId") if isinstance(event, dict) else None
    if not isinstance(key, str) or not key or key.strip() != key:
        raise ValueError("Expected registrationId")
    return key


def _emit(header: dict, items: list[dict]) -> None:
    outcomes = course_outcomes(items, None)
    if final_status(outcomes) != header["status"]:
        raise RuntimeError("Registration status disagrees with persisted decisions")
    if any(i["status"] == "REJECTED" and not i["rejectionReason"] for i in outcomes):
        raise RuntimeError("Rejected course is missing its reason")
    outcome = header["status"].replace("_", " ").lower()
    notification = {
        "event": "student_registration_notification",
        "simulated": True,
        "registrationId": header["registrationId"],
        "studentId": header["studentId"],
        "semester": header["semester"],
        "status": header["status"],
        "message": f"Your course registration for {header['semester']} was {outcome}.",
        "items": outcomes,
    }
    logger.info(json.dumps(notification, ensure_ascii=False, separators=(",", ":")))


def _result(header: dict, action: str) -> dict:
    return {
        "registrationId": header["registrationId"],
        "status": header["status"],
        "notificationStatus": "SENT",
        "action": action,
    }


def _resolve_race(repo: RegistrationRepository, registration_id: str) -> dict:
    current = repo.get_request(registration_id)
    if current["notificationStatus"] == "SENT":
        return _result(current, "SKIPPED")
    raise NotificationBusy("Notification claim changed. Retry after the active attempt.")


def send_notification(registration_id: str, repo: RegistrationRepository) -> dict:
    header = repo.get_request(registration_id)
    if header["status"] not in FINAL_STATUSES or not header.get("processedAt"):
        raise ValueError("Notification requires a finalized registration")
    if header["notificationStatus"] == "SENT":
        return _result(header, "SKIPPED")
    if header["notificationStatus"] not in ("PENDING", "FAILED"):
        raise RuntimeError("Invalid notificationStatus")

    now = int(time.time())
    if header.get("notificationLeaseUntil", 0) > now:
        raise NotificationBusy("Notification attempt is in progress")
    expires = now + LEASE_SECONDS
    if not repo.claim_notification(header, expires):
        return _resolve_race(repo, registration_id)

    try:
        _emit(header, repo.list_items(registration_id))
    except Exception:
        # Only this attempt may release its claim or record delivery failure.
        repo.finish_notification(header, expires, "FAILED")
        raise

    # A lost acknowledgement must never cause a compensating FAILED update.
    if not repo.finish_notification(header, expires, "SENT"):
        return _resolve_race(repo, registration_id)
    return _result(header, "SENT")
