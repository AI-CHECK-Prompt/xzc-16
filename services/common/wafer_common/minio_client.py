"""
MinIO 客户端封装: 大对象存储(Wafer Map 原始图谱 2~8MB, 不进 DB BLOB)
"""
import io
from minio import Minio
from minio.error import S3Error

from .config import settings

_client: Minio = None


def minio_client() -> Minio:
    global _client
    if _client is None:
        _client = Minio(
            settings.minio_endpoint,
            access_key=settings.minio_access,
            secret_key=settings.minio_secret,
            secure=False,
        )
    return _client


def ensure_bucket():
    c = minio_client()
    if not c.bucket_exists(settings.minio_bucket):
        c.make_bucket(settings.minio_bucket)


def put_bytes(key: str, data: bytes, content_type="application/octet-stream") -> str:
    c = minio_client()
    c.put_object(settings.minio_bucket, key, io.BytesIO(data), len(data), content_type=content_type)
    return key


def get_bytes(key: str) -> bytes:
    c = minio_client()
    resp = c.get_object(settings.minio_bucket, key)
    try:
        return resp.read()
    finally:
        resp.close()
        resp.release_conn()
