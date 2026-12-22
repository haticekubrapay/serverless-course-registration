"""Exercise the real handler and transaction requests against a local DynamoDB mock."""

import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from src.handlers import process_enrollment as handler
from src.repositories.enrollment import EnrollmentConflict, EnrollmentRepository
from src.services import process_enrollment as service

from tests.dynamodb_mock import DynamoMock, cancel

ROOT = Path(__file__).parents[1]


@pytest.fixture
def db(monkeypatch):
    database = DynamoMock()
    repo = EnrollmentRepository(database)
    monkeypatch.setattr(handler, "enrollment_repository", lambda: repo)
    monkeypatch.setattr(service, "time", Mock())
    monkeypatch.delenv("ENABLE_ENROLLMENT_TEST_FAULTS", raising=False)
    return database


def setup_request(db, scenario="T6", student="S06", courses=("ART101", "ENG101"), rid=None):
    rid = rid or "REQ-" + scenario
    event = {
        "registrationId": rid,
        "executionId": "exec-" + rid,
        "studentId": student,
        "semester": "2026-FALL",
        "validationResults": [],
    }
    db.rows["RegistrationRequests", rid] = {
        "registrationId": rid, "status": "PROCESSING", "studentId": student,
        "semester": "2026-FALL", "processingExecutionId": event["executionId"],
        "transientFailureInjected": False,
    }
    for index, course in enumerate(courses):
        item = {"itemIndex": index, "courseId": course, "sectionId": scenario}
        db.rows["RegistrationItems", rid, index] = {
            **item, "registrationId": rid, "status": "PENDING",
        }
        event["validationResults"].append({**item, "valid": True, "rejectionReason": None})
    return event


def run(event):
    result = handler.lambda_handler(event, None)
    json.dumps(result)
    assert result["registrationId"] == event["registrationId"]
    return result["items"]


def semester(db, student="S06"):
    return db.rows["StudentSemesters", student, "2026-FALL"]


def section(db, course="ART101", sid="T6"):
    return db.rows["CourseSections", "2026-FALL#" + course, sid]


def test_ordered_approval_exact_limits_and_transaction_guards(db):
    event = setup_request(db)
    event["validationResults"].reverse()
    db.rows["Students", "S06"]["maxCredits"] = 6
    section(db)["capacity"] = 1
    results = run(event)
    assert [(i["itemIndex"], i["status"]) for i in results] == [(0, "APPROVED"), (1, "APPROVED")]
    assert len(db.writes) == 2
    assert semester(db)["registeredCredits"] == 6 and semester(db)["version"] == 2
    assert section(db)["enrolledCount"] == section(db, "ENG101")["enrolledCount"] == 1
    assert db.trace.index("StudentSemesters") < db.trace.index("Enrollments")
    for index, course in enumerate(("ART101", "ENG101")):
        row = db.rows["Enrollments", "S06#2026-FALL", course]
        assert row["registrationId"] == "REQ-T6" and row["credits"] == 3
        assert row["enrolledAt"].endswith("Z")
        assert db.rows["RegistrationItems", "REQ-T6", index]["status"] == "APPROVED"
        actions = {op["TableName"]: op for action in db.writes[index] for op in action.values()}
        assert "processingExecutionId = :owner" in actions["RegistrationRequests"]["ConditionExpression"]
        assert ":pending" in actions["RegistrationItems"]["ConditionExpression"]
        assert "attribute_not_exists" in actions["Enrollments"]["ConditionExpression"]
        assert "enrolledCount < #capacity" in actions["CourseSections"]["ConditionExpression"]
        assert "maxCredits >= :total" in actions["Students"]["ConditionExpression"]
        assert "#version = :expected" in actions["StudentSemesters"]["ConditionExpression"]
    assert db.rows["RegistrationRequests", "REQ-T6"]["status"] == "PROCESSING"


@pytest.mark.parametrize("index", [0, 1])
def test_partial_approval_and_persisted_validation_rejections(db, index):
    event = setup_request(db, "T6b", "S16", ("ENG101", "CS201"))
    event["validationResults"][index].update(valid=False, rejectionReason="PREREQUISITE_NOT_MET")
    result = run(event)
    assert result[index]["status"] == "REJECTED"
    assert result[1-index]["status"] == "APPROVED"
    assert db.rows["RegistrationItems", "REQ-T6b", index]["rejectionReason"] == "PREREQUISITE_NOT_MET"
    assert semester(db, "S16")["registeredCredits"] == 3
    assert len(db.writes[index]) == 3


@pytest.mark.parametrize("scenario,student,course,reason", [
    ("T7", "S07", "BIO101", "TIMETABLE_CONFLICT"),
    ("T8", "S08", "ENG101", "CREDIT_LIMIT_EXCEEDED"),
    ("T5", "S05", "BIO101", "SECTION_FULL"),
    ("T7", "S07", "ART101", "ALREADY_ENROLLED"),
])
def test_rejections_preserve_prior_enrollments_and_counters(db, scenario, student, course, reason):
    event = setup_request(db, scenario, student, [course])
    if scenario == "T7" and course == "BIO101":
        section(db, course, scenario)["schedule"].insert(0, {
            "day": "FRIDAY", "startTime": "08:00", "endTime": "09:00",
        })
    original = deepcopy(db.rows)
    result = run(event)[0]
    assert result["status"] == "REJECTED" and result["rejectionReason"] == reason
    assert [k for k in original if original[k] != db.rows[k]] == [
        ("RegistrationItems", event["registrationId"], 0)
    ]


@pytest.mark.parametrize("start,end", [("08:00", "09:00"), ("10:30", "11:30")])
def test_adjacent_meetings_are_allowed(db, start, end):
    event = setup_request(db, "T7", "S07", ["BIO101"])
    section(db, "BIO101", "T7")["schedule"][0].update(startTime=start, endTime=end)
    assert run(event)[0]["status"] == "APPROVED"


def test_last_seat_goes_to_only_one_student(db):
    first = setup_request(db, courses=["ART101"])
    other = setup_request(db, student="S01", courses=["ART101"], rid="OTHER")
    section(db)["capacity"] = 1
    db.before_write = lambda: run(other)
    assert run(first)[0]["rejectionReason"] == "SECTION_FULL"
    assert section(db)["enrolledCount"] == 1
    assert semester(db)["registeredCredits"] == 0
    assert semester(db, "S01")["registeredCredits"] == 3
    assert ("Enrollments", "S06#2026-FALL", "ART101") not in db.rows


@pytest.mark.parametrize("reason", ["TIMETABLE_CONFLICT", "CREDIT_LIMIT_EXCEEDED", "ALREADY_ENROLLED"])
def test_same_student_race_rechecks_after_version_conflict(db, reason):
    first = setup_request(db, courses=["ENG101"])
    competitor = "ENG101" if reason == "ALREADY_ENROLLED" else "ART101"
    other = setup_request(db, courses=[competitor], rid="COMPETITOR")
    if reason == "TIMETABLE_CONFLICT":
        section(db, "ENG101")["schedule"] = section(db)["schedule"]
    if reason == "CREDIT_LIMIT_EXCEEDED":
        db.rows["Students", "S06"]["maxCredits"] = 3
    db.before_write = lambda: run(other)
    assert run(first)[0]["rejectionReason"] == reason
    assert semester(db)["registeredCredits"] == 3 and semester(db)["version"] == 1
    assert db.rows["Enrollments", "S06#2026-FALL", competitor]["registrationId"] == "COMPETITOR"


def test_limit_decrease_between_read_and_commit(db):
    event = setup_request(db, courses=["ART101"])
    db.before_write = lambda: db.rows["Students", "S06"].update(maxCredits=2)
    assert run(event)[0]["rejectionReason"] == "CREDIT_LIMIT_EXCEEDED"
    assert section(db)["enrolledCount"] == semester(db)["registeredCredits"] == 0


def test_lost_response_and_external_replay_cannot_double_charge(db):
    event = setup_request(db, courses=["ART101"])
    db.lose_response = True
    first = run(event)
    assert first[0]["status"] == "APPROVED" and run(event) == first
    assert len(db.writes) == 1
    assert semester(db)["registeredCredits"] == 3 and section(db)["enrolledCount"] == 1


def test_recover_existing_same_request_even_if_new_validation_rejected(db):
    event = setup_request(db, "T7", "S07", ["ART101"], rid="BASE-S07")
    event["validationResults"][0].update(valid=False, rejectionReason="SECTION_FULL")
    assert run(event)[0]["status"] == "APPROVED"
    assert semester(db, "S07")["registeredCredits"] == 3
    assert semester(db, "S07")["version"] == 0
    assert section(db, "ART101", "T7")["enrolledCount"] == 1


def test_already_decided_items_remain_unchanged(db):
    event = setup_request(db)
    db.rows["RegistrationItems", "REQ-T6", 0]["status"] = "APPROVED"
    db.rows["RegistrationItems", "REQ-T6", 1].update(
        status="REJECTED", rejectionReason="COURSE_ALREADY_SELECTED"
    )
    event["validationResults"] = []
    results = run(event)
    assert [row["status"] for row in results] == ["APPROVED", "REJECTED"]
    assert results[1]["rejectionReason"] == "COURSE_ALREADY_SELECTED"
    assert not db.writes


@pytest.mark.parametrize("change", [
    {"processingExecutionId": "stranger"}, {"status": "FAILED"}, {"status": "APPROVED"},
    {"studentId": "S07"}, {"semester": "2027-SPRING"},
])
def test_must_own_processing_request_before_any_work(db, change):
    event = setup_request(db)
    db.rows["RegistrationRequests", "REQ-T6"].update(change)
    with pytest.raises(service.OwnershipError):
        run(event)
    assert not db.writes


@pytest.mark.parametrize("reject", [False, True])
def test_ownership_change_blocks_both_decisions(db, reject):
    event = setup_request(db, courses=["ART101"])
    if reject:
        event["validationResults"][0].update(valid=False, rejectionReason="SECTION_FULL")
    header = db.rows["RegistrationRequests", "REQ-T6"]
    db.before_write = lambda: header.update(processingExecutionId="other")
    with pytest.raises(service.OwnershipError):
        run(event)
    assert db.rows["RegistrationItems", "REQ-T6", 0]["status"] == "PENDING"
    assert semester(db)["registeredCredits"] == section(db)["enrolledCount"] == 0
    assert ("Enrollments", "S06#2026-FALL", "ART101") not in db.rows


@pytest.mark.parametrize("reject", [False, True])
def test_concurrently_decided_item_is_never_overwritten(db, reject):
    event = setup_request(db, courses=["ART101"])
    if reject:
        event["validationResults"][0].update(valid=False, rejectionReason="SECTION_FULL")
    item = db.rows["RegistrationItems", "REQ-T6", 0]
    db.before_write = lambda: item.update(status="REJECTED", rejectionReason="TIMETABLE_CONFLICT")
    assert run(event)[0]["rejectionReason"] == "TIMETABLE_CONFLICT"
    assert len(db.writes) == 1 and section(db)["enrolledCount"] == 0
    assert semester(db)["version"] == 0


def test_t9_fault_is_durable_across_resumption(db, monkeypatch):
    monkeypatch.setenv("ENABLE_ENROLLMENT_TEST_FAULTS", "true")
    event = setup_request(db, "T9", "S09")
    event["testFault"] = "T9"
    with pytest.raises(service.TemporaryEnrollmentFailure):
        run(event)
    header = db.rows["RegistrationRequests", "REQ-T9"]
    assert header["transientFailureInjected"] is True
    assert db.rows["RegistrationItems", "REQ-T9", 0]["status"] == "APPROVED"
    assert db.rows["RegistrationItems", "REQ-T9", 1]["status"] == "PENDING"
    assert semester(db, "S09")["registeredCredits"] == 3
    assert section(db, "ENG101", "T9")["enrolledCount"] == 0
    # Simulate LoadRegistration returning only the remaining item to the Map.
    event["validationResults"] = event["validationResults"][1:]
    assert [row["status"] for row in run(event)] == ["APPROVED", "APPROVED"]
    assert semester(db, "S09")["version"] == 2 and semester(db, "S09")["registeredCredits"] == 6
    assert section(db, "ENG101", "T9")["enrolledCount"] == 1
    assert section(db, "ART101", "T9")["enrolledCount"] == 1
    assert len(db.writes) == 3


def test_t10_always_fails_before_writing(db, monkeypatch):
    monkeypatch.setenv("ENABLE_ENROLLMENT_TEST_FAULTS", "true")
    event = setup_request(db, "T10", "S10", ["BIO101"])
    event["testFault"] = "T10"
    original = deepcopy(db.rows)
    for _ in range(2):
        with pytest.raises(service.PermanentEnrollmentFailure):
            run(event)
    assert db.rows == original and not db.writes


def test_faults_require_both_explicit_controls(db, monkeypatch):
    event = setup_request(db, "T10", "S10", ["BIO101"])
    with pytest.raises(ValueError, match="disabled"):
        run({**event, "testFault": "T10"})
    assert not db.trace
    monkeypatch.setenv("ENABLE_ENROLLMENT_TEST_FAULTS", "true")
    assert run(event)[0]["status"] == "APPROVED"


def test_transient_conflict_retries_and_rereads(db):
    event = setup_request(db, courses=["ART101"])
    db.before_write = lambda: cancel("TransactionConflict")
    assert run(event)[0]["status"] == "APPROVED"
    assert db.trace.count("StudentSemesters") == db.trace.count("Enrollments") == 2
    assert semester(db)["version"] == 1


def test_conflict_exhaustion_is_technical_and_bounded(db):
    event = setup_request(db)

    def busy():
        db.before_write = busy
        cancel("TransactionConflict")

    db.before_write = busy
    with pytest.raises(EnrollmentConflict):
        run(event)
    assert len(db.writes) == service.MAX_ATTEMPTS
    assert db.rows["RegistrationItems", "REQ-T6", 0]["status"] == "PENDING"
    assert semester(db)["registeredCredits"] == 0


def test_validation_error_is_not_a_conflict(db):
    event = setup_request(db)
    db.before_write = lambda: cancel("ValidationError")
    with pytest.raises(ClientError):
        run(event)
    assert len(db.writes) == 1


@pytest.mark.parametrize("bad", ["missing", "duplicate", "wrong_course", "wrong_section", "unknown"])
def test_validate_complete_map_before_first_write(db, bad):
    event = setup_request(db)
    results = event["validationResults"]
    if bad == "missing":
        results.pop()
    elif bad == "duplicate":
        results.append(results[0])
    elif bad == "wrong_course":
        results[1]["courseId"] = "CS201"
    elif bad == "wrong_section":
        results[1]["sectionId"] = "T8"
    else:
        results[1]["itemIndex"] = 9
    with pytest.raises(ValueError):
        run(event)
    assert not db.writes


def test_missing_schedule_data_is_technical(db):
    event = setup_request(db, "T7", "S07", ["BIO101"])
    del db.rows["CourseSections", "2026-FALL#ART101", "T7"]
    with pytest.raises(RuntimeError, match="missing section"):
        run(event)
    assert not db.writes


def test_documented_mixed_result(db):
    doc = (ROOT / "docs/process-enrollment.md").read_text()
    event, expected = [json.loads(b.split("```")[0]) for b in doc.split("```json")[1:]]
    setup_request(db, "T6b", "S16", ["ENG101", "CS201"])
    assert handler.lambda_handler(event, None) == expected


def test_fractional_credits_cannot_round_down_to_limit(db):
    event = setup_request(db, "T8", "S08", ["ENG101"])
    db.rows["Students", "S08"]["maxCredits"] = 3
    db.rows["Courses", "ENG101"]["credits"] = Decimal("1e-30")
    assert run(event)[0]["rejectionReason"] == "CREDIT_LIMIT_EXCEEDED"
    assert semester(db, "S08")["registeredCredits"] == 3


def test_retry_after_new_owner_claims_failed_t9(db, monkeypatch):
    monkeypatch.setenv("ENABLE_ENROLLMENT_TEST_FAULTS", "true")
    event = setup_request(db, "T9", "S09")
    event["testFault"] = "T9"
    with pytest.raises(service.TemporaryEnrollmentFailure):
        run(event)
    # Reproduce the header after a successful failed-request claim by LoadRegistration.
    db.rows["RegistrationRequests", "REQ-T9"]["processingExecutionId"] = "new-owner"
    with pytest.raises(service.OwnershipError):
        run(event)
    result = run({**event, "executionId": "new-owner"})
    assert [item["status"] for item in result] == ["APPROVED", "APPROVED"]
    assert semester(db, "S09")["registeredCredits"] == 6
    assert section(db, "ART101", "T9")["enrolledCount"] == 1


def test_rejected_item_does_not_block_later_valid_course(db):
    event = setup_request(db, courses=["ART101", "ENG101"])
    section(db)["capacity"] = 0
    results = run(event)
    assert results[0]["rejectionReason"] == "SECTION_FULL"
    assert results[1]["status"] == "APPROVED"
    assert section(db, "ENG101")["enrolledCount"] == 1
    assert semester(db)["version"] == 1


def test_second_item_conflicts_with_earlier_commit(db):
    event = setup_request(db)
    section(db, "ENG101")["schedule"] = [section(db)["schedule"][1]]
    results = run(event)
    assert results[0]["status"] == "APPROVED"
    assert results[1]["rejectionReason"] == "TIMETABLE_CONFLICT"
    assert semester(db)["registeredCredits"] == 3


def test_later_page_enrollment_cannot_be_missed(db):
    first = setup_request(db)
    run(first)
    second = setup_request(db, courses=["ENG101"], rid="NEXT")
    assert run(second)[0]["rejectionReason"] == "ALREADY_ENROLLED"
    assert semester(db)["registeredCredits"] == 6
