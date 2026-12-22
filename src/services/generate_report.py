"""Aggregate cumulative registration results for one active semester."""

from datetime import UTC, datetime
from decimal import Decimal

from src.models.report import SectionStatistics
from src.repositories.report import ReportRepository
from src.services.registration_outcomes import FINAL_STATUSES


def _seat_count(row: dict, field: str) -> int:
    value = row.get(field)
    if (
        isinstance(value, bool)
        or not isinstance(value, (Decimal, int))
        or value < 0
        or value != int(value)
    ):
        raise RuntimeError(f"Missing or invalid CourseSections.{field}")
    return int(value)


def _section(row: dict, semester: str) -> SectionStatistics:
    prefix, separator, course_id = row["semesterCourseId"].partition("#")
    if prefix != semester or not separator or not course_id or not row.get("sectionId"):
        raise RuntimeError("Invalid course section key")
    return SectionStatistics(
        course_id, row["sectionId"], _seat_count(row, "capacity"), _seat_count(row, "enrolledCount")
    )


def generate_report(repo: ReportRepository, bucket: str) -> dict:
    semester = repo.active_semester()
    counts = dict.fromkeys(("APPROVED", "REJECTED", "PARTIALLY_APPROVED", "FAILED", "PROCESSING"), 0)
    for row in repo.requests(semester):
        status = row.get("status")
        if status not in counts:
            raise RuntimeError("Missing or invalid RegistrationRequests.status")
        counts[status] += 1
    counts["totalProcessed"] = sum(counts[status] for status in FINAL_STATUSES)

    sections = sorted(
        (_section(row, semester) for row in repo.sections(semester)),
        key=lambda section: (section.course_id, section.section_id),
    )
    generated_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    key = f"reports/{semester}/report-{generated_at}.json"
    summary = {
        "semester": semester,
        "generatedAt": generated_at,
        "requestCounts": counts,
        "sectionTotals": {
            "sectionCount": len(sections),
            "enrolledCount": sum(s.enrolled_count for s in sections),
            "capacity": sum(s.capacity for s in sections),
            "remainingSeats": sum(s.remaining_seats for s in sections),
        },
    }
    repo.store(bucket, key, {
        **summary,
        "sections": [s.as_dict() for s in sections],
        "fullyOccupiedSections": [s.identity() for s in sections if s.full],
    })
    return {"bucket": bucket, "key": key, **summary}
