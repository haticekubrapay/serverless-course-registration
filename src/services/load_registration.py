"""Validate requests and decide which invocation can start processing."""

import json
from datetime import UTC, datetime

from src.models.registration import Course, RegistrationRequest
from src.repositories.registration import RegistrationRepository, TransactionConflict

# One configuration check, one request and one operation per course.
MAX_COURSES = 98
COMPLETED = {"APPROVED", "PARTIALLY_APPROVED", "REJECTED"}


class InvalidRegistration(ValueError):
    """The submission cannot be accepted as supplied."""


class RegistrationConflict(ValueError):
    """This registration ID belongs to a different submission."""


def _unique_fields(pairs: list[tuple]) -> dict:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise InvalidRegistration("Duplicate JSON field")
    return record


def _identifier(record: dict, field: str, max_bytes: int) -> str:
    value = record.get(field)
    if not isinstance(value, str) or not value or value.strip() != value:
        raise InvalidRegistration(f"{field} must be a nonblank string without outer spaces")
    if field in {"studentId", "semester", "courseId"} and "#" in value:
        raise InvalidRegistration(f"{field} cannot contain #")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise InvalidRegistration(f"{field} contains invalid Unicode") from exc
    if size > max_bytes:
        raise InvalidRegistration(f"{field} exceeds the DynamoDB key size limit")
    return value


def parse_registration(raw: bytes) -> RegistrationRequest:
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidRegistration("Expected UTF-8 JSON") from exc

    if not isinstance(data, dict) or set(data) != {
        "registrationId", "studentId", "semester", "courses"
    }:
        raise InvalidRegistration("Expected registrationId, studentId, semester and courses")

    registration_id = _identifier(data, "registrationId", 2048)
    semester = _identifier(data, "semester", 1024)
    # Leave space for the separator and semester in each composite partition key.
    component_limit = 2048 - 1 - len(semester.encode("utf-8"))
    student_id = _identifier(data, "studentId", component_limit)
    entries = data["courses"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_COURSES:
        raise InvalidRegistration(f"courses must be an array of 1 to {MAX_COURSES} entries")

    courses = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"courseId", "sectionId"}:
            raise InvalidRegistration("Each course requires courseId and sectionId")
        course_id = _identifier(entry, "courseId", min(1024, component_limit))
        courses.append(Course(course_id, _identifier(entry, "sectionId", 1024)))
    return RegistrationRequest(registration_id, student_id, semester, tuple(courses))


def _result(action: str, header: dict, items: list[dict]) -> dict:
    # A concurrent notification attempt may hold a DynamoDB numeric lease.
    header = {key: value for key, value in header.items() if key != "notificationLeaseUntil"}
    should_process = action in {"CREATED", "RESUMED", "RETRY"}
    pending, completed = [], []
    for item in items:
        course = {
            "itemIndex": int(item["itemIndex"]),
            "courseId": item["courseId"],
            "sectionId": item["sectionId"],
            "status": item["status"],
        }
        if "rejectionReason" in item:
            course["rejectionReason"] = item["rejectionReason"]
        if item["status"] == "PENDING":
            pending.append(course)
        else:
            completed.append(course)
    return {
        **header,
        "action": action,
        "shouldProcess": should_process,
        "pendingCourses": pending if should_process else [],
        "completedCourses": completed,
    }


def _initial_records(
    request: RegistrationRequest, digest: str, execution_id: str
) -> tuple[dict, list[dict]]:
    header = {
        "registrationId": request.registration_id,
        "studentId": request.student_id,
        "semester": request.semester,
        "requestHash": digest,
        "processingExecutionId": execution_id,
        "status": "PROCESSING",
        "notificationStatus": "PENDING",
        "createdAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "transientFailureInjected": False,
    }
    items = []
    seen = set()
    for index, course in enumerate(request.courses):
        item = {
            "registrationId": request.registration_id,
            "itemIndex": index,
            **course.as_dict(),
            "status": "PENDING",
        }
        if course.course_id in seen:
            item["status"] = "REJECTED"
            item["rejectionReason"] = "COURSE_ALREADY_SELECTED"
        seen.add(course.course_id)
        items.append(item)
    return header, items


def _load_once(
    request: RegistrationRequest, repo: RegistrationRepository, execution_id: str
) -> dict:
    digest = request.request_hash()
    config, header, items = repo.snapshot(request)
    if header:
        if header["requestHash"] != digest:
            raise RegistrationConflict("registrationId already has a different requestHash")
        status = header["status"]
        if status == "PROCESSING" and header.get("processingExecutionId") != execution_id:
            return _result("IN_PROGRESS", header, [])
        if status not in COMPLETED | {"FAILED", "PROCESSING"}:
            raise RuntimeError("Unexpected registration status")
        for course, item in zip(request.courses, items, strict=True):
            if (
                item.get("courseId") != course.course_id
                or item.get("sectionId") != course.section_id
                or item.get("status") not in {"PENDING", "APPROVED", "REJECTED"}
            ):
                raise RuntimeError("Missing or inconsistent registration item")
        if status == "PROCESSING":
            return _result("RETRY", header, items)
        if status in COMPLETED:
            return _result("COMPLETED", header, items)
    elif any(items):
        raise RuntimeError("Registration items exist without their parent request")

    if not config.get("value"):
        raise RuntimeError("Missing ACTIVE_SEMESTER configuration")
    if request.semester != config["value"]:
        raise InvalidRegistration("semester does not match ACTIVE_SEMESTER")

    if not header:
        header, items = _initial_records(request, digest, execution_id)
        repo.create(header, items)
        return _result("CREATED", header, items)

    repo.resume(header, items, execution_id)
    header["status"] = "PROCESSING"
    header["processingExecutionId"] = execution_id
    header.pop("processedAt", None)
    header.pop("failureDetails", None)
    return _result("RESUMED", header, items)


def load_registration(
    request: RegistrationRequest, repo: RegistrationRepository, execution_id: str
) -> dict:
    try:
        return _load_once(request, repo, execution_id)
    except TransactionConflict:
        # A concurrent invocation may now own the request. Re-read before retrying.
        return _load_once(request, repo, execution_id)
