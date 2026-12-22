"""FinalizeRegistration tests with paginated reads and atomic DynamoDB writes."""

import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from src.handlers import finalize_registration as handler
from src.repositories.registration import RegistrationRepository, TransactionConflict
from src.services import finalize_registration as service
from tests.dynamodb_mock import DynamoMock, cancel

EVENT = {"registrationId": "REQ-T6b", "executionId": "exec-REQ-T6b"}
HEADER = ("RegistrationRequests", EVENT["registrationId"])
ITEMS = ("RegistrationItems", EVENT["registrationId"])


@pytest.fixture
def db(monkeypatch):
    database = DynamoMock()
    repo = RegistrationRepository(database)
    monkeypatch.setattr(handler, "_repository", lambda: repo)
    monkeypatch.setattr(service, "time", Mock())
    database.rows[HEADER] = {
        "registrationId": EVENT["registrationId"],
        "processingExecutionId": EVENT["executionId"],
        "studentId": "S16",
        "semester": "2026-FALL",
        "status": "PROCESSING",
        "notificationStatus": "PENDING",
        "createdAt": "2026-08-01T00:00:00Z",
        "transientFailureInjected": False,
    }
    return database


def add_items(db, *statuses):
    for index, status in enumerate(statuses):
        row = {
            "registrationId": EVENT["registrationId"],
            "itemIndex": index,
            "courseId": ("ENG101", "CS201")[index] if index < 2 else f"C{index}",
            "sectionId": "T6b",
            "status": status,
        }
        if status == "REJECTED":
            row["rejectionReason"] = "PREREQUISITE_NOT_MET"
        db.rows[(*ITEMS, index)] = row


def run(**overrides):
    result = handler.lambda_handler({**EVENT, **overrides}, None)
    json.dumps(result)
    return result


@pytest.mark.parametrize("statuses,expected", [
    (["APPROVED"], "APPROVED"),
    (["APPROVED", "APPROVED"], "APPROVED"),
    (["REJECTED", "REJECTED"], "REJECTED"),
    (["APPROVED", "REJECTED"], "PARTIALLY_APPROVED"),
    (["REJECTED", "APPROVED", "REJECTED"], "PARTIALLY_APPROVED"),
])
def test_normal_completion_uses_all_persisted_pages(db, statuses, expected):
    add_items(db, *statuses)
    before = deepcopy(db.rows)
    result = run(status="REJECTED", items=[], processedAt="untrusted")
    assert result["status"] == expected
    assert [x["status"] for x in result["items"]] == statuses
    assert [x["itemIndex"] for x in result["items"]] == list(range(len(statuses)))
    assert result["processedAt"].endswith("Z")
    assert datetime.fromisoformat(result["processedAt"]).tzinfo == UTC
    assert db.trace == ["RegistrationRequests"] + ["RegistrationItems"] * len(statuses)
    before[HEADER].update(status=expected, processedAt=result["processedAt"])
    assert db.rows == before
    assert len(db.writes) == 1
    assert len(db.writes[0]) == 1 + len(statuses)
    assert all("ConditionCheck" in op for op in db.writes[0][1:])


@pytest.mark.parametrize("reason", [
    "STUDENT_NOT_FOUND", "STUDENT_NOT_ACTIVE", "OUTSTANDING_TUITION",
])
def test_student_rejection_preserves_decisions_and_all_other_tables(db, reason):
    add_items(db, "APPROVED", "PENDING", "REJECTED", "PENDING")
    db.rows[(*ITEMS, 2)]["rejectionReason"] = "COURSE_ALREADY_SELECTED"
    before = deepcopy(db.rows)
    result = run(rejectionReason=reason)
    assert result["status"] == "PARTIALLY_APPROVED"
    assert [r["rejectionReason"] for r in result["items"]] == [
        None, reason, "COURSE_ALREADY_SELECTED", reason,
    ]
    for index in (1, 3):
        before[(*ITEMS, index)].update(status="REJECTED", rejectionReason=reason)
    before[HEADER].update(status="PARTIALLY_APPROVED", processedAt=result["processedAt"])
    assert db.rows == before
    assert len(db.writes) == 1


def test_maximum_size_student_rejection_is_atomic(db):
    add_items(db, *(["PENDING"] * 98))
    result = run(rejectionReason="STUDENT_NOT_FOUND")
    assert result["status"] == "REJECTED"
    assert all(i["status"] == "REJECTED" for i in result["items"])
    assert len(db.writes) == 1 and len(db.writes[0]) == 99
    assert all("Update" in op for op in db.writes[0])


def test_student_rejection_cannot_reverse_all_approved_outcome(db):
    add_items(db, "APPROVED", "APPROVED")
    assert run(rejectionReason="OUTSTANDING_TUITION")["status"] == "APPROVED"


def test_normal_path_refuses_even_one_late_pending_item(db):
    add_items(db, "APPROVED", "REJECTED", "PENDING")
    before = deepcopy(db.rows)
    with pytest.raises(service.UnresolvedItemsError):
        run(items=[{"status": "APPROVED"}])
    assert db.rows == before and not db.writes


@pytest.mark.parametrize("statuses", [[], ["INVALID"], ["APPROVED"] * 99])
def test_missing_or_invalid_item_set(db, statuses):
    add_items(db, *statuses)
    with pytest.raises(RuntimeError):
        run(rejectionReason="STUDENT_NOT_ACTIVE")
    assert not db.writes


def test_missing_index_blocks_finalization(db):
    add_items(db, "APPROVED", "APPROVED")
    del db.rows[(*ITEMS, 0)]
    with pytest.raises(RuntimeError, match="index"):
        run()
    assert not db.writes


@pytest.mark.parametrize("event", [
    None, {}, {**EVENT, "executionId": " "}, {**EVENT, "registrationId": 2},
    {**EVENT, "rejectionReason": "COURSE_NOT_FOUND"}, {**EVENT, "rejectionReason": ""},
    {**EVENT, "rejectionReason": False},
])
def test_invalid_invocations_do_not_access_dynamodb(db, event):
    with pytest.raises(ValueError):
        handler.lambda_handler(event, None)
    assert not db.trace and not db.writes


@pytest.mark.parametrize("reason", [None, "STUDENT_NOT_FOUND"])
@pytest.mark.parametrize("change", [{"status": "FAILED"}, {"processingExecutionId": "another"}])
def test_only_processing_owner_can_write(db, reason, change):
    add_items(db, "REJECTED")
    db.rows[HEADER].update(change)
    with pytest.raises(service.OwnershipError):
        run(rejectionReason=reason)
    assert not db.writes


@pytest.mark.parametrize("reason", [None, "STUDENT_NOT_ACTIVE"])
@pytest.mark.parametrize("change", [{"status": "FAILED"}, {"processingExecutionId": "new-owner"}])
def test_ownership_or_status_change_during_transaction(db, reason, change):
    add_items(db, "PENDING" if reason else "APPROVED")
    db.before_write = lambda: db.rows[HEADER].update(change)
    with pytest.raises(service.OwnershipError):
        run(rejectionReason=reason)
    assert len(db.writes) == 1
    assert "processedAt" not in db.rows[HEADER]
    assert db.rows[(*ITEMS, 0)]["status"] == ("PENDING" if reason else "APPROVED")


def test_approval_wins_race_and_partial_student_rejection_recomputes(db):
    add_items(db, "PENDING", "PENDING")

    def approve_last_item():
        db.rows[(*ITEMS, 1)]["status"] = "APPROVED"

    db.before_write = approve_last_item
    result = run(rejectionReason="STUDENT_NOT_ACTIVE")
    assert len(db.writes) == 2
    assert result["status"] == "PARTIALLY_APPROVED"
    assert [i["status"] for i in result["items"]] == ["REJECTED", "APPROVED"]
    assert "rejectionReason" not in db.rows[(*ITEMS, 1)]


def test_normal_finalization_cannot_commit_stale_snapshot(db):
    add_items(db, "APPROVED", "REJECTED")
    db.before_write = lambda: db.rows[(*ITEMS, 1)].update(status="PENDING")
    with pytest.raises(service.UnresolvedItemsError):
        run()
    assert db.rows[HEADER]["status"] == "PROCESSING"
    assert "processedAt" not in db.rows[HEADER]


@pytest.mark.parametrize("reason", [None, "STUDENT_NOT_FOUND"])
def test_lost_response_and_replay_preserve_timestamp_and_original_outcome(db, reason):
    add_items(db, "APPROVED", "PENDING" if reason else "REJECTED")
    db.lose_response = True
    result = run(rejectionReason=reason)
    before = deepcopy(db.rows)
    assert run() == result
    assert run(rejectionReason="OUTSTANDING_TUITION") == result
    assert result["processedAt"] == before[HEADER]["processedAt"]
    assert db.rows == before and len(db.writes) == 1
    with pytest.raises(service.OwnershipError):
        run(executionId="another")
    assert len(db.writes) == 1


def test_competing_finalizer_returns_first_committed_result(db):
    add_items(db, "PENDING", "PENDING")
    winner = {}
    db.before_write = lambda: winner.update(run(rejectionReason="STUDENT_NOT_ACTIVE"))
    assert run(rejectionReason="OUTSTANDING_TUITION") == winner
    assert all(i["rejectionReason"] == "STUDENT_NOT_ACTIVE" for i in winner["items"])
    assert len(db.writes) == 2


def test_existing_completed_fixture_is_read_only(db):
    header = db.rows["RegistrationRequests", "BASE-S15"]
    result = run(registrationId="BASE-S15", executionId=header["processingExecutionId"])
    assert result["status"] == "PARTIALLY_APPROVED"
    assert result["processedAt"] == header["processedAt"]
    assert not db.writes


def test_inconsistent_completed_record_cannot_be_repaired_by_replay(db):
    add_items(db, "PENDING")
    db.rows[HEADER].update(status="REJECTED", processedAt="2026-08-01T00:00:00Z")
    with pytest.raises(service.UnresolvedItemsError):
        run(rejectionReason="STUDENT_NOT_FOUND")
    assert not db.writes


def test_conflicts_are_bounded_and_do_not_partially_reject(db):
    add_items(db, "PENDING", "PENDING")
    original = deepcopy(db.rows)

    def conflict():
        db.before_write = conflict
        cancel("TransactionConflict")

    db.before_write = conflict
    with pytest.raises(TransactionConflict):
        run(rejectionReason="STUDENT_NOT_FOUND")
    assert len(db.writes) == service.MAX_ATTEMPTS and db.rows == original


def test_technical_error_propagates_without_rejection(db):
    add_items(db, "PENDING")
    db.before_write = lambda: cancel("ValidationError")
    with pytest.raises(ClientError):
        run(rejectionReason="OUTSTANDING_TUITION")
    assert len(db.writes) == 1
    assert db.rows[HEADER]["status"] == "PROCESSING"
    assert db.rows[(*ITEMS, 0)]["status"] == "PENDING"


def test_documented_examples(db):
    doc = (Path(__file__).parents[1] / "docs/finalize-registration.md").read_text()
    normal, rejected, expected = [
        json.loads(block.split("```")[0]) for block in doc.split("```json")[1:]
    ]
    add_items(db, "APPROVED", "REJECTED")
    result = handler.lambda_handler(normal, None)
    assert result == {**expected, "processedAt": result["processedAt"]}

    db.rows["RegistrationRequests", "REQ-T3"] = {
        "registrationId": "REQ-T3", "processingExecutionId": "exec-REQ-T3",
        "studentId": "S03", "semester": "2026-FALL", "status": "PROCESSING",
    }
    db.rows["RegistrationItems", "REQ-T3", 0] = {
        "registrationId": "REQ-T3", "itemIndex": 0, "courseId": "ENG101",
        "sectionId": "T3", "status": "PENDING",
    }
    result = handler.lambda_handler(rejected, None)
    assert result["status"] == "REJECTED"
    assert result["items"][0]["rejectionReason"] == "OUTSTANDING_TUITION"


def test_missing_student_identity_cannot_commit(db):
    add_items(db, "APPROVED")
    del db.rows[HEADER]["studentId"]
    with pytest.raises(RuntimeError, match="student"):
        run()
    assert not db.writes
