"""Optional S3 compatible object storage with a local working cache."""
from functools import lru_cache
import os
from pathlib import Path

BUCKET = os.environ.get("STUDIO_S3_BUCKET", "")


@lru_cache(maxsize=1)
def client():
    import boto3
    return boto3.client("s3", endpoint_url=os.environ.get("STUDIO_S3_ENDPOINT") or None)


def key(path: Path):
    return path.parent.name + "/" + path.name


def publish(path: Path):
    if BUCKET:
        client().upload_file(str(path), BUCKET, key(path))


def materialize(path: Path):
    if BUCKET and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".download")
        try:
            client().download_file(BUCKET, key(path), str(temporary))
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return path


def remove(path: Path):
    if BUCKET:
        client().delete_object(Bucket=BUCKET, Key=key(path))


def remove_album(event_id: str):
    if not BUCKET:
        return
    paginator = client().get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=BUCKET, Prefix=event_id + "/"):
        objects = [{"Key": item["Key"]} for item in page.get("Contents", [])]
        if objects:
            client().delete_objects(Bucket=BUCKET, Delete={"Objects": objects})
