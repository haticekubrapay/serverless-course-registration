"""Section statistics for the cumulative semester report."""

from dataclasses import dataclass


@dataclass(frozen=True)
class SectionStatistics:
    course_id: str
    section_id: str
    capacity: int
    enrolled_count: int

    @property
    def remaining_seats(self) -> int:
        return max(0, self.capacity - self.enrolled_count)

    @property
    def full(self) -> bool:
        return self.capacity > 0 and self.enrolled_count >= self.capacity

    def identity(self) -> dict:
        return {"courseId": self.course_id, "sectionId": self.section_id}

    def as_dict(self) -> dict:
        percent = round(100 * self.enrolled_count / self.capacity, 2) if self.capacity else 0
        return {
            **self.identity(),
            "enrolledCount": self.enrolled_count,
            "capacity": self.capacity,
            "remainingSeats": self.remaining_seats,
            "occupancyPercentage": percent,
        }
