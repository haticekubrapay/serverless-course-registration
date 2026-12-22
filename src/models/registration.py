"""Validated input for a single registration."""

import hashlib
import json
from dataclasses import dataclass


@dataclass(frozen=True)
class LoadRegistrationInput:
    """Step Functions context, kept separate from the hashed S3 payload."""

    execution_id: str
    bucket: str
    key: str
    version_id: str | None = None


@dataclass(frozen=True)
class FinalizationRequest:
    registration_id: str
    execution_id: str
    rejection_reason: str | None = None


@dataclass(frozen=True)
class FailureRequest:
    registration_id: str
    execution_id: str
    error: str
    cause: str


@dataclass(frozen=True)
class Course:
    course_id: str
    section_id: str

    def as_dict(self) -> dict[str, str]:
        return {"courseId": self.course_id, "sectionId": self.section_id}


@dataclass(frozen=True)
class RegistrationRequest:
    registration_id: str
    student_id: str
    semester: str
    courses: tuple[Course, ...]

    def request_hash(self) -> str:
        payload = {
            "studentId": self.student_id,
            "semester": self.semester,
            "courses": [course.as_dict() for course in self.courses],
        }
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
