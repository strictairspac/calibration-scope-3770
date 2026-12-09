# 衡湾检测站·量具证书覆盖检索

衡湾的区域量具服务台受理跨城市计量复校，依据量程端点、证书有效日期和预计交期选实验室。证书范围与临时停单统一进入询价候选生成。

交接结果为带有效证书、统一量纲覆盖余量和交期核验的送校实验室清单。

## 本地运行

使用 Python 3.11.2。应用只依赖标准库，SQLite 以 WAL 模式保存状态。
在新数据文件上运行演示。命令接受 JSON 文件，也可使用 `-` 从标准输入读取。

```sh
export CATALOG_DB=data/example.sqlite3
python3 -m app seed
python3 -m app demo
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m app --actor demo-viewer --role viewer search examples/after-query.json
python3 -m app deltas --limit 4
python3 -m unittest
```

### 月底覆盖份额整批复盘

按发布代次重放全部询价，逐实验室输出名称、有效证书条数、覆盖份额与排名，
份额由代次内有效证书计数直接决定并逐行对账（整批偏差 ≤ 1 个百分点）：

```sh
# 生成 5000 服务线 × 2000 询价的标准场景（东岸真实占比 25%，旧汇总误报 90%）
python3 -I scripts/generate_replay_scenario.py --dir /tmp/replay-scale
# 整批复盘并写出原子报告与按代次归档指针
python3 -m app replay /tmp/replay-scale/dataset.json --generation 2 \
    --out /tmp/replay-scale/report.json --out-dir /tmp/replay-scale/archive
# SLA 与 oracle 自动校验（60s / 240MiB / 1pp）
python3 scripts/scale_check.py --dir /tmp/replay-scale --mode both
```

支持 JSON/JSONL 数据集、中英文与常见字段别名，以及 `--from-db` 直接读取
SQLite 已发布代次快照；详见 [覆盖份额复盘](docs/replay.md)。

正常样例首条结果为 `MB-East`。异常样例命令报告结构化输入错误。
可在已配置 pytest 的测试环境中运行 `pytest -q`。

## 业务流程

- 受理待校设备的项目和铭牌量程。
- 按规范量纲换算端点。
- 从设备目录、方法和历史实验室召回。
- 过滤证书覆盖空档和资质暂停。
- 签发临时资质暂停。
- 为采购输出剩余候选和交期。

## HTTP 服务

通过环境变量传入三枚不同、长度至少 24 位的 ASCII 令牌。
`viewer` 可查询和反馈，`editor` 可导入和预演，`publisher` 可发布、回滚和审计。
`CATALOG_DB` 指定本地 SQLite 文件。`CATALOG_PORT` 可覆盖 Compose 的宿主机端口。

```sh
export CATALOG_VIEWER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_EDITOR_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_PUBLISHER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
docker compose up --build -d
```

默认 Compose 端口为 19802，健康检查为 `/healthz`。本地可运行 `python3 -m app serve --seed`。
可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。

## 目录结构

```text
app/                  Python 应用入口、命令和 HTTP 服务
  access.py           三角色授权与请求身份
  cli*.py             JSON 子命令、输入解析和错误退出
  http_api.py         ThreadingHTTPServer 与请求并发上限
  protocol.py         版本化 HTTP 路由及 JSON 请求边界
  db.py / schema.py   SQLite WAL 初始化、事务和表约束
  inventory.py        有序输入、软撤回与草稿快照
  postings.py         版本化倒排词项及增量更新
  releases.py         发布代次、校验与回滚
  release_checks.py   样例预演及校验签名
  search.py           请求读取固定代次并分发给领域引擎
  coverage.py         代次有效证书口径、份额/排名/对账纯计算引擎
  replay.py           整批复盘加载、原子报告、代次钉住与切换协调
  mutations.py        在同一事务内执行领域操作和重新发布
  feedback.py        曝光与反馈登记
  journal.py         幂等回执和审计事件
  domain/            本业务查询、写入规则与演示数据
    contracts.py    项目约定、演示数据和可用操作
    engine.py       在线检索、推荐或答案选择
    workflow.py     业务变更校验及生成记录变更
    measurements.py  查询和写入共用的业务规则
tests/               unittest 业务规则、并发、发布与端到端测试
scripts/             复盘规模场景生成与 SLA 校验脚本
examples/            正常查询、异常查询和上线操作 JSON
docs/                HTTP 合约、发布运行说明与复盘口径
Dockerfile           固定到 Python 3.11.2 的基础镜像
compose.yaml         API 服务和 SQLite 命名卷
requirements.txt     空依赖清单
pyproject.toml       工程元数据和可选 pytest 发现配置
```
