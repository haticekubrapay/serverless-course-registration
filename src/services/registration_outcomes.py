"""Shared rules for interpreting persisted registration decisions."""

FINAL_STATUSES = {"APPROVED", "PARTIALLY_APPROVED", "REJECTED"}


class UnresolvedItemsError(RuntimeError):
    """Normal completion requires a decision for every item."""


def course_outcomes(items: list[dict], reason: str | None) -> list[dict]:
    if not 1 <= len(items) <= 98:
        raise RuntimeError("Expected 1 to 98 stored registration items")

    outcomes = []
    for index, item in enumerate(items):
        # Query returns numeric sort keys in order, including duplicate selections.
        if item.get("itemIndex") != index:
            raise RuntimeError("Invalid or missing registration item index")
        status = item.get("status")
        rejection = item.get("rejectionReason")
        if status == "PENDING":
            if reason is None:
                raise UnresolvedItemsError(f"Item {index} is still pending")
            status, rejection = "REJECTED", reason
        elif status not in ("APPROVED", "REJECTED"):
            raise RuntimeError("Invalid stored registration item status")
        outcomes.append({
            "itemIndex": index,
            "courseId": item["courseId"],
            "sectionId": item["sectionId"],
            "status": status,
            "rejectionReason": rejection,
        })
    return outcomes


def final_status(outcomes: list[dict]) -> str:
    approved = sum(item["status"] == "APPROVED" for item in outcomes)
    if approved == len(outcomes):
        return "APPROVED"
    if approved == 0:
        return "REJECTED"
    return "PARTIALLY_APPROVED"
