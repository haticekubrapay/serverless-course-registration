"""Structural checks for the Standard reporting workflow."""

import json
from pathlib import Path

from src.handlers.aws_errors import TransientAwsError

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = json.loads((ROOT / "workflows/reporting.asl.json").read_text())
STATES = WORKFLOW["States"]
TASK = STATES["GenerateReport"]


def test_direct_invocation_returns_complete_report_summary():
    assert WORKFLOW["QueryLanguage"] == "JSONPath"
    assert WORKFLOW["StartAt"] == "GenerateReport"
    assert TASK["Type"] == "Task"
    assert TASK["Resource"] == "${GenerateReportArn}"
    assert TASK["End"] is True
    assert "ResultSelector" not in TASK
    assert TASK["ResultPath"] == TASK["OutputPath"] == "$"


def test_only_transient_errors_get_bounded_backoff():
    retry, = TASK["Retry"]
    assert (retry["IntervalSeconds"], retry["BackoffRate"], retry["MaxAttempts"]) == (2, 2, 3)
    errors = set(retry["ErrorEquals"])
    assert {TransientAwsError.__name__, "Lambda.TooManyRequestsException",
            "Lambda.ServiceException", "ReadTimeoutError"} <= errors
    assert errors.isdisjoint({"States.ALL", "States.TaskFailed", "ClientError",
                              "RuntimeError", "ValueError", "AccessDenied"})


def test_exhausted_and_permanent_errors_fail_with_original_error_name():
    catch, = TASK["Catch"]
    assert catch["ErrorEquals"] == ["States.ALL"]
    assert catch["ResultPath"] == "$"
    failure = STATES[catch["Next"]]
    assert failure["Type"] == "Fail"
    assert failure["ErrorPath"] == "$.Error"
