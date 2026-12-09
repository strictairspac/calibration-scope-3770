import argparse
import os

from app.domain.contracts import PROFILE


def parser():
    root = argparse.ArgumentParser(prog="python3 -m app", description=PROFILE["summary"])
    root.add_argument("--db", default=os.environ.get("CATALOG_DB", "data/catalog.sqlite3"),
                      help="SQLite state file")
    root.add_argument("--actor", default="local-operator")
    root.add_argument("--role", choices=("editor", "publisher", "viewer"), default="publisher")
    commands = root.add_subparsers(dest="command", required=True)
    for name, help_text in {
        "seed": "Load the local sample data", "profile": "Print fields and operation names",
        "demo": "Run the sample catalog and query cases", "status": "Check database and active generation",
        "releases": "Inspect release and policy history",
    }.items():
        commands.add_parser(name, help=help_text)
    search = commands.add_parser("search", help="Run a query from JSON")
    search.add_argument("input")
    search.add_argument("--observe", action="store_true")
    preview = commands.add_parser("preview", help="Preview a staged policy on a draft snapshot")
    preview.add_argument("input")
    for name in ("ingest", "stage", "publish", "rollback", "operate"):
        edit = commands.add_parser(name, help="Apply a versioned JSON change")
        edit.add_argument("input")
        edit.add_argument("--key", required=True, help="Retry key, unique per actor")
    responses = commands.add_parser("feedback", help="Record feedback on a visible result")
    responses.add_argument("input")
    metrics = commands.add_parser("measurements", help="Read indicators for a released version")
    metrics.add_argument("generation", type=int)
    changes = commands.add_parser("deltas", help="Page through staged change metadata")
    changes.add_argument("--after", type=int, default=0)
    changes.add_argument("--ceiling", type=int)
    changes.add_argument("--limit", type=int, default=25)
    events = commands.add_parser("audit", help="Read the mutation trail")
    events.add_argument("--after", type=int, default=0)
    replay = commands.add_parser(
        "replay", aliases=["coverage", "coverage-share", "review", "share"],
        help="按发布代次整批复盘询价的实验室有效证书份额与排名")
    replay.add_argument("input", help="数据集 JSON/JSONL 文件（含服务线与询价），或 - 读标准输入")
    replay.add_argument("--inquiries", help="单独的询价文件（JSON 数组/对象或 JSONL），覆盖数据集中的询价")
    replay.add_argument("--from-db", action="store_true",
                        help="服务线取自 --db 指定 SQLite 的已发布代次快照，input 改为询价文件")
    replay.add_argument("--generation", type=int, default=None,
                        help="钉住的发布代次；缺省取数据集 active_generation 或数据库当前代次")
    replay.add_argument("--scope", choices=("inventory", "inquiry"), default="inventory",
                        help="inventory=代次全部有效证书口径（默认）；inquiry=逐询价覆盖口径")
    replay.add_argument("--as-of", default=None, help="复盘基准日 YYYY-MM-DD（默认取数据集声明或今天）")
    replay.add_argument("--out", default="-", help="报告输出路径，- 表示标准输出（默认）")
    replay.add_argument("--format", choices=("auto", "json", "jsonl"), default="auto",
                        help="auto 按 --out 后缀选择；jsonl 每行一条询价结果")
    replay.add_argument("--out-dir", default=None,
                        help="额外写入按代次归档产物、index.json 与 current.json 指针的目录")
    serve = commands.add_parser("serve", help="Start the standard-library HTTP service")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", default=8000, type=int)
    serve.add_argument("--seed", action="store_true")
    return root
