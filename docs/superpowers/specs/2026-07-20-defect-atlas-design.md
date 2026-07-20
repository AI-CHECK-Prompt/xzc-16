# 晶圆缺陷图谱与良率归因平台 — 第一期设计

> 日期: 2026-07-20
> 范围: 数据接入(双协议+CDC) + 缺陷图谱识别(聚类+相似度+人工回流) + 批次全链路追溯 + 多租户 + 仿真器 + 容器一键拉起 + 核心接口自检
> 延后: 良率归因(百亿级多维下钻+归因PDF报告) → 独立 spec

## 1. 业务目标

5 天人工归因 → **分钟级自动归因线索**。第一期把"数据汇拢 + 失效模式识别 + 追溯链路"打通，第二期再叠归因引擎。

## 2. 总体架构

```
┌──────────── 仿真层 (验证/演示) ────────────┐
│  SECS/GEM HSMS Simulator (TCP 5000)       │
│  S14F1 File Drop Simulator (共享卷)        │
│  MES/RMS/EAM CDC Simulator (HTTP)         │
└────────────────┬──────────────────────────┘
                 │ 推送
                 ▼
┌──────────── 接入层 ────────────────────────┐
│  hsms-ingestor   : SECS-II 协议解析         │
│  s14f1-ingestor  : 文件解析 + 坐标归一      │
│  cdc-ingestor    : 变更事件 → 主库          │
└────────────────┬──────────────────────────┘
                 │
                 ▼
┌──────────── 存储层 ────────────────────────┐
│  PostgreSQL (主库, 多租户)                  │
│    - lots / wafers / defects / clusters    │
│    - recipes / equipment / operators       │
│    - tenants (多租户隔离)                   │
│  MinIO (对象存储)                           │
│    - wafer-map-raw/{lot}/{wafer}.bin        │
└────────────────┬──────────────────────────┘
                 │
                 ▼
┌──────────── 识别层 (异步任务) ─────────────┐
│  recognizer: 聚类(DBSCAN) + 规则分类        │
│           + 特征向量 + Top-N 相似度比对      │
└────────────────┬──────────────────────────┘
                 │
                 ▼
┌──────────── API + 前端 ────────────────────┐
│  FastAPI  : REST/JSON, 租户上下文           │
│  Vue3     : 彩色像素图 + 聚类 + 追溯 + 修正  │
└────────────────────────────────────────────┘
```

## 3. 模块拆分(可独立开发/测试)

| 模块 | 端口 | 职责 | 依赖 |
|---|---|---|---|
| postgres | 5432 | 主库 | — |
| minio | 9000/9001 | 对象存储 | — |
| hsms-simulator | 5000 | 仿真 SECS/GEM 设备 | — |
| s14f1-simulator | — | 写 S14F1 文件到共享卷 | — |
| cdc-simulator | 8081 | 仿真 MES/RMS/EAM 变更 | — |
| hsms-ingestor | 7000 | 协议解析+入库 | postgres, minio |
| s14f1-ingestor | 7001 | 文件解析+入库 | postgres, minio |
| cdc-ingestor | 7002 | 变更事件入库 | postgres |
| recognizer | 7003 | 聚类+相似度(worker) | postgres |
| api | 8000 | REST API | postgres, minio |
| frontend | 5173 | Vue3 UI | api |

## 4. 数据模型(主库核心表,均带 tenant_id)

- `tenants` : 租户
- `lots` : 批次(Lot号,产品,时间,良率,租户)
- `wafers` : 晶圆(lot_id, wafer_no, 设备, 良率, 状态)
- `wafer_maps` : 图谱对象(wager_id, minio_path, defect_count)
- `defects` : 缺陷点(wafer_id, x, y, class_code, size)
- `defect_clusters` : 聚类结果(cluster_id, pattern: Ring/Cluster/Edge/Line, score, bbox, sample)
- `cluster_matches` : Top-N 历史相似度(cluster_id, sample_id, similarity, rank)
- `recipes` : 工艺配方(rms_id, version, product)
- `equipment` : 设备(eam_id, name, model, status)
- `operators` : 操作员
- `lot_events` : 批次流转事件(lot_id, eqpt_id, recipe_id, op_id, ts, stage)
- `human_corrections` : 人工修正记录(原始 → 修正后,用于回流训练)

## 5. 关键接口(API)

| 接口 | 说明 |
|---|---|
| `POST /api/tenants` | 创建租户 |
| `GET /api/lots` | 批次列表(支持按良率/时间过滤) |
| `GET /api/wafers/{wafer_id}/map.png` | 渲染彩色像素图 |
| `GET /api/wafers/{wafer_id}/clusters` | 聚类结果 |
| `GET /api/wafers/{wafer_id}/top-matches` | Top-N 历史相似度 |
| `POST /api/clusters/{id}/correct` | 人工修正回流 |
| `GET /api/trace/{wafer_id}` | 批次全链路追溯 |

## 6. 验收点

- `docker compose up -d` 拉起全栈
- `python scripts/selfcheck.py` 跑通:
  1. 启动 HSMS 仿真器 → 等 wafer map 入库
  2. 触发 S14F1 文件投递 → 等 wafer map 入库
  3. 触发 CDC → 等 lot/recipe/equipment 同步
  4. 查询 /api/wafers/{id}/clusters → 拿到 Ring/Cluster/Edge/Line
  5. 查询 /api/wafers/{id}/top-matches → 拿到 Top-3 相似度
  6. POST /api/clusters/{id}/correct → 验证回流记录写入
  7. GET /api/trace/{wafer_id} → 看到完整链路

## 7. 多租户隔离

- 每个请求带 `X-Tenant-Id` header
- SQLAlchemy event listener 自动注入 `tenant_id` 过滤
- MinIO 路径前缀带 `tenant_id`

## 8. 后续(第二期)衔接

- 良率归因服务复用 `lots/wafer_events/recipes/equipment` 表
- 归因特征(设备×配方×班次×原材料)直接基于现有明细做 OLAP
- 归因报告 PDF 由 recognizer 进程扩展,不另起服务
