"""Check the JSONPath wiring against the documented examples and Lambda parsers."""

import json
import re
from pathlib import Path

import boto3
import jmespath
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from src.handlers import check_eligibility, load_registration
from src.repositories.students import StudentsRepository

from src.handlers.load_registration import _parse_event
from src.services import (
    finalize_registration, handle_failure, process_enrollment, send_notification,
    student_checks, validate_course,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = json.loads((ROOT / "workflows/registration.asl.json").read_text())
STATES = WORKFLOW["States"]
EXECUTION = "exec-owner"


def example(doc, index):
    source = (ROOT / "docs" / f"{doc}.md").read_text()
    return json.loads(re.findall(r"```json\n(.*?)```", source, re.S)[index])


def select(path, data, item=None):
    if path == "$":
        return data
    if path == "States.JsonMerge($.defaults, $.original, false)":
        return {**data["defaults"], **data["original"]}
    if path == "$$.Execution.Id":
        return EXECUTION
    if path.startswith("$$.Map.Item.Value."):
        return item[path.split(".")[-1]]
    assert path.startswith("$.")
    if "." not in path[2:] and "[" not in path:
        return data[path[2:]]  # Missing task parameters would fail at runtime.
    return jmespath.search(path[2:], data)


def payload(template, data, item=None):
    result = {}
    for key, value in template.items():
        if key.endswith(".$"):
            result[key[:-2]] = select(value, data, item)
        elif isinstance(value, dict):
            result[key] = payload(value, data, item)
        else:
            result[key] = value
    return result


def choice(name, data):
    state = STATES[name]
    for rule in state["Choices"]:
        if select(rule["Variable"], data) is rule["BooleanEquals"]:
            return rule["Next"]
    return state["Default"]


def test_structure_and_failure_routes():
    assert WORKFLOW["QueryLanguage"] == "JSONPath"
    assert STATES["LoadRegistration"]["ResultPath"] == "$.registration"
    assert STATES["LoadRegistration"]["Next"] == "ShouldProcess"
    for flag, expected in [(False, "NoWork"), (True, "CheckStudent")]:
        assert choice("ShouldProcess", {"registration": {"shouldProcess": flag}}) == expected
    assert STATES["NoWork"] == {"Type": "Succeed", "OutputPath": "$.registration"}
    assert STATES["CheckStudent"]["ResultPath"] == "$.checks"
    assert STATES["CheckStudent"]["Next"] == "StudentDecision"
    assert STATES["ValidateCourses"]["Next"] == "ProcessEnrollment"
    assert STATES["ProcessEnrollment"]["Next"] == "NormalCompletion"
    assert STATES["ProcessEnrollment"]["ResultPath"] is None
    assert STATES["FinalizeRegistration"]["Next"] == "SendNotification"
    assert STATES["FinalizeRegistration"]["ResultPath"] == "$.outcome"
    assert STATES["HandleFailure"]["Next"] == "RegistrationFailed"
    for name in ("LoadFailed", "RegistrationFailed", "FailureRecordingFailed"):
        assert STATES[name]["Type"] == "Fail"
    for name, target in {
        "LoadRegistration": "LoadFailed", "CheckStudent": "HandleFailure",
        "ValidateCourses": "HandleFailure", "ProcessEnrollment": "HandleFailure",
        "FinalizeRegistration": "HandleFailure", "HandleFailure": "FailureRecordingFailed",
    }.items():
        assert STATES[name]["Catch"] == [
            {"ErrorEquals": ["States.ALL"], "ResultPath": "$.error", "Next": target}
        ]
    notify = STATES["SendNotification"]
    assert notify["Next"] == "Complete"
    assert notify["ResultPath"] == "$.outcome.notification"
    assert notify["Catch"] == [
        {"ErrorEquals": ["States.ALL"], "ResultPath": "$.outcome.notificationError",
         "Next": "Complete"}
    ]
    assert STATES["Complete"] == {"Type": "Succeed", "OutputPath": "$.outcome"}


def test_task_resources_and_retries():
    tasks = {k: v for k, v in STATES.items() if v["Type"] == "Task"}
    for graph in [*STATES["CheckStudent"]["Branches"], STATES["ValidateCourses"]["ItemProcessor"]]:
        task = graph["States"][graph["StartAt"]]
        assert task["End"]
        tasks[graph["StartAt"]] = task
    assert len(tasks) == 8
    for name, task in tasks.items():
        assert task["Resource"] == "${" + name + "Arn}"
        retry, = task["Retry"]
        assert retry["MaxAttempts"] > 0 and retry["BackoffRate"] > 1
        errors = set(retry["ErrorEquals"])
        assert {"Lambda.TooManyRequestsException", "TransientAwsError"} <= errors
        assert "ClientError" not in errors
        assert errors.isdisjoint({"States.ALL", "States.TaskFailed", "PermanentEnrollmentFailure"})
        if name == "ProcessEnrollment":
            assert "TemporaryEnrollmentFailure" in errors
        if name == "SendNotification":
            assert "NotificationBusy" in errors and retry["IntervalSeconds"] > 60


@pytest.mark.parametrize("empty", [True, False])
def test_resumed_registration(empty):
    source = prepare_input(example("load-registration", 0))
    event = payload(STATES["LoadRegistration"]["Parameters"], source)
    assert _parse_event(event).execution_id == EXECUTION
    registration = example("load-registration", 2)
    registration["pendingCourses"] = registration["pendingCourses"][1:] if not empty else []
    data = {**source, "registration": registration, "checks": [example("student-checks", 1)] * 2}
    assert choice("StudentDecision", data) == "ValidateCourses"
    course_map = STATES["ValidateCourses"]
    assert course_map["Type"] == "Map"
    assert course_map["ResultPath"] == "$.validationResults"
    assert course_map["ItemProcessor"]["StartAt"] == "ValidateCourse"
    assert "Parameters" not in course_map["ItemProcessor"]["States"]["ValidateCourse"]
    results = []
    for item in select(course_map["ItemsPath"], data):
        course = payload(course_map["ItemSelector"], data, item)
        validate_course.parse_pending_course(course)
        assert course["itemIndex"] == 1
        result = example("validate-course", 2)
        for field in ("itemIndex", "courseId", "sectionId"):
            result[field] = course[field]
        results.append(result)
    data["validationResults"] = results
    event = payload(STATES["ProcessEnrollment"]["Parameters"], data)
    _, validations, _ = process_enrollment.parse_event(event, faults_enabled=False)
    assert list(validations) == ([] if empty else [1])
    assert event["executionId"] == EXECUTION


@pytest.mark.parametrize("invalid,reason", [
    ((), None), ((1,), "OUTSTANDING_TUITION"), ((0, 1), "STUDENT_NOT_ACTIVE"),
])
def test_student_decisions_and_finalization(invalid, reason):
    data = {"registration": example("load-registration", 2), "checks": []}
    parallel = STATES["CheckStudent"]
    assert parallel["Type"] == "Parallel"
    for index, branch in enumerate(parallel["Branches"]):
        name = branch["StartAt"]
        assert name == ("CheckEligibility", "CheckTuition")[index]
        event = payload(branch["States"][name]["Parameters"], data)
        assert student_checks.student_id_from_event(event) == "S06"
        check = example("student-checks", 1)
        if index in invalid:
            check.update(valid=False, rejectionReason=("STUDENT_NOT_ACTIVE", "OUTSTANDING_TUITION")[index])
        data["checks"].append(check)
    next_state = choice("StudentDecision", data)
    if not invalid:
        assert next_state == "ValidateCourses"
        next_state = "NormalCompletion"
    decision = STATES[next_state]
    assert decision["Next"] == "FinalizeRegistration" and decision["ResultPath"] == "$.decision"
    data["decision"] = select(decision["InputPath"], data) if invalid else decision["Result"]
    event = payload(STATES["FinalizeRegistration"]["Parameters"], data)
    finalize_registration.parse_event(event)
    assert event == {"registrationId": "REQ-T6", "executionId": EXECUTION, "rejectionReason": reason}
    data["outcome"] = example("finalize-registration", 2)
    assert send_notification.parse_event(payload(STATES["SendNotification"]["Parameters"], data)) == "REQ-T6b"
    data["error"] = {"Error": "PermanentEnrollmentFailure", "Cause": "private details"}
    failure = payload(STATES["HandleFailure"]["Parameters"], data)
    handle_failure.parse_event(failure)
    assert failure["registrationId"] == "REQ-T6" and failure["executionId"] == EXECUTION
    assert failure["error"]["Error"] == data["error"]["Error"]
    assert "private details" not in str(failure)


def prepare_input(source):
    name = WORKFLOW["StartAt"]
    for _ in range(2):
        state = STATES[name]
        assert state["Type"] == "Pass"
        source = select(state.get("OutputPath", "$"), payload(state["Parameters"], source))
        name = state["Next"]
    assert name == "LoadRegistration"
    return source


@pytest.mark.parametrize("version", [None, "version-123"])
@pytest.mark.parametrize("fault", [None, "T9", "T10"])
def test_optional_workflow_inputs(version, fault):
    source = {"bucket": "input", "key": "registrations/example.json", "executionId": "ignored"}
    if version:
        source["versionId"] = version
    if fault:
        source["testFault"] = fault
    data = prepare_input(source)
    assert source.items() <= data.items()
    load = payload(STATES["LoadRegistration"]["Parameters"], data)
    assert "testFault" not in load
    invocation = _parse_event(load)
    assert invocation.version_id == version and invocation.execution_id == EXECUTION
    data.update(registration=example("load-registration", 2), validationResults=[])
    event = payload(STATES["ProcessEnrollment"]["Parameters"], data)
    assert "versionId" not in event
    assert process_enrollment.parse_event(event, faults_enabled=True)[2] == fault
    if fault:
        with pytest.raises(ValueError, match="fault simulation"):
            process_enrollment.parse_event(event, faults_enabled=False)
    else:
        assert process_enrollment.parse_event(event, faults_enabled=False)[2] is None


@pytest.mark.parametrize("service,code,status,retryable", [
    ("s3", "SlowDown", 503, True),
    ("s3", "RequestTimeout", 400, True),
    ("s3", "AccessDenied", 403, False),
    ("dynamodb", "Throttling", 400, True),
    ("dynamodb", "ProvisionedThroughputExceededException", 400, True),
    ("dynamodb", "RequestLimitExceeded", 400, True),
    ("dynamodb", "UnknownServiceFailure", 502, True),
    ("dynamodb", "AccessDeniedException", 400, False),
    ("dynamodb", "ResourceNotFoundException", 400, False),
])
def test_lambda_exception_name_matches_retry(monkeypatch, service, code, status, retryable):
    client = boto3.client(service, region_name="us-east-1", aws_access_key_id="test",
                          aws_secret_access_key="test")
    if service == "s3":
        monkeypatch.setattr(load_registration, "_client", lambda _: client)
        task = STATES["LoadRegistration"]
        handler = load_registration.lambda_handler
        event = example("load-registration", 0)
        operation = "get_object"
    else:
        monkeypatch.setattr(check_eligibility, "students_repository", lambda: StudentsRepository(client))
        task = STATES["CheckStudent"]["Branches"][0]["States"]["CheckEligibility"]
        handler = check_eligibility.lambda_handler
        event = {"studentId": "S01"}
        operation = "get_item"
    with Stubber(client) as stub:
        stub.add_client_error(operation, code, http_status_code=status)
        with pytest.raises(ClientError) as caught:
            handler(event, None)
        stub.assert_no_pending_responses()
    assert caught.value.response["Error"]["Code"] == code
    assert (type(caught.value).__name__ in task["Retry"][0]["ErrorEquals"]) is retryable
