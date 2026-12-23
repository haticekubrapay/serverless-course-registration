"""T13 handler tests with filtered, paginated DynamoDB scans and mocked S3."""

import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError
from botocore.session import Session
from botocore.validate import validate_parameters

from src.handlers import generate_report as handler
from src.handlers.aws_errors import TransientAwsError
from src.repositories.report import ReportRepository
from src.services import generate_report as service

ROOT = Path(__file__).parents[1]
SEED = json.loads((ROOT / "samples/seed-data.json").read_text())
MODEL = Session().get_service_model("dynamodb")
S3_MODEL = Session().get_service_model("s3")
NOW = datetime(2026, 8, 16, tzinfo=UTC)
BUCKET = "course-report-test"
EMPTY_COUNTS = {
    "totalProcessed": 0, "APPROVED": 0, "PARTIALLY_APPROVED": 0,
    "REJECTED": 0, "FAILED": 0, "PROCESSING": 0,
}


def encode(row):
    return TypeSerializer().serialize(row)["M"]


class MockDatabase:
    def __init__(self):
        self.semester = "2026-FALL"
        self.tables = deepcopy(SEED)
        self.page_size = 100
        self.scans = []

    def get_item(self, **params):
        validate_parameters(params, MODEL.operation_model("GetItem").input_shape)
        assert params == {
            "TableName": "Configuration",
            "Key": {"configKey": {"S": "ACTIVE_SEMESTER"}},
            "ConsistentRead": True,
        }
        return {} if self.semester is None else {"Item": encode({"value": self.semester})}

    def scan(self, **params):
        validate_parameters(params, MODEL.operation_model("Scan").input_shape)
        assert params["ConsistentRead"]
        self.scans.append(params)
        table = params["TableName"]
        names = params["ExpressionAttributeNames"]
        values = params["ExpressionAttributeValues"]
        if table == "RegistrationRequests":
            assert params["FilterExpression"] == "#semester = :semester"
            field = names["#semester"]
            semester = values[":semester"]["S"]
            keys = ("registrationId",)

            def matches(row):
                return row[field] == semester
        else:
            assert table == "CourseSections"
            assert params["FilterExpression"] == "begins_with(semesterCourseId, :prefix)"
            prefix = values[":prefix"]["S"]
            keys = ("semesterCourseId", "sectionId")

            def matches(row):
                return row["semesterCourseId"].startswith(prefix)

        rows = self.tables[table]
        projected = [names.get(k, k) for k in params["ProjectionExpression"].split(", ")]

        def key(row):
            return encode({k: row[k] for k in keys})

        start = 0
        if "ExclusiveStartKey" in params:
            start = next(i + 1 for i, row in enumerate(rows)
                         if key(row) == params["ExclusiveStartKey"])
        page = rows[start:start + self.page_size]
        response = {"Items": [
            encode({k: row[k] for k in projected if k in row})
            for row in page if matches(row)
        ]}
        if start + len(page) < len(rows):
            response["LastEvaluatedKey"] = key(page[-1])
        return response


@pytest.fixture
def aws(monkeypatch):
    db, s3 = MockDatabase(), Mock()
    repo = ReportRepository(db, s3)
    monkeypatch.setenv("REPORT_BUCKET", BUCKET)
    monkeypatch.setattr(handler, "report_repository", lambda: repo)
    clock = Mock()
    clock.now.return_value = NOW
    monkeypatch.setattr(service, "datetime", clock)
    return db, s3


def run(aws, event=None):
    _, s3 = aws
    result = handler.lambda_handler(event or {}, None)
    service.datetime.now.assert_called_once_with(UTC)
    s3.put_object.assert_called_once()
    params = s3.put_object.call_args.kwargs
    validate_parameters(params, S3_MODEL.operation_model("PutObject").input_shape)
    assert params["Bucket"] == result["bucket"] == BUCKET
    assert params["ContentType"] == "application/json"
    assert params["Key"] == result["key"]
    report = json.loads(params["Body"].decode("utf-8"))
    for field in ("semester", "generatedAt", "requestCounts", "sectionTotals"):
        assert report[field] == result[field]
    assert result["key"] == f"reports/{report['semester']}/report-{report['generatedAt']}.json"
    return report


def test_t13_full_baseline(aws, caplog):
    report = run(aws, {"semester": "ignored", "bucket": "ignored", "time": "2026-08-01"})
    assert report["semester"] == "2026-FALL"
    assert report["generatedAt"] == "2026-08-16T00:00:00Z"
    assert report["requestCounts"] == {
        **EMPTY_COUNTS, "totalProcessed": 5, "APPROVED": 4, "PARTIALLY_APPROVED": 1,
    }
    assert report["sectionTotals"] == {
        "sectionCount": 21, "capacity": 201, "enrolledCount": 5, "remainingSeats": 196,
    }
    assert report["fullyOccupiedSections"] == [{"courseId": "BIO101", "sectionId": "T5"}]
    expected = {}
    for row in SEED["CourseSections"]:
        course = row["semesterCourseId"].split("#")[1]
        count = sum(1 for e in SEED["Enrollments"] if e["courseId"] == course
                    and e["sectionId"] == row["sectionId"])
        expected[course, row["sectionId"]] = (
            count, row["capacity"], row["capacity"] - count, count * 100 / row["capacity"]
        )
    assert len(report["sections"]) == 21
    assert {(s["courseId"], s["sectionId"]): (
        s["enrolledCount"], s["capacity"], s["remainingSeats"], s["occupancyPercentage"]
    ) for s in report["sections"]} == expected
    log = json.loads(caplog.records[-1].getMessage())
    assert log["event"] == "registration_report_stored"
    assert log["key"] == "reports/2026-FALL/report-2026-08-16T00:00:00Z.json"
    assert "studentId" not in json.dumps(report)


def test_empty_semester_still_stored(aws):
    db, _ = aws
    db.tables["RegistrationRequests"] = []
    db.tables["CourseSections"] = []
    report = run(aws)
    assert report["requestCounts"] == EMPTY_COUNTS
    assert report["sections"] == report["fullyOccupiedSections"] == []
    assert all(value == 0 for value in report["sectionTotals"].values())


def test_offered_sections_without_requests(aws):
    db, _ = aws
    db.tables["RegistrationRequests"] = []
    for section in db.tables["CourseSections"]:
        section["enrolledCount"] = 0
    report = run(aws)
    assert report["requestCounts"] == EMPTY_COUNTS
    assert len(report["sections"]) == 21
    assert report["fullyOccupiedSections"] == []
    assert all(s["remainingSeats"] == s["capacity"] and s["occupancyPercentage"] == 0
               for s in report["sections"])


def test_filters_and_pagination_include_matches_after_empty_pages(aws):
    db, _ = aws
    db.page_size = 1
    db.semester = "2027-SPRING"
    db.tables["RegistrationRequests"] = [
        {"registrationId": "outside", "semester": "2026-FALL", "status": "APPROVED"},
        *[{"registrationId": str(i), "semester": db.semester, "status": status}
          for i, status in enumerate(["PROCESSING", "FAILED", "REJECTED", "APPROVED"])],
    ]
    db.tables["CourseSections"] = [
        {"semesterCourseId": semester + "#BIO101", "sectionId": section_id,
         "capacity": 3, "enrolledCount": count}
        for semester, section_id, count in [
            ("2027-SPRING2", "A", 3), (db.semester, "B", 1),
            ("2026-FALL", "C", 3), (db.semester, "D", 3),
        ]
    ]
    report = run(aws)
    assert report["semester"] == db.semester
    assert report["requestCounts"] == {
        **EMPTY_COUNTS, "totalProcessed": 2, "REJECTED": 1,
        "APPROVED": 1, "FAILED": 1, "PROCESSING": 1,
    }
    assert [s["sectionId"] for s in report["sections"]] == ["B", "D"]
    assert report["sections"][0]["occupancyPercentage"] == 33.33
    assert report["fullyOccupiedSections"] == [{"courseId": "BIO101", "sectionId": "D"}]
    assert len(db.scans) == 9
    assert sum("ExclusiveStartKey" in call for call in db.scans) == 7


def test_zero_capacity_has_no_occupied_seats(aws):
    db, _ = aws
    db.tables["CourseSections"] = [{
        "semesterCourseId": "2026-FALL#ART101", "sectionId": "Closed",
        "capacity": 0, "enrolledCount": 0,
    }]
    report = run(aws)
    assert report["sections"][0]["occupancyPercentage"] == 0
    assert not report["fullyOccupiedSections"]


@pytest.mark.parametrize("semester", [None, "", "  ", "bad#semester", "../reports"])
def test_missing_or_invalid_semester_never_writes(aws, semester):
    db, s3 = aws
    db.semester = semester
    with pytest.raises(RuntimeError, match="ACTIVE_SEMESTER"):
        run(aws)
    assert not db.scans
    s3.put_object.assert_not_called()


def test_missing_bucket_fails_before_aws(aws, monkeypatch):
    db, s3 = aws
    monkeypatch.delenv("REPORT_BUCKET")
    with pytest.raises(RuntimeError, match="REPORT_BUCKET"):
        run(aws)
    assert not db.scans
    s3.put_object.assert_not_called()


@pytest.mark.parametrize("table,field,bad", [
    ("RegistrationRequests", "status", "UNKNOWN"),
    ("CourseSections", "capacity", -1),
    ("CourseSections", "enrolledCount", True),
])
def test_bad_data_never_creates_partial_report(aws, table, field, bad):
    db, s3 = aws
    db.tables[table][0][field] = bad
    with pytest.raises(RuntimeError):
        run(aws)
    s3.put_object.assert_not_called()


def test_scan_failure_propagates_without_upload(aws):
    db, s3 = aws
    db.scan = Mock(side_effect=ClientError({"Error": {"Code": "AccessDenied"}}, "Scan"))
    with pytest.raises(ClientError, match="AccessDenied"):
        run(aws)
    s3.put_object.assert_not_called()


def test_s3_failure_is_logged_and_propagated(aws, caplog):
    _, s3 = aws
    error = ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")
    s3.put_object.side_effect = error
    with pytest.raises(ClientError) as exc:
        handler.lambda_handler({}, Mock(aws_request_id="request-13"))
    assert exc.value is error
    s3.put_object.assert_called_once()
    assert [json.loads(r.getMessage()) for r in caplog.records] == [{
        "event": "registration_report_failed", "errorType": "ClientError", "requestId": "request-13",
    }]


def test_documented_t13_response_and_report_excerpt(aws):
    doc = (ROOT / "docs/generate-report.md").read_text()
    expected, excerpt = [
        json.loads(block.split("```")[0]) for block in doc.split("```json")[1:]
    ]
    assert handler.lambda_handler({}, None) == expected
    report = json.loads(aws[1].put_object.call_args.kwargs["Body"])
    assert report["fullyOccupiedSections"] == excerpt["fullyOccupiedSections"]
    assert excerpt["sections"][0] in report["sections"]


@pytest.mark.parametrize("operation,code", [
    ("Scan", "ProvisionedThroughputExceededException"),
    ("PutObject", "SlowDown"),
])
def test_transient_report_failure_exposes_workflow_error(aws, operation, code):
    db, s3 = aws
    error = ClientError({"Error": {"Code": code}}, operation)
    if operation == "Scan":
        db.scan = Mock(side_effect=error)
    else:
        s3.put_object.side_effect = error
    with pytest.raises(TransientAwsError) as caught:
        handler.lambda_handler({}, None)
    assert caught.value.__cause__ is error
