"""Identifiers for one owned enrollment pass and its optimistic lock."""

from dataclasses import dataclass
from decimal import Decimal, Inexact, localcontext


@dataclass(frozen=True)
class EnrollmentRequest:
    registration_id: str
    execution_id: str
    student_id: str
    semester: str

    @property
    def semester_key(self) -> dict:
        return {"studentId": self.student_id, "semester": self.semester}

    @property
    def student_semester_id(self) -> str:
        return f"{self.student_id}#{self.semester}"


@dataclass(frozen=True)
class SemesterSnapshot:
    version: int
    registered_credits: Decimal

    def total_with(self, credits: Decimal) -> Decimal:
        # Fail closed if the balance cannot be represented exactly in DynamoDB.
        with localcontext() as context:
            context.prec = 38
            context.traps[Inexact] = True
            return self.registered_credits + credits
