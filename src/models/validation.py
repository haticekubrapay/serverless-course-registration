"""Shared result for the two independent student checks."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ValidationResult:
    student_id: str
    check: str
    rejection_reason: str | None = None

    def as_dict(self) -> dict:
        return {
            "studentId": self.student_id,
            "check": self.check,
            "valid": self.rejection_reason is None,
            "rejectionReason": self.rejection_reason,
        }
