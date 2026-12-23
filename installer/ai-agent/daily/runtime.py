"""AWS side effects for daily: SSE-KMS snapshot objects and SNS notices.

The encrypted S3 object is the source of truth. Snapshot bodies exist only in memory and in
that object: nothing here writes a plaintext capture to the state volume or to /tmp.
Retention is performed as explicit, bounded DeleteObject calls against keys from our own
index; this module never calls put_bucket_lifecycle_configuration, so no lifecycle rule is
ever created remotely. On a versioned bucket a delete only adds a delete marker, so the
noncurrent version still exists until the bucket owner's own policy removes it - that caveat
is reported, not silently assumed away.
"""
import hashlib
import json
import re

SAFE_SEGMENT = re.compile(r"[^A-Za-z0-9_.-]")


class StorageError(RuntimeError):
    """Storage outcome is not provably encrypted/intact; the run is not advanced."""


def canonical_bytes(snapshot):
    return json.dumps(snapshot, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def digest_of(body):
    return hashlib.sha256(body).hexdigest()


# [FullScan3x B2-D09] 스냅샷 저장 상한을 상수로 추출. 수집 옵션 max_bytes 상한(200MB)과 불일치하면
#   수집은 성공해도 저장 단계에서 매일 실패(StorageError)해 기준선을 영구히 못 얻는다. service.check_
#   collector_options 가 이 상수와 교차검증한다.
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024

def safe_segment(value):
    return SAFE_SEGMENT.sub("_", value)[:200]


class SnapshotStore:
    def __init__(self, bucket, prefix, kms_key_arn, region=None, client=None, max_bytes=MAX_SNAPSHOT_BYTES):
        if not bucket or not prefix or not kms_key_arn:
            raise StorageError("bucket, prefix and kms_key_arn must all be explicit")
        self.bucket, self.prefix, self.kms_key_arn = bucket, prefix.strip("/"), kms_key_arn
        self.max_bytes = max_bytes
        if client is not None:
            self.client = client
        else:
            import boto3
            from botocore.config import Config
            self.client = boto3.client("s3", region_name=region,
                                       config=Config(retries={"total_max_attempts": 3}))

    def key_for(self, server_id, target_date, job_id):
        return f"{self.prefix}/{safe_segment(server_id)}/{target_date}/{safe_segment(job_id)}.json"

    def _scoped(self, key):
        if not isinstance(key, str) or not key.startswith(self.prefix + "/"):
            raise StorageError(f"refusing to touch object outside the configured prefix: {key!r}")
        return key

    def _check_encryption(self, response, where):
        if response.get("ServerSideEncryption") != "aws:kms":
            raise StorageError(f"{where}: object is not SSE-KMS encrypted")
        used = response.get("SSEKMSKeyId")
        if ":key/" in self.kms_key_arn and used and used != self.kms_key_arn:
            raise StorageError(f"{where}: object encrypted with an unexpected KMS key")

    def put(self, server_id, target_date, job_id, snapshot):
        body = canonical_bytes(snapshot)
        if len(body) > self.max_bytes:
            # Refuse rather than store an object this process could never read back.
            raise StorageError(f"snapshot is {len(body)} bytes, above the {self.max_bytes} byte budget; "
                               "narrow the collected object scopes")
        digest = digest_of(body)
        key = self.key_for(server_id, target_date, job_id)
        response = self.client.put_object(
            Bucket=self.bucket, Key=key, Body=body, ContentType="application/json",
            ServerSideEncryption="aws:kms", SSEKMSKeyId=self.kms_key_arn,
            Metadata={"sha256": digest, "target-date": target_date, "schema-version": "1"})
        self._check_encryption(response, "put_object")
        return {"key": key, "digest": digest, "bytes": len(body)}

    def get(self, key, digest=None):
        response = self.client.get_object(Bucket=self.bucket, Key=self._scoped(key))
        self._check_encryption(response, "get_object")
        stream = response["Body"]
        try:
            body = stream.read(self.max_bytes + 1)
        finally:
            close = getattr(stream, "close", None)
            if close:
                close()
        if len(body) > self.max_bytes:
            raise StorageError(f"snapshot {key} exceeds the {self.max_bytes} byte read budget")
        actual = digest_of(body)
        recorded = (response.get("Metadata") or {}).get("sha256")
        if digest and actual != digest:
            raise StorageError(f"snapshot {key} does not match the journalled digest")
        if recorded and actual != recorded:
            raise StorageError(f"snapshot {key} does not match its stored object metadata digest")
        return json.loads(body.decode("utf-8"))

    def delete(self, key):
        response = self.client.delete_object(Bucket=self.bucket, Key=self._scoped(key))
        # A delete marker means prior versions survive this retention pass.
        return {"key": key, "version_id": response.get("VersionId"),
                "delete_marker": bool(response.get("DeleteMarker"))}


class Notifier:
    def __init__(self, topic_arn, region=None, client=None, max_bytes=240000):
        if not topic_arn:
            raise RuntimeError("notifications.topic_arn must be explicit")
        self.topic_arn, self.max_bytes = topic_arn, max_bytes
        if client is not None:
            self.client = client
        else:
            import boto3
            from botocore.config import Config
            self.client = boto3.client("sns", region_name=region,
                                       config=Config(retries={"total_max_attempts": 2}))

    CARRY_FIELDS = ("kind", "server_id", "db_identifier", "target_date", "captured_at",
                    "snapshot_key", "snapshot_digest", "omitted")
    MAX_BASELINE_REFS = 10

    def _digest_notice(self, notice, *, with_references):
        """Oversize replacement: identifiers and object references only, never a partial diff.

        Only values already present in ``notice`` are copied; nothing is recomputed or fetched.
        """
        out = {field: notice[field] for field in self.CARRY_FIELDS if field in notice}
        refs = notice.get("baseline_refs") if with_references else None
        if isinstance(refs, list) and refs:
            out["baseline_refs"] = refs[:self.MAX_BASELINE_REFS]
            if len(refs) > self.MAX_BASELINE_REFS:
                out["baseline_refs_omitted"] = len(refs) - self.MAX_BASELINE_REFS
        out["message"] = ("Daily report exceeds the SNS payload limit. The journal keeps a bounded summary only; "
                          "the encrypted snapshot objects are the complete record. Baselines are per scope and "
                          "may sit on different dates: compare snapshot_key with the per-scope objects in "
                          "baseline_refs, or read them from daily.admin when they are not listed here.")
        return out

    def publish(self, notice):
        body = json.dumps(notice, ensure_ascii=False, default=str)
        if len(body.encode("utf-8")) > self.max_bytes:
            body = json.dumps(self._digest_notice(notice, with_references=True), ensure_ascii=False, default=str)
            if len(body.encode("utf-8")) > self.max_bytes:
                # One further step only: identifiers must leave even when the reference list is large.
                body = json.dumps(self._digest_notice(notice, with_references=False),
                                  ensure_ascii=False, default=str)
        # SNS rejects control characters and newlines in a subject; identifiers are sanitized, not trusted.
        subject = re.sub(r"[^\x20-\x7e]", "_", f"[AI DBOps][daily][{notice['kind']}] {notice['server_id']}")[:100]
        return self.client.publish(TopicArn=self.topic_arn, Subject=subject, Message=body)
