"""
共享库: 数据库连接、MinIO 客户端、租户上下文、特征工具
所有服务通过 pip install -e ./common 引用, 避免代码重复
"""
from .config import settings
from .db import Base, get_engine, get_session, session_scope
from .minio_client import minio_client, ensure_bucket
from .tenant import TenantContext, tenant_filter
from .features import (
    normalize_coordinates,
    defect_features,
    class_code_map,
)
from .wafer_map import WaferMap, decode_wafer_map
from .logging import get_logger

__all__ = [
    "settings", "Base", "get_engine", "get_session", "session_scope",
    "minio_client", "ensure_bucket",
    "TenantContext", "tenant_filter",
    "normalize_coordinates", "defect_features", "class_code_map",
    "WaferMap", "decode_wafer_map",
    "get_logger",
]
