"""Exercise both handlers with the stateful DynamoDB mock and local log capture."""

import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from src.handlers import handle_failure, send_notification
from src.repositories.registration import RegistrationRepository
from src.services import send_notification as notifications
from src.services.load_registration import load_registration, parse_registration
from tests.dynamodb_mock import DynamoMock

RID = "BASE-S15"
HEADER = ("RegistrationRequests", RID)
ITEM = ("RegistrationItems", RID)
ERROR = {"Error": "PermanentEnrollmentFailure", "Cause": "T10 fault before enrollment"}
FAILURE = {"registrationId": RID, "executionId": "exec-1", "error": ERROR}


@pytest.fixture
def db(monkeypatch):
    database = DynamoMock()
    repo = RegistrationRepository(database)
    monkeypatch.setattr(send_notification, "registration_repository", lambda: repo)
    monkeypatch.setattr(handle_failure, "registration_repository", lambda: repo)
    monkeypatch.setattr(notifications, "time", Mock(time=Mock(return_value=1000)))
    database.rows[HEADER]["notificationStatus"] = "PENDING"
    return database


@pytest.fixture
def processing(db):
    header = db.rows[HEADER]
    header.update(status="PROCESSING", processingExecutionId="exec-1")
    del header["processedAt"]
    db.rows[(*ITEM, 2)] = {
        "registrationId": RID, "itemIndex": 2, "courseId": "CS201",
        "sectionId": "A", "status": "PENDING",
    }
    return db


def notify(**fields):
    return send_notification.lambda_handler({"registrationId": RID, **fields}, None)


def fail(**fields):
    return handle_failure.lambda_handler({**FAILURE, **fields}, None)


def messages(caplog):
    return [json.loads(record.getMessage()) for record in caplog.records
            if record.name == notifications.logger.name]


@pytest.mark.parametrize("status", ["APPROVED", "PARTIALLY_APPROVED", "REJECTED"])
def test_notification_uses_persisted_decisions_and_skips_replays(db, caplog, status):
    db.rows[HEADER]["status"] = status
    if status == "APPROVED":
        db.rows[(*ITEM, 1)]["status"] = "APPROVED"
        del db.rows[(*ITEM, 1)]["rejectionReason"]
    if status == "REJECTED":
        db.rows[(*ITEM, 0)].update(status="REJECTED", rejectionReason="SECTION_FULL")
    original = deepcopy(db.rows)
    result = notify(studentId="forged", items=[], status="FAILED")
    assert result == {
        "registrationId": RID, "status": status, "notificationStatus": "SENT", "action": "SENT",
    }
    assert db.trace == ["RegistrationRequests", "RegistrationItems", "RegistrationItems"]
    original[HEADER]["notificationStatus"] = "SENT"
    assert db.rows == original
    assert notify() == {**result, "action": "SKIPPED"}
    assert len(db.writes) == 2
    assert db.trace[-1] == "RegistrationRequests"
    message, = messages(caplog)
    assert message["studentId"] == "S15" and message["semester"] == "2026-FALL"
    assert message["status"] == status and message["simulated"] is True
    assert message["registrationId"] == RID
    assert status.replace("_", " ").lower() in message["message"]
    for index, course in enumerate(message["items"]):
        row = db.rows[(*ITEM, index)]
        assert course == {
            "itemIndex": index, "courseId": row["courseId"], "sectionId": row["sectionId"],
            "status": row["status"], "rejectionReason": row.get("rejectionReason"),
        }


@pytest.mark.parametrize("status", ["PROCESSING", "FAILED"])
def test_unfinished_request_cannot_notify(db, caplog, status):
    db.rows[HEADER]["status"] = status
    with pytest.raises(ValueError):
        notify()
    assert not messages(caplog) and not db.writes


@pytest.mark.parametrize("bad", ["PENDING", "missing_reason", "inconsistent"])
def test_malformed_decisions_cannot_be_sent(db, caplog, bad):
    if bad == "PENDING":
        db.rows[(*ITEM, 1)]["status"] = "PENDING"
    elif bad == "missing_reason":
        del db.rows[(*ITEM, 1)]["rejectionReason"]
    else:
        db.rows[HEADER]["status"] = "APPROVED"
    before = deepcopy(db.rows)
    with pytest.raises(RuntimeError):
        notify()
    before[HEADER]["notificationStatus"] = "FAILED"
    assert before == db.rows and not messages(caplog)


def test_delivery_failure_is_retryable_and_never_marks_registration_failed(db, monkeypatch, caplog):
    before = deepcopy(db.rows)
    with monkeypatch.context() as patch:
        patch.setattr(notifications.logger, "info", Mock(side_effect=OSError("sink unavailable")))
        with pytest.raises(OSError):
            notify()
    before[HEADER]["notificationStatus"] = "FAILED"
    assert db.rows == before
    assert fail(executionId=db.rows[HEADER]["processingExecutionId"])["action"] == "SKIPPED"
    assert db.rows == before
    assert notify()["action"] == "SENT"
    assert len(messages(caplog)) == 1


def test_competing_sender_wins_claim(db, caplog):
    db.before_write = notify
    assert notify()["action"] == "SKIPPED"
    assert len(messages(caplog)) == 1


def test_active_lease_blocks_and_expired_lease_is_reclaimable(db, caplog):
    db.rows[HEADER]["notificationLeaseUntil"] = 1001
    with pytest.raises(notifications.NotificationBusy):
        notify()
    assert not db.writes and not messages(caplog)
    notifications.time.time.return_value = 1002
    assert notify()["action"] == "SENT"
    assert "notificationLeaseUntil" not in db.rows[HEADER]


def test_stale_sender_cannot_overwrite_newer_delivery(db, monkeypatch):
    def late_failure(*args):
        db.rows[HEADER]["notificationStatus"] = "SENT"
        db.rows[HEADER].pop("notificationLeaseUntil")
        raise OSError("late failure")

    monkeypatch.setattr(notifications.logger, "info", late_failure)
    with pytest.raises(OSError):
        notify()
    assert db.rows[HEADER]["notificationStatus"] == "SENT"


def test_lost_delivery_ack_is_not_downgraded(db, monkeypatch, caplog):
    emit = notifications._emit

    def lose_ack(*args):
        emit(*args)
        db.lose_response = True

    monkeypatch.setattr(notifications, "_emit", lose_ack)
    with pytest.raises(ReadTimeoutError):
        notify()
    assert db.rows[HEADER]["notificationStatus"] == "SENT"
    assert notify()["action"] == "SKIPPED"
    assert len(messages(caplog)) == 1


def test_permanent_failure_preserves_every_other_record_and_first_error(processing):
    original = deepcopy(processing.rows)
    result = fail()
    assert result["action"] == result["status"] == "FAILED"
    assert datetime.fromisoformat(result["processedAt"]).tzinfo == UTC
    original[HEADER].update(
        status="FAILED", processedAt=result["processedAt"],
        failureDetails={"error": ERROR["Error"], "cause": ERROR["Cause"]},
    )
    assert processing.rows == original
    assert fail(error={"Error": "Different"}) == {**result, "action": "ALREADY_FAILED"}
    assert processing.rows == original and len(processing.writes) == 1
    assert set(processing.trace) == {"RegistrationRequests"}


def test_lost_failure_response_replays_original_timestamp(processing):
    processing.lose_response = True
    with pytest.raises(ReadTimeoutError):
        fail()
    first = deepcopy(processing.rows[HEADER])
    result = fail()
    assert result["action"] == "ALREADY_FAILED"
    assert result["processedAt"] == first["processedAt"]
    assert processing.rows[HEADER] == first and len(processing.writes) == 1


@pytest.mark.parametrize("change", [
    {"processingExecutionId": "another"}, {"status": "APPROVED"},
    {"status": "PARTIALLY_APPROVED"}, {"status": "REJECTED"},
])
def test_late_failure_does_not_touch_another_owner_or_finalized_request(processing, change):
    processing.rows[HEADER].update(change)
    before = deepcopy(processing.rows)
    assert fail()["action"] == "SKIPPED"
    assert not processing.writes and processing.rows == before


def test_failure_before_request_creation_does_not_upsert(db):
    assert fail(registrationId="unknown") == {"registrationId": "unknown", "action": "SKIPPED"}
    assert not db.writes


@pytest.mark.parametrize("change", [{"processingExecutionId": "other"}, {"status": "APPROVED"}])
def test_owner_and_processing_status_checked_at_write_time(processing, change):
    processing.before_write = lambda: processing.rows[HEADER].update(change)
    assert fail()["action"] == "SKIPPED"
    assert "failureDetails" not in processing.rows[HEADER]
    assert "processedAt" not in processing.rows[HEADER]


def test_racing_failures_keep_winning_details(processing):
    processing.before_write = lambda: fail(error={"Error": "Winner"})
    assert fail()["action"] == "ALREADY_FAILED"
    assert processing.rows[HEADER]["failureDetails"] == {"error": "Winner", "cause": ""}


def test_failed_registration_can_resume_only_pending_items(processing):
    courses = [{k: processing.rows[(*ITEM, i)][k] for k in ("courseId", "sectionId")}
               for i in range(3)]
    request = parse_registration(json.dumps({
        "registrationId": RID, "studentId": "S15", "semester": "2026-FALL", "courses": courses
    }).encode())
    processing.rows[HEADER]["requestHash"] = request.request_hash()
    fail()
    repo = RegistrationRepository(processing)
    resumed = load_registration(request, repo, "exec-2")
    assert [i["itemIndex"] for i in resumed["pendingCourses"]] == [2]
    assert [i["status"] for i in resumed["completedCourses"]] == ["APPROVED", "REJECTED"]
    assert "processedAt" not in processing.rows[HEADER] and "failureDetails" not in resumed
    assert "failureDetails" not in processing.rows[HEADER]
    assert fail()["action"] == "SKIPPED"


@pytest.mark.parametrize("overrides", [
    {"error": None}, {"error": {}}, {"error": {"Error": " "}},
    {"error": {"Error": "x", "Cause": []}}, {"executionId": ""}, {"registrationId": 1},
])
def test_invalid_failure_input_rejected_before_access(db, overrides):
    with pytest.raises(ValueError):
        fail(**overrides)
    assert not db.trace and not db.writes


def test_invalid_notification_input(db):
    with pytest.raises(ValueError):
        notify(registrationId="")
    assert not db.trace and not db.writes


def test_database_errors_are_not_reported_as_skips(processing):
    processing.update_item = Mock(side_effect=ClientError(
        {"Error": {"Code": "AccessDeniedException"}}, "UpdateItem"
    ))
    with pytest.raises(ClientError, match="AccessDeniedException"):
        fail()


def examples(filename):
    doc = (Path(__file__).parents[1] / "docs" / filename).read_text()
    return [json.loads(block.split("```")[0]) for block in doc.split("```json")[1:]]


def test_documented_notification_and_log(db, caplog):
    event, expected, notification = examples("send-notification.md")
    assert send_notification.lambda_handler(event, None) == expected
    assert messages(caplog) == [notification]


def test_documented_failure(db):
    event, expected = examples("handle-failure.md")
    db.rows["RegistrationRequests", event["registrationId"]] = {
        "registrationId": event["registrationId"], "status": "PROCESSING",
        "processingExecutionId": event["executionId"],
    }
    result = handle_failure.lambda_handler(event, None)
    assert result == {**expected, "processedAt": result["processedAt"]}


def test_active_notification_lease_does_not_leak_into_registration_replay(db):
    db.rows[HEADER]["notificationLeaseUntil"] = 1060
    payload = {
        "registrationId": RID,
        "studentId": "S15",
        "semester": "2026-FALL",
        "courses": [{"courseId": course, "sectionId": "T13"} for course in ("ENG101", "BIO101")],
    }
    result = load_registration(
        parse_registration(json.dumps(payload).encode()), RegistrationRepository(db), "replay"
    )
    assert result["action"] == "COMPLETED"
    assert "notificationLeaseUntil" not in result
    json.dumps(result)
