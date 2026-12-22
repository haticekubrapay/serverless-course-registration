"""Shared in-memory DynamoDB mock for registration transaction tests."""

import json
import operator
from copy import deepcopy
from pathlib import Path

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.session import Session
from botocore.validate import validate_parameters

ROOT = Path(__file__).parents[1]
SEED = json.loads((ROOT / "samples/seed-data.json").read_text())
DYNAMODB = Session().get_service_model("dynamodb")
KEYS = {
    "Configuration": ("configKey",),
    "Students": ("studentId",),
    "StudentSemesters": ("studentId", "semester"),
    "Courses": ("courseId",),
    "CourseSections": ("semesterCourseId", "sectionId"),
    "RegistrationRequests": ("registrationId",),
    "RegistrationItems": ("registrationId", "itemIndex"),
    "Enrollments": ("studentSemesterId", "courseId"),
}


def encode(row):
    return TypeSerializer().serialize(row)["M"]


def decode(row):
    return TypeDeserializer().deserialize({"M": row})


def cancel(code="ConditionalCheckFailed"):
    raise ClientError({
        "Error": {"Code": "TransactionCanceledException"},
        "CancellationReasons": [{"Code": code}],
    }, "TransactWriteItems")


class DynamoMock:
    """Small stateful mock for the expressions used by the registration and enrollment repositories."""

    def __init__(self):
        self.rows = {}
        for table in KEYS:
            for row in SEED[table]:
                self.rows[self.key(table, row)] = deepcopy(row)
        self.trace = []
        self.writes = []
        self.before_write = None
        self.lose_response = False

    @staticmethod
    def key(table, row):
        return (table, *(row[name] for name in KEYS[table]))

    def get_item(self, **params):
        validate_parameters(params, DYNAMODB.operation_model("GetItem").input_shape)
        assert params["ConsistentRead"]
        key = self.key(params["TableName"], decode(params["Key"]))
        self.trace.append(key[0])
        return {"Item": encode(self.rows[key])} if key in self.rows else {}

    def query(self, **params):
        validate_parameters(params, DYNAMODB.operation_model("Query").input_shape)
        assert params["ConsistentRead"]
        table = params["TableName"]
        self.trace.append(table)
        assert params["KeyConditionExpression"] == KEYS[table][0] + " = :id"
        partition = decode(params["ExpressionAttributeValues"])[":id"]
        keys = sorted(k for k in self.rows if k[:2] == (table, partition))
        # Force pagination even in the small two-course fixtures.
        offset = 0
        if "ExclusiveStartKey" in params:
            offset = keys.index(self.key(table, decode(params["ExclusiveStartKey"]))) + 1
        page = keys[offset:offset + 1]
        result = {"Items": [encode(self.rows[k]) for k in page]}
        if offset + 1 < len(keys):
            result["LastEvaluatedKey"] = encode(dict(zip(KEYS[table], page[0][1:])))
        return result

    def transact_get_items(self, **params):
        validate_parameters(params, DYNAMODB.operation_model("TransactGetItems").input_shape)
        responses = []
        for action in params["TransactItems"]:
            get = action["Get"]
            key = self.key(get["TableName"], decode(get["Key"]))
            responses.append({"Item": encode(self.rows[key])} if key in self.rows else {})
        return {"Responses": responses}

    def transact_write_items(self, **params):
        validate_parameters(params, DYNAMODB.operation_model("TransactWriteItems").input_shape)
        return self._commit(params["TransactItems"])

    def update_item(self, **params):
        validate_parameters(params, DYNAMODB.operation_model("UpdateItem").input_shape)
        try:
            return self._commit([{"Update": params}])
        except ClientError as exc:
            if exc.response.get("CancellationReasons") != [{"Code": "ConditionalCheckFailed"}]:
                raise
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem") from exc

    def _commit(self, actions):
        self.writes.append(actions)
        if self.before_write:
            hook, self.before_write = self.before_write, None
            hook()
        changes = {}
        for action in actions:
            kind, op = next(iter(action.items()))
            key = self.key(op["TableName"], decode(op.get("Key") or op["Item"]))
            assert key not in changes
            row = self.rows.get(key, {}).copy()
            names = op.get("ExpressionAttributeNames", {})
            values = decode(op.get("ExpressionAttributeValues", {}))

            def value(token):
                if token.startswith(":"):
                    return values[token]
                name = names.get(token, token)
                if name not in row:
                    cancel()
                return row[name]

            for condition in op["ConditionExpression"].split(" AND "):
                if condition.startswith("attribute_not_exists("):
                    if condition[21:-1] in row:
                        cancel()
                    continue
                left, comparison, right = condition.split()
                compare = {"=": operator.eq, ">=": operator.ge, "<": operator.lt}[comparison]
                if not compare(value(left), value(right)):
                    cancel()
            if kind == "Put":
                changes[key] = decode(op["Item"])
            elif kind == "Update":
                assignments, _, remove = op["UpdateExpression"].removeprefix("SET ").partition(" REMOVE ")
                for assignment in assignments.split(", "):
                    name, expression = assignment.split(" = ")
                    left, _, right = expression.partition(" + ")
                    row[names.get(name, name)] = value(left) + value(right) if right else value(left)
                for field in remove.split(", "):
                    row.pop(field, None)
                changes[key] = row
            else:
                assert kind == "ConditionCheck"
        self.rows.update(changes)
        if self.lose_response:
            self.lose_response = False
            raise ReadTimeoutError(endpoint_url="mock")
        return {}
