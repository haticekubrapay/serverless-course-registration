"""Create missing course registration tables and verify their primary keys."""

import argparse
import sys

import boto3
from botocore.exceptions import BotoCoreError, ClientError

# Partition key followed by the optional sort key.
TABLES = {
    "Students": ("studentId",),
    "StudentSemesters": ("studentId", "semester"),
    "Courses": ("courseId",),
    "CourseSections": ("semesterCourseId", "sectionId"),
    "AcademicHistory": ("studentId", "courseId"),
    "Enrollments": ("studentSemesterId", "courseId"),
    "RegistrationRequests": ("registrationId",),
    "RegistrationItems": ("registrationId", "itemIndex"),
    "Configuration": ("configKey",),
}


def ensure_table(client, name: str, keys: tuple[str, ...]) -> None:
    schema = [
        {"AttributeName": key, "KeyType": role}
        for key, role in zip(keys, ("HASH", "RANGE"))
    ]
    types = {key: "N" if key == "itemIndex" else "S" for key in keys}

    try:
        table = client.describe_table(TableName=name)["Table"]
    except client.exceptions.ResourceNotFoundException:
        try:
            client.create_table(
                TableName=name,
                BillingMode="PAY_PER_REQUEST",
                KeySchema=schema,
                AttributeDefinitions=[
                    {"AttributeName": key, "AttributeType": kind}
                    for key, kind in types.items()
                ],
            )
            print(f"{name} creation started")
        except client.exceptions.ResourceInUseException:
            # Another initializer may have created the table since our lookup.
            pass
        table = client.describe_table(TableName=name)["Table"]

    if table["TableStatus"] in {"CREATING", "UPDATING"}:
        print(f"Waiting for {name} to become ACTIVE")
        client.get_waiter("table_exists").wait(TableName=name)
        table = client.describe_table(TableName=name)["Table"]

    if table["TableStatus"] != "ACTIVE":
        raise ValueError(f"Expected ACTIVE status, found {table['TableStatus']}")

    # AttributeDefinitions may also contain keys for secondary indexes.
    definitions = {
        attr["AttributeName"]: attr["AttributeType"]
        for attr in table["AttributeDefinitions"]
    }
    actual_types = {
        key["AttributeName"]: definitions[key["AttributeName"]]
        for key in table["KeySchema"]
    }
    if table["KeySchema"] != schema or actual_types != types:
        raise ValueError(
            f"Primary key mismatch. Expected {schema} with {types}, "
            f"found {table['KeySchema']} with {actual_types}"
        )
    print(f"{name} is ACTIVE with the expected primary key")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", help="Override the configured AWS region")
    parser.add_argument("--endpoint-url", help="Override the DynamoDB endpoint")
    args = parser.parse_args()

    context = "DynamoDB client setup"
    try:
        client = boto3.client(
            "dynamodb", region_name=args.region, endpoint_url=args.endpoint_url
        )
        for name, keys in TABLES.items():
            context = name
            ensure_table(client, name, keys)
    except (BotoCoreError, ClientError, ValueError) as exc:
        print(f"{context} failed. {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
