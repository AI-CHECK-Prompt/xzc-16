"""
SQLAlchemy 基础: 所有服务共享同一份 Base, 避免重复定义模型
多租户: 业务表通过 TenantMixin 自动带 tenant_id; 查询时由 TenantContext 注入过滤
"""
from contextlib import contextmanager
from sqlalchemy import create_engine, Column, DateTime, UUID
from sqlalchemy.orm import declarative_base, sessionmaker, scoped_session
from sqlalchemy.sql import func

from .config import settings


Base = declarative_base()

_engine = None
_SessionFactory = None


def get_engine():
    global _engine
    if _engine is None:
        _engine = create_engine(settings.database_url, pool_pre_ping=True, future=True)
    return _engine


def get_session():
    global _SessionFactory
    if _SessionFactory is None:
        _SessionFactory = sessionmaker(bind=get_engine(), expire_on_commit=False, future=True)
    return _SessionFactory()


@contextmanager
def session_scope():
    """事务上下文: with session_scope() as s: ..."""
    s = get_session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


class TimestampMixin:
    created_at = Column(DateTime(timezone=True), server_default=func.now())
