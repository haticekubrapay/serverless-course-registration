"""Access the S3 object identified by the invocation."""

from contextlib import closing

from src.models.registration import LoadRegistrationInput


def read_registration(s3, source: LoadRegistrationInput) -> bytes:
    params = {"Bucket": source.bucket, "Key": source.key}
    if source.version_id is not None:
        params["VersionId"] = source.version_id
    with closing(s3.get_object(**params)["Body"]) as body:
        return body.read()
