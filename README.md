# 晶圆缺陷图谱与良率归因平台 · 第一期

> 5 天人工归因 → 分钟级自动归因线索
> 第一期范围: **数据接入(双协议+CDC) + 缺陷图谱识别(聚类+相似度+人工修正回流) + 批次全链路追溯 + 多租户 + 仿真器 + 容器一键拉起 + 核心接口自检**
> 良率归因(百亿级多维下钻 + 归因 PDF 报告)纳入第二期, 独立 spec

## 一行启动

```bash
# 1) 拉起全栈并自检
python scripts/up_and_check.py

# 或分步
docker compose up -d --build
python scripts/selfcheck.py   # 核心接口自检
```

打开浏览器:
- 前端: <http://localhost:5173>
- API: <http://localhost:8000/docs>
- MinIO 控制台: <http://localhost:9001> (minioadmin / minioadmin)
- CDC 仿真器: <http://localhost:8081>

## 架构

```
┌──────── 仿真 ────────┐    ┌──────── 接入层 ────────┐
│  sim_hsms  (TCP 5000)│───▶│  hsms_ingestor (:7000) │
│  sim_s14f1 (共享卷)  │───▶│  s14f1_ingestor         │
│  sim_cdc   (HTTP 8080)│──▶│  cdc_ingestor           │
└─────────────────────┘    └────────┬─────────────────┘
                                    │
                    ┌───────────────▼────────────────┐
                    │  PostgreSQL + MinIO            │
                    │  lots/wafers/defects/clusters  │
                    │  recipes/equipment/operators   │
                    │  lot_events/corrections        │
                    └───────────────┬────────────────┘
                                    │
                            ┌───────▼────────┐
                            │  recognizer    │  ←─ 聚类+相似度
                            └───────┬────────┘
                                    │
                            ┌───────▼────────┐
                            │  api (:8000)   │  ←─ FastAPI + 多租户
                            └───────┬────────┘
                                    │
                            ┌───────▼────────┐
                            │  frontend      │  ←─ Vue3 (nginx)
                            └────────────────┘
```

## 协议

- **SECS/GEM HSMS** (SEMI E37+E5): TCP 帧 `length(4)+stream(1)+func(1)+sysbytes(4)+srcid(2)+dstid(2)+payload`
- **S14F1**: 文件投递, 头 `tenant(8)+lot(16)+wafer_no(2)+w(4)+h(4)+WaferMap.encode()`

## 关键接口

| 接口 | 用途 |
|---|---|
| `GET  /api/healthz` | 健康 |
| `GET  /api/stats` | 平台统计 |
| `GET  /api/lots` | Lot 列表 |
| `GET  /api/lots/{lot_id}/wafers` | Lot 下晶圆 |
| `GET  /api/wafers/{id}/map.png` | 彩色像素图 |
| `GET  /api/wafers/{id}/clusters` | 聚类结果 |
| `GET  /api/wafers/{id}/top-matches` | Top-N 相似度 |
| `POST /api/clusters/{id}/correct` | 人工修正回流 |
| `GET  /api/trace/{id}` | 全链路追溯 |

## 多租户

所有 API 请求需带 `X-Tenant-Id: <code>` header, 默认 `demo`。
新建租户: 直接往 `tenants` 表插一条, 或后续接管理端。

## 第二期 (待启动)

- 良率归因服务(独立 spec): 百亿级明细 5s 多维下钻, 归因 PDF 报告
- 元数据管理 UI(租户/设备/配方/操作员)
- 告警 / 通知

## 目录

```
.
├── docker-compose.yml
├── db/init/01-schema.sql
├── docs/superpowers/specs/2026-07-20-defect-atlas-design.md
├── scripts/
│   ├── up_and_check.py
│   └── selfcheck.py
├── services/
│   ├── common/                  ← 共享库 (db/minio/tenant/features/wafer_map)
│   ├── sim_hsms/                ← SECS/GEM 仿真器
│   ├── sim_s14f1/               ← S14F1 文件仿真器
│   ├── sim_cdc/                 ← CDC 仿真器 (MES/RMS/EAM)
│   ├── hsms_ingestor/           ← SECS/GEM 接入
│   ├── s14f1_ingestor/          ← S14F1 接入
│   ├── cdc_ingestor/            ← CDC 接入
│   ├── recognizer/              ← 聚类 + 相似度 worker
│   ├── api/                     ← FastAPI
│   └── frontend/                ← Vue3 + nginx
```
