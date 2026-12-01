"""V5 搭载率计分纯函数与分子拆列单测（规格书 §8.1 & §8.3）。"""

from __future__ import annotations

from datetime import date

import pytest

from app import db, db_carry, v5_score


@pytest.mark.parametrize(
    "n, d, exp_state, exp_rate, exp_score",
    [
        (16, 34, "OK", 0.471, 100.0),
        (31, 85, "OK", 0.365, 100.0),
        (24, 72, "OK", 0.333, 94.9),  # 回归锁：先取整 0.333 再算分 -> 94.9（非 95.0）
        (25, 83, "OK", 0.301, 85.3),
        (22, 74, "OK", 0.297, 84.1),
        (33, 118, "OK", 0.280, 79.0),
        (21, 89, "OK", 0.236, 65.8),
        (20, 108, "OK", 0.185, 50.5),
        (192, 663, "OK", 0.290, 82.0),  # 回归锁：0.28959 -> 0.290 -> 82.0
        (15, 100, "OK", 0.150, 40.0),
        (35, 100, "OK", 0.350, 100.0),  # 回归锁：边界 35%
        (5, 0, "ZERO_DENOMINATOR", 0.0, 40.0),
        (5, None, "NO_DENOMINATOR", None, None),
        (0, 100, "OK", 0.000, 40.0),
        (34, 97, "OK", 0.351, 100.0),
        (1, 3, "OK", 0.333, 94.9),
    ],
)
def test_v5_score_table(n, d, exp_state, exp_rate, exp_score):
    res = v5_score.carry_score(n, d)
    assert res["state"] == exp_state
    assert res["rate"] == exp_rate
    assert res["score"] == exp_score


def test_carry_rate_round_half_up():
    # 0.1505 用 ROUND_HALF_UP 应进位成 0.151（银行家舍入会错成 0.150）
    assert v5_score.carry_rate(301, 2000) == 0.151
    with pytest.raises(ValueError):
        v5_score.carry_rate(1, 0)
    with pytest.raises(ValueError):
        v5_score.carry_rate(1, -5)


def test_welcome_split(tmp_db):
    """n_ai + n_cut + n_rebate + n_gift2g + n_welcome + n_other == numerator_count；
    welcome_back 单列展示不影响总分，且全球通/小天才排除在分子外。"""
    with db.get_db() as conn:
        st = conn.execute("SELECT id FROM stores WHERE code='store-alpha'").fetchone()
        sid = int(st["id"])
        uid = int(conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"])
        db.save_daily(
            conn,
            store_id=sid,
            biz_date=date(2026, 11, 15),
            user_id=uid,
            values={
                "ai_contract": 4,
                "coin_cut_new_recharge": 3,
                "coin_cut_new_savings": 2,
                "coin_cut_new_full": 1,
                "phone_discount": 5,
                "gift_2g": 6,
                "welcome_back": 7,
                "coin_cut_old_cmcc": 99,  # 必须排除
                "coin_cut_xtc": 88,       # 必须排除
            },
            note="",
        )
        num = db_carry.numerator_of_month(conn, [sid], date(2026, 11, 30))[sid]
        assert num["n_ai"] == 4
        assert num["n_cut"] == 6
        assert num["n_rebate"] == 5
        assert num["n_gift2g"] == 6
        assert num["n_welcome"] == 7
        assert num["n_other"] == 0
        assert (
            num["n_ai"] + num["n_cut"] + num["n_rebate"] + num["n_gift2g"] + num["n_welcome"] + num["n_other"]
            == num["total"]
            == 28
        )
        # 无论 welcome_back 归在 n_welcome 还是并进 n_cut，总分完全一致
        s_split = v5_score.carry_score(num["total"], 100)["score"]
        s_merged = v5_score.carry_score(num["n_ai"] + (num["n_cut"] + num["n_welcome"]) + num["n_rebate"] + num["n_gift2g"], 100)["score"]
        assert s_split == s_merged == 79.0
