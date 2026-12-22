import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import boto3
import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from src.handlers.validate_course import lambda_handler
from src.repositories.course_validation import course_validation_repository

ROOT = Path(__file__).parents[1]
SEED = json.loads((ROOT / "samples/seed-data.json").read_text())
EVENT = {
    "studentId": "S01",
    "semester": "2026-FALL",
    "itemIndex": 7,
    "courseId": "CS201",
    "sectionId": "T1",
    "status": "PENDING",
}
COURSE = {"courseId": "CS201"}
SECTION = {"semesterCourseId": "2026-FALL#CS201", "sectionId": "T1"}
HISTORY = {"studentId": "S01", "courseId": "CS101"}
OPEN = {"capacity": 5, "enrolledCount": 4}


@pytest.fixture
def db(monkeypatch):
    client = boto3.client(
        "dynamodb", region_name="us-east-1", config=Config(signature_version=UNSIGNED)
    )
    course_validation_repository.cache_clear()
    monkeypatch.setattr(boto3, "client", Mock(return_value=client))
    try:
        with Stubber(client) as stub:
            yield stub
            stub.assert_no_pending_responses()
    finally:
        course_validation_repository.cache_clear()


def read(stub, table, key, record):
    response = {} if record is None else {
        "Item": TypeSerializer().serialize({**key, **record})["M"]
    }
    stub.add_response("get_item", response, {
        "TableName": table,
        "Key": TypeSerializer().serialize(key)["M"],
        "ConsistentRead": True,
    })


def expected(event, reason=None):
    return {
        "itemIndex": event["itemIndex"],
        "courseId": event["courseId"],
        "sectionId": event["sectionId"],
        "valid": reason is None,
        "rejectionReason": reason,
    }


@pytest.mark.parametrize("student,course,section,reason", [
    ("S01", "CS201", "T1", None),
    ("S04", "CS201", "T4", "PREREQUISITE_NOT_MET"),
    ("S05", "BIO101", "T5", "SECTION_FULL"),
    ("S07", "BIO101", "T7", None),  # Timetable conflict belongs to ProcessEnrollment.
    ("S08", "ENG101", "T8", None),  # Credit limit belongs to ProcessEnrollment.
    ("S07", "ART101", "T7", None),  # Already enrolled.
])
def test_baseline_fixtures(db, student, course, section, reason):
    event = {**EVENT, "studentId": student, "courseId": course, "sectionId": section}
    course_row = next(c for c in SEED["Courses"] if c["courseId"] == course)
    section_key = {"semesterCourseId": "2026-FALL#" + course, "sectionId": section}
    section_row = next(
        row for row in SEED["CourseSections"] if section_key.items() <= row.items()
    )
    read(db, "Courses", {"courseId": course}, course_row)
    read(db, "CourseSections", section_key, section_row)
    for prerequisite in course_row["prerequisites"]:
        key = {"studentId": student, "courseId": prerequisite}
        history = next((r for r in SEED["AcademicHistory"] if key.items() <= r.items()), None)
        read(db, "AcademicHistory", key, history)
    assert lambda_handler(event, None) == expected(event, reason)


def test_missing_course_stops_before_section_lookup(db):
    read(db, "Courses", COURSE, None)
    assert lambda_handler(EVENT, None) == expected(EVENT, "COURSE_NOT_FOUND")


def test_missing_section_in_requested_semester(db):
    event = {**EVENT, "semester": "2027-SPRING"}
    read(db, "Courses", COURSE, {"prerequisites": ["CS101"]})
    read(db, "CourseSections", {**SECTION, "semesterCourseId": "2027-SPRING#CS201"}, None)
    assert lambda_handler(event, None) == expected(event, "SECTION_NOT_FOUND")


@pytest.mark.parametrize("status", ["PASSED", "FAILED", "IN_PROGRESS", "WITHDRAWN", None])
def test_every_prerequisite_must_pass(db, status):
    read(db, "Courses", COURSE, {"prerequisites": ["CS101", "MATH101"]})
    read(db, "CourseSections", SECTION, OPEN)
    read(db, "AcademicHistory", HISTORY, {"status": "PASSED"})
    read(db, "AcademicHistory", {**HISTORY, "courseId": "MATH101"},
         {"status": status} if status else None)
    reason = None if status == "PASSED" else "PREREQUISITE_NOT_MET"
    assert lambda_handler(EVENT, None) == expected(EVENT, reason)


def test_prerequisite_rejection_precedes_capacity(db):
    read(db, "Courses", COURSE, {"prerequisites": ["CS101"]})
    read(db, "CourseSections", SECTION, {"capacity": 1, "enrolledCount": 1})
    read(db, "AcademicHistory", HISTORY, None)
    assert lambda_handler(EVENT, None) == expected(EVENT, "PREREQUISITE_NOT_MET")


def test_availability_is_read_again_on_retry(db):
    event = {**EVENT, "itemIndex": 97}
    del event["status"]
    for count, reason in [(0, None), (1, "SECTION_FULL"), (2, "SECTION_FULL")]:
        read(db, "Courses", COURSE, {"prerequisites": []})
        read(db, "CourseSections", SECTION, {"capacity": 1, "enrolledCount": count})
        assert lambda_handler(event, None) == expected(event, reason)


@pytest.mark.parametrize("changes", [
    {"studentId": None}, {"studentId": "S#01"}, {"semester": ""},
    {"courseId": "CS#101"}, {"sectionId": 2}, {"sectionId": " "},
    {"itemIndex": -1}, {"itemIndex": 98}, {"itemIndex": True}, {"itemIndex": 1.0},
    {"itemIndex": "1"}, {"status": "APPROVED"}, {"status": "REJECTED"},
    {"semester": "x" * 1024, "courseId": "x" * 1024},
])
def test_invalid_event_raises_before_aws_access(db, changes):
    with pytest.raises(ValueError):
        lambda_handler({**EVENT, **changes}, None)
    boto3.client.assert_not_called()


@pytest.mark.parametrize("bad", [None, "CS101", [" "], [1]])
def test_corrupt_prerequisites_are_technical_errors(db, bad):
    read(db, "Courses", COURSE, {"prerequisites": bad})
    read(db, "CourseSections", SECTION, OPEN)
    with pytest.raises(RuntimeError, match="prerequisites"):
        lambda_handler(EVENT, None)


@pytest.mark.parametrize("section", [
    {}, {**OPEN, "enrolledCount": -1}, {**OPEN, "capacity": True},
    {**OPEN, "capacity": "5"}, {**OPEN, "enrolledCount": None},
])
def test_invalid_capacity_is_a_technical_error(db, section):
    read(db, "Courses", COURSE, {"prerequisites": []})
    read(db, "CourseSections", SECTION, section)
    with pytest.raises(RuntimeError, match="CourseSections"):
        lambda_handler(EVENT, None)


def test_unknown_history_status_is_a_technical_error(db):
    read(db, "Courses", COURSE, {"prerequisites": ["CS101"]})
    read(db, "CourseSections", SECTION, OPEN)
    read(db, "AcademicHistory", HISTORY, {"status": "UNKNOWN"})
    with pytest.raises(RuntimeError, match="AcademicHistory"):
        lambda_handler(EVENT, None)


@pytest.mark.parametrize("step", ["course", "section", "history"])
def test_aws_errors_propagate(db, step):
    if step != "course":
        read(db, "Courses", COURSE, {"prerequisites": ["CS101"]})
    if step == "history":
        read(db, "CourseSections", SECTION, OPEN)
    db.add_client_error("get_item", "ProvisionedThroughputExceededException")
    with pytest.raises(ClientError, match="ProvisionedThroughputExceededException"):
        lambda_handler(EVENT, None)


def test_parallel_map_entries_are_independent_and_read_only(monkeypatch):
    barrier = Barrier(2, timeout=5)

    def get_item(TableName, Key, ConsistentRead):
        assert ConsistentRead
        if TableName == "Courses":
            barrier.wait()
            row = {"prerequisites": []}
        else:
            assert TableName == "CourseSections"
            row = {"capacity": 1, "enrolledCount": int(Key["sectionId"]["S"] == "T5")}
        return {"Item": TypeSerializer().serialize(row)["M"]}

    client = Mock()
    client.get_item.side_effect = get_item
    monkeypatch.setattr(boto3, "client", Mock(return_value=client))
    events = [
        {**EVENT, "itemIndex": 2, "courseId": "ENG101", "sectionId": "T6"},
        {**EVENT, "itemIndex": 9, "courseId": "BIO101", "sectionId": "T5"},
    ]
    original = deepcopy(events)
    course_validation_repository.cache_clear()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(lambda_handler, event, None) for event in events]
            results = [task.result() for task in tasks]
    finally:
        course_validation_repository.cache_clear()
    assert events == original
    assert results == [expected(events[0]), expected(events[1], "SECTION_FULL")]
    assert [entry[0] for entry in client.method_calls] == ["get_item"] * 4
    json.dumps(results)


def test_documented_map_example(db):
    doc = (ROOT / "docs/validate-course.md").read_text()
    selector, event, result = [
        json.loads(block.split("```")[0]) for block in doc.split("```json")[1:]
    ]
    assert selector["itemIndex.$"] == "$$.Map.Item.Value.itemIndex"
    read(db, "Courses", COURSE, {"prerequisites": ["CS101"]})
    read(db, "CourseSections", SECTION, OPEN)
    read(db, "AcademicHistory", HISTORY, {"status": "PASSED"})
    assert lambda_handler(event, None) == result
