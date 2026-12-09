#!/usr/bin/env python3
"""生成「月底供应商覆盖份额复盘」规模场景。

场景口径（与任务描述对齐）：

* 当前发布代次 = 2，复盘基准日 = 2026-12-09。
* 5000 条服务线：4800 条有效 + 200 条失效（暂停/到期/撤回/结构损坏各一批）。
* 东岸（east）有效证书 1200 条，占全部有效证书 4800 条的恰好 25%；
  北岸 1440（30%）、西岸 1200（25%）、南岸 960（20%）。
* 另有旧代次 1（2000 条，分布完全不同），用于验证整批一次性代次切换与
  旧代次产物不丢失。
* 2000 条询价。
* ``oracle.json`` 同时记录错误的月底汇总（东岸 90%，来自曝光/首条命中偏置）
  与正确的代次有效证书分布，供复盘结果对账。

用法：

    python3 -I scripts/generate_replay_scenario.py --dir /tmp/replay-scale
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

AS_OF = "2026-12-09"
ACTIVE_GENERATION = 2

# 代次 2（当前代次）的真实有效分布：东岸恰好四分之一。
CURRENT_LABS = [
    {"lab": "east", "name": "东岸", "valid": 1200, "invalid": 50},
    {"lab": "north", "name": "北岸", "valid": 1440, "invalid": 50},
    {"lab": "west", "name": "西岸", "valid": 1200, "invalid": 50},
    {"lab": "south", "name": "南岸", "valid": 960, "invalid": 50},
]

# 代次 1（旧代次）：分布与当前代次明显不同，用于切换隔离断言。
OLD_LABS = [
    {"lab": "east", "name": "东岸", "valid": 200, "invalid": 0},
    {"lab": "north", "name": "北岸", "valid": 800, "invalid": 0},
    {"lab": "west", "name": "西岸", "valid": 600, "invalid": 0},
    {"lab": "south", "name": "南岸", "valid": 400, "invalid": 0},
]

METHODS = ["pressure", "force"]
PRESSURE_UNITS = [("kPa", [[0, 8], [8, 25]]), ("Pa", [[0, 40000]]),
                  ("MPa", [[0, 1]]), ("kPa", [[0, 10], [12, 35]])]
FORCE_UNITS = [("kN", [[0, 10]]), ("N", [[0, 10000]])]
MODELS = ["DG20", "MANOMETER", "SPRING", "PRESS-9", "FORCE-X"]


def _cert(index: int, lab: dict, generation: int, invalid_kind: str | None,
          rng: random.Random) -> dict:
    method = METHODS[index % 2]
    if method == "pressure":
        unit, bands = rng.choice(PRESSURE_UNITS)
    else:
        unit, bands = rng.choice(FORCE_UNITS)
    cert = {
        "id": f"SL-G{generation}-{index:05d}",
        "generation": generation,
        "lab": lab["lab"],
        "lab_name": lab["name"],
        "ticket": f"MC-{generation}{index:05d}",
        "catalog": [rng.choice(MODELS).lower()],
        "method": method,
        "bands": [list(band) for band in bands],
        "unit": unit,
        "until": "2027-12-31",
        "lead_days": rng.randint(1, 20),
        "uncertainty": rng.randint(10, 80),
        "paused": False,
        "withdrawn": False,
    }
    if invalid_kind == "paused":
        cert["paused"] = True
    elif invalid_kind == "expired":
        cert["until"] = "2026-06-30"
    elif invalid_kind == "withdrawn":
        cert["withdrawn"] = True
    elif invalid_kind == "malformed":
        cert["bands"] = []
    elif invalid_kind == "bad_date":
        cert["until"] = "not-a-date"
    return cert


def _lab_table(labs: list[dict], total_valid: int) -> list[dict]:
    rows = []
    ordered = sorted(labs, key=lambda item: (-item["valid"], item["name"]))
    previous = None
    rank = 0
    for position, lab in enumerate(ordered):
        if previous is None or lab["valid"] != previous:
            rank = position + 1
            previous = lab["valid"]
        rows.append({
            "rank": rank,
            "lab": lab["lab"],
            "name": lab["name"],
            "valid_count": lab["valid"],
            "coverage_share": round(lab["valid"] / total_valid, 6),
            "share_percent": round(100.0 * lab["valid"] / total_valid, 2),
        })
    return rows


def generate(out_dir: str | Path, *, lines: int = 5000, inquiries: int = 2000,
              seed: int = 20261209) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)

    # ---- 当前代次服务线（按 labs 配额精确构造，保证东岸 = 25%）----
    current_lines: list[dict] = []
    index = 0
    invalid_cycle = ["paused", "expired", "withdrawn", "malformed"]
    for lab in CURRENT_LABS:
        for _ in range(lab["valid"]):
            index += 1
            current_lines.append(_cert(index, lab, ACTIVE_GENERATION, None, rng))
        for k in range(lab["invalid"]):
            index += 1
            kind = invalid_cycle[k % len(invalid_cycle)]
            current_lines.append(_cert(index, lab, ACTIVE_GENERATION, kind, rng))
    if lines != len(current_lines):
        # 调用方改规模时按比例补足/截断仍保持东岸比例（默认参数即 5000）。
        current_lines = current_lines[:lines] if lines < len(current_lines) else current_lines + [
            _cert(len(current_lines) + i + 1, CURRENT_LABS[i % 4], ACTIVE_GENERATION, None, rng)
            for i in range(lines - len(current_lines))]

    # ---- 旧代次服务线 ----
    old_lines: list[dict] = []
    old_index = 0
    for lab in OLD_LABS:
        for _ in range(lab["valid"]):
            old_index += 1
            old_lines.append(_cert(old_index, lab, 1, None, rng))

    # ---- 询价 ----
    inquiry_lines: list[dict] = []
    for i in range(inquiries):
        method = METHODS[i % 2]
        if method == "pressure":
            unit = rng.choice(["kPa", "Pa", "MPa"])
            if unit == "kPa":
                low, high = rng.choice([(0, 20), (0, 8), (11, 35), (0, 60)])
            elif unit == "Pa":
                low, high = rng.choice([(0, 40000), (11000, 35000), (0, 10000)])
            else:
                low, high = rng.choice([(0, 1), (0, 0.5)])
        else:
            unit = rng.choice(["kN", "N"])
            low, high = (0, 10) if unit == "kN" else (0, 10000)
        inquiry_lines.append({
            "id": f"Q-{i + 1:06d}",
            "method": method,
            "model": rng.choice(MODELS),
            "low": low,
            "high": high,
            "unit": unit,
            "due": rng.choice(["2027-03-01", "2027-06-30", "2027-12-31", "2028-01-01"]),
            "max_uncertainty": rng.randint(20, 100),
            "max_days": rng.randint(5, 30),
        })

    def write_jsonl(name: str, rows: list[dict]) -> Path:
        path = out / name
        with path.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        return path

    lines_path = write_jsonl("service-lines.jsonl", current_lines + old_lines)
    inquiries_path = write_jsonl("inquiries.jsonl", inquiry_lines)
    old_only_path = write_jsonl("old-service-lines.jsonl", old_lines)

    # 合一数据集（只含当前代次 + 全部询价 + 元信息 + 错误汇总对照）。
    current_valid_total = sum(lab["valid"] for lab in CURRENT_LABS)
    oracle = {
        "as_of": AS_OF,
        "active_generation": ACTIVE_GENERATION,
        "scale": {"service_lines": len(current_lines), "inquiries": len(inquiry_lines)},
        "expected_generations": {
            str(ACTIVE_GENERATION): {
                "total_lines": len(current_lines),
                "total_valid": current_valid_total,
                "labs": _lab_table(CURRENT_LABS, current_valid_total),
            },
            "1": {
                "total_lines": len(old_lines),
                "total_valid": sum(lab["valid"] for lab in OLD_LABS),
                "labs": _lab_table(OLD_LABS, sum(lab["valid"] for lab in OLD_LABS)),
            },
        },
        # 旧的月底汇总口径：按询价首条命中/曝光加权，东岸虚高到九成。
        "buggy_month_end_summary": [
            {"rank": 1, "lab": "east", "name": "东岸", "coverage_share": 0.90,
             "metric": "top1_hit_weighted", "note": "偏置口径：东岸在演示询价中常为首条结果"},
            {"rank": 2, "lab": "north", "name": "北岸", "coverage_share": 0.05},
            {"rank": 3, "lab": "west", "name": "西岸", "coverage_share": 0.03},
            {"rank": 4, "lab": "south", "name": "南岸", "coverage_share": 0.02},
        ],
    }
    dataset = {
        "schema": "hengwan.replay-scenario/v1",
        "as_of": AS_OF,
        "active_generation": ACTIVE_GENERATION,
        "service_lines": current_lines,
        "inquiries": inquiry_lines,
        "oracle": oracle,
        "buggy_month_end_summary": oracle["buggy_month_end_summary"],
    }
    dataset_path = out / "dataset.json"
    dataset_path.write_text(json.dumps(dataset, ensure_ascii=False, separators=(",", ":")),
                            encoding="utf-8")
    (out / "oracle.json").write_text(json.dumps(oracle, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
    return {"dir": str(out), "dataset": str(dataset_path), "lines_jsonl": str(lines_path),
            "inquiries_jsonl": str(inquiries_path), "old_lines_jsonl": str(old_only_path),
            "oracle": oracle}


def main() -> int:
    parser = argparse.ArgumentParser(description="生成覆盖份额复盘规模场景数据")
    parser.add_argument("--dir", default="/tmp/replay-scale", help="输出目录（会被创建）")
    parser.add_argument("--lines", type=int, default=5000)
    parser.add_argument("--inquiries", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=20261209)
    args = parser.parse_args()
    info = generate(args.dir, lines=args.lines, inquiries=args.inquiries, seed=args.seed)
    print(json.dumps({k: v for k, v in info.items() if k != "oracle"},
                     ensure_ascii=False, indent=2))
    east = info["oracle"]["expected_generations"]["2"]["labs"]
    print("代次2 期望表：", [(row["name"], row["valid_count"], row["coverage_share"], row["rank"])
                            for row in east])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
