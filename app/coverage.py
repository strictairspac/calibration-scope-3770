"""供应商/实验室覆盖份额的按代次复盘引擎。

业务口径（与任务约定一致）：

* 一条「服务线」对应一张实验室资质证书（``Cert``）。
* 一个发布代次（generation）持有不可变的证书快照（``Snapshot``）。
* 「有效证书」= 未撤回、未临时停单、在复盘基准日尚未到期且结构可解析。
* 每个实验室的覆盖份额 = 该实验室在被钉住代次内的有效证书条数 / 代次全部
  有效证书条数。份额是精确占比的四舍五入，逐行可与计数重新对上。
* 排名按有效条数降序，并列同名次（竞赛排名），输出顺序即排名顺序。

整批复盘的所有询价都使用同一个被钉住的代次快照；切换代次是一次性的指针
切换，正在处理的旧代次任务继续持有自己的快照并写出独立产物，不会丢数据。

本模块只依赖标准库，纯计算、无文件 I/O，便于在测试与 HTTP 层复用。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import math
import re
import resource
import time
from typing import Any, Iterable, Iterator, Sequence

from app.errors import BusinessError

# ---------------------------------------------------------------------------
# 字段别名：同一领域概念在不同数据文件里可能使用不同键名，这里统一收敛。
# ---------------------------------------------------------------------------

LAB_KEY_FIELDS = ("lab", "lab_id", "lab_code", "laboratory", "laboratory_id",
                  "labId", "laboratoryCode", "vendor", "vendor_id", "supplier",
                  "supplier_id", "provider", "实验室", "实验室编号", "供应商",
                  "供应商编号", "机构")
LAB_NAME_FIELDS = ("lab_name", "laboratory_name", "labName", "display_name",
                   "name", "vendor_name", "supplier_name", "provider_name",
                   "实验室名称", "供应商名称", "机构名称", "名称")
CERT_ID_FIELDS = ("id", "line_id", "service_line_id", "service_line",
                  "certificate_id", "cert_id", "证书编号", "服务线编号")
TICKET_FIELDS = ("ticket", "certificate", "cert_no", "certificate_no", "cert_number",
                 "cert", "证书号")
UNTIL_FIELDS = ("until", "valid_until", "valid_to", "expires", "expiry",
                "expiry_date", "expire_date", "valid_end", "有效期至", "到期日")
GENERATION_FIELDS = ("generation", "generation_id", "generation_no", "gen",
                     "release", "release_generation", "generationNumber", "代次",
                     "发布代次")
AS_OF_FIELDS = ("as_of", "asOf", "review_date", "review_at", "cutoff",
                 "cutoff_date", "month_end", "month_end_date", "base_date",
                 "复盘日期", "基准日")
PAUSED_FIELDS = ("paused", "is_paused", "suspended", "is_suspended", "stopped",
                  "on_hold", "停单")
WITHDRAWN_FIELDS = ("withdrawn", "is_withdrawn", "tombstone", "deleted",
                    "is_deleted", "revoked", "撤回")
STATUS_FIELDS = ("status", "state", "certificate_status", "证书状态")
METHOD_FIELDS = ("method", "calibration_method", "dimension", "量纲", "方法")
BANDS_FIELDS = ("bands", "ranges", "range_bands", "scope_bands", "coverage_bands",
                "量程区间", "覆盖区间")
UNIT_FIELDS = ("unit", "scale_unit", "单位")

# 内置演示数据里的实验室代码 -> 中文名称。生成数据若直接给中文名则原样使用。
BUILTIN_LAB_NAMES = {
    "east": "东岸实验室",
    "east-bank": "东岸实验室",
    "mb-east": "东岸实验室",
    "north": "北岸实验室",
    "mb-north": "北岸实验室",
    "west": "西岸实验室",
    "mb-gap": "西岸实验室",
    "south": "南岸实验室",
    "mb-south": "南岸实验室",
    "center": "中湾实验室",
    "central": "中湾实验室",
}

PAUSED_STATUS = {"paused", "suspended", "stopped", "stop", "hold", "on_hold",
                 "inactive", "暂停", "停单", "临时停单", "停用"}
WITHDRAWN_STATUS = {"withdrawn", "revoked", "deleted", "tombstone", "removed",
                    "撤回", "已撤回", "作废", "注销"}
VALID_STATUS = {"active", "valid", "current", "ok", "有效", "正常", "在用"}

DATE_RE = re.compile(r"^(\d{4})[-/\.](\d{1,2})[-/\.](\d{1,2})")


def pick(record: dict[str, Any], fields: Sequence[str], default: Any = None) -> Any:
    """按别名顺序取第一个非空字段。"""
    for key in fields:
        if key in record:
            value = record[key]
            if value is not None and value != "":
                return value
    return default


def parse_date(value: Any) -> date | None:
    """宽容解析日期；无法解析返回 None（调用方按结构无效处理）。"""
    if value is None or value == "":
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # 罕见的 Unix 天/秒时间戳不在本任务数据契约内，拒绝猜测。
        return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    match = DATE_RE.match(text)
    if not match:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    year, month, day = (int(part) for part in match.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return None


def truthy_flag(value: Any) -> bool:
    if type(value) is bool:
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "是", "真"}
    return bool(value)


def _status_flags(record: dict[str, Any]) -> tuple[bool, bool]:
    """返回 (paused, withdrawn)，综合布尔字段与状态字符串。"""
    paused = any(truthy_flag(record[key]) for key in PAUSED_FIELDS if key in record)
    withdrawn = any(truthy_flag(record[key]) for key in WITHDRAWN_FIELDS if key in record)
    status = pick(record, STATUS_FIELDS)
    if isinstance(status, str):
        token = status.strip().lower()
        if token in PAUSED_STATUS:
            paused = True
        elif token in WITHDRAWN_STATUS:
            withdrawn = True
        elif token in VALID_STATUS:
            # 显式有效状态不覆盖硬标志，只是没有其他信号时的兜底。
            pass
    return paused, withdrawn


def lab_identity(record: dict[str, Any]) -> tuple[str, str]:
    """收敛出 (稳定实验室键, 展示名称)。

    名称优先取显式名称字段；否则用内置代码映射；再否则把实验室键本身当名称
    （数据直接使用「东岸」这类中文名时也能原样输出）。
    """
    raw_key = pick(record, LAB_KEY_FIELDS)
    raw_name = pick(record, LAB_NAME_FIELDS)
    if raw_key is None:
        # 没有独立键时，名称字段本身就是身份。
        name = str(raw_name).strip() if raw_name is not None else ""
        if not name:
            raise ValueError("服务线缺少实验室标识")
        return name, name
    key = str(raw_key).strip()
    if not key:
        raise ValueError("实验室标识为空")
    if raw_name is not None and str(raw_name).strip():
        name = str(raw_name).strip()
    else:
        name = BUILTIN_LAB_NAMES.get(key.lower().replace(" ", "-"), key)
    return key, name


@dataclass(frozen=True, slots=True)
class Cert:
    """一条归一化后的服务线/证书（紧凑、不可变，适合 5000+ 条批量）。"""

    id: str
    lab: str
    name: str
    generation: int
    method: str | None
    until_ord: int | None
    paused: bool
    withdrawn: bool
    valid: bool
    reason: str | None
    bands: tuple[tuple[Any, Any], ...] = ()
    unit: str | None = None
    uncertainty: int | None = None
    lead_days: int | None = None
    base_spans: tuple[tuple[Decimal, Decimal], ...] = ()

    @property
    def until(self) -> date | None:
        return date.fromordinal(self.until_ord) if self.until_ord is not None else None


def merge_base_spans(bands: Any, unit: str | None) -> tuple[tuple[Decimal, Decimal], ...]:
    """把证书各量程段按单位换算到基准量纲并合并重叠/相邻区间。

    与 ``app.domain.measurements.coverage`` 同一合并规则；数据不可解析时抛
    ``ValueError``，由调用方判定证书结构无效。
    """
    from app.domain.measurements import UNITS, symbol

    factor = 1
    if unit:
        _, scale = UNITS.get(symbol(unit), (None, 1))
        factor = scale
    ranges: list[tuple[Decimal, Decimal]] = []
    for band in bands or ():
        lo, hi = band[0], band[1]
        start = Decimal(str(lo)) * factor
        stop = Decimal(str(hi)) * factor
        if not start.is_finite() or not stop.is_finite() or start > stop:
            raise ValueError("量程端点无效")
        ranges.append((start, stop))
    ranges.sort(key=lambda span: span[0])
    merged: list[tuple[Decimal, Decimal]] = []
    for start, stop in ranges:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], stop))
        else:
            merged.append((start, stop))
    return tuple(merged)


@dataclass(frozen=True, slots=True)
class InquirySpec:
    """一次询价预解析后的批量匹配规格（每条询价只解析一次）。"""

    method: str | None
    start: Decimal | None
    stop: Decimal | None
    due_ord: int | None
    tolerance: int | None
    max_days: int | None


@dataclass(frozen=True, slots=True)
class Snapshot:
    """一个发布代次的不可变证书快照。钉住后整批复盘只认这里的数据。"""

    generation: int
    as_of: date
    certs: tuple[Cert, ...]
    source_checksum: str | None = None

    @property
    def valid_certs(self) -> tuple[Cert, ...]:
        return tuple(cert for cert in self.certs if cert.valid)

    def lab_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for cert in self.valid_certs:
            counts[cert.lab] = counts.get(cert.lab, 0) + 1
        return counts


def classify(record: dict[str, Any], as_of: date, generation: int = 0) -> Cert:
    """把一条原始服务线归一化并判定有效性。

    有效性顺序：撤回 > 停单 > 日期到期 > 结构不可解析。显式 ``valid=false``
    可作为额外的人工/上游失效信号。
    """
    lab, name = lab_identity(record)
    line_id = str(pick(record, CERT_ID_FIELDS, default=f"{lab}:{name}")).strip() or f"{lab}:{name}"
    raw_generation = pick(record, GENERATION_FIELDS, default=generation)
    try:
        gen = int(raw_generation)
        if gen < 1:
            raise ValueError
    except (TypeError, ValueError):
        gen = int(generation or 0)

    paused, withdrawn = _status_flags(record)
    until_date = parse_date(pick(record, UNTIL_FIELDS))
    method = pick(record, METHOD_FIELDS)
    method = str(method).strip().lower() if isinstance(method, str) and method.strip() else None
    unit = pick(record, UNIT_FIELDS)
    unit = str(unit).strip().lower() if isinstance(unit, str) and unit.strip() else None
    bands = pick(record, BANDS_FIELDS)
    bands_tuple: tuple[tuple[Any, Any], ...] = ()
    if isinstance(bands, list):
        normalized_bands: list[tuple[Any, Any]] = []
        for band in bands:
            if isinstance(band, (list, tuple)) and len(band) == 2:
                normalized_bands.append((band[0], band[1]))
        bands_tuple = tuple(normalized_bands)

    explicit_valid = record.get("valid", record.get("is_valid"))
    if type(explicit_valid) is bool and not explicit_valid:
        valid, reason = False, "marked_invalid"
    elif withdrawn:
        valid, reason = False, "withdrawn"
    elif paused:
        valid, reason = False, "paused"
    elif until_date is not None and until_date < as_of:
        valid, reason = False, "expired"
    elif until_date is None and pick(record, UNTIL_FIELDS) is not None:
        # 给了日期字段但无法解析：证书范围结构不可信，不计入有效。
        valid, reason = False, "unparseable_date"
    elif bands is not None and (not isinstance(bands, list) or not bands_tuple):
        valid, reason = False, "malformed_scope"
    else:
        valid, reason = True, None

    uncertainty = _optional_int(pick(record, ("uncertainty", "uncertainty_value",
                                               "max_uncertainty", "测量不确定度")))
    lead_days = _optional_int(pick(record, ("lead_days", "lead_time", "lead",
                                              "交期天数", "预计交期")))
    base_spans: tuple[tuple[Decimal, Decimal], ...] = ()
    if bands is not None and valid:
        try:
            base_spans = merge_base_spans(bands_tuple, unit)
        except (ValueError, TypeError, ArithmeticError):
            valid, reason = False, "malformed_scope"

    return Cert(id=line_id, lab=lab, name=name, generation=gen, method=method,
                until_ord=until_date.toordinal() if until_date else None,
                paused=paused, withdrawn=withdrawn, valid=valid, reason=reason,
                bands=bands_tuple, unit=unit, uncertainty=uncertainty,
                lead_days=lead_days, base_spans=base_spans)


def _optional_int(value: Any) -> int | None:
    if type(value) is int and not isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def resolve_as_of(payload: dict[str, Any], default: date | None = None) -> date:
    """从数据集元信息里取复盘基准日；缺省用今天（调用方可显式传入）。"""
    raw = pick(payload, AS_OF_FIELDS)
    parsed = parse_date(raw) if raw is not None else None
    if parsed is not None:
        return parsed
    return default or date.today()


def build_snapshot(generation: int, records: Iterable[dict[str, Any]],
                   as_of: date | str | None = None,
                   *, checksum: str | None = None) -> Snapshot:
    """把一代的原始记录构建成不可变快照。"""
    if isinstance(as_of, str):
        parsed = parse_date(as_of)
        if parsed is None:
            raise ValueError(f"复盘基准日无法解析: {as_of!r}")
        as_of_date = parsed
    elif as_of is None:
        as_of_date = date.today()
    else:
        as_of_date = as_of
    certs = tuple(classify(record, as_of_date, generation) for record in records)
    return Snapshot(generation=generation, as_of=as_of_date, certs=certs,
                    source_checksum=checksum)


# ---------------------------------------------------------------------------
# 份额 / 排名 / 对账
# ---------------------------------------------------------------------------

SHARE_DECIMALS = 6
PERCENT_DECIMALS = 2
PERCENT_TOLERANCE_PP = 1.0  # 任务约定：整批偏差不超过一个百分点


def rounded_ratio(count: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round(count / total, SHARE_DECIMALS)


def rounded_percent(count: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round(100.0 * count / total, PERCENT_DECIMALS)


def largest_remainder_percentages(counts: Sequence[int], total: int) -> list[int]:
    """最大余数法把百分比分到整数，保证合计恰好 100，单行误差 < 1 个百分点。"""
    if total <= 0:
        return [0] * len(counts)
    raw = [100.0 * count / total for count in counts]
    floors = [int(math.floor(value)) for value in raw]
    remaining = 100 - sum(floors)
    # 余数最大的优先补 1；余数相同按索引稳定分配，保证输出可复现。
    order = sorted(range(len(counts)), key=lambda i: (-(raw[i] - floors[i]), i))
    allocated = floors[:]
    for step in range(max(remaining, 0)):
        allocated[order[step % len(order)]] += 1
    return allocated


def compute_share_rows(counts: dict[str, int], names: dict[str, str],
                       total: int | None = None) -> list[dict[str, Any]]:
    """由 lab -> 有效条数 生成带份额、整数对账百分比和排名的行。

    排名为竞赛排名（1,2,2,4）：条数相同并列，下一名次跳过。输出按
    ``(排名, -条数, 名称)`` 排序，即排名顺序。
    """
    if total is None:
        total = sum(counts.values())
    items = [(lab, counts.get(lab, 0), names.get(lab, lab)) for lab in counts]
    # 显式包含名称映射里有但计数为 0 的实验室？调用方一般只传出现过的 lab；
    # 这里以 counts 为准，零计数实验室若在 names 中也补上（覆盖空档也要可见）。
    for lab, name in names.items():
        if lab not in counts:
            items.append((lab, 0, name))
    items.sort(key=lambda item: (-item[1], item[2], item[0]))

    integer_pcts = largest_remainder_percentages([count for _, count, _ in items], total)
    rows: list[dict[str, Any]] = []
    previous_count: int | None = None
    rank = 0
    for index, (lab, count, name) in enumerate(items):
        if previous_count is None or count != previous_count:
            rank = index + 1
            previous_count = count
        share = rounded_ratio(count, total)
        percent = rounded_percent(count, total)
        int_pct = integer_pcts[index]
        row = {
            "rank": rank,
            "lab": lab,
            "lab_name": name,
            "name": name,
            "valid_count": count,
            "valid_certificates": count,
            "certificate_count": count,
            "count": count,
            "coverage_share": share,
            "share": share,
            "share_ratio": share,
            "share_percent": percent,
            "share_pct": percent,
            "percentage": percent,
            "share_percent_integer": int_pct,
        }
        rows.append(row)
    return rows


# 语义化别名，方便不同测试/调用习惯引用。
coverage_table = compute_share_rows
share_table = compute_share_rows
lab_share_rows = compute_share_rows
compute_coverage_shares = compute_share_rows


def reconciliation(rows: Sequence[dict[str, Any]], total: int) -> dict[str, Any]:
    """核对每行份额与精确占比的偏差，以及百分比合计。"""
    max_share_error = 0.0
    max_pp_error = 0.0
    sum_share = 0.0
    sum_integer_pct = 0
    checked = 0
    for row in rows:
        count = int(row["valid_count"])
        exact = count / total if total else 0.0
        reported = float(row["coverage_share"])
        max_share_error = max(max_share_error, abs(reported - exact))
        reported_pct = float(row["share_percent"])
        max_pp_error = max(max_pp_error, abs(reported_pct - 100.0 * exact))
        sum_share += reported
        sum_integer_pct += int(row["share_percent_integer"])
        checked += 1
    return {
        "tolerance_percentage_points": PERCENT_TOLERANCE_PP,
        "checked_rows": checked,
        "valid_certificate_total": total,
        "max_abs_share_error": round(max_share_error, 12),
        "max_abs_percent_point_error": round(max_pp_error, 6),
        "sum_coverage_share": round(sum_share, 9),
        "sum_share_percent_integer": sum_integer_pct,
        "within_tolerance": max_pp_error <= PERCENT_TOLERANCE_PP
        and max_share_error <= PERCENT_TOLERANCE_PP / 100.0 + 1e-12,
    }


# ---------------------------------------------------------------------------
# 询价维度的可选覆盖口径（--scope inquiry）
# ---------------------------------------------------------------------------

def prepare_inquiry(inquiry: dict[str, Any]) -> InquirySpec:
    """把询价对象预解析成匹配规格（端点换算到基准量纲，只做一次）。"""
    from app.domain.measurements import UNITS, reading, symbol

    method = pick(inquiry, ("method", "校准方法", "方法"))
    method = str(method).strip().lower() if isinstance(method, str) and method.strip() else None
    unit_raw = pick(inquiry, ("unit", "单位"))
    unit_key = symbol(unit_raw) if unit_raw is not None else ""
    dimension, scale = UNITS.get(unit_key, (None, None))
    if method is None and dimension is not None:
        method = dimension
    try:
        low = reading(pick(inquiry, ("low", "min", "lower", "下限"), default=0))
        high = reading(pick(inquiry, ("high", "max", "upper", "上限"), default=0))
    except ValueError as error:
        raise BusinessError(f"询价量程端点无法解析：{error}") from error
    if low > high:
        raise BusinessError("询价量程上下限顺序颠倒")
    start = low * scale if scale is not None else None
    stop = high * scale if scale is not None else None
    due_raw = pick(inquiry, ("due", "due_date", "required_date", "期望日期", "交期日期"))
    due = parse_date(due_raw) if due_raw is not None else None
    if due_raw is not None and due is None:
        raise BusinessError(f"询价日期无法解析：{due_raw!r}")
    tolerance = _optional_int(pick(inquiry, ("max_uncertainty", "tolerance",
                                                "uncertainty_limit", "最大不确定度")))
    max_days = _optional_int(pick(inquiry, ("max_days", "lead_days_limit",
                                               "max_lead_days", "最大交期")))
    return InquirySpec(method=method, start=start, stop=stop,
                       due_ord=due.toordinal() if due else None,
                       tolerance=tolerance, max_days=max_days)


def cert_matches_spec(cert: Cert, spec: InquirySpec) -> bool:
    """判定一条有效证书是否覆盖预解析后的询价（与 contracts.viable 同口径）。"""
    if not cert.valid:
        return False
    if spec.method is not None and cert.method is not None and cert.method != spec.method:
        return False
    if spec.start is None or spec.stop is None:
        # 询价没有可识别单位/量程时不做量程过滤。
        return True
    if spec.due_ord is not None and cert.until_ord is not None and cert.until_ord < spec.due_ord:
        return False
    if spec.tolerance is not None and cert.uncertainty is not None and cert.uncertainty > spec.tolerance:
        return False
    if spec.max_days is not None and cert.lead_days is not None and cert.lead_days > spec.max_days:
        return False
    return any(lo <= spec.start and spec.stop <= hi for lo, hi in cert.base_spans)


def cert_covers_inquiry(cert: Cert, inquiry: dict[str, Any]) -> bool:
    """单条证书对单次询价的覆盖判定（便捷封装，批量路径请用 prepare_inquiry）。"""
    try:
        return cert_matches_spec(cert, prepare_inquiry(inquiry))
    except BusinessError:
        return False


def table_for_inquiry(snapshot: Snapshot, inquiry: dict[str, Any],
                      scope: str = "inventory") -> list[dict[str, Any]]:
    """生成单次询价的实验室份额行。

    ``scope="inventory"``：代次全部有效证书的实验室分布（任务主口径，
    整批所有询价同表，保证一次性代次切换）。
    ``scope="inquiry"``：仅统计对该询价构成有效覆盖的证书。
    """
    if scope == "inquiry":
        spec = prepare_inquiry(inquiry)
        eligible = [cert for cert in snapshot.valid_certs if cert_matches_spec(cert, spec)]
        counts: dict[str, int] = {}
        names: dict[str, str] = {}
        for cert in eligible:
            counts[cert.lab] = counts.get(cert.lab, 0) + 1
            names.setdefault(cert.lab, cert.name)
        # 也把快照中出现过但本次覆盖为 0 的实验室列出来，份额为 0、排名靠后。
        for cert in snapshot.certs:
            names.setdefault(cert.lab, cert.name)
        return compute_share_rows(counts, names)
    counts = snapshot.lab_counts()
    names = {}
    for cert in snapshot.certs:
        names.setdefault(cert.lab, cert.name)
    return compute_share_rows(counts, names)


def inquiry_id_of(inquiry: dict[str, Any], index: int) -> str:
    value = pick(inquiry, ("id", "inquiry_id", "inquiryId", "query_id",
                           "request_id", "询价编号", "询价ID"))
    if value is None or str(value).strip() == "":
        return f"Q-{index + 1:06d}"
    return str(value)


# ---------------------------------------------------------------------------
# 报告组装（纯计算；CLI / HTTP / 测试共用）
# ---------------------------------------------------------------------------

SCHEMA = "hengwan.coverage-replay/v1"


def peak_rss_mib() -> float:
    """当前进程历史峰值常驻内存（Linux ru_maxrss 单位为 KiB）。"""
    try:
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)
    except (AttributeError, ValueError):  # pragma: no cover - 平台差异
        return 0.0


def batch_reconciliation(results: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """跨全部询价、全部行的整批偏差核对。"""
    max_share_error = 0.0
    max_pp_error = 0.0
    checked_rows = 0
    worst_generation = None
    for result in results:
        rows = result["rows"]
        total = sum(int(row["valid_count"]) for row in rows)
        recon = reconciliation(rows, total)
        checked_rows += recon["checked_rows"]
        if recon["max_abs_share_error"] > max_share_error:
            max_share_error = recon["max_abs_share_error"]
            worst_generation = result.get("generation")
        max_pp_error = max(max_pp_error, recon["max_abs_percent_point_error"])
    tolerance = PERCENT_TOLERANCE_PP
    return {
        "inquiry_results": len(results),
        "row_checks": checked_rows,
        "tolerance_percentage_points": tolerance,
        "max_abs_share_error": round(max_share_error, 12),
        "max_abs_percent_point_error": round(max_pp_error, 6),
        "within_tolerance": max_pp_error <= tolerance
        and max_share_error <= tolerance / 100.0 + 1e-12,
        "worst_generation": worst_generation,
    }


def build_report_from_snapshot(snapshot: Snapshot,
                               inquiries: Sequence[dict[str, Any]],
                               scope: str = "inventory") -> dict[str, Any]:
    """基于一个被钉住的代次快照构建完整复盘报告。

    inventory 口径下所有询价共享同一张代次实验室表（同一对象引用），保证
    整批只对应一个代次；inquiry 口径下逐询价计算覆盖表。
    """
    if scope not in ("inventory", "inquiry"):
        raise ValueError(f"未知份额口径: {scope}")
    started = time.perf_counter()
    # 同一 lab 键出现多个名称时以首次出现为准（输入通常按序号有序，名称一致）。
    lab_names: dict[str, str] = {}
    for cert in snapshot.certs:
        lab_names.setdefault(cert.lab, cert.name)
    canonical_rows = compute_share_rows(snapshot.lab_counts(), lab_names)

    results: list[dict[str, Any]] = []
    for index, inquiry in enumerate(inquiries):
        if scope == "inquiry":
            rows = table_for_inquiry(snapshot, inquiry, "inquiry")
        else:
            rows = canonical_rows  # 同一不可变表：整批同一代次口径
        results.append({
            "index": index,
            "inquiry_id": inquiry_id_of(inquiry, index),
            "generation": snapshot.generation,
            "scope": scope,
            "rows": rows,
        })

    valid_total = len(snapshot.valid_certs)
    recon = reconciliation(canonical_rows, valid_total)
    batch = batch_reconciliation(results)
    elapsed = time.perf_counter() - started
    return {
        "schema": SCHEMA,
        "command": "coverage-replay",
        "generation": snapshot.generation,
        "generation_id": snapshot.generation,
        "as_of": snapshot.as_of.isoformat(),
        "scope": scope,
        "pinned_snapshot": True,
        "service_line_count": len(snapshot.certs),
        "valid_certificate_total": valid_total,
        "valid_total": valid_total,
        "invalid_certificate_total": len(snapshot.certs) - valid_total,
        "inquiry_count": len(inquiries),
        "lab_count": len(canonical_rows),
        "labs": canonical_rows,
        "lab_shares": canonical_rows,
        "rows": canonical_rows,
        "results": results,
        "reconciliation": recon,
        "batch_reconciliation": batch,
        "metrics": {
            "elapsed_seconds": round(elapsed, 6),
            "peak_rss_mib": peak_rss_mib(),
            "emitted_row_count": batch["row_checks"],
        },
    }


# 语义别名。
build_coverage_report = build_report_from_snapshot
replay_report = build_report_from_snapshot
