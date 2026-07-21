# 晶圆厂 SPC 智能分析平台 — 第二期设计

> 日期: 2026-07-21
> 范围: 实时 Cpk 计算 + 多图型 SPC 控制图 + Westgard 规则引擎 + 异常自动建工单 + 设备健康度预测与 RUL + 设备-Lot 归因配对 + 90 天回放 + 容器一键自检 + 仿真器
> 基础: 沿用第一期 [defect-atlas 平台](../2026-07-20-defect-atlas-design.md) 的 Python/FastAPI/PostgreSQL/Vue3/Docker 体系

## 1. 业务目标

把工艺工程师"点开 4 个系统、手算 2 小时"的工作流压到 **分钟级自动归因**:

| 现状 | 目标 |
|---|---|
| 三套系统切换 + 人工算 Cpk (~2h) | 单页 SPC Dashboard 切换维度即可看 Cpk + 控制图 + 健康度 |
| 凭经验猜嫌疑设备 | Cpk 时间窗 vs Lot 良率时间窗自动配对, 输出嫌疑清单 |
| 故障事后看报告 | 7 天趋势预测 + RUL + 风险评分, 提前介入 |
| 异常靠人盯 | Westgard 规则违反 → 自动建工单 |

## 2. 总体架构(在第一期基础上叠加)

```
┌──── 仿真层(扩展) ────────────────────────────────┐
│  sim_cdc_equip   : 仿真 EAM 设备工艺参数(1Hz)   │
│  sim_cdc_lot     : 仿真 Lot 良率事件             │
│  (复用第一期 sim_hsms / sim_s14f1)              │
└────────────────┬─────────────────────────────────┘
                 │ 推送
                 ▼
┌──── 接入层(扩展) ────────────────────────────────┐
│  cdc_equip_ingestor  : 工艺参数 → eqpt_params     │
│  cdc_lot_ingestor    : 良率事件 → lot_yield_evt   │
│  (复用第一期 cdc_ingestor)                       │
└────────────────┬─────────────────────────────────┘
                 │
                 ▼
┌──── 计算层(新增) ────────────────────────────────┐
│  cpk_worker     : 滚动窗口 Cpk/Cpkm 写入          │
│  spc_engine     : Westgard 规则扫描 + 工单         │
│  forecast_engine: Prophet 训练 + 7 天预测 + RUL    │
│  attribution    : 设备 Cpk 窗 × Lot 良率窗 配对    │
└────────────────┬─────────────────────────────────┘
                 │
                 ▼
┌──── 存储层(扩展 PostgreSQL) ─────────────────────┐
│  eqpt_params  / cpk_results  / spc_alerts         │
│  spc_rules    / cpk_config   / work_orders        │
│  forecast_models / forecast_results              │
│  lot_yield_rolling / attribution_results         │
│  (保留第一期全部表)                               │
└────────────────┬─────────────────────────────────┘
                 │
                 ▼
┌──── API + 前端(扩展) ────────────────────────────┐
│  FastAPI  : /api/spc/* 新增                      │
│  Vue3     : SPC Dashboard 新页                   │
└──────────────────────────────────────────────────┘
```

## 3. 模块拆分

| 模块 | 端口 | 职责 | 依赖 |
|---|---|---|---|
| `sim_cdc_equip` | 8090 | 仿真 EAM 工艺参数流 | — |
| `sim_cdc_lot` | 8091 | 仿真 Lot 良率事件 | — |
| `cdc_equip_ingestor` | 7010 | 工艺参数落库 | postgres |
| `cdc_lot_ingestor` | 7011 | 良率事件落库 | postgres |
| `cpk_worker` | — | 滚动 Cpk 计算(后台线程/进程) | postgres |
| `spc_engine` | — | Westgard 规则 + 工单 | postgres |
| `forecast_engine` | — | Prophet 训练/预测/RUL | postgres |
| `attribution_worker` | — | 时间窗配对 | postgres |
| `api` | 8000 | REST(扩展) | postgres |
| `frontend` | 5173 | SPC Dashboard(扩展) | api |

## 4. 数据模型(新增,均带 tenant_id)

- `eqpt_params` : 设备工艺参数时序(eqpt_id, param_name, ts, value, lot_id) — 1Hz 采样
- `cpk_config` : Cpk 计算配置(product, step, param_name, USL, LSL, Target, sample_size, window_min)
- `cpk_results` : 滚动 Cpk 结果(eqpt_id, param_name, window_start, window_end, mean, std, Cp, Cpk, Cpkm, sample_n)
- `spc_rules` : Westgard 规则模板(code, name, description, k_value, n_consecutive, enabled)
- `spc_alerts` : SPC 告警(cpk_result_id, rule_code, severity, message, ts, work_order_id)
- `work_orders` : 自动化工单(eqpt_id, alert_id, title, status, created_at, assignee)
- `forecast_models` : 预测模型版本(eqpt_id, param_name, version, trained_at, metrics_json, model_path)
- `forecast_results` : 预测结果(model_id, ts, predicted, lower, upper, risk_score, rul_days)
- `lot_yield_events` : Lot 良率事件(lot_id, eqpt_id, step, ts, yield_pct, pass_count, fail_count)
- `lot_yield_rolling` : Lot 良率滚动均值(lot_id, window_start, window_end, mean_yield, std_yield)
- `attribution_results` : 归因配对(cpk_window_id, lot_window_id, correlation_score, evidence_json)

## 5. Cpk 计算逻辑

```
窗口 = 配置的 window_min (默认 60min)
每 (window_min/10) 触发一次刷新:
  SELECT param_name, AVG(value) mean, STDDEV_POP(value) std, COUNT(*) n
  FROM eqpt_params
  WHERE eqpt_id=? AND ts >= now() - window_min
  GROUP BY param_name

Cp  = (USL - LSL) / (6 * std)
Cpk = min(USL - mean, mean - LSL) / (3 * std)
Cpkm = Cpk * (1 - |mean - Target| / ((USL - LSL)/2))
```

落库 `cpk_results`, 关联 `cpk_config`(按 product+step+param_name 维度)。

## 6. SPC 控制图与 Westgard 规则

控制图类型:
- **Xbar-R**: 子组均值 + 极差, 用于子组 n=2~9
- **Xbar-S**: 子组均值 + 标准差, 用于子组 n≥10
- **I-MR**: 单值 + 移动极差, 用于低频采样
- **p-chart**: 不合格品率, 用于 Lot 良率维度
- **c-chart**: 不合格数, 用于缺陷计数维度

Westgard 规则(默认开启, 可在 cpk_config 中关闭单条):

| 规则 | 判定 |
|---|---|
| 1-3s | 1 点超出 ±3σ |
| 2-2s | 连续 2 点同侧 ±2σ |
| R-4s | 连续 2 点之差 ≥ 4σ |
| 4-1s | 连续 4 点同侧 ±1σ |
| 10-x | 连续 10 点落在均值同侧 |

任一规则违反 → 写 `spc_alerts` + 调 `spc_engine` → 创建 `work_orders`(默认 P3 优先级, 1-3s 升 P2)。

## 7. 设备健康度预测与 RUL

- 训练触发: 每台设备每个关键参数每 24h 训练一次 Prophet(冷启动 7 天)
- 输入: `eqpt_params` 最近 90 天
- 输出: 未来 7 天 hourly 预测, 同时计算:
  - **risk_score** = 0~100, 基于 7 天内预测值越限概率
  - **RUL(days)** = 基于漂移速率外推 USL/LSL 距离
- 落库 `forecast_results`, 同时写 `forecast_models` 模型版本
- 容器化: Prophet 基础镜像约 600MB, 用 `python:3.11-slim` 装 `prophet`/`pandas` 即可, 不上 ETNA

## 8. 归因配对

```
1. 对每台设备每个参数, 扫描 cpk_results, 找 Cpk 下降超过阈值的窗口 [t1, t2]
2. 对每个 Lot, 扫描 lot_yield_rolling, 找良率下降超过阈值的窗口 [T1, T2]
3. 配对条件: 设备窗口与 Lot 窗口有交集 且 该 Lot 在该窗口内使用了该设备
4. 输出 attribution_results: 嫌疑设备清单 + Cpk 证据 + 影响 Lot 清单
```

`correlation_score` = 0~1, 综合: 时间窗重合度 + Cpk 下降幅度 + Lot 良率下降幅度 + 设备-Lot 关联强度。

## 9. 90 天回放

- API: `POST /api/spc/replay` body: `{from_ts, to_ts, eqpt_id, param_name}`
- 后端: 读 `eqpt_params` 历史 + 用当时的 `cpk_config` 跑一次离线 Cpk + Westgard
- 输出: 当时本应该产生的告警清单 + 工单清单(不真写库, 仅返回)
- 前端: 时间轴 scrubber, 拖动到任意时刻展示当时控制图 + 告警

## 10. 仿真器(自检用)

- `sim_cdc_equip`: 3 台设备 × 4 个关键参数(温度/压力/气体流量/射频功率) × 1Hz
  - 默认稳定态 + 周期注入 1-3s 越限(可配)
- `sim_cdc_lot`: 每 30s 推一个 Lot 良率事件, 偶发良率下滑
- 仿真器用 HTTP POST 推 ingestor, 沿用第一期协议

## 11. 验收标准(对应需求原文)

| 验收项 | 实现位置 |
|---|---|
| 单台设备某关键参数过去 90 天 Xbar-R 控制图, 违反 Westgard 规则时高亮 | `GET /api/spc/chart?eqpt_id&param&from&to&type=xbar_r` + 前端 Plotly |
| 查看设备健康度评分与 RUL | `GET /api/spc/health?eqpt_id` + Dashboard |
| Lot 良率下滑时自动列出嫌疑设备清单及 Cpk 证据 | `GET /api/spc/attribution?lot_id` + Dashboard |
| 历史真实数据"如果当时有 Cpk 告警"回放 | `POST /api/spc/replay` + 前端时间轴 |
| 本地容器一键拉起并通过核心接口自检 | `python scripts/up_and_check.py` 扩展 |

## 12. 目录结构(新增/扩展)

```
.
├── docker-compose.yml                     # 扩展
├── db/init/02-spc-schema.sql              # 新增
├── scripts/
│   ├── up_and_check.py                    # 扩展(增加 SPC 自检)
│   └── selfcheck_spc.py                   # 新增
├── services/
│   ├── common/wafer_common/
│   │   ├── cpk.py                         # 新增 Cpk 工具
│   │   ├── spc_rules.py                   # 新增 Westgard 判定
│   │   └── prophet_forecaster.py          # 新增 Prophet 封装
│   ├── sim_cdc_equip/                     # 新增
│   ├── sim_cdc_lot/                       # 新增
│   ├── cdc_equip_ingestor/                # 新增
│   ├── cdc_lot_ingestor/                  # 新增
│   ├── cpk_worker/                        # 新增
│   ├── spc_engine/                        # 新增
│   ├── forecast_engine/                   # 新增
│   ├── attribution_worker/                # 新增
│   ├── api/main.py                        # 扩展(注册 /api/spc/*)
│   └── frontend/                          # 扩展 SPC Dashboard
```

## 13. 风险与权衡

- **1Hz 采样 90 天** = 单设备单参数 7.7M 行, 100 设备 100 参数 = 7.7B 行 — PG 撑得住但需分区(按月)+ BRIN 索引, 不上 TimescaleDB 保一键拉起
- **Prophet 训练慢** — 用后台 worker + 缓存, 不阻塞 ingest
- **归因可能误报** — 默认阈值保守, 告警仅 P3, 误报成本可控
- **第一期表不动** — 全部新表, 兼容升级

## 14. 不做(明确范围外)

- 实时秒级 Cpk(默认 60min 滚动, 够用)
- 多租户配额/计费
- 移动端
- 工艺参数原始波形前端展示(只展示统计指标, 避免前端卡顿)
