import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, call

import boto3
import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from src.handlers.check_eligibility import lambda_handler as eligibility
from src.handlers.check_tuition import lambda_handler as tuition
from src.repositories.students import students_repository

CHECKS = [(eligibility, "ELIGIBILITY"), (tuition, "TUITION")]
ROOT = Path(__file__).parents[1]
STUDENTS = {
    row["studentId"]: row
    for row in json.loads((ROOT / "samples/seed-data.json").read_text())["Students"]
}


@pytest.fixture
def db(monkeypatch):
    client = boto3.client(
        "dynamodb", region_name="us-east-1", config=Config(signature_version=UNSIGNED)
    )
    students_repository.cache_clear()
    monkeypatch.setattr(boto3, "client", Mock(return_value=client))
    with Stubber(client) as stub:
        yield stub
        stub.assert_no_pending_responses()
    students_repository.cache_clear()


def expect_read(db, student_id, student):
    response = {} if student is None else {"Item": TypeSerializer().serialize(student)["M"]}
    db.add_response("get_item", response, {
        "TableName": "Students",
        "Key": {"studentId": {"S": student_id}},
        "ConsistentRead": True,
        "ProjectionExpression": "studentId, #status, hasOutstandingTuition",
        "ExpressionAttributeNames": {"#status": "status"},
    })


@pytest.mark.parametrize("handler,check", CHECKS)
@pytest.mark.parametrize("student_id,expected", [
    ("S01", {}),
    ("S02", {"ELIGIBILITY": "STUDENT_NOT_ACTIVE"}),
    ("S03", {"TUITION": "OUTSTANDING_TUITION"}),
    ("UNKNOWN", {"ELIGIBILITY": "STUDENT_NOT_FOUND", "TUITION": "STUDENT_NOT_FOUND"}),
])
def test_seeded_business_results(db, handler, check, student_id, expected):
    expect_read(db, student_id, STUDENTS.get(student_id))
    result = handler({"studentId": student_id}, None)
    assert result == {
        "studentId": student_id,
        "check": check,
        "valid": check not in expected,
        "rejectionReason": expected.get(check),
    }
    json.dumps(result)


@pytest.mark.parametrize("status", ["INACTIVE", "SUSPENDED", "GRADUATED"])
def test_non_active_status_rejected_without_tuition_field(db, status):
    expect_read(db, "S01", {"studentId": "S01", "status": status})
    result = eligibility({"studentId": "S01"}, None)
    assert not result["valid"]
    assert result["rejectionReason"] == "STUDENT_NOT_ACTIVE"


def test_tuition_reads_current_flag_without_status_or_cached_student(db):
    for outstanding in (True, False):
        expect_read(db, "S01", {"studentId": "S01", "hasOutstandingTuition": outstanding})
        result = tuition({"studentId": "S01"}, None)
        assert result["valid"] is not outstanding


@pytest.mark.parametrize("handler,check", CHECKS)
@pytest.mark.parametrize("event", [
    None, [], {}, {"studentId": None}, {"studentId": 1}, {"studentId": ""},
    {"studentId": " S01"}, {"studentId": "S01#2026-FALL"}, {"studentId": "é" * 1025},
])
def test_invalid_input_fails_before_aws_access(db, handler, check, event):
    with pytest.raises(ValueError, match="studentId"):
        handler(event, None)
    boto3.client.assert_not_called()


@pytest.mark.parametrize("handler,fields", [
    (eligibility, {}),
    (eligibility, {"status": "UNKNOWN"}),
    (eligibility, {"status": False}),
    (tuition, {}),
    (tuition, {"hasOutstandingTuition": None}),
    (tuition, {"hasOutstandingTuition": "false"}),
    (tuition, {"hasOutstandingTuition": 0}),
    (tuition, {"hasOutstandingTuition": 1}),
])
def test_invalid_student_record_is_a_technical_error(db, handler, fields):
    expect_read(db, "S01", {"studentId": "S01", **fields})
    with pytest.raises(RuntimeError, match="Students"):
        handler({"studentId": "S01"}, None)


@pytest.mark.parametrize("handler,check", CHECKS)
@pytest.mark.parametrize("code", ["ProvisionedThroughputExceededException", "ResourceNotFoundException"])
def test_dynamodb_failures_propagate(db, handler, check, code):
    db.add_client_error("get_item", code)
    with pytest.raises(ClientError) as error:
        handler({"studentId": "S01"}, None)
    assert error.value.response["Error"]["Code"] == code


def test_parallel_checks_accept_same_load_registration_output_without_writes(monkeypatch):
    doc = (ROOT / "docs/load-registration.md").read_text()
    event = json.loads(doc.split("```json")[-1].split("```")[0])
    original = deepcopy(event)
    student = STUDENTS[event["studentId"]]
    both_reading = Barrier(2, timeout=5)

    def read(**kwargs):
        both_reading.wait()
        return {"Item": TypeSerializer().serialize(student)["M"]}

    client = Mock()
    client.get_item.side_effect = read
    monkeypatch.setattr(boto3, "client", Mock(return_value=client))
    students_repository.cache_clear()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(handler, event, None) for handler, _ in CHECKS]
            results = [task.result() for task in tasks]
    finally:
        students_repository.cache_clear()

    assert event == original
    assert [r["check"] for r in results] == ["ELIGIBILITY", "TUITION"]
    assert all(r["valid"] and r["rejectionReason"] is None for r in results)
    assert client.method_calls == [call.get_item(
        TableName="Students",
        Key={"studentId": {"S": event["studentId"]}},
        ConsistentRead=True,
        ProjectionExpression="studentId, #status, hasOutstandingTuition",
        ExpressionAttributeNames={"#status": "status"},
    )] * 2
