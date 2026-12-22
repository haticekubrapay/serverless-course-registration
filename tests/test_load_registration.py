import hashlib
import json
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import boto3
import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from src.handlers import load_registration as handler
from src.repositories.registration import TransactionConflict
from src.services.load_registration import (
    InvalidRegistration,
    RegistrationConflict,
    parse_registration,
)

EVENT = {
    "bucket": "test-registrations",
    "key": "registrations/a+b.json",
    "executionId": "execution-a",
}
SEED = json.loads(
    (Path(__file__).parents[1] / "samples" / "seed-data.json").read_text()
)
CONFIG = SEED["Configuration"][0]


@pytest.fixture
def payload():
    return {
        "registrationId": "REQ-T6",
        "studentId": "S06",
        "semester": "2026-FALL",
        "courses": [
            {"courseId": "ART101", "sectionId": "T6"},
            {"courseId": "ENG101", "sectionId": "T6"},
        ],
    }


@pytest.fixture
def aws(monkeypatch):
    # Stubber validates the real SDK request shapes without signing or sending.
    db = boto3.client(
        "dynamodb", region_name="us-east-1", config=Config(signature_version=UNSIGNED)
    )
    s3 = Mock()
    db.transact_write_items = Mock(wraps=db.transact_write_items)
    db.transact_get_items = Mock(wraps=db.transact_get_items)
    monkeypatch.setattr(handler, "_client", {"s3": s3, "dynamodb": db}.__getitem__)
    with Stubber(db) as stub:
        yield s3, db, stub
        stub.assert_no_pending_responses()


def invoke(aws, data, event=EVENT):
    body = BytesIO(data if isinstance(data, bytes) else json.dumps(data).encode())
    aws[0].get_object.return_value = {"Body": body}
    try:
        return handler.lambda_handler(event, None)
    finally:
        assert body.closed


def snapshot(stub, header=None, items=(None, None), config=CONFIG):
    responses = [
        {"Item": TypeSerializer().serialize(record)["M"]} if record else {}
        for record in (config, header, *items)
    ]
    stub.add_response("transact_get_items", {"Responses": responses})


def existing(payload, status, decisions):
    header = {
        "registrationId": payload["registrationId"],
        "studentId": payload["studentId"],
        "semester": payload["semester"],
        "status": status,
        "processingExecutionId": "execution-b",
        "requestHash": parse_registration(json.dumps(payload).encode()).request_hash(),
        "createdAt": "2026-08-15T10:00:00Z",
        "notificationStatus": "PENDING",
        "transientFailureInjected": True,
    }
    items = [
        dict(course, registrationId=header["registrationId"], itemIndex=i, status=decision)
        for i, (course, decision) in enumerate(zip(payload["courses"], decisions, strict=True))
    ]
    return header, items


def test_new_registration_is_one_conditional_transaction(aws, payload):
    s3, db, stub = aws
    snapshot(stub)
    stub.add_response("transact_write_items", {})
    result = invoke(aws, payload)
    s3.get_object.assert_called_once_with(Bucket=EVENT["bucket"], Key=EVENT["key"])
    assert result["action"] == "CREATED" and result["shouldProcess"]
    assert result["status"] == "PROCESSING"
    assert result["notificationStatus"] == "PENDING"
    assert result["transientFailureInjected"] is False
    assert result["createdAt"].endswith("Z")
    assert result["completedCourses"] == []
    assert result["pendingCourses"] == [
        dict(course, status="PENDING", itemIndex=i)
        for i, course in enumerate(payload["courses"])
    ]
    json.dumps(result)
    reads = db.transact_get_items.call_args.kwargs["TransactItems"]
    assert reads[0]["Get"]["Key"] == {"configKey": {"S": "ACTIVE_SEMESTER"}}
    assert reads[1]["Get"]["Key"] == {"registrationId": {"S": "REQ-T6"}}
    assert [read["Get"]["Key"]["itemIndex"]["N"] for read in reads[2:]] == ["0", "1"]
    db.transact_write_items.assert_called_once()
    check, *puts = db.transact_write_items.call_args.kwargs["TransactItems"]
    assert check["ConditionCheck"] == {
        "TableName": "Configuration",
        "Key": {"configKey": {"S": "ACTIVE_SEMESTER"}},
        "ConditionExpression": "#value = :semester",
        "ExpressionAttributeNames": {"#value": "value"},
        "ExpressionAttributeValues": {":semester": {"S": "2026-FALL"}},
    }
    assert [p["Put"]["TableName"] for p in puts] == [
        "RegistrationRequests", "RegistrationItems", "RegistrationItems"
    ]
    for p in puts:
        assert p["Put"]["ConditionExpression"] == "attribute_not_exists(registrationId)"
        assert p["Put"]["Item"]["registrationId"] == {"S": "REQ-T6"}
    header = puts[0]["Put"]["Item"]
    assert header["status"] == {"S": "PROCESSING"}
    assert header["processingExecutionId"] == {"S": EVENT["executionId"]}
    assert result["processingExecutionId"] == EVENT["executionId"]
    assert header["requestHash"] == {"S": result["requestHash"]}
    for i, p in enumerate(puts[1:]):
        item = p["Put"]["Item"]
        assert item["itemIndex"] == {"N": str(i)}
        assert item["status"] == {"S": "PENDING"}
        assert item["courseId"] == {"S": payload["courses"][i]["courseId"]}


def test_s3_notification_decodes_key_and_pins_version(aws, payload):
    event = {"executionId": EVENT["executionId"], "Records": [{"s3": {
        "bucket": {"name": "test-bucket"},
        "object": {"key": "registrations%2Ffile+one%2B.json", "versionId": "v1"},
    }}]}
    snapshot(aws[2])
    aws[2].add_response("transact_write_items", {})
    invoke(aws, payload, event)
    aws[0].get_object.assert_called_once_with(
        Bucket="test-bucket", Key="registrations/file one+.json", VersionId="v1"
    )


@pytest.mark.parametrize("event", [
    None, {}, {"bucket": EVENT["bucket"], "key": EVENT["key"]},
    {**EVENT, "executionId": " "}, {**EVENT, "executionId": 1},
    {**EVENT, "key": "incoming/file.json"}, {**EVENT, "key": "registrations/"},
    {**EVENT, "key": "registrations-other/file.json"},
    {**EVENT, "Records": []}, {**EVENT, "Records": [{}, {}]}, {**EVENT, "Records": [{}]},
    {**EVENT, "Records": [{"s3": {
        "bucket": {"name": "bucket"}, "object": {"key": "reports%2Ffile.json"}
    }}]},
])
def test_malformed_locations_do_not_read_s3(aws, event):
    with pytest.raises(ValueError):
        handler.lambda_handler(event, None)
    aws[0].get_object.assert_not_called()


@pytest.mark.parametrize("bad", [
    b"not JSON", b"\xff", b"[]", b'{"courses":[],"courses":[]}', {},
    {"registrationId": " "}, {"studentId": 14}, {"semester": None},
    {"studentId": "A#B"}, {"courses": []}, {"courses": "CS101"},
    {"courses": [None]}, {"courses": [{"courseId": "CS101"}]},
    {"courses": [{"courseId": "", "sectionId": "A"}]},
    {"courses": [{"courseId": "CS101", "sectionId": 1}]},
    {"courses": [{"courseId": "CS101", "sectionId": "A"}] * 99},
    {"courses": [{"courseId": str(i), "sectionId": "A"} for i in range(99)]},
])
def test_bad_submissions_do_not_touch_dynamodb(aws, payload, bad):
    if isinstance(bad, dict) and bad:
        bad = {**payload, **bad}
    with pytest.raises(InvalidRegistration):
        invoke(aws, bad)
    aws[1].transact_get_items.assert_not_called()
    aws[1].transact_write_items.assert_not_called()


def test_limit_fits_one_transaction(aws, payload):
    payload["courses"] = [{"courseId": str(i), "sectionId": "A"} for i in range(98)]
    snapshot(aws[2], items=[None] * 98)
    aws[2].add_response("transact_write_items", {})
    invoke(aws, payload)
    assert len(aws[1].transact_write_items.call_args.kwargs["TransactItems"]) == 100


def test_canonical_hash_uses_utf8_and_preserves_array_order(payload):
    payload["studentId"] = "Zoë"
    expected = (
        '{"courses":[{"courseId":"ART101","sectionId":"T6"},'
        '{"courseId":"ENG101","sectionId":"T6"}],"semester":"2026-FALL","studentId":"Zoë"}'
    )
    digest = hashlib.sha256(expected.encode()).hexdigest()
    payload["registrationId"] = "another-id"
    assert parse_registration(json.dumps(payload, indent=2).encode()).request_hash() == digest
    payload["courses"].reverse()
    assert parse_registration(json.dumps(payload).encode()).request_hash() != digest


@pytest.mark.parametrize("header", SEED["RegistrationRequests"])
def test_seed_hashes_and_completed_replays(aws, header):
    rows = sorted(
        (i for i in SEED["RegistrationItems"] if i["registrationId"] == header["registrationId"]),
        key=lambda i: i["itemIndex"],
    )
    payload = {k: header[k] for k in ("registrationId", "studentId", "semester")}
    payload["courses"] = [{k: i[k] for k in ("sectionId", "courseId")} for i in rows]
    snapshot(aws[2], header, rows)
    result = invoke(aws, payload)
    assert result["action"] == "COMPLETED" and not result["shouldProcess"]
    assert result["status"] == header["status"]
    assert result["processedAt"] == header["processedAt"]
    assert result["pendingCourses"] == []
    assert result["completedCourses"] == [
        {k: v for k, v in i.items() if k != "registrationId"} for i in rows
    ]
    json.dumps(result)
    aws[1].transact_write_items.assert_not_called()


def test_rejected_replay_after_semester_rollover(aws, payload):
    header, rows = existing(payload, "REJECTED", ["REJECTED", "REJECTED"])
    snapshot(aws[2], header, rows, config={"value": "2027-SPRING"})
    assert invoke(aws, payload)["status"] == "REJECTED"
    aws[1].transact_write_items.assert_not_called()


@pytest.mark.parametrize("status", ["APPROVED", "FAILED", "PROCESSING"])
def test_different_hash_never_claims_request(aws, payload, status):
    header, rows = existing(payload, status, ["PENDING", "PENDING"])
    snapshot(aws[2], header, rows)
    payload["courses"].reverse()
    with pytest.raises(RegistrationConflict):
        invoke(aws, payload)
    aws[1].transact_write_items.assert_not_called()


def test_resume_preserves_decisions_and_claims_only_failed_header(aws, payload):
    payload["courses"].append({"courseId": "CS201", "sectionId": "T6"})
    header, rows = existing(payload, "FAILED", ["APPROVED", "REJECTED", "PENDING"])
    header["processedAt"] = "2026-08-15T11:00:00Z"
    header["failureDetails"] = {"error": "ServiceError", "cause": "Unavailable"}
    rows[1]["rejectionReason"] = "TIMETABLE_CONFLICT"
    snapshot(aws[2], header, rows)
    aws[2].add_response("transact_write_items", {})
    result = invoke(aws, payload)
    assert result["action"] == "RESUMED" and result["shouldProcess"]
    assert result["status"] == "PROCESSING" and "processedAt" not in result
    assert "failureDetails" not in result
    assert result["transientFailureInjected"] is True
    assert result["createdAt"] == header["createdAt"]
    assert [i["itemIndex"] for i in result["pendingCourses"]] == [2]
    assert [i["status"] for i in result["completedCourses"]] == ["APPROVED", "REJECTED"]
    assert result["completedCourses"][1]["rejectionReason"] == "TIMETABLE_CONFLICT"
    json.dumps(result)
    check, update, *guards = aws[1].transact_write_items.call_args.kwargs["TransactItems"]
    assert check["ConditionCheck"]["TableName"] == "Configuration"
    claim = update["Update"]
    assert claim["TableName"] == "RegistrationRequests"
    assert result["processingExecutionId"] == EVENT["executionId"]
    assert claim["ConditionExpression"] == (
        "#status = :failed AND requestHash = :hash AND processingExecutionId = :previous"
    )
    assert claim["ExpressionAttributeValues"][":owner"] == {"S": EVENT["executionId"]}
    assert claim["ExpressionAttributeValues"][":previous"] == {"S": "execution-b"}
    assert claim["ExpressionAttributeValues"][":hash"] == {"S": header["requestHash"]}
    assert claim["ExpressionAttributeValues"][":failed"] == {"S": "FAILED"}
    assert claim["UpdateExpression"] == (
        "SET #status = :processing, processingExecutionId = :owner REMOVE processedAt, failureDetails"
    )
    assert [op["ConditionCheck"]["ExpressionAttributeValues"][":status"]["S"]
            for op in guards] == ["APPROVED", "REJECTED", "PENDING"]


@pytest.mark.parametrize("failed", [True, False])
def test_missing_or_orphaned_items_fail_closed(aws, payload, failed):
    header, rows = existing(payload, "FAILED", ["PENDING", "PENDING"])
    snapshot(aws[2], header if failed else None, [rows[0], None])
    with pytest.raises(RuntimeError):
        invoke(aws, payload)
    aws[1].transact_write_items.assert_not_called()


@pytest.mark.parametrize("config,error", [(None, RuntimeError), ({"value": "2027"}, InvalidRegistration)])
def test_config_is_required(aws, payload, config, error):
    snapshot(aws[2], config=config)
    with pytest.raises(error, match="ACTIVE_SEMESTER"):
        invoke(aws, payload)
    aws[1].transact_write_items.assert_not_called()


@pytest.mark.parametrize("scenario", ["create", "resume", "rollover", "different", "busy"])
def test_competing_transactions(aws, payload, scenario):
    _, db, stub = aws
    header, rows = existing(payload, "PROCESSING", ["APPROVED", "PENDING"])
    if scenario == "resume":
        snapshot(stub, {**header, "status": "FAILED"}, rows)
    else:
        snapshot(stub)
    stub.add_client_error("transact_write_items", "TransactionCanceledException")
    if scenario == "rollover":
        snapshot(stub, config={"value": "2027-SPRING"})
        with pytest.raises(InvalidRegistration):
            invoke(aws, payload)
    elif scenario == "different":
        snapshot(stub, {**header, "requestHash": "different"}, rows)
        with pytest.raises(RegistrationConflict):
            invoke(aws, payload)
    elif scenario == "busy":
        snapshot(stub)
        stub.add_client_error("transact_write_items", "TransactionCanceledException")
        with pytest.raises(TransactionConflict):
            invoke(aws, payload)
        assert db.transact_write_items.call_count == 2
        return
    else:
        snapshot(stub, header, rows)
        result = invoke(aws, payload)
        assert result["action"] == "IN_PROGRESS" and not result["shouldProcess"]
        assert result["pendingCourses"] == []
    db.transact_write_items.assert_called_once()


def test_s3_error_propagates_without_database_writes(aws):
    aws[0].get_object.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
    with pytest.raises(ClientError, match="NoSuchKey"):
        handler.lambda_handler(EVENT, None)
    aws[1].transact_get_items.assert_not_called()


def test_db_error_is_not_misclassified_as_duplicate(aws, payload):
    snapshot(aws[2])
    aws[2].add_client_error("transact_write_items", "AccessDeniedException")
    with pytest.raises(ClientError, match="AccessDeniedException"):
        invoke(aws, payload)
    aws[1].transact_write_items.assert_called_once()


def test_read_conflict_rechecks_owner_before_starting(aws, payload):
    header, rows = existing(payload, "PROCESSING", ["PENDING", "PENDING"])
    aws[2].add_client_error("transact_get_items", "TransactionCanceledException")
    snapshot(aws[2], header, rows)
    result = invoke(aws, payload)
    assert result["action"] == "IN_PROGRESS"
    assert result["pendingCourses"] == result["completedCourses"] == []
    aws[1].transact_write_items.assert_not_called()


def test_failed_request_with_all_decisions_can_finish_without_reprocessing(aws, payload):
    header, rows = existing(payload, "FAILED", ["APPROVED", "REJECTED"])
    snapshot(aws[2], header, rows)
    aws[2].add_response("transact_write_items", {})
    result = invoke(aws, payload)
    assert result["action"] == "RESUMED" and result["shouldProcess"]
    assert not result["pendingCourses"]
    assert len(result["completedCourses"]) == 2


def test_failed_request_cannot_resume_after_rollover(aws, payload):
    header, rows = existing(payload, "FAILED", ["APPROVED", "PENDING"])
    snapshot(aws[2], header, rows, config={"value": "2027-SPRING"})
    with pytest.raises(InvalidRegistration):
        invoke(aws, payload)
    aws[1].transact_write_items.assert_not_called()


def test_documented_example_matches_actual_response(aws):
    doc = (Path(__file__).parents[1] / "docs" / "load-registration.md").read_text()
    event, data, expected = [
        json.loads(block.split("```")[0]) for block in doc.split("```json")[1:]
    ]
    snapshot(aws[2])
    aws[2].add_response("transact_write_items", {})
    result = invoke(aws, data, event)
    assert result == {**expected, "createdAt": result["createdAt"]}


def test_repeated_course_ids_keep_every_index_and_hash_entry(aws, payload):
    first, second = payload["courses"]
    payload["courses"] = [first, first, second, {**first, "sectionId": "another"}, second]
    snapshot(aws[2], items=[None] * 5)
    aws[2].add_response("transact_write_items", {})
    result = invoke(aws, payload)

    canonical = {k: payload[k] for k in ("studentId", "semester", "courses")}
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode())
    assert result["requestHash"] == digest.hexdigest()
    assert [c["itemIndex"] for c in result["pendingCourses"]] == [0, 2]
    assert [c["itemIndex"] for c in result["completedCourses"]] == [1, 3, 4]
    writes = aws[1].transact_write_items.call_args.kwargs["TransactItems"]
    assert len(writes) == 7
    for index, course in enumerate(payload["courses"]):
        expected = {**course, "itemIndex": index, "status": "PENDING"}
        if index in (1, 3, 4):
            expected.update(status="REJECTED", rejectionReason="COURSE_ALREADY_SELECTED")
            assert expected in result["completedCourses"]
        else:
            assert expected in result["pendingCourses"]
        expected["registrationId"] = payload["registrationId"]
        assert writes[index + 2]["Put"]["Item"] == TypeSerializer().serialize(expected)["M"]


def test_98_entries_can_all_select_the_same_course(aws, payload):
    payload["courses"] = [payload["courses"][0]] * 98
    snapshot(aws[2], items=[None] * 98)
    aws[2].add_response("transact_write_items", {})
    result = invoke(aws, payload)
    assert len(result["pendingCourses"]) == 1
    assert len(result["completedCourses"]) == 97
    assert result["completedCourses"][-1]["itemIndex"] == 97


def test_same_execution_recovers_lost_initialization_response(aws, payload):
    snapshot(aws[2])
    aws[2].add_response("transact_write_items", {})
    created = invoke(aws, payload)
    writes = aws[1].transact_write_items.call_args.kwargs["TransactItems"]
    # Replay the exact committed image, as if the first Lambda response was lost.
    aws[2].add_response("transact_get_items", {
        "Responses": [
            {"Item": TypeSerializer().serialize(CONFIG)["M"]},
            *({"Item": op["Put"]["Item"]} for op in writes[1:]),
        ]
    })
    assert invoke(aws, payload) == {**created, "action": "RETRY"}
    aws[1].transact_write_items.assert_called_once()


def test_owner_retry_returns_only_pending_work_and_keeps_duplicate_rejection(aws, payload):
    payload["courses"].insert(1, payload["courses"][0])
    header, items = existing(payload, "PROCESSING", ["APPROVED", "REJECTED", "PENDING"])
    header["processingExecutionId"] = EVENT["executionId"]
    items[1]["rejectionReason"] = "COURSE_ALREADY_SELECTED"
    snapshot(aws[2], header, items)
    result = invoke(aws, payload)
    assert result["action"] == "RETRY" and result["shouldProcess"]
    assert result["pendingCourses"] == [
        {**payload["courses"][2], "itemIndex": 2, "status": "PENDING"}
    ]
    assert result["completedCourses"][0]["status"] == "APPROVED"
    assert result["completedCourses"][1]["rejectionReason"] == "COURSE_ALREADY_SELECTED"
    aws[1].transact_write_items.assert_not_called()


@pytest.mark.parametrize("owner", ["execution-b", None])
def test_another_execution_cannot_take_processing_request(aws, payload, owner):
    header, items = existing(payload, "PROCESSING", ["APPROVED", "PENDING"])
    if owner is None:
        del header["processingExecutionId"]
    snapshot(aws[2], header, items)
    result = invoke(aws, payload)
    assert result["action"] == "IN_PROGRESS" and not result["shouldProcess"]
    assert result.get("processingExecutionId") == owner
    assert result["pendingCourses"] == result["completedCourses"] == []
    aws[1].transact_write_items.assert_not_called()


def test_same_owner_cannot_change_submission(aws, payload):
    header, items = existing(payload, "PROCESSING", ["PENDING", "PENDING"])
    header["processingExecutionId"] = EVENT["executionId"]
    snapshot(aws[2], header, items)
    payload["courses"][1] = payload["courses"][0]
    with pytest.raises(RegistrationConflict):
        invoke(aws, payload)
    aws[1].transact_write_items.assert_not_called()


def test_legacy_failed_request_claim_is_conditional(aws, payload):
    header, items = existing(payload, "FAILED", ["APPROVED", "PENDING"])
    del header["processingExecutionId"]
    snapshot(aws[2], header, items)
    aws[2].add_response("transact_write_items", {})
    result = invoke(aws, payload)
    claim = aws[1].transact_write_items.call_args.kwargs["TransactItems"][1]["Update"]
    assert "attribute_not_exists(processingExecutionId)" in claim["ConditionExpression"]
    assert result["processingExecutionId"] == EVENT["executionId"]
    assert result["action"] == "RESUMED"
