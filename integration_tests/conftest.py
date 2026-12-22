"""Real boto3 calls to isolated tables on DynamoDB Local. No AWS fallback."""

import json
import socket
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import boto3
import pytest
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config

from scripts.create_tables import TABLES
from src.handlers import finalize_registration, load_registration
from src.repositories.course_validation import course_validation_repository
from src.repositories.enrollment import enrollment_repository
from src.repositories.registration import registration_repository
from src.repositories.report import report_repository
from src.repositories.students import students_repository

ENDPOINT = "http://localhost:8000"
REGION = "eu-north-1"
ROOT = Path(__file__).resolve().parents[1]
SEED = json.loads((ROOT / "samples/seed-data.json").read_text())
CACHED_FACTORIES = (
    load_registration._client, finalize_registration._repository,
    students_repository, course_validation_repository, enrollment_repository,
    registration_repository, report_repository,
)


def encode(row):
    return TypeSerializer().serialize(row)["M"]


def decode(row):
    return TypeDeserializer().deserialize({"M": row})


class MemoryS3:
    def __init__(self):
        self.objects = {}

    def get_object(self, *, Bucket, Key):
        return {"Body": BytesIO(self.objects[Bucket, Key])}

    def put_object(self, *, Bucket, Key, Body, ContentType):
        assert ContentType == "application/json"
        self.objects[Bucket, Key] = Body
        return {}


class LocalDatabase:
    def __init__(self, client):
        self.client = client
        self.s3 = MemoryS3()
        self.prefix = "it_" + uuid4().hex + "_"

    def route_tables(self, params, model, **kwargs):
        """Translate logical table names before boto3 validates and signs the call."""
        if model.name in {"TransactGetItems", "TransactWriteItems"}:
            targets = [next(iter(op.values())) for op in params["TransactItems"]]
        elif "TableName" in params:
            targets = [params]
        else:
            raise AssertionError(f"Unsupported DynamoDB operation: {model.name}")
        for target in targets:
            name = target["TableName"]
            if name not in TABLES:
                raise AssertionError(f"Unexpected table: {name}")
            target["TableName"] = self.prefix + name

    def verify_request(self, request, **kwargs):
        """Fail closed if any operation reaches the transport without isolation."""
        if request.url != ENDPOINT + "/":
            raise AssertionError(f"Unexpected endpoint: {request.url}")
        payload = json.loads(request.body)
        targets = [payload]
        if "TransactItems" in payload:
            targets = [next(iter(action.values())) for action in payload["TransactItems"]]
        allowed = {self.prefix + name for name in TABLES}
        if not targets or any(target.get("TableName") not in allowed for target in targets):
            raise AssertionError("Refusing access outside the current test's tables")

    def create(self, table, keys):
        self.client.create_table(
            TableName=table,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[
                {"AttributeName": key, "KeyType": role}
                for key, role in zip(keys, ("HASH", "RANGE"))
            ],
            AttributeDefinitions=[
                {"AttributeName": key, "AttributeType": "N" if key == "itemIndex" else "S"}
                for key in keys
            ],
        )

    def put(self, table, row):
        self.client.put_item(TableName=table, Item=encode(row))

    def get(self, table, *keys):
        response = self.client.get_item(
            TableName=table, ConsistentRead=True,
            Key=encode(dict(zip(TABLES[table], keys, strict=True))),
        )
        return decode(response["Item"]) if "Item" in response else None

    def rows(self, table):
        pages = self.client.get_paginator("scan").paginate(TableName=table, ConsistentRead=True)
        return [decode(row) for page in pages for row in page["Items"]]


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    """Reject non-loopback network access, including client or proxy misconfiguration."""
    connect = socket.socket.connect

    def guarded_connect(sock, address):
        if not isinstance(address, tuple) or address[:2] not in {
            ("127.0.0.1", 8000), ("::1", 8000),
        }:
            raise AssertionError(f"Integration network access denied: {address}")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    for key in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "ENABLE_ENROLLMENT_TEST_FAULTS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    monkeypatch.setenv("REPORT_BUCKET", "local-reports")
    for factory in CACHED_FACTORIES:
        factory.cache_clear()
    yield
    for factory in CACHED_FACTORIES:
        factory.cache_clear()


@pytest.fixture
def db(monkeypatch, loopback_only):
    session = boto3.Session(
        aws_access_key_id="local", aws_secret_access_key="local", region_name=REGION
    )
    client = session.client(
        "dynamodb", endpoint_url=ENDPOINT,
        config=Config(proxies={}, ignore_configured_endpoint_urls=True, connect_timeout=2,
                      retries={"total_max_attempts": 2}),
    )
    local = LocalDatabase(client)
    client.meta.events.register("before-parameter-build.dynamodb", local.route_tables)
    client.meta.events.register("before-send.dynamodb", local.verify_request)

    def local_client(service):
        if service == "dynamodb":
            return client
        if service == "s3":
            return local.s3
        raise AssertionError(f"Unexpected AWS service: {service}")

    monkeypatch.setattr(boto3, "client", local_client)
    with ExitStack() as cleanup:
        cleanup.callback(client.close)
        for name, keys in TABLES.items():
            # Register deletion only after our own successful CreateTable.
            local.create(name, keys)
            cleanup.callback(client.delete_table, TableName=name)
        for name, rows in SEED.items():
            for row in rows:
                local.put(name, row)
        yield local
