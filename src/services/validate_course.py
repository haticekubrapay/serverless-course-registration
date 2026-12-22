"""Validate one pending selection without reserving a seat."""

from decimal import Decimal

from src.models.course_validation import PendingCourse
from src.repositories.course_validation import CourseValidationRepository
from src.services.student_checks import student_id_from_event


def _valid_id(value: object, *, allow_hash: bool = False) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and (allow_hash or "#" not in value)
        and len(value.encode("utf-8")) <= 1024
    )


def parse_pending_course(event: dict) -> PendingCourse:
    student_id = student_id_from_event(event)
    for field in ("semester", "courseId", "sectionId"):
        if not _valid_id(event.get(field), allow_hash=field == "sectionId"):
            raise ValueError(f"Expected a valid {field}")
    semester = event["semester"]
    course_id = event["courseId"]
    if len(f"{semester}#{course_id}".encode("utf-8")) > 2048:
        raise ValueError("semesterCourseId exceeds the DynamoDB partition key limit")
    index = event.get("itemIndex")
    if type(index) is not int or not 0 <= index < 98:
        raise ValueError("Expected an integer itemIndex from 0 through 97")
    if event.get("status", "PENDING") != "PENDING":
        raise ValueError("Only PENDING items can be validated")
    return PendingCourse(student_id, semester, index, course_id, event["sectionId"])


def _seat_count(section: dict, field: str) -> int:
    value = section.get(field)
    if (
        isinstance(value, bool)
        or not isinstance(value, (Decimal, int))
        or value < 0
        or value != int(value)
    ):
        raise RuntimeError(f"Missing or invalid CourseSections.{field}")
    return int(value)


def validate_course(item: PendingCourse, repo: CourseValidationRepository) -> dict:
    course = repo.course(item.course_id)
    if course is None:
        return item.result("COURSE_NOT_FOUND")

    section = repo.section(item.semester, item.course_id, item.section_id)
    if section is None:
        return item.result("SECTION_NOT_FOUND")

    prerequisites = course.get("prerequisites")
    if not isinstance(prerequisites, list) or not all(_valid_id(p) for p in prerequisites):
        raise RuntimeError("Missing or invalid Courses.prerequisites")

    for prerequisite in dict.fromkeys(prerequisites):
        history = repo.history(item.student_id, prerequisite)
        if history is None or history.get("status") in ("FAILED", "IN_PROGRESS", "WITHDRAWN"):
            return item.result("PREREQUISITE_NOT_MET")
        if history.get("status") != "PASSED":
            raise RuntimeError("Missing or invalid AcademicHistory.status")

    # ProcessEnrollment must enforce capacity again at write time.
    if _seat_count(section, "enrolledCount") >= _seat_count(section, "capacity"):
        return item.result("SECTION_FULL")
    return item.result()
