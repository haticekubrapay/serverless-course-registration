"""DynamoDB access for registration requests and course decisions."""

from functools import cache

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from src.models.registration import FailureRequest, FinalizationRequest, RegistrationRequest

_serializer = TypeSerializer()
_deserializer = TypeDeserializer()
_ACTIVE_KEY = {"configKey": {"S": "ACTIVE_SEMESTER"}}


def _encode(record: dict) -> dict:
    return {key: _serializer.serialize(value) for key, value in record.items()}


def _decode(response: dict) -> dict:
    return {
        key: _deserializer.deserialize(value)
        for key, value in response.get("Item", {}).items()
    }


def _semester_check(semester: str) -> dict:
    return {
        "ConditionCheck": {
            "TableName": "Configuration",
            "Key": _ACTIVE_KEY,
            "ConditionExpression": "#value = :semester",
            "ExpressionAttributeNames": {"#value": "value"},
            "ExpressionAttributeValues": {":semester": {"S": semester}},
        }
    }


def _insert(table: str, record: dict) -> dict:
    return {
        "Put": {
            "TableName": table,
            "Item": _encode(record),
            "ConditionExpression": "attribute_not_exists(registrationId)",
        }
    }


class TransactionConflict(RuntimeError):
    """Another writer may have changed a request or the active semester."""


class RegistrationRepository:
    def __init__(self, client):
        self.client = client

    def find_request(self, registration_id: str) -> dict | None:
        response = self.client.get_item(
            TableName="RegistrationRequests",
            Key=_encode({"registrationId": registration_id}),
            ConsistentRead=True,
        )
        return _decode(response) if "Item" in response else None

    def get_request(self, registration_id: str) -> dict:
        header = self.find_request(registration_id)
        if header is None:
            raise RuntimeError("Registration request not found")
        return header

    def _update_request(self, registration_id: str, condition: str, update: str, values: dict) -> bool:
        try:
            self.client.update_item(
                TableName="RegistrationRequests",
                Key=_encode({"registrationId": registration_id}),
                ConditionExpression=condition,
                UpdateExpression=update,
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues=_encode(values),
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def mark_failed(self, request: FailureRequest, processed_at: str) -> bool:
        return self._update_request(
            request.registration_id,
            "#status = :processing AND processingExecutionId = :owner",
            "SET #status = :failed, failureDetails = :details, processedAt = :now",
            {
                ":processing": "PROCESSING", ":owner": request.execution_id,
                ":failed": "FAILED", ":now": processed_at,
                ":details": {"error": request.error, "cause": request.cause},
            },
        )

    def claim_notification(self, header: dict, expires: int) -> bool:
        condition = "#status = :outcome AND notificationStatus = :observed"
        values = {
            ":outcome": header["status"], ":observed": header["notificationStatus"],
            ":expires": expires,
        }
        if "notificationLeaseUntil" in header:
            condition += " AND notificationLeaseUntil = :previous"
            values[":previous"] = header["notificationLeaseUntil"]
        else:
            condition += " AND attribute_not_exists(notificationLeaseUntil)"
        return self._update_request(
            header["registrationId"], condition, "SET notificationLeaseUntil = :expires", values
        )

    def finish_notification(self, header: dict, expires: int, result: str) -> bool:
        return self._update_request(
            header["registrationId"],
            "#status = :outcome AND notificationStatus = :observed AND notificationLeaseUntil = :expires",
            "SET notificationStatus = :result REMOVE notificationLeaseUntil",
            {
                ":outcome": header["status"], ":observed": header["notificationStatus"],
                ":expires": expires, ":result": result,
            },
        )

    def list_items(self, registration_id: str) -> list[dict]:
        params = {
            "TableName": "RegistrationItems",
            "KeyConditionExpression": "registrationId = :id",
            "ExpressionAttributeValues": _encode({":id": registration_id}),
            "ConsistentRead": True,
        }
        items = []
        while True:
            page = self.client.query(**params)
            items.extend(_decode({"Item": row}) for row in page["Items"])
            if not page.get("LastEvaluatedKey"):
                return items
            params["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def finalize(
        self, request: FinalizationRequest, items: list[dict], status: str, processed_at: str
    ) -> None:
        writes = [{
            "Update": {
                "TableName": "RegistrationRequests",
                "Key": _encode({"registrationId": request.registration_id}),
                "ConditionExpression": "#status = :processing AND processingExecutionId = :owner",
                "UpdateExpression": "SET #status = :final, processedAt = :now",
                "ExpressionAttributeNames": {"#status": "status"},
                "ExpressionAttributeValues": _encode({
                    ":processing": "PROCESSING", ":owner": request.execution_id,
                    ":final": status, ":now": processed_at,
                }),
            }
        }]
        for item in items:
            guard = {
                "TableName": "RegistrationItems",
                "Key": _encode({
                    "registrationId": request.registration_id, "itemIndex": item["itemIndex"],
                }),
                "ConditionExpression": "#status = :observed AND courseId = :course AND sectionId = :section",
                "ExpressionAttributeNames": {"#status": "status"},
                "ExpressionAttributeValues": _encode({
                    ":observed": item["status"], ":course": item["courseId"],
                    ":section": item["sectionId"],
                }),
            }
            if item["status"] == "PENDING":
                if not request.rejection_reason:
                    raise ValueError("A pending item needs a student rejection reason")
                guard["UpdateExpression"] = "SET #status = :rejected, rejectionReason = :reason"
                guard["ExpressionAttributeValues"].update(_encode({
                    ":rejected": "REJECTED", ":reason": request.rejection_reason,
                }))
                writes.append({"Update": guard})
            else:
                writes.append({"ConditionCheck": guard})
        self._transact(self.client.transact_write_items, writes)

    def snapshot(self, request: RegistrationRequest) -> tuple[dict, dict, list[dict]]:
        """Read configuration, request and ordered item slots at the same instant."""
        key = {"registrationId": request.registration_id}
        reads = [
            {"Get": {"TableName": "Configuration", "Key": _ACTIVE_KEY}},
            {"Get": {"TableName": "RegistrationRequests", "Key": _encode(key)}},
        ]
        for index in range(len(request.courses)):
            reads.append({
                "Get": {
                    "TableName": "RegistrationItems",
                    "Key": _encode({**key, "itemIndex": index}),
                }
            })
        response = self._transact(self.client.transact_get_items, reads)
        config, header, *items = map(_decode, response["Responses"])
        return config, header, items

    def create(self, header: dict, items: list[dict]) -> None:
        writes = [
            _semester_check(header["semester"]),
            _insert("RegistrationRequests", header),
            *(_insert("RegistrationItems", item) for item in items),
        ]
        self._transact(self.client.transact_write_items, writes)

    def resume(self, header: dict, items: list[dict], execution_id: str) -> None:
        # Match the snapshot even if another owner has since resumed and failed.
        condition = "#status = :failed AND requestHash = :hash"
        values = {
            ":failed": "FAILED",
            ":processing": "PROCESSING",
            ":hash": header["requestHash"],
            ":owner": execution_id,
        }
        if "processingExecutionId" in header:
            condition += " AND processingExecutionId = :previous"
            values[":previous"] = header["processingExecutionId"]
        else:
            condition += " AND attribute_not_exists(processingExecutionId)"

        writes = [
            _semester_check(header["semester"]),
            {
                "Update": {
                    "TableName": "RegistrationRequests",
                    "Key": _encode({"registrationId": header["registrationId"]}),
                    "UpdateExpression": (
                        "SET #status = :processing, processingExecutionId = :owner "
                        "REMOVE processedAt, failureDetails"
                    ),
                    "ConditionExpression": condition,
                    "ExpressionAttributeNames": {"#status": "status"},
                    "ExpressionAttributeValues": _encode(values),
                }
            },
        ]
        for item in items:
            writes.append({
                "ConditionCheck": {
                    "TableName": "RegistrationItems",
                    "Key": _encode({
                        "registrationId": item["registrationId"],
                        "itemIndex": item["itemIndex"],
                    }),
                    "ConditionExpression": "#status = :status",
                    "ExpressionAttributeNames": {"#status": "status"},
                    "ExpressionAttributeValues": _encode({":status": item["status"]}),
                }
            })
        self._transact(self.client.transact_write_items, writes)

    @staticmethod
    def _transact(operation, actions: list[dict]) -> dict:
        try:
            return operation(TransactItems=actions)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            reasons = exc.response.get("CancellationReasons", [])
            conflicts = {None, "None", "ConditionalCheckFailed", "TransactionConflict"}
            if any(reason.get("Code") not in conflicts for reason in reasons):
                raise
            raise TransactionConflict("Registration transaction conflict") from exc


@cache
def registration_repository() -> RegistrationRepository:
    return RegistrationRepository(boto3.client("dynamodb"))
