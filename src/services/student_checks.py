"""Independent student validation rules for course registration."""

from src.models.validation import ValidationResult
from src.repositories.students import StudentsRepository


def student_id_from_event(event: dict) -> str:
    student_id = event.get("studentId") if isinstance(event, dict) else None
    if (
        not isinstance(student_id, str)
        or not student_id
        or student_id != student_id.strip()
        or "#" in student_id
        or len(student_id.encode("utf-8")) > 2048
    ):
        raise ValueError("Expected a valid studentId")
    return student_id


def check_eligibility(student_id: str, repo: StudentsRepository) -> ValidationResult:
    student = repo.get(student_id)
    if student is None:
        return ValidationResult(student_id, "ELIGIBILITY", "STUDENT_NOT_FOUND")

    status = student.get("status")
    if status == "ACTIVE":
        return ValidationResult(student_id, "ELIGIBILITY")
    if status in ("INACTIVE", "SUSPENDED", "GRADUATED"):
        return ValidationResult(student_id, "ELIGIBILITY", "STUDENT_NOT_ACTIVE")
    raise RuntimeError("Missing or invalid Students.status")


def check_tuition(student_id: str, repo: StudentsRepository) -> ValidationResult:
    student = repo.get(student_id)
    if student is None:
        return ValidationResult(student_id, "TUITION", "STUDENT_NOT_FOUND")

    outstanding = student.get("hasOutstandingTuition")
    if not isinstance(outstanding, bool):
        raise RuntimeError("Missing or invalid Students.hasOutstandingTuition")
    if outstanding:
        return ValidationResult(student_id, "TUITION", "OUTSTANDING_TUITION")
    return ValidationResult(student_id, "TUITION")
