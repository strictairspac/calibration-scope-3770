from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import re


UNITS = {"pa": ("pressure", 1), "kpa": ("pressure", 1000), "mpa": ("pressure", 1000000),
         "n": ("force", 1), "kn": ("force", 1000)}


def symbol(value):
    if not isinstance(value, str):
        raise ValueError("型号或单位须是文本")
    return re.sub(r"[^a-z0-9]", "", value.strip().lower())


def reading(value):
    if type(value) not in (int, float, str):
        raise ValueError("量程端点须是数字")
    try:
        result = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError("量程端点无法解析") from error
    if not result.is_finite() or abs(result) > 10**9 or result.as_tuple().exponent < -9:
        raise ValueError("量程端点越界")
    return result


def day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("须使用 YYYY-MM-DD 日期")
    return date.fromisoformat(value)


def integer(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("整数参数超出范围")
    return value


def unit(value, method):
    dimension, scale = UNITS.get(symbol(value), (None, None))
    if dimension != method:
        raise ValueError("单位与校准方法量纲不符")
    return scale


@dataclass(frozen=True, order=True)
class Interval:
    start: Decimal
    stop: Decimal

    @classmethod
    def measure(cls, low, high, scale):
        bounds = cls(reading(low) * scale, reading(high) * scale)
        if bounds.start > bounds.stop:
            raise ValueError("量程上下限顺序颠倒")
        return bounds

    def contains(self, other):
        return self.start <= other.start <= other.stop <= self.stop


def coverage(row):
    factor = unit(row["unit"], row["method"])
    bands = row["bands"]
    if not isinstance(bands, list) or not 1 <= len(bands) <= 100:
        raise ValueError("证书的量程列表无效")
    ranges = sorted(Interval.measure(lo, hi, factor) for lo, hi in bands)
    merged = []
    for span in ranges:
        if merged and span.start <= merged[-1].stop:
            previous = merged.pop()
            span = Interval(previous.start, max(previous.stop, span.stop))
        merged.append(span)
    return merged
