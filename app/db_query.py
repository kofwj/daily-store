"""门店查询层：月累计、日值、保存、校准、区间事实与看板聚合。"""
from __future__ import annotations

import sqlite3
from datetime import date
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .db_core import (
    _now,
    begin_immediate,
    get_report,
    list_metrics,
    month_bounds,
    record_edit,
    sql_in,
)
from .metrics_seed import to_stored


def prev_month_cum(
    conn: sqlite3.Connection, store_id: int, biz_date: date
) -> Dict[str, int]:
    """本月 1 号到昨日（不含当天）的累计。"""
    start, _end = month_bounds(biz_date)
    yesterday = date.fromordinal(biz_date.toordinal() - 1).isoformat() if biz_date.day > 1 else None
    out = {row["code"]: 0 for row in list_metrics(conn)}
    if yesterday is None:
        return out
    rows = conn.execute(
        """
        SELECT metric_code, SUM(day_value) AS total
        FROM daily_facts
        WHERE store_id=? AND biz_date>=? AND biz_date<=?
        GROUP BY metric_code
        """,
        (store_id, start, yesterday),
    )
    for row in rows:
        out[row["metric_code"]] = int(row["total"] or 0)
    return out

def month_cum_through(
    conn: sqlite3.Connection, store_id: int, biz_date: date
) -> Dict[str, int]:
    start, end = month_bounds(biz_date)
    out = {row["code"]: 0 for row in list_metrics(conn)}
    rows = conn.execute(
        """
        SELECT metric_code, SUM(day_value) AS total
        FROM daily_facts
        WHERE store_id=? AND biz_date>=? AND biz_date<=?
        GROUP BY metric_code
        """,
        (store_id, start, end),
    )
    for row in rows:
        out[row["metric_code"]] = int(row["total"] or 0)
    return out

def day_values(conn: sqlite3.Connection, store_id: int, biz_date: date) -> Dict[str, int]:
    out = {row["code"]: 0 for row in list_metrics(conn)}
    rows = conn.execute(
        """
        SELECT metric_code, day_value FROM daily_facts
        WHERE store_id=? AND biz_date=?
        """,
        (store_id, biz_date.isoformat()),
    )
    for row in rows:
        out[row["metric_code"]] = int(row["day_value"] or 0)
    return out

def save_daily(
    conn: sqlite3.Connection,
    *,
    store_id: int,
    biz_date: date,
    values: Dict[str, int],
    user_id: int,
    compact: bool = False,
    note: str = "",
) -> Optional[Tuple[int, int]]:
    # 最高频写路径：先占写锁再写，避免并发保存时 DEFERRED 升级写锁偶发 locked
    begin_immediate(conn)
    codes = {row["code"] for row in list_metrics(conn)}
    day = biz_date.isoformat()
    conn.execute(
        """
        INSERT INTO daily_reports(biz_date, store_id, submitted_by, submitted_at, compact, note)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(biz_date, store_id) DO UPDATE SET
            submitted_by=excluded.submitted_by,
            submitted_at=excluded.submitted_at,
            compact=excluded.compact,
            note=excluded.note
        """,
        (day, store_id, user_id, _now(), 1 if compact else 0, note or ""),
    )
    for code, raw in values.items():
        if code not in codes:
            continue
        value = max(0, to_stored(code, raw) if not isinstance(raw, int) else max(0, raw))
        conn.execute(
            """
            INSERT INTO daily_facts(biz_date, store_id, metric_code, day_value)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(biz_date, store_id, metric_code) DO UPDATE SET
                day_value=excluded.day_value
            """,
            (day, store_id, code, value),
        )
    # 未提交的指标写成 0，避免旧值残留
    for code in codes:
        if code not in values:
            conn.execute(
                """
                INSERT INTO daily_facts(biz_date, store_id, metric_code, day_value)
                VALUES (?, ?, ?, 0)
                ON CONFLICT(biz_date, store_id, metric_code) DO UPDATE SET
                    day_value=0
                """,
                (day, store_id, code),
            )
    return auto_calibrate_phone_sales(
        conn, store_id=store_id, biz_date=biz_date, user_id=user_id
    )

POS_CAL_NOTE = "POS流水校准"
POS_AUTOCAL_NOTE = "POS流水校准（补交自动）"


def save_pos_phone_sales(
    conn: sqlite3.Connection, biz_date: date, per_store: Mapping[int, int]
) -> None:
    """把某天 POS 手机净销量快照写进库（覆盖同一天）：只传流水里出现过的门店。"""
    begin_immediate(conn)
    day = biz_date.isoformat()
    conn.execute("DELETE FROM pos_phone_sales WHERE biz_date=?", (day,))
    now = _now()
    for sid, qty in per_store.items():
        conn.execute(
            "INSERT INTO pos_phone_sales(biz_date, store_id, qty, updated_at) VALUES (?, ?, ?, ?)",
            (day, int(sid), max(0, int(qty)), now),
        )


def pos_phone_qty(
    conn: sqlite3.Connection, store_id: int, biz_date: date
) -> Optional[int]:
    """POS 那天那店的手机净销量；没快照（流水里没这家店 / 那天没导过流水）返回 None。"""
    row = conn.execute(
        "SELECT qty FROM pos_phone_sales WHERE biz_date=? AND store_id=?",
        (biz_date.isoformat(), int(store_id)),
    ).fetchone()
    return int(row["qty"]) if row is not None else None


def auto_calibrate_phone_sales(
    conn: sqlite3.Connection, *, store_id: int, biz_date: date, user_id: int
) -> Optional[Tuple[int, int]]:
    """补交 / 补录日报保存后，按当天 POS 快照自动校准手机销量；返回 (旧值, 新值)。

    只在有 POS 快照（当天流水里出现过这家店）且手填数与 POS 不一致时才改；
    跟 save_daily 同一笔事务，记 report_edits（备注跟早间校准分开，便于识别）。
    """
    target = pos_phone_qty(conn, store_id, biz_date)
    if target is None:
        return None
    current = int(day_values(conn, store_id, biz_date).get("phone_sales", 0) or 0)
    if current == target:
        return None
    conn.execute(
        """
        INSERT INTO daily_facts(biz_date, store_id, metric_code, day_value)
        VALUES (?, ?, 'phone_sales', ?)
        ON CONFLICT(biz_date, store_id, metric_code) DO UPDATE SET
            day_value=excluded.day_value
        """,
        (biz_date.isoformat(), int(store_id), int(target)),
    )
    record_edit(
        conn,
        biz_date=biz_date,
        store_id=int(store_id),
        user_id=user_id,
        before={"phone_sales": current},
        after={"phone_sales": int(target)},
        note=POS_AUTOCAL_NOTE,
    )
    return (current, int(target))


def week_metric_total(
    conn: sqlite3.Connection, store_id: int, start: date, end: date, metric_codes: Sequence[str]
) -> int:
    codes = [c for c in metric_codes if c]
    if not codes:
        return 0
    placeholders = ",".join("?" * len(codes))
    row = conn.execute(
        f"""
        SELECT COALESCE(SUM(day_value), 0) AS total
        FROM daily_facts
        WHERE store_id=? AND biz_date>=? AND biz_date<=? AND metric_code IN ({placeholders})
        """,
        (store_id, start.isoformat(), end.isoformat(), *codes),
    ).fetchone()
    return int(row["total"] or 0)


def set_day_value(
    conn: sqlite3.Connection,
    *,
    store_id: int,
    biz_date: date,
    metric_code: str,
    value: int,
    user_id: int,
    note: str = "校准单元格",
) -> None:
    """只改某一天某一个指标，不动其它格子。"""
    begin_immediate(conn)
    codes = {row["code"] for row in list_metrics(conn)}
    if metric_code not in codes:
        raise ValueError("没有这个指标")
    value = max(0, to_stored(metric_code, value) if not isinstance(value, int) else int(value or 0))
    day = biz_date.isoformat()
    before = {metric_code: int(day_values(conn, store_id, biz_date).get(metric_code, 0) or 0)}
    if before[metric_code] == value:
        return
    report = get_report(conn, store_id, biz_date)
    if report is None:
        conn.execute(
            """
            INSERT INTO daily_reports(biz_date, store_id, submitted_by, submitted_at, compact, note)
            VALUES (?, ?, ?, ?, 0, ?)
            """,
            (day, store_id, user_id, _now(), "管理员校准单元格"),
        )
    conn.execute(
        """
        INSERT INTO daily_facts(biz_date, store_id, metric_code, day_value)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(biz_date, store_id, metric_code) DO UPDATE SET
            day_value=excluded.day_value
        """,
        (day, store_id, metric_code, value),
    )
    record_edit(
        conn,
        biz_date=biz_date,
        store_id=store_id,
        user_id=user_id,
        before=before,
        after={metric_code: value},
        note=note or "校准单元格",
    )

def facts_in_range(
    conn: sqlite3.Connection, store_id: int, start: date, end: date
) -> List[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT f.biz_date, f.metric_code, f.day_value, m.name, m.section, m.sort_order
            FROM daily_facts f
            JOIN metrics m ON m.code = f.metric_code
            WHERE f.store_id=? AND f.biz_date>=? AND f.biz_date<=?
            ORDER BY f.biz_date, m.sort_order
            """,
            (store_id, start.isoformat(), end.isoformat()),
        )
    )

def dashboard_today(conn: sqlite3.Connection, store_ids: Iterable[int], biz_date: date) -> List[Dict[str, Any]]:
    ids = list(store_ids)
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    stores = list(
        conn.execute(
            f"SELECT * FROM stores WHERE id IN ({placeholders}) ORDER BY sort_order, id",
            ids,
        )
    )
    reports = {
        row["store_id"]: row
        for row in conn.execute(
            f"""
            SELECT r.*, u.display_name AS submitter_name
            FROM daily_reports r
            LEFT JOIN users u ON u.id = r.submitted_by
            WHERE r.biz_date=? AND r.store_id IN ({placeholders})
            """,
            [biz_date.isoformat(), *ids],
        )
    }
    out = []
    for store in stores:
        report = reports.get(store["id"])
        out.append(
            {
                "store": store,
                "submitted": report is not None,
                "submitted_at": report["submitted_at"] if report else None,
                "submitter_name": report["submitter_name"] if report else None,
            }
        )
    return out


def stores_reported_in_range(
    conn: sqlite3.Connection,
    store_ids: Iterable[int],
    start: date,
    end: date,
) -> Set[int]:
    """区间内交过日报的门店 ID 集合。空列表或非法区间返回空集。"""
    if end < start:
        return set()
    clause, params = sql_in("store_id", list(store_ids))
    if clause == "1=0":
        return set()
    return {
        int(row["store_id"])
        for row in conn.execute(
            f"""
            SELECT DISTINCT store_id FROM daily_reports
            WHERE biz_date>=? AND biz_date<=? AND {clause}
            """,
            [start.isoformat(), end.isoformat(), *params],
        )
    }


def last_report_date(
    conn: sqlite3.Connection,
    store_ids: Iterable[int],
    start: date,
    end: date,
) -> Optional[date]:
    """区间内最后一次交日报的日期，也就是「数据实际到哪天」；一条都没有返回 None。

    考核页抬头用它：日报当晚才填，白天看本月累计时今天通常是空的，
    抬头写今天会让人以为今天的数已经进来了。
    """
    if end < start:
        return None
    clause, params = sql_in("store_id", list(store_ids))
    if clause == "1=0":
        return None
    row = conn.execute(
        f"""
        SELECT MAX(biz_date) AS d FROM daily_reports
        WHERE biz_date>=? AND biz_date<=? AND {clause}
        """,
        [start.isoformat(), end.isoformat(), *params],
    ).fetchone()
    raw = ((row["d"] if row is not None else "") or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def stores_reported_in_month(
    conn: sqlite3.Connection, store_ids: Iterable[int], as_of: date
) -> Set[int]:
    """本月 1 号到 as_of 交过日报的店 id。空列表返回空集（保持向后兼容）。"""
    start = as_of.replace(day=1)
    return stores_reported_in_range(conn, store_ids, start, as_of)


def store_reported_days(
    conn: sqlite3.Connection,
    store_ids: Sequence[int],
    start: date,
    end: date,
) -> Dict[int, int]:
    """区间内各店交过日报的天数：{store_id: 交报天数}。"""
    if end < start:
        return {}
    clause, params = sql_in("store_id", store_ids)
    if clause == "1=0":
        return {}
    rows = conn.execute(
        f"""
        SELECT store_id, COUNT(*) AS n
        FROM daily_reports
        WHERE biz_date>=? AND biz_date<=? AND {clause}
        GROUP BY store_id
        """,
        [start.isoformat(), end.isoformat(), *params],
    )
    return {int(row["store_id"]): int(row["n"]) for row in rows}


def daily_reports_on_date(
    conn: sqlite3.Connection,
    store_ids: Sequence[int],
    day: date,
) -> Dict[int, sqlite3.Row]:
    """某天指定门店的交报元数据（含提交人姓名与备注）：{store_id: row}。"""
    clause, params = sql_in("r.store_id", store_ids)
    if clause == "1=0":
        return {}
    rows = conn.execute(
        f"""
        SELECT r.store_id, r.submitted_at, r.note, u.display_name AS submitter_name
        FROM daily_reports r
        LEFT JOIN users u ON u.id = r.submitted_by
        WHERE r.biz_date=? AND {clause}
        """,
        [day.isoformat(), *params],
    )
    return {int(row["store_id"]): row for row in rows}


def store_month_daily_reports(
    conn: sqlite3.Connection,
    store_id: int,
    start: date,
    end: date,
) -> Dict[str, sqlite3.Row]:
    """单店在指定区间逐日的交报元数据：{biz_date: row}。"""
    rows = conn.execute(
        """
        SELECT r.biz_date, r.submitted_at, u.display_name AS submitter_name
        FROM daily_reports r
        LEFT JOIN users u ON u.id = r.submitted_by
        WHERE r.store_id=? AND r.biz_date>=? AND r.biz_date<=?
        ORDER BY r.biz_date
        """,
        (int(store_id), start.isoformat(), end.isoformat()),
    )
    return {str(row["biz_date"]): row for row in rows}


def store_reported_dates(
    conn: sqlite3.Connection,
    store_id: int,
    start: date,
    end: date,
) -> Set[str]:
    """单店在指定区间内已交日报的日期集合（ISO 字符串）。"""
    rows = conn.execute(
        """
        SELECT biz_date FROM daily_reports
        WHERE store_id=? AND biz_date>=? AND biz_date<=?
        """,
        (int(store_id), start.isoformat(), end.isoformat()),
    )
    return {row["biz_date"] for row in rows}


def range_metric_days(
    conn: sqlite3.Connection,
    store_ids: Iterable[int],
    start: date,
    end: date,
    metric_codes: Sequence[str],
) -> List[sqlite3.Row]:
    """区间内各店各指标按日明细，供按店不同截止日再截断。"""
    ids = [int(sid) for sid in store_ids]
    codes = [c for c in metric_codes if c]
    if not ids or not codes or end < start:
        return []
    id_ph = ",".join("?" * len(ids))
    code_ph = ",".join("?" * len(codes))
    return list(
        conn.execute(
            f"""
            SELECT store_id, biz_date, metric_code, day_value
            FROM daily_facts
            WHERE store_id IN ({id_ph}) AND biz_date>=? AND biz_date<=?
              AND metric_code IN ({code_ph})
            """,
            [*ids, start.isoformat(), end.isoformat(), *codes],
        )
    )


def range_metric_totals(
    conn: sqlite3.Connection,
    store_ids: Iterable[int],
    start: date,
    end: date,
    metric_codes: Sequence[str],
) -> Dict[int, Dict[str, int]]:
    """区间内各店各指标合计。空店/空码返回空 dict。"""
    ids = [int(sid) for sid in store_ids]
    codes = [c for c in metric_codes if c]
    if not ids or not codes:
        return {}
    id_ph = ",".join("?" * len(ids))
    code_ph = ",".join("?" * len(codes))
    out: Dict[int, Dict[str, int]] = {sid: {c: 0 for c in codes} for sid in ids}
    for row in conn.execute(
        f"""
        SELECT store_id, metric_code, COALESCE(SUM(day_value), 0) AS total
        FROM daily_facts
        WHERE store_id IN ({id_ph}) AND biz_date>=? AND biz_date<=?
          AND metric_code IN ({code_ph})
        GROUP BY store_id, metric_code
        """,
        [*ids, start.isoformat(), end.isoformat(), *codes],
    ):
        sid = int(row["store_id"])
        code = row["metric_code"]
        if sid in out and code in out[sid]:
            out[sid][code] = int(row["total"] or 0)
    return out

