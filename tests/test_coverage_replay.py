"""覆盖份额复盘（app.coverage / app.replay）的业务、CLI、并发切换与规模测试。"""

import importlib.util
import json
import os
import resource
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import date
from pathlib import Path

from app import coverage, replay
from app.access import Actor
from app.domain.contracts import QUERY
from app.http_api import create_server
from tests.support import CatalogCase, VIEWER

WORKSPACE = Path(__file__).resolve().parent.parent
SCRIPTS_GENERATOR = WORKSPACE / "scripts" / "generate_replay_scenario.py"

VIEW_TOKEN = "replay-viewer-token-local-0001"
PUBLISH_TOKEN = "replay-publisher-token-local-002"


def load_generator():
    spec = importlib.util.spec_from_file_location("replay_scenario_generator", SCRIPTS_GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cert(lab, name=None, **overrides):
    row = {
        "id": overrides.pop("id", f"SL-{lab}-{len(overrides)}"),
        "lab": lab,
        "lab_name": name or lab,
        "ticket": f"MC-{lab}",
        "method": "pressure",
        "bands": [[0, 20]],
        "unit": "kPa",
        "until": "2027-12-31",
        "paused": False,
        "withdrawn": False,
    }
    row.update(overrides)
    return row


class CoverageEngineTests(unittest.TestCase):
    def setUp(self):
        self.as_of = date(2026, 12, 9)
        # 有效条数：北 3、东 2、西 2、南 1，合计 8；东岸恰为 25%。
        self.records = (
            [cert("north", "北岸", id="N1"), cert("north", "北岸", id="N2"),
             cert("north", "北岸", id="N3")]
            + [cert("east", "东岸", id="E1"), cert("east", "东岸", id="E2")]
            + [cert("west", "西岸", id="W1"), cert("west", "西岸", id="W2")]
            + [cert("south", "南岸", id="S1")]
        )

    def test_east_is_quarter_with_rank_and_reconciled_share(self):
        snapshot = coverage.build_snapshot(2, self.records, self.as_of)
        report = coverage.build_report_from_snapshot(snapshot, [{"id": "Q1"}], "inventory")
        rows = {row["lab"]: row for row in report["labs"]}
        east = rows["east"]
        self.assertEqual(east["name"], "东岸")
        self.assertEqual(east["valid_count"], 2)
        self.assertEqual(east["coverage_share"], 0.25)
        self.assertEqual(east["share_percent"], 25.0)
        # 北 3 第 1；东/西各 2 并列第 2；南 1 第 4（竞赛排名）。
        self.assertEqual(rows["north"]["rank"], 1)
        self.assertEqual(east["rank"], 2)
        self.assertEqual(rows["west"]["rank"], 2)
        self.assertEqual(rows["south"]["rank"], 4)
        recon = report["reconciliation"]
        self.assertTrue(recon["within_tolerance"])
        self.assertLessEqual(recon["max_abs_percent_point_error"], 1.0)
        self.assertEqual(recon["sum_coverage_share"], 1.0)
        self.assertEqual(sum(row["share_percent_integer"] for row in report["labs"]), 100)
        # 每行份额都能由计数重新对上。
        for row in report["labs"]:
            self.assertAlmostEqual(row["coverage_share"], row["valid_count"] / 8, delta=1e-6)
        # 每次询价都带同一代次表。
        self.assertEqual(len(report["results"]), 1)
        self.assertEqual(report["results"][0]["generation"], 2)
        self.assertIs(report["results"][0]["rows"], report["labs"])

    def test_buggy_ninety_percent_summary_is_not_reproduced(self):
        # 旧汇总声称东岸 90%；引擎只认真实证书计数，东岸必须是 25%。
        snapshot = coverage.build_snapshot(2, self.records, self.as_of)
        rows = coverage.compute_share_rows(snapshot.lab_counts(),
                                           {c.lab: c.name for c in snapshot.certs})
        east = next(row for row in rows if row["lab"] == "east")
        self.assertNotAlmostEqual(east["coverage_share"], 0.9, delta=0.01)
        self.assertAlmostEqual(east["coverage_share"], 0.25, delta=0.001)

    def test_invalid_certificates_are_excluded(self):
        records = self.records + [
            cert("east", "东岸", id="E-PAUSED", paused=True),
            cert("east", "东岸", id="E-EXPIRED", until="2026-06-30"),
            cert("east", "东岸", id="E-WD", withdrawn=True),
            cert("east", "东岸", id="E-BADBANDS", bands=[]),
            cert("east", "东岸", id="E-BADDATE", until="not-a-date"),
            cert("east", "东岸", id="E-STATUS", status="paused"),
        ]
        snapshot = coverage.build_snapshot(2, records, self.as_of)
        reasons = {c.id: c.reason for c in snapshot.certs if not c.valid}
        self.assertEqual(set(reasons), {"E-PAUSED", "E-EXPIRED", "E-WD", "E-BADBANDS",
                                       "E-BADDATE", "E-STATUS"})
        self.assertEqual(len(snapshot.valid_certs), 8)
        counts = snapshot.lab_counts()
        self.assertEqual(counts["east"], 2)

    def test_alias_fields_and_builtin_lab_names(self):
        records = [
            {"id": "V1", "supplier": "east", "supplier_name": "东岸银行实验室",
             "ticket": "T1", "method": "pressure", "bands": [[0, 5]], "unit": "kPa",
             "until": "2027-01-01"},
            {"id": "V2", "实验室编号": "north", "实验室名称": "北岸所",
             "ticket": "T2", "method": "pressure", "bands": [[0, 5]], "unit": "kPa",
             "until": "2027-01-01"},
            {"id": "V3", "lab": "east", "ticket": "T3", "method": "force",
             "bands": [[0, 10]], "unit": "kN", "until": "2027-01-01"},
        ]
        snapshot = coverage.build_snapshot(1, records, self.as_of)
        cert_names = {c.id: c.name for c in snapshot.certs}
        self.assertEqual(cert_names["V1"], "东岸银行实验室")
        self.assertEqual(cert_names["V2"], "北岸所")
        self.assertEqual(cert_names["V3"], "东岸实验室")  # 无名称字段时用内置映射
        # 内置代码在没有名称字段时映射为中文名。
        self.assertEqual(coverage.lab_identity({"lab": "mb-east"}),
                         ("mb-east", "东岸实验室"))
        self.assertEqual(coverage.lab_identity({"lab": "east"}), ("east", "东岸实验室"))
        # 数据直接给中文名时原样使用。
        self.assertEqual(coverage.lab_identity({"lab": "东岸"}), ("东岸", "东岸"))

    def test_largest_remainder_integer_percents_sum_to_hundred(self):
        alloc = coverage.largest_remainder_percentages([1, 1, 1], 3)
        self.assertEqual(sum(alloc), 100)
        self.assertEqual(sorted(alloc), [33, 33, 34])
        for count, pct in zip([1, 1, 1], alloc):
            self.assertLessEqual(abs(pct - 100 * count / 3), 1.0)

    def test_inquiry_scope_counts_only_covering_certs(self):
        records = [
            cert("east", "东岸", id="E-RANGE", bands=[[0, 10], [8, 25]], unit="kPa"),
            cert("north", "北岸", id="N-RANGE", bands=[[0, 40000]], unit="Pa"),
        ]
        snapshot = coverage.build_snapshot(2, records, self.as_of)
        # 询价 0–30 kPa：东岸合并区间 [0,25] 不覆盖；北岸 40000 Pa = 40 kPa 覆盖。
        inquiry = {"id": "Q-RANGE", "method": "pressure", "low": 0, "high": 30,
                   "unit": "kPa", "due": "2027-03-01"}
        rows = coverage.table_for_inquiry(snapshot, inquiry, "inquiry")
        by_lab = {row["lab"]: row for row in rows}
        self.assertEqual(by_lab["north"]["valid_count"], 1)
        self.assertEqual(by_lab["east"]["valid_count"], 0)
        self.assertEqual(by_lab["north"]["rank"], 1)

    def test_report_batch_reconciliation_over_every_inquiry_row(self):
        snapshot = coverage.build_snapshot(2, self.records, self.as_of)
        inquiries = [{"id": f"Q-{i}", "method": "pressure"} for i in range(5)]
        report = coverage.build_report_from_snapshot(snapshot, inquiries, "inventory")
        batch = report["batch_reconciliation"]
        self.assertEqual(batch["inquiry_results"], 5)
        self.assertEqual(batch["row_checks"], 5 * 4)
        self.assertTrue(batch["within_tolerance"])
        self.assertLessEqual(batch["max_abs_percent_point_error"], 1.0)


class ReplayCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="replay-cli-")
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "catalog.sqlite3"

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args, stdin=None):
        return subprocess.run(
            [sys.executable, "-m", "app", "--db", str(self.db), "replay", *args],
            cwd=WORKSPACE, input=stdin, capture_output=True, text=True, timeout=60)

    def write_dataset(self):
        dataset = {
            "schema": "test/v1", "as_of": "2026-12-09", "active_generation": 7,
            "service_lines": [
                cert("east", "东岸", id="E1"), cert("east", "东岸", id="E2"),
                cert("north", "北岸", id="N1"), cert("west", "西岸", id="W1"),
            ],
            "inquiries": [{"id": "Q1", "method": "pressure", "low": 0, "high": 20,
                           "unit": "kPa", "due": "2027-03-01"}],
        }
        path = self.dir / "dataset.json"
        path.write_text(json.dumps(dataset, ensure_ascii=False), encoding="utf-8")
        return path

    def test_cli_json_file_output_and_summary(self):
        path = self.write_dataset()
        out = self.dir / "report.json"
        proc = self.run_cli(str(path), "--generation", "7", "--out", str(out),
                            "--out-dir", str(self.dir / "archive"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        summary = json.loads(proc.stdout)
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["generation"], 7)
        self.assertEqual(summary["valid_certificate_total"], 4)
        east = next(lab for lab in summary["labs"] if lab["lab"] == "east")
        self.assertEqual(east["valid_count"], 2)
        self.assertAlmostEqual(east["coverage_share"], 0.5, delta=1e-6)
        report = json.loads(out.read_text("utf-8"))
        self.assertEqual(report["results"][0]["inquiry_id"], "Q1")
        self.assertTrue((self.dir / "archive" / "current.json").exists())
        current = json.loads((self.dir / "archive" / "current.json").read_text())
        self.assertEqual(current["generation"], 7)
        # 原子写不留临时文件。
        self.assertEqual(list(self.dir.glob("*.tmp")), [])

    def test_cli_stdout_emits_full_report(self):
        path = self.write_dataset()
        proc = self.run_cli(str(path))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["generation"], 7)
        self.assertEqual(len(report["results"]), 1)

    def test_cli_jsonl_with_separate_inquiries_file(self):
        lines = self.dir / "lines.jsonl"
        lines.write_text("\n".join(json.dumps(cert(lab, name, id=f"{lab}-{i}"), ensure_ascii=False)
                                   for i, (lab, name) in enumerate([("east", "东岸"), ("east", "东岸"),
                                                                   ("north", "北岸")])) + "\n",
                         encoding="utf-8")
        inquiries = self.dir / "inq.jsonl"
        inquiries.write_text(json.dumps({"id": "Q9", "method": "pressure"}) + "\n", encoding="utf-8")
        out = self.dir / "report.jsonl"
        proc = self.run_cli(str(lines), "--inquiries", str(inquiries),
                            "--as-of", "2026-12-09", "--out", str(out))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = [json.loads(line) for line in out.read_text("utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        by_lab = {row["lab"]: row for row in rows[0]["rows"]}
        self.assertEqual(by_lab["east"]["valid_count"], 2)
        self.assertEqual(by_lab["north"]["valid_count"], 1)

    def test_cli_bad_input_returns_structured_error(self):
        bad = self.dir / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        proc = self.run_cli(str(bad))
        self.assertEqual(proc.returncode, 2)
        error = json.loads(proc.stderr)
        self.assertIn("error", error)


class AtomicGenerationSwitchTests(unittest.TestCase):
    def test_running_old_generation_keeps_its_snapshot_and_artifact(self):
        old_records = [cert("east", "东岸", id=f"OE{i}") for i in range(2)] + \
                      [cert("north", "北岸", id=f"ON{i}") for i in range(8)] + \
                      [cert("west", "西岸", id=f"OW{i}") for i in range(6)] + \
                      [cert("south", "南岸", id=f"OS{i}") for i in range(4)]
        new_records = [cert("east", "东岸", id=f"NE{i}") for i in range(1200)] + \
                      [cert("north", "北岸", id=f"NN{i}") for i in range(1440)] + \
                      [cert("west", "西岸", id=f"NW{i}") for i in range(1200)] + \
                      [cert("south", "南岸", id=f"NS{i}") for i in range(960)]
        old_snap = coverage.build_snapshot(1, old_records, date(2026, 12, 9))
        new_snap = coverage.build_snapshot(2, new_records, date(2026, 12, 9))

        tmp = tempfile.TemporaryDirectory(prefix="replay-atomic-")
        self.addCleanup(tmp.cleanup)
        out_dir = Path(tmp.name) / "archive"
        store = replay.GenerationStore()
        store.register(old_snap, activate=True)
        store.register(new_snap, activate=False)
        coordinator = replay.ReplayCoordinator(out_dir, store)

        inquiries = [{"id": f"Q-{i}"} for i in range(20)]
        started = threading.Event()
        release_old = threading.Event()

        def slow_progress(index, total, generation):
            if index == 1:
                started.set()
                self.assertTrue(release_old.wait(5), "旧代次任务阻塞超时")

        old_thread = threading.Thread(
            target=coordinator.run_generation, args=(1, inquiries),
            kwargs={"progress": slow_progress}, daemon=True)
        old_thread.start()
        self.assertTrue(started.wait(5), "旧代次复盘未进入处理")

        # 新证书发布：活跃指针一次性切到代次 2，并立即完成新代次复盘。
        store.switch(2)
        new_artifact = coordinator.run_generation(2, inquiries)
        current = json.loads((out_dir / "current.json").read_text("utf-8"))
        self.assertEqual(current["generation"], 2)
        new_report = json.loads(new_artifact.read_text("utf-8"))
        east_new = next(r for r in new_report["labs"] if r["lab"] == "east")
        self.assertEqual(east_new["valid_count"], 1200)
        self.assertAlmostEqual(east_new["coverage_share"], 0.25, delta=1e-6)

        # 放行旧代次任务并等待其完成。
        release_old.set()
        old_thread.join(5)
        self.assertFalse(old_thread.is_alive(), "旧代次复盘线程未结束")

        # 旧代次产物完整保留、数据仍是旧分布，且没有回拨 current 指针。
        old_artifact = out_dir / "replay-generation-1.json"
        self.assertTrue(old_artifact.exists(), "旧代次产物丢失")
        old_report = json.loads(old_artifact.read_text("utf-8"))
        self.assertEqual(old_report["generation"], 1)
        self.assertEqual(len(old_report["results"]), 20)
        self.assertTrue(all(result["generation"] == 1 for result in old_report["results"]))
        east_old = next(r for r in old_report["labs"] if r["lab"] == "east")
        self.assertEqual(east_old["valid_count"], 2)
        self.assertAlmostEqual(east_old["coverage_share"], 0.1, delta=1e-6)
        current_after = json.loads((out_dir / "current.json").read_text("utf-8"))
        self.assertEqual(current_after["generation"], 2, "旧代次完成后不应回拨 current")
        index = json.loads((out_dir / "index.json").read_text("utf-8"))
        self.assertEqual(set(index["generations"]), {"1", "2"})

    def test_atomic_write_replaces_file_and_keeps_content_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            replay.atomic_write_json(path, {"a": 1})
            self.assertEqual(json.loads(path.read_text()), {"a": 1})
            replay.atomic_write_json(path, {"a": 2, "b": [1, 2, 3]})
            self.assertEqual(json.loads(path.read_text()), {"a": 2, "b": [1, 2, 3]})
            self.assertEqual(list(Path(tmp).glob(".*.tmp")), [])


class CatalogReplayTests(CatalogCase):
    def test_service_replay_uses_pinned_published_generation(self):
        generation = self.seed()
        report = self.catalog.replay(VIEWER, {"inquiries": [QUERY], "as_of": "2026-12-09"})
        self.assertEqual(report["generation"], generation)
        self.assertEqual(report["inquiry_count"], 1)
        by_lab = {row["lab"]: row for row in report["labs"]}
        # 种子快照：east 两张（MB-East、MB-Weigh），north、west 各一张，共 4 张有效。
        self.assertEqual(by_lab["east"]["valid_count"], 2)
        self.assertEqual(by_lab["north"]["valid_count"], 1)
        self.assertEqual(by_lab["west"]["valid_count"], 1)
        self.assertAlmostEqual(by_lab["east"]["coverage_share"], 0.5, delta=1e-6)
        self.assertTrue(report["batch_reconciliation"]["within_tolerance"])

    def test_new_release_switches_whole_replay_and_old_snapshot_remains(self):
        first = self.seed()
        # 撤回 MB-Weigh（east 的 force 证书）并发布新代次。
        self.edit("ingest", {"events": [
            {"id": "MB-Weigh", "sequence": 2, "withdrawn": True}]}, "withdraw-weigh")
        second = self.edit("publish", {"expected_generation": first, "revision": 1},
                           "publish-after-withdraw")["generation"]
        self.assertNotEqual(first, second)
        current_report = self.catalog.replay(VIEWER, {"inquiries": [QUERY], "as_of": "2026-12-09"})
        self.assertEqual(current_report["generation"], second)
        east_now = next(r for r in current_report["labs"] if r["lab"] == "east")
        self.assertEqual(east_now["valid_count"], 1)  # MB-Weigh 已撤回
        old_report = self.catalog.replay(VIEWER, {"inquiries": [QUERY], "as_of": "2026-12-09",
                                                   "generation": first})
        self.assertEqual(old_report["generation"], first)
        east_old = next(r for r in old_report["labs"] if r["lab"] == "east")
        self.assertEqual(east_old["valid_count"], 2)  # 历史代次快照不可变、不丢数据

    def test_http_replay_route_and_auth(self):
        import http.client
        self.seed()
        tokens = {VIEW_TOKEN: VIEWER, PUBLISH_TOKEN: Actor("replay-publisher", "publisher")}
        server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02},
                                 daemon=True)
        thread.start()

        def close_server():
            server.shutdown()
            server.server_close()
            thread.join(2)

        self.addCleanup(close_server)
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            body = json.dumps({"inquiries": [QUERY], "as_of": "2026-12-09"})
            conn.request("POST", "/v1/replay", body=body,
                         headers={"Content-Type": "application/json",
                                  "Authorization": f"Bearer {VIEW_TOKEN}"})
            response = conn.getresponse()
            payload = json.loads(response.read())
            self.assertEqual(response.status, 200)
            self.assertEqual(payload["schema"], replay.SCHEMA)
            self.assertEqual(payload["inquiry_count"], 1)
            conn.request("POST", "/v1/replay", body=body,
                         headers={"Content-Type": "application/json"})
            unauthorized = conn.getresponse()
            self.assertEqual(unauthorized.status, 401)
            unauthorized.read()
        finally:
            conn.close()


class ScaleSlaTests(unittest.TestCase):
    """5000 服务线 × 2000 询价的整批复盘 SLA（60s / 240MiB / 1pp）。"""

    def test_full_scale_batch_meets_sla_and_oracle(self):
        generator = load_generator()
        with tempfile.TemporaryDirectory(prefix="replay-scale-test-") as tmp:
            data_dir = Path(tmp) / "scenario"
            info = generator.generate(data_dir)
            oracle = info["oracle"]
            db = Path(tmp) / "cli.sqlite3"
            report_path = data_dir / "report.json"
            started = time.perf_counter()
            proc = subprocess.run(
                [sys.executable, "-m", "app", "--db", str(db), "replay",
                 str(data_dir / "dataset.json"), "--generation", "2",
                 "--out", str(report_path)],
                cwd=WORKSPACE, capture_output=True, text=True, timeout=90)
            elapsed = time.perf_counter() - started
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rss_mib = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0
            self.assertLess(elapsed, 60.0, f"整批复盘耗时 {elapsed:.1f}s 超过 60s")
            self.assertLess(rss_mib, 240.0, f"子进程峰值内存 {rss_mib:.1f}MiB 超过 240MiB")

            report = json.loads(report_path.read_text("utf-8"))
            expected = {row["lab"]: row for row in oracle["expected_generations"]["2"]["labs"]}
            actual = {row["lab"]: row for row in report["labs"]}
            self.assertEqual(report["inquiry_count"], 2000)
            self.assertEqual(report["valid_certificate_total"], 4800)
            for lab, exp in expected.items():
                self.assertEqual(actual[lab]["valid_count"], exp["valid_count"])
                self.assertEqual(actual[lab]["rank"], exp["rank"])
                self.assertLessEqual(abs(actual[lab]["coverage_share"] - exp["coverage_share"]) * 100,
                                     1.0)
            east = actual["east"]
            self.assertEqual(east["valid_count"], 1200)
            self.assertAlmostEqual(east["coverage_share"], 0.25, delta=1e-9)
            self.assertTrue(report["batch_reconciliation"]["within_tolerance"])
            self.assertEqual(report["batch_reconciliation"]["row_checks"], 8000)
            # 记录实测值，便于 CI 输出。
            print(f"\n[scale] elapsed={elapsed:.3f}s rss_peak={rss_mib:.1f}MiB "
                  f"compute={report['metrics']['elapsed_seconds']}s")


if __name__ == "__main__":
    unittest.main()
