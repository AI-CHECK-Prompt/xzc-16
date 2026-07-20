"""ORM 模型: 接入层和 API 层共用, 避免重复定义"""
from sqlalchemy import Column, String, Integer, Numeric, DateTime, ForeignKey, Boolean, Text, JSON
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
import uuid
from sqlalchemy.sql import func

from wafer_common.db import Base


class Tenant(Base):
    __tablename__ = "tenants"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    code = Column(String(64), unique=True, nullable=False)
    name = Column(String(128), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class Recipe(Base):
    __tablename__ = "recipes"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    rms_id = Column(String(64), nullable=False)
    product = Column(String(64), nullable=False)
    version = Column(String(32), nullable=False)
    params = Column(JSONB)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class Equipment(Base):
    __tablename__ = "equipment"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    eam_id = Column(String(64), nullable=False)
    name = Column(String(128), nullable=False)
    model = Column(String(64))
    stage = Column(String(32))
    status = Column(String(16), default="IDLE")
    updated_at = Column(DateTime(timezone=True), server_default=func.now())


class Operator(Base):
    __tablename__ = "operators"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    badge_no = Column(String(32), nullable=False)
    name = Column(String(64), nullable=False)
    shift = Column(String(16))


class Lot(Base):
    __tablename__ = "lots"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    lot_no = Column(String(64), nullable=False)
    product = Column(String(64), nullable=False)
    started_at = Column(DateTime(timezone=True))
    finished_at = Column(DateTime(timezone=True))
    yield_pct = Column(Numeric(5, 2))
    status = Column(String(16), default="RUNNING")


class Wafer(Base):
    __tablename__ = "wafers"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    lot_id = Column(UUID(as_uuid=True), ForeignKey("lots.id"), nullable=False, index=True)
    wafer_no = Column(Integer, nullable=False)
    eqpt_id = Column(UUID(as_uuid=True), ForeignKey("equipment.id"))
    recipe_id = Column(UUID(as_uuid=True), ForeignKey("recipes.id"))
    yield_pct = Column(Numeric(5, 2))
    scanned_at = Column(DateTime(timezone=True))


class WaferMap(Base):
    __tablename__ = "wafer_maps"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    wafer_id = Column(UUID(as_uuid=True), ForeignKey("wafers.id"), nullable=False, index=True)
    source = Column(String(16), nullable=False)
    minio_path = Column(String(256), nullable=False)
    width = Column(Integer, nullable=False)
    height = Column(Integer, nullable=False)
    defect_count = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # 多扫描去重字段 (2026-07-20): 同 wafer 多次扫描只一张主图参与聚类/匹配
    scan_seq = Column(Integer, nullable=False, default=1)
    is_primary = Column(Boolean, nullable=False, default=True)
    superseded_by = Column(UUID(as_uuid=True), ForeignKey("wafer_maps.id"), nullable=True)
    merged_defect_count = Column(Integer, nullable=False, default=0)
    merged_from_count = Column(Integer, nullable=False, default=0)
    dedupe_note = Column(Text, nullable=True)


class Defect(Base):
    __tablename__ = "defects"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    wafer_map_id = Column(UUID(as_uuid=True), ForeignKey("wafer_maps.id"), nullable=False, index=True)
    x = Column(Integer, nullable=False)
    y = Column(Integer, nullable=False)
    class_code = Column(Integer, nullable=False)
    size_um = Column(Numeric(8, 2))
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class DefectCluster(Base):
    __tablename__ = "defect_clusters"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    wafer_map_id = Column(UUID(as_uuid=True), ForeignKey("wafer_maps.id"), nullable=False, index=True)
    cluster_idx = Column(Integer, nullable=False)
    pattern = Column(String(16), nullable=False)
    score = Column(Numeric(5, 2), nullable=False)
    defect_count = Column(Integer, nullable=False)
    bbox_x = Column(Integer); bbox_y = Column(Integer)
    bbox_w = Column(Integer); bbox_h = Column(Integer)
    corrected = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class ClusterSample(Base):
    __tablename__ = "cluster_samples"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    pattern = Column(String(16), nullable=False)
    feature_vec = Column(JSONB, nullable=False)
    label = Column(String(64))
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class ClusterMatch(Base):
    __tablename__ = "cluster_matches"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    cluster_id = Column(UUID(as_uuid=True), ForeignKey("defect_clusters.id"), nullable=False)
    sample_id = Column(UUID(as_uuid=True), ForeignKey("cluster_samples.id"), nullable=False)
    similarity = Column(Numeric(5, 3), nullable=False)
    rank = Column(Integer, nullable=False)


class LotEvent(Base):
    __tablename__ = "lot_events"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    lot_id = Column(UUID(as_uuid=True), ForeignKey("lots.id"), nullable=False, index=True)
    wafer_id = Column(UUID(as_uuid=True), ForeignKey("wafers.id"))
    eqpt_id = Column(UUID(as_uuid=True), ForeignKey("equipment.id"))
    recipe_id = Column(UUID(as_uuid=True), ForeignKey("recipes.id"))
    op_id = Column(UUID(as_uuid=True), ForeignKey("operators.id"))
    stage = Column(String(32), nullable=False)
    event_ts = Column(DateTime(timezone=True), nullable=False, index=True)
    payload = Column(JSONB)


class HumanCorrection(Base):
    __tablename__ = "human_corrections"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id = Column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    cluster_id = Column(UUID(as_uuid=True), ForeignKey("defect_clusters.id"), nullable=False)
    original_pattern = Column(String(16), nullable=False)
    corrected_pattern = Column(String(16), nullable=False)
    corrected_by = Column(String(64), nullable=False)
    note = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
