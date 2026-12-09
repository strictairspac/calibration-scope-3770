from collections import Counter

from .measurements import Interval, coverage, day, integer, symbol, unit


def viable(row, requested, due, tolerance, max_days):
    if type(row.get("paused")) is not bool:
        raise ValueError("证书状态无效")
    if row["paused"]:
        return "paused", None
    if day(row["until"]) < due:
        return "scope_expired", None
    lead = integer(row["lead_days"], 0, 365)
    if lead > max_days:
        return "lead_days", None
    error = integer(row["uncertainty"], 1, 100000)
    if error > tolerance:
        return "uncertainty", None
    span = next((span for span in coverage(row) if span.contains(requested)), None)
    if span is None:
        return "range_gap", None
    return None, span


def evaluate(query, records, policy, context):
    method = query.get("method")
    if method not in ("pressure", "force"):
        raise ValueError("请输入校准方法")
    model = symbol(query.get("model", ""))
    prior = symbol(query.get("prior_lab", ""))
    requested = Interval.measure(query.get("low"), query.get("high"), unit(query.get("unit"), method))
    due = day(query.get("due"))
    tolerance = integer(query.get("max_uncertainty"), 1, 100000)
    max_days = integer(query.get("max_days", policy["max_days"]), 1, 365)
    limit = integer(query.get("limit", policy["limit"]), 1, policy["limit"])
    holds = Counter()
    candidates = []
    for row in records:
        if row.get("method") != method:
            continue
        try:
            channels = ["method"]
            if model and model in {symbol(term) for term in row["catalog"]}:
                channels.append("model")
            if prior and prior == symbol(row["lab"]):
                channels.append("prior_lab")
            reason, span = viable(row, requested, due, tolerance, max_days)
            if reason:
                holds[reason] += 1
                continue
            score = sum(policy["weights"][channel] for channel in channels)
            margin = min(requested.start - span.start, span.stop - requested.stop)
            item = {"id": row["id"], "lab": row["lab"], "certificate": row["ticket"], "channels": channels,
                    "deadline": row["until"], "lead_days": row["lead_days"], "uncertainty": row["uncertainty"],
                    "scope": [str(span.start), str(span.stop)], "minimum_margin": str(margin)}
            candidates.append((-score, row["lead_days"], row["uncertainty"], -margin, row["id"], item))
        except (KeyError, TypeError, ValueError):
            holds["malformed_scope"] += 1
    candidates.sort(key=lambda row: row[:-1])
    return {"items": [row[-1] for row in candidates[:limit]], "excluded": dict(holds), "method": method,
            "input_interval": [str(requested.start), str(requested.stop)], "policy_revision": policy["revision"]}
