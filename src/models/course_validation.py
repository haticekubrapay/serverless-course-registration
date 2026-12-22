"""One pending course and its original registration position."""

from dataclasses import dataclass


@dataclass(frozen=True)
class PendingCourse:
    student_id: str
    semester: str
    item_index: int
    course_id: str
    section_id: str

    def result(self, rejection_reason: str | None = None) -> dict:
        return {
            "itemIndex": self.item_index,
            "courseId": self.course_id,
            "sectionId": self.section_id,
            "valid": rejection_reason is None,
            "rejectionReason": rejection_reason,
        }
