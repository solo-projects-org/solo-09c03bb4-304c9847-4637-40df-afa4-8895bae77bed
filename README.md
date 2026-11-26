# 冷库探头入仓 / 核查 / 供数 API

冷库探头试用新固件后又退回旧版，日志没有记录两次固件切换的位置。本服务用
FastAPI + SQLite 实现入仓、核查和版本化供数：

- 每批固定同一探头，最多 200 条原始记录；每条含唯一采样号和整数温度码，入仓后按采样号排序。
- 只有**中间一段连续且非空**的记录使用新固件 0.01 ℃ 分辨率，其余（含首尾）使用旧固件 0.1 ℃。
- 切换位置未知，因此把所有“严格位于中间、连续、非空”的区段都当作候选试运行区段。
- 质检员携带**所见核查版号**，为单笔采样补录/更正现场测得的摄氏温度**闭区间**。
- 候选区段通过全部核查才算符合核查；某采样在所有符合核查的区段下换算温度都相同，才供下游，否则列入待核。
- 没有任何符合核查的区段时，整批停供并返回核查冲突。

## 换算与核查规则

- 温度码 `code` 的换算：
  - 位于试运行区段内：`℃ = code × 0.01`
  - 位于区段外（含首尾）：`℃ = code × 0.1`
- 候选区段为排序后位置 `[start, end)`（半开区间），要求 `1 ≤ start < end ≤ n-1`，
  即不得包含首条或尾条记录。
- 一笔核查是某个采样号的闭区间 `[low_c, high_c]`；候选区段内该采样的换算温度落在区间内，
  这笔核查才通过。区段必须通过当前版的**全部**核查。
- 对每个采样，取所有通过区段下的换算温度集合：
  - 集合只有一个值 → `available`，输出该摄氏温度；
  - 集合有多个值 → `pending`（原因 `inconsistent_conversion`）；
  - 没有通过区段 → `pending`（原因 `no_segment_passed`），且整批返回 409 核查冲突。
- 同一采样的多次核查以最新版为准（旧版区间被更正取代）。
- 内部所有比较用整数百分之一度（centi-degree）和 `Decimal`，避免浮点误差。

## 版本与并发

- 每批核查版号从 0 开始，每成功写入一笔核查 +1。
- 写核查必须带 `seen_version` 且等于当前版，否则返回 `409 stale_version`，不产生新版。
- 写入失败时事务回滚，核查与供数都保留原版（测试中以注入故障验证）。
- SQLite 写事务使用 `BEGIN IMMEDIATE` 串行化，避免并发下的版号竞争。
- 全量取数返回当前核查版版号、可用采样（含摄氏温度）和待核名单。
- 带 `since_version` 时，增量返回相对该版的 `added` / `changed` / `withdrawn`，并附当前版号；
  引用不存在的版号返回 409。

## 启动（Docker Compose）

```bash
docker compose up --build
# 服务监听 http://localhost:8000，SQLite 数据存于命名卷 cold-store-data
# 交互式文档: http://localhost:8000/docs
```

本地（无 Docker 时）：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/batches` | 入仓一批原始记录（≤200 条，采样号唯一） |
| `GET` | `/api/batches` | 批次列表 |
| `GET` | `/api/batches/{batch_id}` | 批次元数据与排序后的记录 |
| `POST` | `/api/batches/{batch_id}/checks` | 补录/更正单笔采样的闭区间核查（乐观锁） |
| `GET` | `/api/batches/{batch_id}/supply` | 全量供数；带 `?since_version=N` 为增量 |
| `GET` | `/healthz` | 健康检查 |

### 可直接试的请求

```bash
# 1) 入仓（乱序提交，服务按采样号排序存储）
curl -sS -X POST http://localhost:8000/api/batches \
  -H 'Content-Type: application/json' -d '{
    "batch_id":"batch-001","probe_id":"probe-7",
    "records":[
      {"sample_id":5,"temp_code":50},
      {"sample_id":1,"temp_code":10},
      {"sample_id":3,"temp_code":30},
      {"sample_id":2,"temp_code":25},
      {"sample_id":4,"temp_code":40}
    ]}'

# 2) 尚无核查时取数：全部待核，版本 0
curl -sS http://localhost:8000/api/batches/batch-001/supply

# 3) 首笔核查（seen_version=0）：采样 2 现场测得 0.20~0.30 ℃
curl -sS -X POST http://localhost:8000/api/batches/batch-001/checks \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":2,"low_c":"0.20","high_c":"0.30","seen_version":0}'

# 4) 全量取数：返回当前版号、可用采样（温度）与待核名单
curl -sS http://localhost:8000/api/batches/batch-001/supply

# 5) 过期版号更正 -> 409，版号不变
curl -sS -X POST http://localhost:8000/api/batches/batch-001/checks \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":3,"low_c":"0.10","high_c":"0.50","seen_version":0}'

# 6) 基于最新版补录第二笔核查
curl -sS -X POST http://localhost:8000/api/batches/batch-001/checks \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":3,"low_c":"0.25","high_c":"0.35","seen_version":1}'

# 7) 增量取数（相对版 1 的新增/改值/撤回，附当前版号）
curl -sS "http://localhost:8000/api/batches/batch-001/supply?since_version=1"

# 8) 写入不可能满足的区间 -> 整批停供，供数返回 409 check_conflict
curl -sS -X POST http://localhost:8000/api/batches/batch-001/checks \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":2,"low_c":"9.00","high_c":"9.50","seen_version":2}'
curl -sS -i http://localhost:8000/api/batches/batch-001/supply
```

也可以一键跑冒烟脚本：

```bash
BASE=http://localhost:8000 bash scripts/smoke.sh
```

### 典型结果说明（5 条记录，码值 10/25/30/40/50）

首笔核查要求采样 2 在 `0.20~0.30 ℃`：

- 通过区段为 `[1,2) [1,3) [1,4)`（采样 2 在这些区段内按 0.01 ℃ 换算为 0.25 ℃）。
- 采样 1、5 是首尾，任何候选区段都不含它们，恒为 1.0 ℃ / 5.0 ℃ → 可用。
- 采样 2 在所有通过区段下都是 0.25 ℃ → 可用。
- 采样 3、4 在部分通过区段内（0.01 分辨率）、部分在外（0.1 分辨率），换算值不一致 → 待核。

## 测试

```bash
pip install -r requirements.txt pytest httpx
pytest -q
```

覆盖：候选区段枚举、分辨率换算、一致性判定、冲突停供、同采样更正取代、
版号增量差异（新增/改值/撤回）、过期版号拒绝、写入失败回滚、200/201 条边界与输入校验。

## 目录

```
app/
  main.py       FastAPI 路由与事务
  services.py   纯领域逻辑（候选区段、核查判定、快照、差异）
  db.py         SQLite 连接、建表、仓储函数
  models.py     Pydantic 模型
tests/          pytest 套件（17 个用例）
scripts/smoke.sh  端到端冒烟脚本
Dockerfile / docker-compose.yml
```
