"""S3 buckets through the provider's cloud operations (``AwsCloud``, in process)
on Floci, against buckets made out of band: a bucket of the same name created
in us-east-1 (where CreateBucket answers 200 on a bucket the account owns), the
tags step beside foreign tags (review 12-18, findings 2 and 4)."""

from __future__ import annotations

import uuid

import pytest

from aws.conftest import BUNDLE, aws_env, botocore_client
from buldoz_aws.cloud import AwsCloud
from buldoz_provider.errors import CloudError
from buldoz_provider.registry import Registry

BUCKET = "aws:AWS::S3::Bucket"
EAST = {"partition": "aws", "account": "000000000000", "region": "us-east-1"}
MARKERS = {"buldoz:managed-by": "s3test", "buldoz:stack": "s3test"}


def _kv(tags: dict[str, str]) -> list[dict[str, str]]:
    return [{"Key": k, "Value": v} for k, v in sorted(tags.items())]


@pytest.fixture
def cloud(monkeypatch):
    for key, value in aws_env().items():
        monkeypatch.setenv(key, value)
    return AwsCloud(Registry(BUNDLE))


@pytest.fixture
def raw_bucket():
    """A bucket made out of band in us-east-1, with a foreign tag; deleted after the test."""
    s3 = botocore_client("s3", "us-east-1")
    name = f"bdzt-s3-{uuid.uuid4().hex[:10]}"
    s3.create_bucket(Bucket=name)
    s3.put_bucket_tagging(Bucket=name, Tagging={"TagSet": _kv({"team": "foreign"})})
    yield s3, name
    s3.delete_bucket(Bucket=name)


def test_a_create_in_us_east_1_never_takes_over_an_existing_bucket(cloud, raw_bucket):
    s3, name = raw_bucket
    with pytest.raises(CloudError) as caught:
        cloud.cloud("create", instance=EAST, type=BUCKET, properties={"BucketName": name, "Tags": _kv(MARKERS)})
    assert caught.value.error_class == "AlreadyExists"
    assert s3.get_bucket_tagging(Bucket=name)["TagSet"] == _kv({"team": "foreign"})  # untouched


def test_a_retried_create_of_our_own_bucket_in_us_east_1_succeeds(cloud):
    name = f"bdzt-s3-{uuid.uuid4().hex[:10]}"
    props = {"BucketName": name, "Tags": _kv(MARKERS)}
    try:
        first = cloud.cloud("create", instance=EAST, type=BUCKET, properties=props)
        again = cloud.cloud("create", instance=EAST, type=BUCKET, properties=props)  # its response was lost
        assert again["done"]["pid"] == first["done"]["pid"]
    finally:
        cloud.cloud("delete", instance=EAST, type=BUCKET, identifier={"BucketName": name})


def test_the_tags_step_keeps_foreign_tags(cloud, raw_bucket):
    s3, name = raw_bucket
    s3.put_bucket_tagging(Bucket=name, Tagging={"TagSet": _kv({**MARKERS, "team": "foreign", "env": "a"})})
    cloud.cloud("update", instance=EAST, type=BUCKET, identifier={"BucketName": name}, step="tags",
                properties={"Tags": _kv({**MARKERS, "env": "b"})})
    assert s3.get_bucket_tagging(Bucket=name)["TagSet"] == _kv({**MARKERS, "env": "b", "team": "foreign"})
