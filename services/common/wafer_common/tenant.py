"""
多租户上下文: 用 contextvars 存储当前请求的 tenant_id + code
- API 层中间件在请求入口 set, 出口 reset
- CDC ingestor 在每个事件里 set
- 业务代码可通过 TenantContext.get() / .get_code() 取
"""
import contextvars
from sqlalchemy.orm import Query

_current_tenant: contextvars.ContextVar[str] = contextvars.ContextVar("current_tenant", default=None)
_current_code: contextvars.ContextVar[str] = contextvars.ContextVar("current_code", default="demo")


class TenantContext:
    @staticmethod
    def set(tenant_id: str):
        return _current_tenant.set(tenant_id)

    @staticmethod
    def get() -> str:
        t = _current_tenant.get()
        if t is None:
            raise RuntimeError("TenantContext not set for current request")
        return t

    @staticmethod
    def set_code(code: str):
        return _current_code.set(code)

    @staticmethod
    def get_code() -> str:
        return _current_code.get() or "demo"

    @staticmethod
    def reset(token):
        _current_tenant.reset(token)

    @staticmethod
    def reset_code(token):
        _current_code.reset(token)


def tenant_filter(query: Query) -> Query:
    """对带 tenant_id 列的 ORM 查询自动追加 WHERE tenant_id = :tid"""
    tid = _current_tenant.get()
    if tid is None:
        return query
    # 兼容 raw Column / aliased
    from sqlalchemy import inspect
    mapper = query.column_descriptions[0]["entity"] if query.column_descriptions else None
    if mapper is None:
        return query
    try:
        insp = inspect(mapper)
    except Exception:
        return query
    if "tenant_id" in [c.key for c in insp.columns]:
        return query.filter(mapper.tenant_id == tid)
    return query
