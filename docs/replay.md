# 覆盖份额整批复盘

月底供应商覆盖份额汇总必须以**发布代次内的有效证书条数**为准，而不是询价首条
命中或曝光加权。旧汇总里东岸长期显示 90%，是偏置口径；同一代次全部有效证书中
东岸的真实占比应为计数决定的 25%。

`app/coverage.py` 是纯计算引擎，`app/replay.py` 负责数据集加载、批量编排、
原子产物与代次切换。只依赖标准库。

## 命令

```sh
# 合一数据集（JSON 对象，含 service_lines 与 inquiries，声明 active_generation）
python3 -m app replay scenario/dataset.json --generation 2 --out report.json \
    --out-dir replay-out

# 大规模推荐路径：JSONL 服务线 + JSONL 询价，逐行解析
python3 -m app replay service-lines.jsonl --inquiries inquiries.jsonl \
    --generation 2 --as-of 2026-12-09 --out report.json

# 报告直接写到标准输出（完整 JSON 信封）
python3 -m app replay dataset.json

# 每行一条询价结果的 JSONL
python3 -m app replay dataset.json --format jsonl --out results.jsonl

# 服务线直接取自 SQLite 已发布代次快照（checksum 校验），input 为询价文件
python3 -m app --db data/catalog.sqlite3 replay inquiries.jsonl --from-db
```

别名：`coverage`、`coverage-share`、`review`、`share`。

输入也可以是 `-`（标准输入）。数据集支持：

- JSON 对象：`service_lines`（或 `certificates`/`lines`/`records`/`documents`）
  + `inquiries`（或 `queries`/`requests`）；多代次用 `generations: [{generation,
  service_lines}]` 或记录自带 `generation` 字段；元信息 `active_generation`、
  `as_of`（或 `review_date`/`month_end`/`cutoff`）。
- JSON 数组：自动判别为服务线或询价。
- JSONL：每行一条记录；可用 `{"type":"service_line",...}` /
  `{"type":"inquiry",...}` 信封，无类型时按 `bands/ticket/until` 与
  `low/high/due` 字段自动判别。

字段命名兼容中英文与常见别名：实验室键 `lab/lab_id/supplier/vendor/实验室编号`，
名称 `name/lab_name/supplier_name/实验室名称`，有效期 `until/valid_until/expires/
有效期至`，状态 `paused/suspended/status`、`withdrawn/tombstone` 等。

## 业务口径

有效证书判定顺序：撤回（`withdrawn`/`status=withdrawn`）→ 临时停单
（`paused`/`status=paused`）→ 基准日已到期（`until < as_of`，含当日有效）→
日期或量程结构不可解析。显式 `valid: false` 也计为无效。

每个实验室一行：

| 字段 | 含义 |
|---|---|
| `rank` | 按有效条数降序的竞赛排名（并列同名次，如 1,2,2,4） |
| `lab` / `lab_name` / `name` | 实验室稳定键与展示名称 |
| `valid_count`（别名 `valid_certificates`/`count`/`certificate_count`） | 有效证书条数 |
| `coverage_share`（别名 `share`/`share_ratio`） | 份额 = 条数 / 代次有效证书总数，保留 6 位小数 |
| `share_percent`（别名 `share_pct`/`percentage`） | 百分比，保留 2 位小数 |
| `share_percent_integer` | 最大余数法整数百分比，全表合计恰好 100 |

报告信封含 `generation`、`as_of`、`scope`、`service_line_count`、
`valid_certificate_total`、`labs`（代次表）与 `results`（每次询价一条，
各自携带 `inquiry_id`、`generation`、`rows`），以及 `reconciliation` 与
`batch_reconciliation`：逐行重算偏差，`max_abs_percent_point_error` 必须
≤ 1 个百分点、`within_tolerance=true`。

`--scope inquiry` 时改用与在线检索一致的覆盖规则（方法/量纲换算/量程包含/
到期/不确定度/交期）逐询价统计；默认 `inventory` 为代次全部有效证书口径，
整批 2000 次询价共享同一张代次表。

HTTP：`POST /v1/replay`，请求体 `{"inquiries": [...], "generation": optional,
"scope": "inventory", "as_of": "YYYY-MM-DD"}`，需要 viewer 及以上令牌。

## 代次切换与不丢数据

- 一次复盘在开始时钉住一个不可变 `Snapshot`（`GenerationStore.pin` 或
  `releases.checked_snapshot`），整批只使用该代次；运行中发布新证书、移动
  `live` 指针都不会改变本批数据。
- `--out` 与归档产物都走「同目录临时文件 + `os.replace`」原子替换，读者
  永远看不到半份报告。
- `--out-dir` 下每个代次独立产物 `replay-generation-<g>.json`，并更新
  `index.json` 与 `current.json`（均原子写）。旧代次任务晚于新代次切换
  完成时，其产物与索引条目完整保留，但不会把 `current.json` 回拨到旧代次。
- `app.replay.ReplayCoordinator` / `GenerationStore` 提供线程内的注册表、
  原子指针切换与并发作业编排；`tests/test_coverage_replay.py` 用线程栅栏
  覆盖「旧代次处理中发布新代次」场景。

## 规模与性能

`scripts/generate_replay_scenario.py` 生成 5000 服务线（当前代次 4800 有效、
东岸 1200 恰占 25%）+ 2000 询价 + 旧代次与错误汇总对照；
`scripts/scale_check.py` 以子进程运行 CLI 并校验 SLA 与 oracle：

```sh
python3 scripts/generate_replay_scenario.py --dir /tmp/replay-scale
python3 scripts/scale_check.py --dir /tmp/replay-scale --mode both
```

本机（容器内）实测 JSON/JSONL 两种模式整批墙钟约 0.2–0.5 秒（限 60 秒），
子进程峰值 RSS 约 46–56 MiB（限 240 MiB），逐行对账偏差为 0。
`pytest tests/test_coverage_replay.py` 内含同样的 5000×2000 规模门禁。
