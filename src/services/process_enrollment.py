"""Sequential, retry-safe decisions for an owned registration."""

import random
import time
from datetime import time as meeting_time
from decimal import Decimal

from botocore.exceptions import ConnectionClosedError, ReadTimeoutError

from src.models.enrollment import EnrollmentRequest, SemesterSnapshot
from src.repositories.enrollment import EnrollmentConflict, EnrollmentRepository

MAX_ATTEMPTS = 4
PRELIMINARY_REASONS = {
    "COURSE_NOT_FOUND", "SECTION_NOT_FOUND", "PREREQUISITE_NOT_MET", "SECTION_FULL",
}


class OwnershipError(RuntimeError):
    """The caller no longer owns a processing request."""


class TemporaryEnrollmentFailure(RuntimeError):
    """Controlled T9 failure."""


class PermanentEnrollmentFailure(RuntimeError):
    """Controlled T10 failure."""


def parse_event(event: dict, *, faults_enabled: bool) -> tuple[EnrollmentRequest, dict, str | None]:
    if not isinstance(event, dict):
        raise ValueError("Expected an enrollment event")
    for field in ("registrationId", "executionId", "studentId", "semester"):
        value = event.get(field)
        if not isinstance(value, str) or not value or value.strip() != value:
            raise ValueError(f"Invalid {field}")
    req = EnrollmentRequest(
        event["registrationId"], event["executionId"], event["studentId"], event["semester"]
    )
    fault = event.get("testFault")
    if fault is not None and (not faults_enabled or fault not in ("T9", "T10")):
        raise ValueError("Enrollment fault simulation is disabled or unknown")

    results = event.get("validationResults")
    if not isinstance(results, list) or len(results) > 98:
        raise ValueError("Expected validationResults from ValidateCourse")
    validations = {}
    for row in results:
        if not isinstance(row, dict):
            raise ValueError("Invalid course result")
        index = row.get("itemIndex")
        if type(index) is not int or not 0 <= index < 98 or index in validations:
            raise ValueError("Invalid or duplicate itemIndex")
        valid, reason = row.get("valid"), row.get("rejectionReason")
        if (
            not isinstance(valid, bool)
            or (valid and reason is not None)
            or (not valid and (not isinstance(reason, str) or reason not in PRELIMINARY_REASONS))
        ):
            raise ValueError("Inconsistent course validation result")
        validations[index] = row
    return req, validations, fault


def _owned_request(repo, req) -> dict:
    header = repo.request(req)
    if (
        header.get("status") != "PROCESSING"
        or header.get("processingExecutionId") != req.execution_id
        or header.get("studentId") != req.student_id
        or header.get("semester") != req.semester
    ):
        raise OwnershipError("Expected a PROCESSING request owned by this execution")
    return header


def _check_item(item, validation) -> None:
    index = _number(item, "itemIndex", whole=True)
    if index >= 98:
        raise RuntimeError("Invalid RegistrationItems.itemIndex")
    if item.get("status") not in ("APPROVED", "REJECTED", "PENDING"):
        raise RuntimeError("Invalid RegistrationItems.status")
    if validation is None:
        if item["status"] == "PENDING":
            raise ValueError("Missing validation for a pending item")
    elif any(validation.get(k) != item[k] for k in ("itemIndex", "courseId", "sectionId")):
        raise ValueError("Validation does not match the stored registration item")


def _number(record, field: str, *, whole=False) -> Decimal:
    value = record.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise RuntimeError(f"Missing or invalid {field}")
    value = Decimal(value)
    if not value.is_finite() or value < 0 or (whole and value != int(value)):
        raise RuntimeError(f"Invalid {field}")
    return value


def _meetings(section: dict) -> list[tuple]:
    schedule = section.get("schedule")
    if not isinstance(schedule, list):
        raise RuntimeError("Missing or invalid section schedule")
    meetings = []
    for entry in schedule:
        try:
            day = entry["day"].strip().upper()
            start = meeting_time.fromisoformat(entry["startTime"])
            end = meeting_time.fromisoformat(entry["endTime"])
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise RuntimeError("Invalid weekly meeting") from exc
        if not day or start.tzinfo or end.tzinfo or start >= end:
            raise RuntimeError("Expected a same-day meeting in local time")
        meetings.append((day, start, end))
    return meetings


def _overlaps(repo, semester, section, enrollments) -> bool:
    requested = _meetings(section)
    for enrollment in enrollments:
        existing = repo.catalog.section(
            semester, enrollment["courseId"], enrollment["sectionId"]
        )
        if existing is None:
            raise RuntimeError("An existing enrollment references a missing section")
        for day, start, end in _meetings(existing):
            for other_day, other_start, other_end in requested:
                if day == other_day and start < other_end and other_start < end:
                    return True
    return False


def _attempt(repo, req, item, validation, inject_once) -> str | None:
    """Persist one decision. Return a rejection reason or None on approval."""
    # Every change to the enrollment set must also advance this version.
    semester = repo.semester(req)
    snapshot = SemesterSnapshot(
        int(_number(semester, "version", whole=True)), _number(semester, "registeredCredits")
    )
    enrollments = repo.enrollments(req)
    course_id = item["courseId"]
    existing = next((e for e in enrollments if e["courseId"] == course_id), None)

    def reject(reason: str) -> str:
        repo.reject(req, item, snapshot, reason)
        return reason

    if existing is not None:
        if existing["registrationId"] != req.registration_id:
            return reject("ALREADY_ENROLLED")
        if existing["sectionId"] != item["sectionId"]:
            raise RuntimeError("Existing enrollment has a different section for this request")
        repo.confirm_existing(req, item)
        return None

    if not validation["valid"]:
        return reject(validation["rejectionReason"])

    course = repo.catalog.course(course_id)
    if course is None:
        return reject("COURSE_NOT_FOUND")
    section = repo.catalog.section(req.semester, course_id, item["sectionId"])
    if section is None:
        return reject("SECTION_NOT_FOUND")
    if _overlaps(repo, req.semester, section, enrollments):
        return reject("TIMETABLE_CONFLICT")

    credits = _number(course, "credits")
    limit = _number(repo.student(req), "maxCredits")
    if snapshot.total_with(credits) > limit:
        return reject("CREDIT_LIMIT_EXCEEDED")
    if _number(section, "enrolledCount", whole=True) >= _number(section, "capacity", whole=True):
        return reject("SECTION_FULL")

    if inject_once:
        repo.mark_transient_failure(req, item)
        raise TemporaryEnrollmentFailure("T9 fault before the second enrollment")
    repo.approve(req, item, snapshot, credits, section)
    return None


def _decide(repo, req, item, validation, header, second_write):
    for attempt in range(MAX_ATTEMPTS):
        if attempt:
            time.sleep(random.uniform(0, 0.025 * 2 ** (attempt - 1)))
            header = _owned_request(repo, req)
            item = repo.item(req, item["itemIndex"])
            _check_item(item, validation)
        if item["status"] != "PENDING":
            return item
        try:
            inject = second_write and not header["transientFailureInjected"]
            reason = _attempt(repo, req, item, validation, inject)
        except (EnrollmentConflict, ReadTimeoutError, ConnectionClosedError):
            if attempt == MAX_ATTEMPTS - 1:
                raise
            continue
        if reason is not None:
            return {**item, "status": "REJECTED", "rejectionReason": reason}
        return {**item, "status": "APPROVED"}


def process_enrollment(
    req: EnrollmentRequest, validations: dict, repo: EnrollmentRepository, fault: str | None
) -> dict:
    header = _owned_request(repo, req)
    items = sorted(repo.items(req), key=lambda row: row["itemIndex"])
    if not items or len(items) > 98:
        raise RuntimeError("Invalid number of stored registration items")
    # Check the complete Map output before making any changes.
    if validations.keys() - {item["itemIndex"] for item in items}:
        raise ValueError("Validation references an unknown item")
    for item in items:
        _check_item(item, validations.get(item["itemIndex"]))

    if fault == "T10" and any(item["status"] == "PENDING" for item in items):
        raise PermanentEnrollmentFailure("T10 fault before enrollment")

    results = []
    approved = 0
    for item in items:
        index = int(item["itemIndex"])
        decided = _decide(
            repo, req, item, validations.get(index), header,
            second_write=fault == "T9" and approved == 1,
        )
        if decided["status"] == "APPROVED":
            approved += 1
        results.append({
            "itemIndex": index,
            "courseId": decided["courseId"],
            "sectionId": decided["sectionId"],
            "status": decided["status"],
            "rejectionReason": decided.get("rejectionReason"),
        })
    return {"registrationId": req.registration_id, "items": results}
