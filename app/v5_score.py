"""V5 店长运营商终端业务搭载率计分。纯函数，不碰 conn，便于单测。"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, Optional

FULL_RATE = 0.35
FLOOR_RATE = 0.15
FULL_SCORE = 100.0
FLOOR_SCORE = 40.0
SLOPE = 300.0  # 每 1 个百分点 +3 分

_D_FULL_RATE = Decimal("0.35")
_D_FLOOR_RATE = Decimal("0.15")
_D_FLOOR_SCORE = Decimal("40")
_D_SLOPE = Decimal("300")
_D_RATE_QUANT = Decimal("0.001")
_D_SCORE_QUANT = Decimal("0.1")


def carry_rate(numerator: int, denominator: int) -> float:
    """搭载率，先取到 0.1 个百分点（0.001，ROUND_HALF_UP）。分母 <= 0 抛 ValueError。"""
    if denominator is None or isinstance(denominator, bool):
        raise ValueError("denominator must be a positive integer")
    if denominator <= 0:
        raise ValueError(f"denominator must be > 0, got {denominator}")
    if numerator < 0:
        raise ValueError(f"numerator must be >= 0, got {numerator}")
    r = (Decimal(int(numerator)) / Decimal(int(denominator))).quantize(
        _D_RATE_QUANT, rounding=ROUND_HALF_UP
    )
    return float(r)


def carry_score(numerator: int, denominator: Optional[int]) -> Dict[str, Any]:
    """返回 {"state": ..., "rate": float|None, "score": float|None}。

    - denominator is None → {"state": "NO_DENOMINATOR", "rate": None, "score": None}
    - denominator == 0    → {"state": "ZERO_DENOMINATOR", "rate": 0.0, "score": 40.0}
    - denominator < 0     → 抛 ValueError（非法分母由调用方判定，不静默吞错）
    - else                → {"state": "OK", "rate": r, "score": s}
    """
    if denominator is None:
        return {"state": "NO_DENOMINATOR", "rate": None, "score": None}
    if isinstance(denominator, bool) or denominator < 0:
        raise ValueError(f"invalid denominator: {denominator}")
    if numerator < 0:
        raise ValueError(f"invalid numerator: {numerator}")
    if denominator == 0:
        return {"state": "ZERO_DENOMINATOR", "rate": 0.0, "score": FLOOR_SCORE}

    r_dec = (Decimal(int(numerator)) / Decimal(int(denominator))).quantize(
        _D_RATE_QUANT, rounding=ROUND_HALF_UP
    )
    if r_dec >= _D_FULL_RATE:
        score = FULL_SCORE
    elif r_dec <= _D_FLOOR_RATE:
        score = FLOOR_SCORE
    else:
        s_dec = (_D_FLOOR_SCORE + (r_dec - _D_FLOOR_RATE) * _D_SLOPE).quantize(
            _D_SCORE_QUANT, rounding=ROUND_HALF_UP
        )
        score = float(s_dec)
    return {"state": "OK", "rate": float(r_dec), "score": score}
