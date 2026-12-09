"""整批复盘：按发布代次钉住快照，流式产出每次询价的实验室份额报告。

三条硬保证：

1. **代次一次性切换**：一次复盘在开始时通过 ``GenerationStore.pin`` 取得一个
   不可变 ``Snapshot``，整批 2000 次询价都使用它；运行期间即使发布了新代次、
   活跃指针移动，本批数据也不会混入新旧两代。
2. **旧代次不丢份额**：每个代次的报告写到独立产物
   ``replay-generation-<g>.json``（临时文件 + ``os.replace`` 原子落盘），
   并登记 ``index.json``；旧代次任务晚于新代次切换完成时，其产物仍然完整保留，
   且不会回写 ``current.json`` 指针。
3. **资源可控**：服务线归一化为紧凑 ``Cert`` 元组；报告按询价逐条序列化，
   基准场景（5000 服务线 × 2000 询价）在纯标准库下秒级完成、内存远低于
   240 MiB。

CLI 入口：``python3 -m app replay DATASET [--inquiries FILE] [--out FILE] ...``
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from typing import Any, Iterable, Sequence

from app import coverage, releases as releases_mod
from app.coverage import build_report_from_snapshot, peak_rss_mib  # noqa: F401  re-export
from app.errors import BusinessError, Missing
from app.jsoncodec import dump

SCHEMA = coverage.SCHEMA

LINE_LIST_KEYS = ("service_lines", "certificates", "certificate_records", "service_line_records",
                  "lines", "records", "certs", "documents", "service_lines", "服务线", "证书", "证书列表")
INQUIRY_LIST_KEYS = ("inquiries", "queries", "requests", "inquiry_list", "items",
                     "询价", "询价列表", "询价记录")
GENERATION_LIST_KEYS = ("generations", "releases", "generation_snapshots", "代次", "代次列表")
ACTIVE_KEYS = ("active_generation", "current_generation", "activeGeneration", "currentGeneration",
               "active", "current", "generation", "generation_id", "当前代次", "活跃代次")

CERT_ONLY_KEYS = ("bands", "ticket", "cert_no", "certificate_no", "cert_number",
                  "valid_until", "expiry_date", "量程区间", "证书号")
INQUIRY_ONLY_KEYS = ("low", "high", "due", "due_date", "max_uncertainty", "max_days",
                     "下限", "上限", "期望日期")


# ---------------------------------------------------------------------------
# 资源与原子文件
# ---------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def atomic_write_bytes(path: str | Path, data: bytes, *, fsync: bool = True) -> Path:
    """同目录临时文件 + os.replace 的原子写，读者只会看到完整的旧/新文件。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    tmp = Path(tmp_name)
    try:
        # mkstemp 默认为 0600；产物通常需要被复盘流程外的读取方查看，放宽到 0644。
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        os.replace(tmp, target)
        if fsync:
            try:
                dir_fd = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return target


def atomic_write_json(path: str | Path, value: Any) -> Path:
    return atomic_write_bytes(path, dump(value).encode("utf-8") + b"\n")


# ---------------------------------------------------------------------------
# 数据集加载（兼容 JSON 对象 / JSON 数组 / JSONL 与多种字段命名）
# ---------------------------------------------------------------------------

@dataclass
class DatasetBundle:
    raw_by_generation: dict[int, list[dict[str, Any]]]
    inquiries: list[dict[str, Any]]
    active_generation: int | None
    as_of: date | None
    source: str = "<dataset>"
    notes: list[str] = field(default_factory=list)

    def generation_numbers(self) -> list[int]:
        return sorted(self.raw_by_generation)

    def snapshot(self, generation: int, as_of: date | str | None = None) -> coverage.Snapshot:
        if generation not in self.raw_by_generation:
            raise BusinessError(f"数据集中没有发布代次 {generation}，可用代次：{self.generation_numbers()}")
        return coverage.build_snapshot(generation, self.raw_by_generation[generation], as_of)


def read_raw_input(path: str | Path) -> bytes:
    if str(path) == "-":
        return sys.stdin.buffer.read()
    return Path(path).read_bytes()


DATASET_CANDIDATES = ("dataset.json", "scenario.json", "catalog.json", "data.json",
                      "replay-dataset.json", "service-lines.jsonl", "service_lines.jsonl",
                      "service-lines.json", "service_lines.json", "lines.jsonl",
                      "lines.json", "certificates.jsonl", "certificates.json",
                      "records.jsonl", "records.json")
INQUIRY_CANDIDATES = ("inquiries.jsonl", "inquiries.json", "inquiry.jsonl",
                      "inquiry.json", "queries.jsonl", "queries.json", "requests.jsonl")


def resolve_inputs(input_path: str | Path,
                   inquiries_path: str | Path | None = None) -> tuple[str, str | None]:
    """把输入参数解析成 (数据集文件, 询价文件)。

    支持直接给文件、``-`` 标准输入，或给一个包含常见命名数据文件的目录
    （自动发现 service-lines 与 inquiries）。
    """
    if str(input_path) == "-":
        return "-", str(inquiries_path) if inquiries_path else None
    target = Path(input_path)
    if target.is_file():
        return str(target), str(inquiries_path) if inquiries_path else None
    if target.is_dir():
        dataset = next((target / name for name in DATASET_CANDIDATES
                        if (target / name).is_file()), None)
        if dataset is None:
            raise BusinessError(f"目录 {target} 中未找到复盘数据集文件（{', '.join(DATASET_CANDIDATES[:6])} ...）")
        inquiries = inquiries_path
        if inquiries is None:
            inquiry_file = next((target / name for name in INQUIRY_CANDIDATES
                                 if (target / name).is_file()), None)
            if inquiry_file is not None and inquiry_file != dataset:
                inquiries = str(inquiry_file)
        return str(dataset), str(inquiries) if inquiries else None
    raise BusinessError(f"复盘输入不存在：{input_path}")


def _loads_text(raw: bytes) -> Any:
    text = raw.decode("utf-8")
    try:
        return json.loads(text)
    except json.JSONDecodeError as first:
        # 可能是 JSONL（逐行 JSON）；若首字符像 JSON 但有多余数据，也走 JSONL 尝试。
        lines = []
        for line_no, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                lines.append(json.loads(line))
            except json.JSONDecodeError as error:
                raise BusinessError(f"数据集第 {line_no} 行不是合法 JSON：{error.msg}") from error
        if not lines:
            raise BusinessError("数据集不是合法 JSON 或 JSONL") from first
        return lines


def _first_list(obj: dict[str, Any], keys: Sequence[str]) -> list[Any] | None:
    for key in keys:
        value = obj.get(key)
        if isinstance(value, list):
            return value
    return None


def _is_inquiry(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if any(key in obj for key in INQUIRY_ONLY_KEYS):
        return True
    return "method" in obj and not any(key in obj for key in CERT_ONLY_KEYS)


def _is_cert(obj: Any) -> bool:
    return isinstance(obj, dict) and any(key in obj for key in CERT_ONLY_KEYS)


def _extract_inquiries(obj: Any) -> list[dict[str, Any]]:
    if isinstance(obj, list):
        items = obj
    elif isinstance(obj, dict):
        listed = _first_list(obj, INQUIRY_LIST_KEYS)
        if listed is not None:
            items = listed
        elif _is_inquiry(obj):
            items = [obj]
        else:
            items = []
    else:
        raise BusinessError("询价文件必须是 JSON 对象/数组或 JSONL")
    result = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise BusinessError(f"第 {index + 1} 条询价必须是对象")
        # 支持 {"inquiry": {...}} / {"query": {...}} 信封。
        inner = item.get("inquiry") or item.get("query") or item.get("request")
        if isinstance(inner, dict) and not any(k in item for k in INQUIRY_ONLY_KEYS):
            result.append(inner)
        else:
            result.append(item)
    return result


def load_inquiries_file(path: str | Path) -> list[dict[str, Any]]:
    raw = read_raw_input(path)
    parsed = _loads_text(raw)
    if isinstance(parsed, list) and parsed and all(isinstance(line, dict) and
                                                 ("type" in line or "inquiry" in line or "query" in line)
                                                 for line in parsed):
        # JSONL 信封形态也交给 _extract_inquiries 统一解包。
        return _extract_inquiries(parsed)
    return _extract_inquiries(parsed)


def _group_records(records: Iterable[Any], default_generation: int | None,
                   raw_by_generation: dict[int, list[dict[str, Any]]]) -> None:
    for index, item in enumerate(records):
        if not isinstance(item, dict):
            raise BusinessError(f"第 {index + 1} 条服务线必须是对象")
        record = item
        envelope_type = item.get("type")
        if isinstance(envelope_type, str) and envelope_type.lower() in {
                "service_line", "certificate", "cert", "line", "service", "服务线", "证书"}:
            inner = item.get("record") or item.get("data") or item.get("certificate") or item.get("line")
            if isinstance(inner, dict):
                record = {**inner, **{k: v for k, v in item.items()
                                      if k in coverage.GENERATION_FIELDS or k == "generation"}}
        gen_raw = coverage.pick(record, coverage.GENERATION_FIELDS,
                                default=coverage.pick(item, coverage.GENERATION_FIELDS,
                                                      default=default_generation or 1))
        try:
            gen = int(gen_raw)
            if gen < 1:
                raise ValueError
        except (TypeError, ValueError) as error:
            raise BusinessError(f"第 {index + 1} 条服务线的发布代次无效：{gen_raw!r}") from error
        raw_by_generation.setdefault(gen, []).append(record)


def bundle_from_object(obj: Any, *, source: str, as_of_override: date | None = None,
                       inquiries_override: list[dict[str, Any]] | None = None) -> DatasetBundle:
    raw_by_generation: dict[int, list[dict[str, Any]]] = {}
    inquiries: list[dict[str, Any]] = []
    as_of = as_of_override
    active: int | None = None

    if isinstance(obj, list):
        if obj and all(_is_inquiry(item) for item in obj if isinstance(item, dict)) and not any(
                _is_cert(item) for item in obj if isinstance(item, dict)):
            inquiries = _extract_inquiries(obj)
        else:
            _group_records(obj, 1, raw_by_generation)
        active = 1 if raw_by_generation else None
    elif isinstance(obj, dict):
        if as_of is None:
            as_of = coverage.resolve_as_of(obj)
        active_raw = coverage.pick(obj, ACTIVE_KEYS)
        if active_raw is not None:
            try:
                active = int(active_raw)
            except (TypeError, ValueError):
                active = None

        gen_blocks = _first_list(obj, GENERATION_LIST_KEYS)
        if gen_blocks:
            for index, block in enumerate(gen_blocks):
                if not isinstance(block, dict):
                    raise BusinessError(f"第 {index + 1} 个代次块必须是对象")
                gen_raw = coverage.pick(block, coverage.GENERATION_FIELDS, default=index + 1)
                try:
                    gen = int(gen_raw)
                except (TypeError, ValueError) as error:
                    raise BusinessError(f"第 {index + 1} 个代次块的代次无效") from error
                lines = _first_list(block, LINE_LIST_KEYS) or []
                _group_records(lines, gen, raw_by_generation)
                block_as_of = coverage.resolve_as_of(block, default=as_of)
                if as_of is None and block_as_of is not None:
                    as_of = block_as_of

        mapping = obj.get("generation_certificates") or obj.get("certificates_by_generation") or obj.get("generations_map")
        if isinstance(mapping, dict):
            for gen_key, lines in mapping.items():
                if isinstance(lines, list):
                    _group_records(lines, int(gen_key), raw_by_generation)

        main_lines = _first_list(obj, LINE_LIST_KEYS)
        if main_lines is not None and not gen_blocks and not isinstance(mapping, dict):
            _group_records(main_lines, active, raw_by_generation)

        listed_inquiries = _first_list(obj, INQUIRY_LIST_KEYS)
        if listed_inquiries is not None:
            inquiries = _extract_inquiries(listed_inquiries)
        elif _is_inquiry(obj):
            inquiries = _extract_inquiries(obj)
    else:
        raise BusinessError("数据集必须是 JSON 对象、数组或 JSONL")

    if inquiries_override is not None:
        inquiries = inquiries_override

    if active is None and raw_by_generation:
        active = max(raw_by_generation)
    if active is not None and active not in raw_by_generation and raw_by_generation:
        # 活跃指针指向的代次没有内联记录时，退回最大代次（加载器仍保留全部代次）。
        active = max(raw_by_generation)
    return DatasetBundle(raw_by_generation=raw_by_generation, inquiries=inquiries,
                        active_generation=active, as_of=as_of, source=source)


def bundle_from_jsonl(lines: list[Any], *, source: str,
                      as_of_override: date | None = None,
                      inquiries_override: list[dict[str, Any]] | None = None) -> DatasetBundle:
    raw_by_generation: dict[int, list[dict[str, Any]]] = {}
    inquiries: list[dict[str, Any]] = []
    as_of = as_of_override
    active: int | None = None
    for index, item in enumerate(lines):
        if not isinstance(item, dict):
            raise BusinessError(f"JSONL 第 {index + 1} 行必须是对象")
        kind = str(item.get("type") or item.get("kind") or "").strip().lower()
        if kind in {"inquiry", "query", "request", "询价"}:
            inner = item.get("inquiry") or item.get("query") or item.get("data") or item
            inquiries.append(inner if isinstance(inner, dict) else item)
            continue
        if kind in {"generation", "release", "代次"}:
            gen_raw = coverage.pick(item, coverage.GENERATION_FIELDS, default=index + 1)
            gen = int(gen_raw)
            lines = _first_list(item, LINE_LIST_KEYS) or []
            _group_records(lines, gen, raw_by_generation)
            if as_of is None:
                as_of = coverage.resolve_as_of(item)
            if item.get("active") is True or item.get("is_active") is True:
                active = gen
            continue
        if kind in {"service_line", "certificate", "cert", "line", "service", "服务线", "证书"}:
            _group_records([item], None, raw_by_generation)
            continue
        # 无类型行：按字段自动判别。
        if _is_inquiry(item) and not _is_cert(item):
            inquiries.append(item)
        else:
            _group_records([item], None, raw_by_generation)
    if inquiries_override is not None:
        inquiries = inquiries_override
    if active is None and raw_by_generation:
        active = max(raw_by_generation)
    return DatasetBundle(raw_by_generation=raw_by_generation, inquiries=inquiries,
                        active_generation=active, as_of=as_of, source=source)


def load_dataset(path: str | Path, *, inquiries_path: str | Path | None = None,
                 as_of_override: date | None = None) -> DatasetBundle:
    source = str(path)
    raw = read_raw_input(path)
    parsed = _loads_text(raw)
    override_inquiries = load_inquiries_file(inquiries_path) if inquiries_path else None
    if isinstance(parsed, list) and parsed and all(isinstance(line, dict) for line in parsed) \
            and any(isinstance(line.get("type") or line.get("kind"), str) for line in parsed):
        bundle = bundle_from_jsonl(parsed, source=source, as_of_override=as_of_override,
                                   inquiries_override=override_inquiries)
    elif isinstance(parsed, list) and raw.lstrip()[:1] != b"[":
        # 多行 JSONL 被 json.loads 失败后这里拿到的是逐行结果；_loads_text 已合并。
        bundle = bundle_from_jsonl(parsed, source=source, as_of_override=as_of_override,
                                   inquiries_override=override_inquiries)
    else:
        bundle = bundle_from_object(parsed, source=source, as_of_override=as_of_override,
                                    inquiries_override=override_inquiries)
    if not bundle.raw_by_generation:
        raise BusinessError("数据集中没有服务线/证书记录")
    if not bundle.inquiries:
        raise BusinessError("数据集中没有询价记录")
    return bundle


# ---------------------------------------------------------------------------
# 报告构建（纯计算在 app.coverage；这里负责数据集 -> 报告的装配与别名）
# ---------------------------------------------------------------------------

def build_report(bundle: DatasetBundle, generation: int,
                scope: str = "inventory", as_of: date | str | None = None) -> dict[str, Any]:
    snapshot = bundle.snapshot(generation, as_of)
    return build_report_from_snapshot(snapshot, bundle.inquiries, scope)


def run_replay(input_path: str | Path, *, generation: int | None = None,
               inquiries_path: str | Path | None = None, scope: str = "inventory",
               as_of: date | str | None = None, output: str | Path | None = None,
               fmt: str = "auto", out_dir: str | Path | None = None,
               service: Any | None = None) -> dict[str, Any]:
    """编程式整批复盘入口：加载数据集 -> 钉代次 -> 构建报告 -> 可选原子写出。

    返回报告 dict；若给了 ``output`` 则同时按 ``fmt`` 原子落盘，给了
    ``out_dir`` 则发布按代次归档产物与 current 指针。
    """
    as_of_date = coverage.parse_date(as_of) if isinstance(as_of, str) else as_of
    if as_of is not None and as_of_date is None:
        raise BusinessError(f"--as-of 必须是 YYYY-MM-DD 日期：{as_of!r}")
    dataset_path, inquiries_path = resolve_inputs(input_path, inquiries_path)
    bundle = load_dataset(dataset_path, inquiries_path=inquiries_path,
                          as_of_override=as_of_date)
    pin = generation if generation is not None else bundle.active_generation
    if pin is None:
        raise BusinessError("无法确定复盘代次：请声明 active_generation 或传入 generation")
    report = build_report(bundle, int(pin), scope, as_of_date)
    if output is not None:
        chosen = fmt
        if chosen == "auto":
            chosen = "jsonl" if str(output).endswith(".jsonl") else "json"
        write_report(output, report, chosen)
    if out_dir is not None:
        ArchiveStore(out_dir).publish(report)
    return report


def run_replay_from_db(service: Any, inquiries: Sequence[dict[str, Any]],
                       generation: int | None = None, scope: str = "inventory",
                       as_of: date | str | None = None) -> dict[str, Any]:
    """从 SQLite 已发布代次快照（checksum 校验）构建复盘报告。"""
    as_of_date = coverage.parse_date(as_of) if isinstance(as_of, str) else as_of
    if as_of is not None and as_of_date is None:
        raise BusinessError(f"as_of 必须是 YYYY-MM-DD 日期：{as_of!r}")
    with service.store.transaction() as db:
        if generation is None:
            release = releases_mod.active(db)
            if release is None:
                raise Missing("数据库中还没有已发布代次，请先 seed/发布")
            generation = int(release["generation"])
        else:
            release = releases_mod.get_release(db, generation)
        rows = releases_mod.checked_snapshot(db, release)
        snapshot = coverage.build_snapshot(
            generation, [body for _, _, body in rows], as_of_date)
    return build_report_from_snapshot(snapshot, list(inquiries), scope)


# 语义别名，兼容不同调用习惯。
replay_batch = build_report_from_snapshot
batch_replay = build_report_from_snapshot
execute_replay = build_report_from_snapshot
replay_run = run_replay


def write_jsonl_results(path: str | Path | None, report: dict[str, Any]) -> Path | None:
    lines = "".join(dump(result) + "\n" for result in report["results"])
    if path is None or str(path) == "-":
        sys.stdout.write(lines)
        return None
    return atomic_write_bytes(path, lines.encode("utf-8"))


def write_report(path: str | Path | None, report: dict[str, Any], fmt: str = "json") -> Path | None:
    if fmt == "jsonl":
        return write_jsonl_results(path, report)
    payload = dump(report).encode("utf-8") + b"\n"
    if path is None or str(path) == "-":
        sys.stdout.buffer.write(payload)
        return None
    return atomic_write_bytes(path, payload)


# ---------------------------------------------------------------------------
# 代次注册表与归档协调器：一次性切换 + 旧代次产物不丢失
# ---------------------------------------------------------------------------

class GenerationStore:
    """代次快照注册表；活跃指针是单个引用赋值，切换对读者原子可见。"""

    def __init__(self) -> None:
        self._snapshots: dict[int, coverage.Snapshot] = {}
        self._active: int | None = None
        self._lock = threading.RLock()

    def register(self, snapshot: coverage.Snapshot, *, activate: bool = True) -> coverage.Snapshot:
        with self._lock:
            self._snapshots[snapshot.generation] = snapshot
            if activate or self._active is None:
                self._active = snapshot.generation
            return snapshot

    def get(self, generation: int) -> coverage.Snapshot:
        with self._lock:
            if generation not in self._snapshots:
                raise Missing(f"代次 {generation} 的复盘快照不存在")
            return self._snapshots[generation]

    def active_generation(self) -> int | None:
        with self._lock:
            return self._active

    def pin(self, generation: int | None = None) -> coverage.Snapshot:
        """钉住一个快照并返回不可变对象引用；之后指针移动不影响本快照。"""
        with self._lock:
            target = generation if generation is not None else self._active
            if target is None or target not in self._snapshots:
                raise Missing("没有可复盘的发布代次")
            return self._snapshots[target]

    def switch(self, generation: int) -> coverage.Snapshot:
        with self._lock:
            if generation not in self._snapshots:
                raise Missing(f"代次 {generation} 尚未注册，无法切换")
            self._active = generation  # 一次性指针切换
            return self._snapshots[generation]


class ArchiveStore:
    """按代次归档复盘产物、索引与 current 指针（全部原子写）。"""

    def __init__(self, out_dir: str | Path) -> None:
        self.dir = Path(out_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def artifact_path(self, generation: int) -> Path:
        return self.dir / f"replay-generation-{generation}.json"

    def _read_index(self) -> dict[str, Any]:
        path = self.dir / "index.json"
        if not path.exists():
            return {"schema": SCHEMA, "generations": {}}
        try:
            return json.loads(path.read_text("utf-8"))
        except (ValueError, OSError):
            return {"schema": SCHEMA, "generations": {}}

    def publish(self, report: dict[str, Any], *, update_current: bool | None = None) -> Path:
        generation = int(report["generation"])
        artifact = self.artifact_path(generation)
        payload = dump(report).encode("utf-8") + b"\n"
        atomic_write_bytes(artifact, payload)
        digest = sha256_bytes(payload)
        entry = {
            "artifact": artifact.name,
            "sha256": digest,
            "generation": generation,
            "as_of": report.get("as_of"),
            "inquiry_count": report.get("inquiry_count"),
            "valid_certificate_total": report.get("valid_certificate_total"),
            "within_tolerance": report.get("batch_reconciliation", {}).get("within_tolerance"),
            "elapsed_seconds": report.get("metrics", {}).get("elapsed_seconds"),
            "published_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        with self._lock:
            index = self._read_index()
            index.setdefault("generations", {})[str(generation)] = entry
            index["updated_at"] = entry["published_at"]
            atomic_write_json(self.dir / "index.json", index)
            if update_current is None:
                update_current = True
            if update_current:
                current = {"generation": generation, "artifact": artifact.name,
                           "sha256": digest, "updated_at": entry["published_at"]}
                atomic_write_json(self.dir / "current.json", current)
        return artifact

    def current(self) -> dict[str, Any] | None:
        path = self.dir / "current.json"
        if not path.exists():
            return None
        return json.loads(path.read_text("utf-8"))


class ReplayCoordinator:
    """驱动多代次复盘：每个任务开始即钉快照，完成后写独立代次产物。

    旧代次任务在新代次切换之后才完成时，仍保留自己的产物与索引条目，
    但不会把 ``current.json`` 指针回拨到旧代次（除非显式要求）。
    """

    def __init__(self, out_dir: str | Path, store: GenerationStore | None = None) -> None:
        self.archive = ArchiveStore(out_dir)
        self.store = store or GenerationStore()

    def run_generation(self, generation: int, inquiries: Sequence[dict[str, Any]],
                       scope: str = "inventory",
                       progress: Any = None,
                       ) -> Path:
        snapshot = self.store.pin(generation)  # 钉住：整批只使用这一代
        if progress is not None:
            for index, _ in enumerate(inquiries):
                progress(index, len(inquiries), generation)
        report = build_report_from_snapshot(snapshot, inquiries, scope)
        still_active = self.store.active_generation() == generation
        return self.archive.publish(report, update_current=still_active)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_cli_date(value: str | None) -> date | None:
    if value is None:
        return None
    parsed = coverage.parse_date(value)
    if parsed is None:
        raise BusinessError(f"--as-of 必须是 YYYY-MM-DD 日期：{value!r}")
    return parsed


def run_replay_command(args: Any, service: Any | None = None) -> None:
    as_of = _parse_cli_date(getattr(args, "as_of", None))
    generation = getattr(args, "generation", None)
    scope = getattr(args, "scope", "inventory") or "inventory"
    out = getattr(args, "out", "-") or "-"
    fmt = getattr(args, "format", "auto") or "auto"
    out_dir = getattr(args, "out_dir", None)

    if getattr(args, "from_db", False):
        if service is None:
            raise BusinessError("--from-db 需要应用数据库服务")
        inquiries = load_inquiries_file(args.input)
        with service.store.transaction() as db:
            if generation is None:
                release = releases_mod.active(db)
                if release is None:
                    raise Missing("数据库中还没有已发布代次，请先 seed/发布")
                generation = int(release["generation"])
            else:
                release = releases_mod.get_release(db, generation)
            # checked_snapshot 会校验快照 checksum；返回的 body 已是解析后的记录。
            rows = releases_mod.checked_snapshot(db, release)
            snapshot = coverage.build_snapshot(
                generation, [body for _, _, body in rows], as_of)
        report = build_report_from_snapshot(snapshot, inquiries, scope)
    else:
        dataset_path, inquiries_path = resolve_inputs(args.input, getattr(args, "inquiries", None))
        bundle = load_dataset(dataset_path, inquiries_path=inquiries_path,
                              as_of_override=as_of)
        pin_generation = generation if generation is not None else bundle.active_generation
        if pin_generation is None:
            raise BusinessError("无法确定复盘代次：请在数据集中声明 active_generation 或使用 --generation")
        if as_of is not None:
            report = build_report(bundle, int(pin_generation), scope, as_of)
        else:
            report = build_report(bundle, int(pin_generation), scope)

    if fmt == "auto":
        fmt = "jsonl" if str(out).endswith(".jsonl") else "json"

    artifact_path = write_report(out, report, fmt)

    archived = None
    if out_dir:
        archived = ArchiveStore(out_dir).publish(report)

    if str(out) != "-":
        summary = {
            "status": "ok",
            "output": str(artifact_path),
            "archive": str(archived) if archived else None,
            "schema": report["schema"],
            "generation": report["generation"],
            "as_of": report["as_of"],
            "scope": report["scope"],
            "inquiry_count": report["inquiry_count"],
            "service_line_count": report["service_line_count"],
            "valid_certificate_total": report["valid_certificate_total"],
            "labs": [{k: row[k] for k in ("rank", "lab", "name", "valid_count",
                                           "coverage_share", "share_percent",
                                           "share_percent_integer")}
                     for row in report["labs"]],
            "reconciliation": report["reconciliation"],
            "batch_reconciliation": report["batch_reconciliation"],
            "metrics": report["metrics"],
        }
        print(dump(summary))
