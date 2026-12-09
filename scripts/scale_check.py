#!/usr/bin/env python3
"""端到端 SLA 校验：5000 服务线 × 2000 询价，复盘 ≤ 60s、峰值 ≤ 240MiB，
且每行份额与 oracle 的实际占比对得上（整批偏差 ≤ 1 个百分点）。

用法：

    python3 scripts/scale_check.py [--dir /tmp/replay-scale] [--mode json|jsonl]
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from generate_replay_scenario import generate  # noqa: E402

WORKSPACE = Path(__file__).resolve().parent.parent
LIMIT_SECONDS = 60.0
LIMIT_RSS_MIB = 240.0
TOLERANCE_PP = 1.0


def run_cli(mode: str, data_dir: Path, db_path: Path) -> tuple[float, int, subprocess.CompletedProcess]:
    report_path = data_dir / f"report-{mode}.json"
    if mode == "json":
        target = [sys.executable, "-m", "app", "--db", str(db_path), "replay",
                  str(data_dir / "dataset.json"), "--generation", "2",
                  "--out", str(report_path), "--out-dir", str(data_dir / "archive-json")]
    else:
        target = [sys.executable, "-m", "app", "--db", str(db_path), "replay",
                  str(data_dir / "service-lines.jsonl"),
                  "--inquiries", str(data_dir / "inquiries.jsonl"),
                  "--generation", "2", "--as-of", "2026-12-09",
                  "--out", str(report_path), "--out-dir", str(data_dir / "archive-jsonl")]
    started = time.perf_counter()
    proc = subprocess.run(target, cwd=WORKSPACE, capture_output=True, text=True, timeout=120)
    elapsed = time.perf_counter() - started
    if proc.returncode != 0:
        print(proc.stdout)
        print(proc.stderr, file=sys.stderr)
        raise SystemExit(f"CLI 失败（{mode}）：returncode={proc.returncode}")
    child_rss_kib = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return elapsed, child_rss_kib, proc, report_path


def validate(report_path: Path, oracle: dict) -> list[str]:
    report = json.loads(report_path.read_text("utf-8"))
    errors: list[str] = []
    expected = oracle["expected_generations"]["2"]
    exp_labs = {row["lab"]: row for row in expected["labs"]}

    if report["generation"] != 2:
        errors.append(f"报告代次应为 2，实际 {report['generation']}")
    if report["inquiry_count"] != 2000:
        errors.append(f"询价数应为 2000，实际 {report['inquiry_count']}")
    if report["valid_certificate_total"] != expected["total_valid"]:
        errors.append(f"有效证书总数应为 {expected['total_valid']}，实际 {report['valid_certificate_total']}")
    if len(report["results"]) != 2000:
        errors.append(f"结果询价数应为 2000，实际 {len(report['results'])}")

    actual_labs = {row["lab"]: row for row in report["labs"]}
    if set(actual_labs) != set(exp_labs):
        errors.append(f"实验室集合不一致：{set(actual_labs)} vs {set(exp_labs)}")

    max_pp = 0.0
    for lab, exp in exp_labs.items():
        row = actual_labs.get(lab)
        if row is None:
            continue
        if row["name"] != exp["name"]:
            errors.append(f"{lab} 名称应为 {exp['name']!r}，实际 {row['name']!r}")
        if row["valid_count"] != exp["valid_count"]:
            errors.append(f"{lab} 有效条数应为 {exp['valid_count']}，实际 {row['valid_count']}")
        if row["rank"] != exp["rank"]:
            errors.append(f"{lab} 排名应为 {exp['rank']}，实际 {row['rank']}")
        for key in ("coverage_share", "share"):
            diff_pp = abs(row[key] - exp["coverage_share"]) * 100
            max_pp = max(max_pp, diff_pp)
            if diff_pp > TOLERANCE_PP:
                errors.append(f"{lab} {key}={row[key]} 与实际占比 {exp['coverage_share']} 偏差 {diff_pp:.4f}pp")
        if abs(row["share_percent"] - exp["share_percent"]) > TOLERANCE_PP:
            errors.append(f"{lab} share_percent 超差")

    # 每条询价的每行都要对得上（整批偏差）。
    batch = report["batch_reconciliation"]
    if not batch["within_tolerance"]:
        errors.append(f"整批对账超差：{batch}")
    if batch["row_checks"] != 2000 * len(exp_labs):
        errors.append(f"整批行数应为 {2000 * len(exp_labs)}，实际 {batch['row_checks']}")
    if batch["max_abs_percent_point_error"] > TOLERANCE_PP:
        errors.append(f"整批最大百分点偏差 {batch['max_abs_percent_point_error']} 超过 1pp")

    # 东岸必须是 25%，而不是旧汇总的 90%。
    east = actual_labs.get("east")
    if east is None or abs(east["coverage_share"] - 0.25) > 0.01:
        errors.append(f"东岸真实占比应为 25%，实际 {east and east['coverage_share']}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", default="/tmp/replay-scale")
    parser.add_argument("--mode", choices=("json", "jsonl", "both"), default="both")
    args = parser.parse_args()

    data_dir = Path(args.dir)
    print(f"[1/3] 生成场景数据到 {data_dir} ...")
    info = generate(data_dir)
    oracle = info["oracle"]
    db_path = data_dir / "cli-check.sqlite3"

    modes = ("json", "jsonl") if args.mode == "both" else (args.mode,)
    all_ok = True
    for mode in modes:
        print(f"[2/3] 运行复盘 CLI（{mode} 模式，5000 线 × 2000 询价）...")
        elapsed, child_rss_kib, proc, report_path = run_cli(mode, data_dir, db_path)
        rss_mib = child_rss_kib / 1024.0
        summary = json.loads(proc.stdout) if proc.stdout.strip() else {}
        print(f"      耗时 {elapsed:.3f}s（限 {LIMIT_SECONDS:.0f}s）；"
              f"子进程峰值 RSS {rss_mib:.1f} MiB（限 {LIMIT_RSS_MIB:.0f} MiB）；"
              f"报告 {report_path}")
        print(f"      CLI 自报 metrics={summary.get('metrics')}")
        errors = validate(report_path, oracle)
        time_ok = elapsed <= LIMIT_SECONDS
        mem_ok = rss_mib <= LIMIT_RSS_MIB
        if errors:
            all_ok = False
            print("[3/3] 对账失败：")
            for error in errors:
                print("  -", error)
        else:
            print("[3/3] 对账通过：名称/条数/份额/排名逐行一致，整批偏差 ≤ 1pp，东岸 = 25%")
        if not time_ok:
            all_ok = False
            print(f"  ✗ 耗时超限：{elapsed:.2f}s > {LIMIT_SECONDS}s")
        if not mem_ok:
            all_ok = False
            print(f"  ✗ 内存超限：{rss_mib:.1f} MiB > {LIMIT_RSS_MIB} MiB")
        archive_current = data_dir / f"archive-{mode}" / "current.json"
        if archive_current.exists():
            current = json.loads(archive_current.read_text())
            print(f"      归档指针 current.json -> generation {current['generation']}")
            if current["generation"] != 2:
                all_ok = False
                print("  ✗ current 指针未切换到代次 2")
    print("RESULT:", "PASS" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
