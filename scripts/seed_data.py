"""Insert missing synthetic course registration fixtures."""

import argparse
import json
import sys
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from create_tables import TABLES

DATA_FILE = Path(__file__).resolve().parents[1] / "samples" / "seed-data.json"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", help="Override the configured AWS region")
    parser.add_argument("--endpoint-url", help="Override the DynamoDB endpoint")
    args = parser.parse_args()

    context = str(DATA_FILE)
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if data.keys() != TABLES.keys():
            raise ValueError("Fixture tables must match create_tables.py")

        context = "DynamoDB setup"
        db = boto3.resource(
            "dynamodb", region_name=args.region, endpoint_url=args.endpoint_url
        )
        for name, keys in TABLES.items():
            context = name
            table = db.Table(name)
            inserted = skipped = 0
            for item in data[name]:
                context = f"{name} {tuple(item[key] for key in keys)}"
                try:
                    # DynamoDB evaluates this condition at the complete primary key.
                    table.put_item(
                        Item=item,
                        ConditionExpression="attribute_not_exists(#pk)",
                        ExpressionAttributeNames={"#pk": keys[0]},
                    )
                    inserted += 1
                except db.meta.client.exceptions.ConditionalCheckFailedException:
                    skipped += 1
            print(f"{name} inserted {inserted}, skipped {skipped}")
    except (OSError, ValueError, KeyError, TypeError, BotoCoreError, ClientError) as exc:
        print(f"Seeding failed at {context}. {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
