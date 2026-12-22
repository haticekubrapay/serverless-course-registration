"""Run the handlers in process against DynamoDB Local, without a workflow."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock

import pytest

from src.handlers import (
    check_eligibility, check_tuition, finalize_registration, generate_report,
    handle_failure, load_registration, process_enrollment, send_notification, validate_course,
)
from src.services.load_registration import RegistrationConflict
from src.services.process_enrollment import PermanentEnrollmentFailure, TemporaryEnrollmentFailure

SEMESTER = "2026-FALL"


def invocation(db, scenario, student, courses, rid=None):
    rid = rid or "REQ-" + scenario
    key = f"registrations/{rid}.json"
    request = {
        "registrationId": rid, "studentId": student, "semester": SEMESTER,
        "courses": [{"courseId": course, "sectionId": scenario} for course in courses],
    }
    db.s3.objects["local-input", key] = json.dumps(request).encode()
    return {"bucket": "local-input", "key": key, "executionId": "exec-" + rid}


def prepare(event):
    loaded = load_registration.lambda_handler(event, None)
    assert loaded["shouldProcess"] and loaded["status"] == "PROCESSING"
    ids = {"registrationId": loaded["registrationId"], "executionId": event["executionId"]}
    checks = [fn.lambda_handler(loaded, None) for fn in (check_eligibility, check_tuition)]
    rejection = next((check["rejectionReason"] for check in checks if not check["valid"]), None)
    if rejection:
        return {**ids, "rejectionReason": rejection}, None
    student = {"studentId": loaded["studentId"], "semester": loaded["semester"]}
    results = [
        validate_course.lambda_handler({**student, **item}, None)
        for item in loaded["pendingCourses"]
    ]
    return ids, {**ids, **student, "validationResults": results}


def finish(ids):
    final = finalize_registration.lambda_handler(ids, None)
    sent = send_notification.lambda_handler(final, None)
    assert sent["action"] == "SENT" and sent["notificationStatus"] == "SENT"
    return final


def pipeline(event):
    ids, enrollment = prepare(event)
    if enrollment is not None:
        process_enrollment.lambda_handler(enrollment, None)
    return finish(ids)


def assert_persisted(db, result, student, scenario, courses, decisions):
    rid = result["registrationId"]
    header = db.get("RegistrationRequests", rid)
    approved = sum(reason is None for reason in decisions)
    expected = ("REJECTED" if not approved else
                "APPROVED" if approved == len(courses) else "PARTIALLY_APPROVED")
    assert result["status"] == header["status"] == expected
    assert result["processedAt"] == header["processedAt"]
    assert header["notificationStatus"] == "SENT"
    assert "notificationLeaseUntil" not in header
    assert len(result["items"]) == len(courses)
    for index, (course, reason) in enumerate(zip(courses, decisions, strict=True)):
        row = db.get("RegistrationItems", rid, index)
        assert row["sectionId"] == scenario and row["courseId"] == course
        assert row["status"] == ("REJECTED" if reason else "APPROVED")
        assert row.get("rejectionReason") == result["items"][index]["rejectionReason"] == reason
        enrollment = db.get("Enrollments", student + "#" + SEMESTER, course)
        if reason is None:
            assert enrollment["registrationId"] == rid and enrollment["sectionId"] == scenario
            assert enrollment["credits"] == 3 and enrollment["enrolledAt"].endswith("Z")
        else:
            assert enrollment is None or enrollment["registrationId"] != rid


def assert_balances(db):
    """Independently reconcile persisted enrollments with both counters."""
    enrollments = db.rows("Enrollments")
    for row in db.rows("StudentSemesters"):
        student = row["studentId"]
        enrolled = [e for e in enrollments if e["studentSemesterId"] == student + "#" + row["semester"]]
        assert row["registeredCredits"] == sum(e["credits"] for e in enrolled)
        assert row["registeredCredits"] <= db.get("Students", student)["maxCredits"]
        assert row["version"] == sum(not e["registrationId"].startswith("BASE-") for e in enrolled)
    for row in db.rows("CourseSections"):
        semester, course = row["semesterCourseId"].split("#")
        count = sum(
            e["courseId"] == course and e["sectionId"] == row["sectionId"]
            and e["studentSemesterId"].endswith("#" + semester) for e in enrollments
        )
        assert row["enrolledCount"] == count <= row["capacity"]


@pytest.mark.parametrize("scenario,student,courses,reasons", [
    ("T1", "S01", ["CS201"], [None]),
    ("T2", "S02", ["ART101"], ["STUDENT_NOT_ACTIVE"]),
    ("T3", "S03", ["ENG101"], ["OUTSTANDING_TUITION"]),
    ("T4", "S04", ["CS201"], ["PREREQUISITE_NOT_MET"]),
    ("T5", "S05", ["BIO101"], ["SECTION_FULL"]),
    ("T6", "S06", ["ART101", "ENG101"], [None, None]),
    ("T6b", "S16", ["ENG101", "CS201"], [None, "PREREQUISITE_NOT_MET"]),
    ("T7", "S07", ["BIO101"], ["TIMETABLE_CONFLICT"]),
    ("T8", "S08", ["ENG101"], ["CREDIT_LIMIT_EXCEEDED"]),
    ("T12", "S12", ["ART101"], [None]),
], ids=["T1", "T2", "T3", "T4", "T5", "T6", "T6b", "T7", "T8", "T12"])
def test_registration(db, scenario, student, courses, reasons):
    result = pipeline(invocation(db, scenario, student, courses))
    assert_persisted(db, result, student, scenario, courses, reasons)
    assert_balances(db)


def test_t9_transient_failure_and_retry(db, monkeypatch):
    monkeypatch.setenv("ENABLE_ENROLLMENT_TEST_FAULTS", "true")
    courses = ["ART101", "ENG101"]
    event = invocation(db, "T9", "S09", courses)
    ids, enrollment = prepare(event)
    enrollment["testFault"] = "T9"
    with pytest.raises(TemporaryEnrollmentFailure):
        process_enrollment.lambda_handler(enrollment, None)
    assert db.get("RegistrationRequests", "REQ-T9")["transientFailureInjected"] is True
    assert db.get("RegistrationItems", "REQ-T9", 0)["status"] == "APPROVED"
    assert db.get("RegistrationItems", "REQ-T9", 1)["status"] == "PENDING"
    first = db.get("Enrollments", "S09#2026-FALL", "ART101")
    assert first["registrationId"] == "REQ-T9"
    assert db.get("Enrollments", "S09#2026-FALL", "ENG101") is None
    assert db.get("StudentSemesters", "S09", SEMESTER)["registeredCredits"] == 3
    assert_balances(db)
    retry = load_registration.lambda_handler(event, None)
    assert retry["action"] == "RETRY"
    assert [row["itemIndex"] for row in retry["pendingCourses"]] == [1]
    process_enrollment.lambda_handler(enrollment, None)
    assert db.get("Enrollments", "S09#2026-FALL", "ART101") == first
    assert_persisted(db, finish(ids), "S09", "T9", courses, [None, None])
    assert_balances(db)


def test_t10_permanent_failure_and_explicit_resumption(db, monkeypatch):
    monkeypatch.setenv("ENABLE_ENROLLMENT_TEST_FAULTS", "true")
    event = invocation(db, "T10", "S10", ["BIO101"])
    ids, enrollment = prepare(event)
    for _ in range(2):
        with pytest.raises(PermanentEnrollmentFailure) as error:
            process_enrollment.lambda_handler({**enrollment, "testFault": "T10"}, None)
    failure = {**ids, "error": {"Error": type(error.value).__name__, "Cause": str(error.value)}}
    failed = handle_failure.lambda_handler(failure, None)
    assert failed["action"] == "FAILED"
    header = db.get("RegistrationRequests", "REQ-T10")
    assert header["status"] == "FAILED" and header["processedAt"] == failed["processedAt"]
    assert header["failureDetails"]["error"] == "PermanentEnrollmentFailure"
    assert handle_failure.lambda_handler(failure, None)["action"] == "ALREADY_FAILED"
    assert db.get("RegistrationRequests", "REQ-T10") == header
    assert db.get("RegistrationItems", "REQ-T10", 0)["status"] == "PENDING"
    assert db.get("Enrollments", "S10#2026-FALL", "BIO101") is None
    assert db.get("StudentSemesters", "S10", SEMESTER)["registeredCredits"] == 0
    assert db.get("CourseSections", "2026-FALL#BIO101", "T10")["enrolledCount"] == 0
    assert_balances(db)

    # Separate recovery check after removing the explicit fault.
    resumed = {**event, "executionId": "new-execution"}
    assert load_registration.lambda_handler(resumed, None)["action"] == "RESUMED"
    claimed = db.get("RegistrationRequests", "REQ-T10")
    assert claimed["processingExecutionId"] == "new-execution"
    assert "failureDetails" not in claimed and "processedAt" not in claimed
    assert handle_failure.lambda_handler(failure, None)["action"] == "SKIPPED"
    assert_persisted(db, pipeline(resumed), "S10", "T10", ["BIO101"], [None])
    assert_balances(db)


def test_t11_duplicate_request_and_replays(db, caplog):
    event = invocation(db, "T11", "S11", ["ENG101"])
    other = {**event, "executionId": "other"}
    ids, enrollment = prepare(event)
    busy = load_registration.lambda_handler(other, None)
    assert busy["action"] == "IN_PROGRESS" and not busy["shouldProcess"]
    outcome = process_enrollment.lambda_handler(enrollment, None)
    assert process_enrollment.lambda_handler(enrollment, None) == outcome
    result = finish(ids)
    original = db.get("RegistrationRequests", "REQ-T11")
    assert finalize_registration.lambda_handler(ids, None) == result
    assert send_notification.lambda_handler(result, None)["action"] == "SKIPPED"
    replay = load_registration.lambda_handler(other, None)
    assert replay["action"] == "COMPLETED" and not replay["shouldProcess"]
    assert replay["processedAt"] == original["processedAt"]
    changed = invocation(db, "T11", "S11", ["BIO101"])
    with pytest.raises(RegistrationConflict):
        load_registration.lambda_handler(changed, None)
    assert db.get("RegistrationRequests", "REQ-T11") == original
    assert len([r for r in db.rows("RegistrationItems") if r["registrationId"] == "REQ-T11"]) == 1
    assert sum(r.name == "src.services.send_notification" for r in caplog.records) == 1
    assert_persisted(db, result, "S11", "T11", ["ENG101"], [None])
    assert_balances(db)


def test_t13_cumulative_report(db):
    result = generate_report.lambda_handler({}, None)
    assert result["bucket"] == "local-reports"
    assert result["key"] == f"reports/2026-FALL/report-{result['generatedAt']}.json"
    report = json.loads(db.s3.objects[result["bucket"], result["key"]])
    assert report["requestCounts"] == {
        "totalProcessed": 5, "APPROVED": 4, "PARTIALLY_APPROVED": 1,
        "REJECTED": 0, "FAILED": 0, "PROCESSING": 0,
    }
    assert report["sectionTotals"] == {
        "sectionCount": 21, "capacity": 201, "enrolledCount": 5, "remainingSeats": 196,
    }
    assert report["fullyOccupiedSections"] == [{"courseId": "BIO101", "sectionId": "T5"}]
    assert len(report["sections"]) == 21
    for row in report["sections"]:
        stored = db.get("CourseSections", SEMESTER + "#" + row["courseId"], row["sectionId"])
        assert row["enrolledCount"] == stored["enrolledCount"]
        assert row["remainingSeats"] == stored["capacity"] - stored["enrolledCount"]
        assert row["occupancyPercentage"] == 100 * stored["enrolledCount"] / stored["capacity"]


def race(db, events):
    # Release both real transactions only after both handlers have made their first decision.
    barrier = Barrier(2, timeout=10)
    lock = Lock()
    arrivals = set()

    def synchronize(params, **kwargs):
        for action in params["TransactItems"]:
            put = action.get("Put")
            if put and "studentSemesterId" in put["Item"]:
                rid = put["Item"]["registrationId"]["S"]
                with lock:
                    if rid in arrivals:
                        return
                    arrivals.add(rid)
                barrier.wait()

    db.client.meta.events.register("before-parameter-build.dynamodb.TransactWriteItems", synchronize)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(pipeline, events))
    assert len(arrivals) == 2
    assert sorted(r["status"] for r in results) == ["APPROVED", "REJECTED"]
    return results


def test_concurrent_last_seat(db):
    key = "2026-FALL#ART101"
    db.put("CourseSections", {**db.get("CourseSections", key, "T12"), "capacity": 1})
    students = ["S01", "S12"]
    events = [invocation(db, "T12", s, ["ART101"], "LAST-" + s) for s in students]
    results = race(db, events)
    for student, result in zip(students, results, strict=True):
        reason = None if result["status"] == "APPROVED" else "SECTION_FULL"
        assert_persisted(db, result, student, "T12", ["ART101"], [reason])
    assert db.get("CourseSections", key, "T12")["enrolledCount"] == 1
    assert_balances(db)


@pytest.mark.parametrize("scenario,courses,reason", [
    ("T6", ["ART101", "ENG101"], "CREDIT_LIMIT_EXCEEDED"),
    ("T7", ["ART101", "BIO101"], "TIMETABLE_CONFLICT"),
    ("T6", ["ART101", "ART101"], "ALREADY_ENROLLED"),
])
def test_concurrent_same_student(db, scenario, courses, reason):
    if reason == "CREDIT_LIMIT_EXCEEDED":
        db.put("Students", {**db.get("Students", "S06"), "maxCredits": 3})
    events = [invocation(db, scenario, "S06", [course], f"RACE-{i}")
              for i, course in enumerate(courses)]
    results = race(db, events)
    for course, result in zip(courses, results, strict=True):
        expected = None if result["status"] == "APPROVED" else reason
        assert_persisted(db, result, "S06", scenario, [course], [expected])
    semester = db.get("StudentSemesters", "S06", SEMESTER)
    assert semester["version"] == 1 and semester["registeredCredits"] == 3
    assert_balances(db)


def test_duplicate_course_keeps_original_map_indexes(db):
    event = invocation(db, "T6", "S06", ["ART101", "ART101", "ENG101"])
    ids, enrollment = prepare(event)
    assert [r["itemIndex"] for r in enrollment["validationResults"]] == [0, 2]
    process_enrollment.lambda_handler(enrollment, None)
    result = finish(ids)
    assert result["status"] == "PARTIALLY_APPROVED"
    assert [r["status"] for r in result["items"]] == ["APPROVED", "REJECTED", "APPROVED"]
    assert db.get("RegistrationItems", "REQ-T6", 1)["rejectionReason"] == "COURSE_ALREADY_SELECTED"
    assert db.get("StudentSemesters", "S06", SEMESTER)["registeredCredits"] == 6
    assert_balances(db)


def test_concurrent_initialization_allows_only_one_owner(db):
    event = invocation(db, "T11", "S11", ["ENG101"])
    events = [event, {**event, "executionId": "competitor"}]
    barrier = Barrier(2, timeout=10)

    def synchronize(params, **kwargs):
        if any("Put" in op and "requestHash" in op["Put"]["Item"]
               for op in params["TransactItems"]):
            barrier.wait()

    db.client.meta.events.register("before-parameter-build.dynamodb.TransactWriteItems", synchronize)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(load_registration.lambda_handler, e, None) for e in events]
        loaded = [future.result() for future in futures]
    assert sorted(r["action"] for r in loaded) == ["CREATED", "IN_PROGRESS"]
    winners = [event for event, result in zip(events, loaded, strict=True) if result["shouldProcess"]]
    assert len(winners) == 1
    assert db.get("RegistrationRequests", "REQ-T11")["processingExecutionId"] == winners[0]["executionId"]
    assert_persisted(db, pipeline(winners[0]), "S11", "T11", ["ENG101"], [None])
    assert_balances(db)
