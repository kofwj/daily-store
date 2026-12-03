"""垫资台账：门店记流水，管理员兑付，月底按店汇总。"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .db_core import _now, begin_immediate, month_bounds, require_lastrowid, today_local
from .db_core import sql_in as _store_in

MAX_AMOUNT = 10_000_000.0


def yuan_to_cents(value: Any) -> int:
    number = float(value or 0)
    if not math.isfinite(number) or abs(number) > MAX_AMOUNT:
        raise ValueError("金额必须是有限数字且不超过 1000 万")
    return int(round(number * 100))


def cents_to_yuan(value: Any) -> float:
    return round(int(value or 0) / 100, 2)


_THOUSANDS_RE = re.compile(r"^\d{1,3}[,，]\d{3}([,，]\d{3})*(\.\d+)?$")


def parse_money(raw: Any) -> float:
    """只剥正规的千分位（1,234）；「12,5」这类含糊输入直接报错，不猜。"""
    text = str(raw or "").strip()
    if text and ("," in text or "，" in text):
        if not _THOUSANDS_RE.fullmatch(text):
            raise ValueError("金额格式不对")
        text = text.replace(",", "").replace("，", "")
    if not text:
        return 0.0
    return cents_to_yuan(yuan_to_cents(text))


def money_ok(*amounts: float) -> bool:
    """三类金额至少一项非零。不抛异常；非数字或超限视为 0。"""
    for v in amounts:
        try:
            if abs(yuan_to_cents(v)) >= 1:
                return True
        except (ValueError, TypeError):
            continue
    return False


def store_advance_window(today: date) -> Tuple[date, date]:
    """门店能填的垫资业务日窗口：本月，外加次月 1 日当天的上月补录。

    也就是说 10 月 1 日还能补 9 月的垫资，10 月 2 日起就只认 10 月了。
    管理员不受这条限制（见 views_advance）。
    """
    month_start = today.replace(day=1)
    if today.day == 1:
        return (month_start - timedelta(days=1)).replace(day=1), today
    return month_start, today


def _money_select(alias: str = "a") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"ROUND({prefix}broadband / 100.0, 2) AS broadband, "
        f"ROUND({prefix}rebate / 100.0, 2) AS rebate, "
        f"ROUND({prefix}other / 100.0, 2) AS other, "
        f"ROUND({prefix}sesame / 100.0, 2) AS sesame, "
        f"{prefix}source AS source, {prefix}ext_id AS ext_id, "
        f"ROUND(({prefix}broadband + {prefix}rebate + {prefix}other + {prefix}sesame) / 100.0, 2) AS total"
    )


def _snapshot(row: Optional[sqlite3.Row], *, cents: bool = False) -> dict:
    if row is None:
        return {}
    out = {key: row[key] for key in row.keys()}
    if cents:
        for key in ("broadband", "rebate", "other", "sesame"):
            if key in out:
                out[key] = cents_to_yuan(out[key])
    return out


def _audit(conn, row, *, user_id: int, action: str, before: dict, after: dict, note: str = "") -> None:
    conn.execute(
        """INSERT INTO advance_edits(advance_id, store_id, user_id, biz_date, edited_at,
           action, before_json, after_json, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (row["id"], row["store_id"], user_id, row["biz_date"], _now(), action,
         json.dumps(before, ensure_ascii=False, default=str),
         json.dumps(after, ensure_ascii=False, default=str), note),
    )


def record_advance(
    conn: sqlite3.Connection,
    *,
    store_id: int,
    user_id: int,
    biz_date: date,
    phone: str = "",
    broadband: float = 0,
    rebate: float = 0,
    other: float = 0,
    sesame: float = 0,
    note: str = "",
    source: str = "",
    ext_id: str = "",
    paid: bool = False,
    advance_id: Optional[int] = None,
) -> int:
    payload: Dict[str, Any] = {
        "user_id": user_id,
        "updated_at": _now(),
        "biz_date": biz_date.isoformat(),
        "phone": (phone or "").strip()[:20],
        "broadband": yuan_to_cents(broadband),
        "rebate": yuan_to_cents(rebate),
        "other": yuan_to_cents(other),
        "sesame": yuan_to_cents(sesame),
        "note": (note or "").strip()[:500],
        "source": (source or "").strip()[:20],
        "ext_id": (ext_id or "").strip()[:80],
    }
    if advance_id:
        row = conn.execute(
            "SELECT * FROM advance_posts WHERE id=? AND store_id=?",
            (advance_id, store_id),
        ).fetchone()
        if row is None:
            raise ValueError("missing")
        # 官方导入（芝麻）与系统自动生成（顺差让利）都不许手改：要改只能作废再来
        if (row["source"] or "") in ("sesame", "imei"):
            raise ValueError("imported_locked")
        if int(row["paid"] or 0):
            raise ValueError("paid_locked")
        before = _snapshot(row, cents=True)
        conn.execute(
            """
            UPDATE advance_posts
            SET user_id=:user_id, updated_at=:updated_at, biz_date=:biz_date,
                phone=:phone, broadband=:broadband, rebate=:rebate, other=:other,
                sesame=:sesame, note=:note
            WHERE id=:id
            """,
            {**payload, "id": int(advance_id)},
        )
        after = conn.execute("SELECT * FROM advance_posts WHERE id=?", (int(advance_id),)).fetchone()
        _audit(conn, after, user_id=user_id, action="update", before=before, after=_snapshot(after, cents=True))
        return int(advance_id)
    paid_flag = 1 if paid else 0
    paid_at = payload["updated_at"][:10] if paid else ""
    paid_by = user_id if paid else None
    cur = conn.execute(
        """
        INSERT INTO advance_posts(
            store_id, user_id, created_at, updated_at, biz_date, phone,
            broadband, rebate, other, sesame, source, ext_id, note, paid, paid_at, paid_by
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            store_id,
            payload["user_id"],
            payload["updated_at"],
            payload["updated_at"],
            payload["biz_date"],
            payload["phone"],
            payload["broadband"],
            payload["rebate"],
            payload["other"],
            payload["sesame"],
            payload["source"],
            payload["ext_id"],
            payload["note"],
            paid_flag,
            paid_at,
            paid_by,
        ),
    )
    new_id = require_lastrowid(cur)
    created = conn.execute("SELECT * FROM advance_posts WHERE id=?", (new_id,)).fetchone()
    _audit(conn, created, user_id=user_id, action="create", before={}, after=_snapshot(created, cents=True))
    return new_id


def get_advance(conn: sqlite3.Connection, advance_id: int, store_id: int):
    return conn.execute(
        f"""
        SELECT id, store_id, user_id, created_at, updated_at, biz_date, phone, note,
               paid, paid_at, paid_by, {_money_select('')}
        FROM advance_posts WHERE id=? AND store_id=?
        """,
        (advance_id, store_id),
    ).fetchone()


def delete_advance(
    conn: sqlite3.Connection, advance_id: int, store_id: int, *, user_id: int, allow_imported: bool = False
) -> bool:
    row = get_advance(conn, advance_id, store_id)
    if row is None:
        return False
    is_imported = (row["source"] or "") in ("sesame", "imei")
    if is_imported and not allow_imported:
        raise ValueError("imported_locked")
    if int(row["paid"] or 0) and not (is_imported and allow_imported):
        return False
    before = _snapshot(row)  # get_advance() 已按元返回
    conn.execute("DELETE FROM advance_posts WHERE id=? AND store_id=?", (advance_id, store_id))
    _audit(conn, row, user_id=user_id, action="delete", before=before, after={})
    return True


def set_advance_phone(
    conn: sqlite3.Connection, advance_id: int, store_id: int, phone: str, *, user_id: int
) -> str:
    """只写 `phone` 一个字段，任何金额都不碰。

    顺差让利确认时自动生成的行（`source='imei'`）和芝麻官方导入的行金额锁死是
    对的——那是钱。但号码回答的只是「这笔钱付给了谁」，漏了就逼人作废重录，代价
    远大于收益：作废会把已经兑付的流水冲开，还要用负数冲账把账做平。

    所以这里开一条窄路径：只 UPDATE `phone`，`broadband/rebate/other/sesame/paid/
    source/ext_id` 一个字段都不动，改动照常落 `advance_edits`（action='update_phone'）。
    返回 missing / empty / unchanged / ok，由视图翻成人话。
    """
    row = conn.execute(
        "SELECT * FROM advance_posts WHERE id=? AND store_id=?",
        (int(advance_id), int(store_id)),
    ).fetchone()
    if row is None:
        return "missing"
    new_phone = (phone or "").strip()[:20]
    if not new_phone:
        return "empty"
    if new_phone == str(row["phone"] or ""):
        return "unchanged"
    before = _snapshot(row, cents=True)
    conn.execute(
        "UPDATE advance_posts SET phone=?, updated_at=?, user_id=? WHERE id=?",
        (new_phone, _now(), user_id, int(advance_id)),
    )
    after = conn.execute(
        "SELECT * FROM advance_posts WHERE id=?", (int(advance_id),)
    ).fetchone()
    _audit(
        conn,
        after,
        user_id=user_id,
        action="update_phone",
        before=before,
        after=_snapshot(after, cents=True),
        note="只补号码，金额未动",
    )
    return "ok"


def set_advance_paid(
    conn: sqlite3.Connection,
    advance_ids: Iterable[int | str],
    *,
    paid: bool,
    user_id: int,
    paid_at: Optional[date] = None,
) -> int:
    ids = [int(i) for i in advance_ids if str(i).isdigit() or isinstance(i, int)]
    if not ids:
        return 0
    begin_immediate(conn)
    now_s = _now()
    rows = []
    for i in ids:
        row = conn.execute("SELECT * FROM advance_posts WHERE id=?", (i,)).fetchone()
        if row is not None:
            rows.append(row)
    day = (paid_at or today_local()).isoformat()
    changed = 0
    for old in rows:
        was_paid = int(old["paid"] or 0)
        if paid and was_paid:
            continue
        if not paid and not was_paid:
            continue
        if paid:
            cur = conn.execute(
                "UPDATE advance_posts SET paid=1, paid_at=?, paid_by=?, updated_at=? WHERE id=? AND paid=0",
                (day, user_id, now_s, old["id"]),
            )
        else:
            # 芝麻导入的记录「导入即已兑」，不进取消兑付；与其他路径对 sesame 的保护一致
            cur = conn.execute(
                "UPDATE advance_posts SET paid=0, paid_at='', paid_by=NULL, updated_at=? "
                "WHERE id=? AND paid=1 AND source NOT IN ('sesame','imei')",
                (now_s, old["id"]),
            )
        if cur.rowcount <= 0:
            # 状态没变（典型：勾进了受保护的芝麻记录），不算成功、不写审计
            continue
        new = conn.execute("SELECT * FROM advance_posts WHERE id=?", (old["id"],)).fetchone()
        _audit(conn, new, user_id=user_id, action="pay" if paid else "unpay",
               before=_snapshot(old, cents=True), after=_snapshot(new, cents=True), note="兑付状态变更")
        changed += 1
    return changed


def count_advances(
    conn: sqlite3.Connection,
    *,
    store_id: Optional[int],
    start: date,
    end: date,
    paid: Optional[int] = None,
    store_ids: Optional[Sequence[int]] = None,
) -> int:
    where = ["biz_date>=?", "biz_date<=?"]
    params: List[Any] = [start.isoformat(), end.isoformat()]
    if store_id:
        where.append("store_id=?")
        params.append(store_id)
    elif store_ids is not None:
        clause, ids = _store_in("store_id", store_ids)
        where.append(clause)
        params.extend(ids)
    if paid is not None:
        where.append("paid=?")
        params.append(int(paid))
    return int(
        conn.execute(
            f"SELECT COUNT(*) FROM advance_posts WHERE {' AND '.join(where)}",
            params,
        ).fetchone()[0]
        or 0
    )

def list_advance_ids(
    conn: sqlite3.Connection,
    *,
    store_id: Optional[int],
    start: date,
    end: date,
    paid: Optional[int] = None,
    store_ids: Optional[Sequence[int]] = None,
    limit: int = 2000,
) -> List[int]:
    """筛选条件下的 id 列表，给「全部兑付 / 全部取消兑付」用。

    WHERE 跟 count_advances / list_advances 同一套，翻页看不全也能一次处理完。
    要判断「有没有超上限」的调用方请自己传 limit=上限+1：默认值一旦被改小，
    护栏就失效，那是静默少兑——钱少了还不报错。
    """
    where = ["biz_date>=?", "biz_date<=?"]
    params: List[Any] = [start.isoformat(), end.isoformat()]
    if store_id:
        where.append("store_id=?")
        params.append(store_id)
    elif store_ids is not None:
        clause, ids = _store_in("store_id", store_ids)
        where.append(clause)
        params.extend(ids)
    if paid is not None:
        where.append("paid=?")
        params.append(int(paid))
    params.append(int(limit))
    return [
        int(row["id"])
        for row in conn.execute(
            f"SELECT id FROM advance_posts WHERE {' AND '.join(where)} ORDER BY id LIMIT ?",
            params,
        )
    ]


def advance_paid_totals(
    conn: sqlite3.Connection,
    *,
    start: date,
    end: date,
    store_id: Optional[int] = None,
    store_ids: Optional[Sequence[int]] = None,
) -> Dict[str, Any]:
    """区间内「可兑付 / 可撤回」的笔数与金额，一条 SQL，给兑付页的批量按钮兜底。

    可撤回要排除芝麻导入（导入即已兑，set_advance_paid 也撤不动它），
    不然按钮上的笔数会比实际能撤的多，点下去才发现少了几笔。
    """
    where = ["biz_date>=?", "biz_date<=?"]
    params: List[Any] = [start.isoformat(), end.isoformat()]
    if store_id:
        where.append("store_id=?")
        params.append(int(store_id))
    elif store_ids is not None:
        clause, ids = _store_in("store_id", store_ids)
        where.append(clause)
        params.extend(ids)
    row = conn.execute(
        f"""
        SELECT
            SUM(CASE WHEN IFNULL(paid, 0)=0 THEN 1 ELSE 0 END) AS unpaid_n,
            ROUND(SUM(CASE WHEN IFNULL(paid, 0)=0
                           THEN broadband + rebate + other + sesame ELSE 0 END) / 100.0, 2) AS unpaid_total,
            SUM(CASE WHEN IFNULL(paid, 0)=1 AND source NOT IN ('sesame','imei') THEN 1 ELSE 0 END) AS revert_n,
            ROUND(SUM(CASE WHEN IFNULL(paid, 0)=1 AND source NOT IN ('sesame','imei')
                           THEN broadband + rebate + other + sesame ELSE 0 END) / 100.0, 2) AS revert_total
        FROM advance_posts
        WHERE {' AND '.join(where)}
        """,
        params,
    ).fetchone()
    return {
        "unpaid_n": int(row["unpaid_n"] or 0),
        "unpaid_total": float(row["unpaid_total"] or 0),
        "revert_n": int(row["revert_n"] or 0),
        "revert_total": float(row["revert_total"] or 0),
    }


def list_advances(
    conn: sqlite3.Connection,
    *,
    store_id: Optional[int],
    start: date,
    end: date,
    paid: Optional[int] = None,
    limit: int = 50,
    offset: int = 0,
    store_ids: Optional[Sequence[int]] = None,
) -> List[sqlite3.Row]:
    where = ["a.biz_date>=?", "a.biz_date<=?"]
    params: List[Any] = [start.isoformat(), end.isoformat()]
    if store_id:
        where.append("a.store_id=?")
        params.append(store_id)
    elif store_ids is not None:
        clause, ids = _store_in("a.store_id", store_ids)
        where.append(clause)
        params.extend(ids)
    if paid is not None:
        where.append("a.paid=?")
        params.append(int(paid))
    params.extend([limit, offset])
    return list(
        conn.execute(
            f"""
            SELECT a.id, a.store_id, a.user_id, a.created_at, a.updated_at, a.biz_date,
                   a.phone, a.note, a.paid, a.paid_at, a.paid_by,
                   {_money_select('a')},
                   st.name AS store_name, st.short_name AS store_short,
                   st.city AS store_city, u.display_name AS submitter_name,
                   p.display_name AS payer_name
            FROM advance_posts a
            JOIN stores st ON st.id = a.store_id
            LEFT JOIN users u ON u.id = a.user_id
            LEFT JOIN users p ON p.id = a.paid_by
            WHERE {' AND '.join(where)}
            ORDER BY a.biz_date DESC, a.id DESC
            LIMIT ? OFFSET ?
            """,
            params,
        )
    )


def list_all_advances(
    conn: sqlite3.Connection, start: date, end: date
) -> List[sqlite3.Row]:
    return list(
        conn.execute(
            f"""
            SELECT a.id, a.store_id, a.user_id, a.created_at, a.updated_at, a.biz_date,
                   a.phone, a.note, a.paid, a.paid_at, a.paid_by,
                   {_money_select('a')},
                   st.name AS store_name, st.short_name AS store_short,
                   st.city AS store_city, st.sort_order AS store_sort
            FROM advance_posts a
            JOIN stores st ON st.id = a.store_id
            WHERE a.biz_date>=? AND a.biz_date<=?
            ORDER BY st.sort_order, st.id, a.biz_date, a.id
            """,
            (start.isoformat(), end.isoformat()),
        )
    )


def advance_carry_over_inbox(
    conn: sqlite3.Connection,
    before: date,
    *,
    end: Optional[date] = None,
    store_ids: Optional[Sequence[int]] = None,
) -> List[sqlite3.Row]:
    """历史遗留：biz_date 早于 before 的未兑付垫资，按店汇总。

    垫资页固定看本月，跨月未兑的旧账就没有入口。这个函数专门给「历史未兑付」
    盘点用：只列真·旧账（before 之前），当月的不算——当月本来就能在本月列表删。
    """
    where = ["a.biz_date < ?", "IFNULL(a.paid, 0) = 0"]
    params: List[Any] = [before.isoformat()]
    if end is not None:
        where.append("a.biz_date <= ?")
        params.append(end.isoformat())
    if store_ids is not None:
        clause, ids = _store_in("a.store_id", store_ids)
        where.append(clause)
        params.extend(ids)
    return list(
        conn.execute(
            f"""
            SELECT a.store_id,
                   st.short_name AS store_short,
                   st.name AS store_name,
                   MIN(a.biz_date) AS first_date,
                   MAX(a.biz_date) AS last_date,
                   COUNT(*) AS n,
                   ROUND(SUM(a.broadband + a.rebate + a.other + a.sesame) / 100.0, 2) AS total
            FROM advance_posts a
            JOIN stores st ON st.id = a.store_id
            WHERE {' AND '.join(where)}
            GROUP BY a.store_id
            ORDER BY st.sort_order, st.id
            """,
            params,
        )
    )


def list_carry_over_advances(
    conn: sqlite3.Connection,
    before: date,
    *,
    end: Optional[date] = None,
    store_ids: Optional[Sequence[int]] = None,
) -> List[sqlite3.Row]:
    """历史遗留未兑付的明细行（与 advance_carry_over_inbox 同一口径）。"""
    where = ["a.biz_date < ?", "IFNULL(a.paid, 0) = 0"]
    params: List[Any] = [before.isoformat()]
    if end is not None:
        where.append("a.biz_date <= ?")
        params.append(end.isoformat())
    if store_ids is not None:
        clause, ids = _store_in("a.store_id", store_ids)
        where.append(clause)
        params.extend(ids)
    return list(
        conn.execute(
            f"""
            SELECT a.id, a.store_id, a.user_id, a.created_at, a.updated_at, a.biz_date,
                   a.phone, a.note, a.paid, a.paid_at, a.paid_by, a.source,
                   {_money_select('a')},
                   st.name AS store_name, st.short_name AS store_short,
                   st.city AS store_city, u.display_name AS submitter_name
            FROM advance_posts a
            JOIN stores st ON st.id = a.store_id
            LEFT JOIN users u ON u.id = a.user_id
            WHERE {' AND '.join(where)}
            ORDER BY a.biz_date ASC, a.id ASC
            """,
            params,
        )
    )


def advance_inbox(conn: sqlite3.Connection, start: date, end: date) -> List[sqlite3.Row]:
    """区间内未兑付按店汇总，管理员看谁有待兑。"""
    return list(
        conn.execute(
            """
            SELECT a.store_id,
                   st.short_name AS store_short,
                   st.name AS store_name,
                   COUNT(*) AS n,
                   ROUND(SUM(a.broadband + a.rebate + a.other + a.sesame) / 100.0, 2) AS total
            FROM advance_posts a
            JOIN stores st ON st.id = a.store_id
            WHERE a.biz_date>=? AND a.biz_date<=? AND a.paid=0
            GROUP BY a.store_id
            ORDER BY st.sort_order, st.id
            """,
            (start.isoformat(), end.isoformat()),
        )
    )


def advance_today_inbox(conn: sqlite3.Connection, day: date) -> List[sqlite3.Row]:
    """当天未兑付：按店汇总，管理员用来看谁交了要兑。"""
    return advance_inbox(conn, day, day)


def advance_range_sums(
    conn: sqlite3.Connection,
    *,
    start: date,
    end: date,
    store_id: Optional[int] = None,
    store_ids: Optional[Sequence[int]] = None,
) -> Dict[str, float]:
    """区间垫资合计 + 未兑笔数，一条 SQL。给兑付页顶栏用，避免把全月行拉进 Python。"""
    where = ["biz_date>=?", "biz_date<=?"]
    params: List[Any] = [start.isoformat(), end.isoformat()]
    if store_id:
        where.append("store_id=?")
        params.append(int(store_id))
    elif store_ids is not None:
        clause, ids = _store_in("store_id", store_ids)
        where.append(clause)
        params.extend(ids)
    row = conn.execute(
        f"""
        SELECT
            ROUND(SUM(broadband) / 100.0, 2) AS broadband,
            ROUND(SUM(rebate) / 100.0, 2) AS rebate,
            ROUND(SUM(other) / 100.0, 2) AS other,
            ROUND(SUM(sesame) / 100.0, 2) AS sesame,
            SUM(CASE WHEN IFNULL(paid, 0)=0 THEN 1 ELSE 0 END) AS unpaid
        FROM advance_posts
        WHERE {' AND '.join(where)}
        """,
        params,
    ).fetchone()
    broadband = float(row["broadband"] or 0)
    rebate = float(row["rebate"] or 0)
    other = float(row["other"] or 0)
    sesame = float(row["sesame"] or 0)
    return {
        "broadband": broadband,
        "rebate": rebate,
        "other": other,
        "sesame": sesame,
        "total": round(broadband + rebate + other + sesame, 2),
        "unpaid": int(row["unpaid"] or 0),
    }


def advance_month_totals(
    conn: sqlite3.Connection, store_ids: Iterable[int], as_of: date
) -> Dict[int, Dict[str, float]]:
    ids = [int(sid) for sid in store_ids]
    out = {
        sid: {"broadband": 0.0, "rebate": 0.0, "other": 0.0, "sesame": 0.0, "total": 0.0}
        for sid in ids
    }
    if not ids:
        return out
    start, end = month_bounds(as_of)
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        f"""
        SELECT store_id,
               ROUND(SUM(broadband) / 100.0, 2) AS broadband,
               ROUND(SUM(rebate) / 100.0, 2) AS rebate,
               ROUND(SUM(other) / 100.0, 2) AS other,
               ROUND(SUM(sesame) / 100.0, 2) AS sesame
        FROM advance_posts
        WHERE biz_date>=? AND biz_date<=? AND store_id IN ({placeholders})
        GROUP BY store_id
        """,
        # date 一律转 ISO 字符串：默认 adapter 自 Python 3.12 起已弃用
        [str(start), str(end), *ids],
    )
    for row in rows:
        sid = int(row["store_id"])
        broadband = float(row["broadband"] or 0)
        rebate = float(row["rebate"] or 0)
        other = float(row["other"] or 0)
        sesame = float(row["sesame"] or 0)
        out[sid] = {
            "broadband": broadband,
            "rebate": rebate,
            "other": other,
            "sesame": sesame,
            "total": round(broadband + rebate + other + sesame, 2),
        }
    return out
