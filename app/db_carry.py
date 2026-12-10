"""V5 搭载率考核：交易流水净销量导入、分母聚合、考核快照、状态机与审计。"""

from __future__ import annotations

import calendar
import hashlib
import json
import re
import sqlite3
import zipfile
from datetime import date, datetime
from io import BytesIO
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import openpyxl
from openpyxl.utils.exceptions import InvalidFileException

from . import db_core, v5_score

# 分子 7 个指标码（不可配置常量，避免现场改口径）
NUMERATOR_CODES: Tuple[str, ...] = (
    "ai_contract",
    "coin_cut_new_recharge",
    "coin_cut_new_savings",
    "coin_cut_new_full",
    "phone_discount",
    "gift_2g",
    "welcome_back",  # 2026-11 管理层拍板计入
)

_CUT_CODES = frozenset({"coin_cut_new_recharge", "coin_cut_new_savings", "coin_cut_new_full"})
_VALID_DOCTYPES = frozenset({"零售单", "零售退货"})
_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_DATE_RE = re.compile(r"(\d{4})\D(\d{1,2})(?:\D(\d{1,2}))?")

# 交易流水固定列位（0-based）
COL_DOCTYPE = 0
COL_ORDER_NO = 1
COL_FINISH_DATE = 3
COL_STORE_NAME = 11
COL_CATEGORY = 44
COL_IMEI = 59
COL_QTY = 63
COL_PRODUCT_NAME = 48   # 商品名称（「S60t全网通(12+512G) 星星海」这样），用来切机型系列

# 演示机出库判据（与 work 侧 tools/demo_machine.py 同口径，双闸取并集）：
# ① 订单备注含「演示机出库」；② 商品档案四级分类含「演示用机／陈列演示用机」。
# 演示机是门店领用陈列，不是消费者购买；混进分母会把终端销量与搭载率考核一起顶高。
COL_NOTE = 6
COL_CATEGORY4 = 46
DEMO_NOTE_KEY = "演示机出库"
DEMO_CAT_KEY = "演示"


def series_of(product_name: Any) -> str:
    """机型系列：与 分析库 build_db.series_of 同一口径（按「全网通」切段取前面）。

    交易流水不直接给「系列」，只给整条商品名称；分析库（AI 通报）用的就是
    这个切法，两边必须一致，否则 V5 提成跳档分母与分析库通报会对不上。
    """
    if not product_name:
        return ""
    return str(product_name).split("全网通")[0].strip()

CATEGORY_LABELS = {
    "MAIN_STORE": "独立主力店",
    "AFFILIATED_STORE": "挂靠小店",
    "TELECOM_STORE": "电信专营",
}

STATE_LABELS = {
    "DRAFT": "草稿",
    "NO_DENOMINATOR": "待导入分母",
    "ZERO_DENOMINATOR": "无销量",
    "CONFIRMED": "已确认",
    "LOCKED": "已锁定",
}


class DuplicateImportError(ValueError):
    def __init__(self, batch_id: int, filename: str):
        self.batch_id = batch_id
        self.filename = filename
        super().__init__(f"该文件本月已导入（批次 #{batch_id}），如需重导请勾选覆盖")


def parse_month_str(month: str) -> Tuple[int, int]:
    m = _MONTH_RE.match((month or "").strip())
    if not m:
        raise ValueError(f"月份格式应为 YYYY-MM：{month!r}")
    y, mo = int(m.group(1)), int(m.group(2))
    if not (1 <= mo <= 12):
        raise ValueError(f"月份无效：{month!r}")
    return y, mo


def month_last_day(month: str) -> date:
    y, mo = parse_month_str(month)
    return date(y, mo, calendar.monthrange(y, mo)[1])


def v5_score_from(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM app_meta WHERE key='v5_score_from'").fetchone()
    return (row["value"] if row else "") or "2026-11"


def v5_seed_configured() -> bool:
    try:
        from . import stores_v5_seed  # noqa: F401

        return True
    except ImportError:
        return False


def is_month_locked(conn: sqlite3.Connection, month: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM store_month_carry WHERE month=? AND state='LOCKED' LIMIT 1",
        (month,),
    ).fetchone()
    return row is not None


def has_any_import(conn: sqlite3.Connection, month: str) -> bool:
    """本月是否已导入过任何交易流水（或手工补过分母）。

    V5 分母口径（2026-12-02 用户拍板）：只要本月有流水入库，没卖到手机的店就是
    「销量 0」按 0 台计（保底 40 分），不再挂「待导入分母」卡住整月确认。
    真正「没导入过」才保留 NO_DENOMINATOR。
    """
    row = conn.execute(
        "SELECT 1 FROM store_carry_import WHERE month=? LIMIT 1", (month,)
    ).fetchone()
    return row is not None


def _parse_finish_date(val: Any) -> Tuple[str, str]:
    """返回 (YYYY-MM, YYYY-MM-DD)；解析失败返回 ('', '')。"""
    if isinstance(val, datetime):
        d = val.date()
        return d.strftime("%Y-%m"), d.isoformat()
    if isinstance(val, date):
        return val.strftime("%Y-%m"), val.isoformat()
    text = str(val or "").strip()
    if not text:
        return "", ""
    m = _DATE_RE.search(text)
    if not m:
        return "", ""
    y, mo = int(m.group(1)), int(m.group(2))
    if not (1 <= mo <= 12):
        return "", ""
    ym = f"{y:04d}-{mo:02d}"
    if m.group(3):
        dy = int(m.group(3))
        if 1 <= dy <= 31:
            return ym, f"{y:04d}-{mo:02d}-{dy:02d}"
    return ym, ""


def _parse_qty(val: Any) -> Tuple[int, bool]:
    """返回 (abs_qty, used_fallback)。零售退货的销量列常为负数（如 -1），取绝对值；空或 0 按 1 台兜底。"""
    if val is None or val == "":
        return 1, True
    try:
        n = abs(int(float(val)))
    except (TypeError, ValueError):
        return 1, True
    if n == 0:
        return 1, True
    return n, False


def parse_transaction_xlsx(content: bytes, target_month: str) -> Dict[str, Any]:
    """解析运营商交易流水 xlsx，返回按门店名称聚合的零售/退货台数与跳过统计。"""
    parse_month_str(target_month)
    try:
        wb = openpyxl.load_workbook(BytesIO(content), read_only=True, data_only=True)
    except (zipfile.BadZipFile, InvalidFileException, KeyError, OSError) as exc:
        raise ValueError(f"不是有效的 xlsx 文件：{exc}") from exc
    try:
        ws = wb["Sheet1"] if "Sheet1" in wb.sheetnames else wb.active
        # 导出文件常带 <dimension ref="A1"/> 错标，必须 reset_dimensions 避免截断到 1 列
        ws.reset_dimensions()

        rows_read = 0
        rows_used = 0
        skipped_category = 0
        skipped_demo = 0
        skipped_doctype: Dict[str, int] = {}
        skipped_month = 0
        qty_fallback_rows = 0
        by_store: Dict[str, Dict[str, Any]] = {}
        all_days: Set[str] = set()

        for row in ws.iter_rows(values_only=True):
            if not row:
                continue
            store_raw = row[COL_STORE_NAME] if len(row) > COL_STORE_NAME else None
            store_name = str(store_raw or "").strip()
            if not store_name or store_name == "门店名称":
                continue

            rows_read += 1
            category = str(row[COL_CATEGORY] if len(row) > COL_CATEGORY else "" or "").strip()
            if category != "手机":
                skipped_category += 1
                continue

            # 演示机出库 = 门店领用陈列，不是消费者购买：不进终端销量与考核分母
            note = str((row[COL_NOTE] if len(row) > COL_NOTE else "") or "").strip()
            cat4 = str((row[COL_CATEGORY4] if len(row) > COL_CATEGORY4 else "") or "").strip()
            if DEMO_NOTE_KEY in note or DEMO_CAT_KEY in cat4:
                skipped_demo += 1
                continue

            doctype = str(row[COL_DOCTYPE] if len(row) > COL_DOCTYPE else "" or "").strip()
            if doctype not in _VALID_DOCTYPES:
                skipped_doctype[doctype or "(空)"] = skipped_doctype.get(doctype or "(空)", 0) + 1
                continue

            ym, day_iso = _parse_finish_date(
                row[COL_FINISH_DATE] if len(row) > COL_FINISH_DATE else None
            )
            if ym != target_month:
                skipped_month += 1
                continue

            qty, used_fb = _parse_qty(row[COL_QTY] if len(row) > COL_QTY else None)
            if used_fb:
                qty_fallback_rows += 1

            rows_used += 1
            entry = by_store.setdefault(
                store_name, {"sales": 0, "refund": 0, "days": set(), "orders": [], "_seen": set()}
            )
            order_no = str((row[COL_ORDER_NO] if len(row) > COL_ORDER_NO else "") or "").strip()
            imei = str((row[COL_IMEI] if len(row) > COL_IMEI else "") or "").strip()
            # 机型系列（与 分析库 series_of 同一口径：商品名称按「全网通」切段）：
            # V5 提成跳档分母要按机型判定，聚合时一并留痕，避免事后回去重解析原件。
            series = series_of(row[COL_PRODUCT_NAME] if len(row) > COL_PRODUCT_NAME else "")
            if order_no:
                okey = (order_no, doctype, imei)
                if okey in entry["_seen"]:
                    continue
                entry["_seen"].add(okey)
            # 单据带上完成日期：机型有效期按销售日判定，不能一律拿「今天」去比
            entry["orders"].append([order_no, doctype, imei, qty, series, day_iso])
            if doctype == "零售单":
                entry["sales"] += qty
            else:
                entry["refund"] += qty
            if day_iso:
                entry["days"].add(day_iso)
                all_days.add(day_iso)
    finally:
        wb.close()

    rows_skipped = skipped_category + skipped_demo + sum(skipped_doctype.values()) + skipped_month
    return {
        "month": target_month,
        "rows_read": rows_read,
        "rows_used": rows_used,
        "rows_skipped": rows_skipped,
        "skipped_category": skipped_category,
        "skipped_doctype": skipped_doctype,
        "skipped_month": skipped_month,
        "skipped_demo": skipped_demo,
        "qty_fallback_rows": qty_fallback_rows,
        "days_seen": sorted(all_days),
        "by_store": {
            name: {
                "sales": v["sales"],
                "refund": v["refund"],
                "net": v["sales"] - v["refund"],
                "days": sorted(v["days"]),
                "orders": v["orders"],
            }
            for name, v in by_store.items()
        },
    }


def _recompute_phone_sales(
    conn: sqlite3.Connection, month: str, store_ids: Iterable[int]
) -> None:
    """从 store_carry_rows 明细重算聚合写入 store_month_phone_sales（跨文件按单据编码+IMEI去重）。"""
    sids = sorted({int(s) for s in store_ids})
    if not sids:
        return
    now = db_core._now()
    for sid in sids:
        rows = conn.execute(
            """
            SELECT batch_id, sales_count, refund_count, days_json, orders_json
            FROM store_carry_rows
            WHERE month=? AND store_id=?
            ORDER BY batch_id ASC, id ASC
            """,
            (month, sid),
        ).fetchall()
        if not rows:
            conn.execute(
                "DELETE FROM store_month_phone_sales WHERE month=? AND store_id=?",
                (month, sid),
            )
            continue
        sales_total = 0
        refund_total = 0
        eligible_total = 0
        seen_orders: Set[Tuple[str, str, str]] = set()
        days: Set[str] = set()
        batches: Set[int] = set()
        for r in rows:
            batches.add(int(r["batch_id"]))
            raw_days = r["days_json"] or ""
            if raw_days:
                try:
                    days.update(json.loads(raw_days))
                except ValueError:
                    pass
            raw_orders = r["orders_json"] or ""
            parsed_orders = None
            if raw_orders:
                try:
                    parsed_orders = json.loads(raw_orders)
                except ValueError:
                    parsed_orders = None
            if parsed_orders:
                for item in parsed_orders:
                    order_no, doctype, imei, qty = item[0], item[1], item[2], item[3]
                    series = str(item[4]) if len(item) > 4 else ""
                    sold_day = str(item[5]) if len(item) > 5 and item[5] else ""
                    if order_no:
                        okey = (str(order_no), str(doctype), str(imei))
                        if okey in seen_orders:
                            continue
                        seen_orders.add(okey)
                    q = abs(int(qty))
                    sign = 1 if doctype == "零售单" else -1
                    if doctype == "零售单":
                        sales_total += q
                    else:
                        refund_total += q
                    # 可办理机型净销量：机型在 AI 白名单，且「销售日」落在机型有效期内。
                    # 有效期不能用今天去比——8 月的流水不能用 11-14 之后的机型库判。
                    if series and model_ok(conn, series, sold_day):
                        eligible_total += sign * q
            else:
                sales_total += int(r["sales_count"] or 0)
                refund_total += int(r["refund_count"] or 0)
        net_total = sales_total - refund_total
        conn.execute(
            """
            INSERT INTO store_month_phone_sales(
                month, store_id, sales_count, refund_count, net_count,
                eligible_count, days_covered, rows_batches, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(month, store_id) DO UPDATE SET
                sales_count=excluded.sales_count,
                refund_count=excluded.refund_count,
                net_count=excluded.net_count,
                eligible_count=excluded.eligible_count,
                days_covered=excluded.days_covered,
                rows_batches=excluded.rows_batches,
                updated_at=excluded.updated_at
            """,
            (
                month, sid, sales_total, refund_total, net_total,
                max(0, eligible_total), len(days), len(batches), now,
            ),
        )


def model_ok(conn: sqlite3.Connection, series: str, sold_day: Optional[str]) -> bool:
    """机型在 AI 可办理白名单内，且**销售日**落在该机型有效期内。

    `sold_day` 为空（老数据没有完成日期）时只判白名单，不判有效期——宁可算进
    分母也不悄悄漏掉一台，漏了会虚高提成档位。
    """
    if not series:
        return False
    row = conn.execute(
        "SELECT valid_from, valid_until, status FROM ai_model_whitelist WHERE series=?",
        (series,),
    ).fetchone()
    if row is None or (row["status"] or "") != "active":
        return False
    day = (sold_day or "").strip()
    if not day:
        return True
    vfrom = (row["valid_from"] or "").strip()
    vuntil = (row["valid_until"] or "").strip()
    if vfrom and day < vfrom:
        return False
    if vuntil and day >= vuntil:
        return False
    return True


def import_transaction_file(
    conn: sqlite3.Connection,
    month: str,
    filename: str,
    content: bytes,
    *,
    uid: Optional[int] = None,
    force: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """导入单份交易流水 xlsx：指纹判重 → 写批次与明细 → 聚合分母 → 回算未锁定 V5 店。"""
    parse_month_str(month)
    if not dry_run and is_month_locked(conn, month):
        raise ValueError(f"{month} 已锁定，拒绝导入；请先解锁后再操作")

    fp = hashlib.sha256(f"{month}|".encode("utf-8") + content).hexdigest()
    parsed = parse_transaction_xlsx(content, month)

    # 精确匹配 stores.name
    name_to_store = {
        row["name"]: dict(row)
        for row in conn.execute("SELECT id, code, name, short_name FROM stores")
    }
    matched: List[Dict[str, Any]] = []
    unmatched: List[Dict[str, Any]] = []
    for store_name, stats in sorted(parsed["by_store"].items()):
        st = name_to_store.get(store_name)
        if st is None:
            unmatched.append({"name": store_name, "qty": stats["net"]})
        else:
            matched.append(
                {
                    "store_id": int(st["id"]),
                    "code": st["code"],
                    "name": store_name,
                    "sales": stats["sales"],
                    "refund": stats["refund"],
                    "net": stats["net"],
                    "days": stats["days"],
                    "orders": stats["orders"],
                }
            )

    y, mo = parse_month_str(month)
    total_days_in_month = calendar.monthrange(y, mo)[1]
    result: Dict[str, Any] = {
        "month": month,
        "filename": filename,
        "sha256": fp,
        "rows_read": parsed["rows_read"],
        "rows_used": parsed["rows_used"],
        "rows_skipped": parsed["rows_skipped"],
        "skipped_category": parsed["skipped_category"],
        "skipped_doctype": parsed["skipped_doctype"],
        "skipped_month": parsed["skipped_month"],
        "skipped_demo": parsed["skipped_demo"],
        "qty_fallback_rows": parsed["qty_fallback_rows"],
        "days_seen": parsed["days_seen"],
        "days_in_month": total_days_in_month,
        "matched": matched,
        "unmatched": unmatched,
        "stores_matched": len(matched),
        "stores_unmatched": len(unmatched),
        "batch_id": None,
        "replaced_batch_id": None,
    }
    if dry_run:
        return result

    existing = conn.execute(
        "SELECT id, filename FROM store_carry_import WHERE month=? AND sha256=?",
        (month, fp),
    ).fetchone()
    if existing and not force:
        raise DuplicateImportError(int(existing["id"]), existing["filename"])

    affected_store_ids: Set[int] = {m["store_id"] for m in matched}
    replaced_id: Optional[int] = None
    if force:
        old_batch = existing
        if old_batch is None and filename:
            old_batch = conn.execute(
                """
                SELECT id, filename FROM store_carry_import
                WHERE month=? AND kind='TRANSACTION' AND filename=?
                ORDER BY id DESC LIMIT 1
                """,
                (month, filename),
            ).fetchone()
        if old_batch is not None:
            replaced_id = int(old_batch["id"])
            old_rows = conn.execute(
                "SELECT store_id, sales_count, refund_count FROM store_carry_rows WHERE batch_id=?",
                (replaced_id,),
            ).fetchall()
            for r in old_rows:
                affected_store_ids.add(int(r["store_id"]))
            conn.execute("DELETE FROM store_carry_rows WHERE batch_id=?", (replaced_id,))
            conn.execute("DELETE FROM store_carry_import WHERE id=?", (replaced_id,))

    now = db_core._now()
    cur = conn.execute(
        """
        INSERT INTO store_carry_import(
            month, kind, filename, sha256,
            rows_read, rows_used, rows_skipped,
            stores_matched, stores_unmatched, unmatch_json,
            imported_by, imported_at
        ) VALUES (?, 'TRANSACTION', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            month,
            filename,
            fp,
            parsed["rows_read"],
            parsed["rows_used"],
            parsed["rows_skipped"],
            len(matched),
            len(unmatched),
            json.dumps(unmatched, ensure_ascii=False),
            uid,
            now,
        ),
    )
    batch_id = db_core.require_lastrowid(cur)
    for m in matched:
        conn.execute(
            """
            INSERT INTO store_carry_rows(month, batch_id, store_id, sales_count, refund_count, days_json, orders_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                month,
                batch_id,
                m["store_id"],
                m["sales"],
                m["refund"],
                json.dumps(m["days"], ensure_ascii=False),
                json.dumps(m["orders"], ensure_ascii=False),
            ),
        )

    _recompute_phone_sales(conn, month, affected_store_ids)

    if replaced_id is not None:
        for sid in sorted(affected_store_ids):
            conn.execute(
                """
                INSERT INTO store_carry_audit(month, store_id, action, before_json, after_json, user_id, created_at, reason)
                VALUES (?, ?, 'RECALC', ?, ?, ?, ?, ?)
                """,
                (
                    month,
                    sid,
                    json.dumps({"replaced_batch_id": replaced_id}),
                    json.dumps({"new_batch_id": batch_id, "filename": filename}, ensure_ascii=False),
                    uid,
                    now,
                    f"覆盖重导批次 #{replaced_id}",
                ),
            )

    if affected_store_ids:
        build_month_carry(conn, month, uid=uid, only_store_ids=sorted(affected_store_ids))

    result["batch_id"] = batch_id
    result["replaced_batch_id"] = replaced_id
    return result


def delete_import_batch(
    conn: sqlite3.Connection, batch_id: int, *, uid: Optional[int] = None
) -> Dict[str, Any]:
    """删除单个导入批次并重算受影响门店的分母与考核分。"""
    batch = conn.execute(
        "SELECT id, month, filename FROM store_carry_import WHERE id=?",
        (batch_id,),
    ).fetchone()
    if batch is None:
        raise ValueError(f"批次 #{batch_id} 不存在")
    month = batch["month"]
    if is_month_locked(conn, month):
        raise ValueError(f"{month} 已锁定，拒绝删除批次")
    sids = [
        int(r["store_id"])
        for r in conn.execute(
            "SELECT DISTINCT store_id FROM store_carry_rows WHERE batch_id=?",
            (batch_id,),
        ).fetchall()
    ]
    conn.execute("DELETE FROM store_carry_rows WHERE batch_id=?", (batch_id,))
    conn.execute("DELETE FROM store_carry_import WHERE id=?", (batch_id,))
    _recompute_phone_sales(conn, month, sids)
    now = db_core._now()
    for sid in sids:
        conn.execute(
            """
            INSERT INTO store_carry_audit(month, store_id, action, before_json, after_json, user_id, created_at, reason)
            VALUES (?, ?, 'RECALC', ?, '{}', ?, ?, ?)
            """,
            (
                month,
                sid,
                json.dumps({"deleted_batch_id": batch_id, "filename": batch["filename"]}, ensure_ascii=False),
                uid,
                now,
                f"删除导入批次 #{batch_id}",
            ),
        )
    if sids:
        build_month_carry(conn, month, uid=uid, only_store_ids=sids)
    return {"batch_id": batch_id, "month": month, "filename": batch["filename"], "affected": len(sids)}


def numerator_of_month(
    conn: sqlite3.Connection,
    store_ids: Sequence[int],
    as_of: date,
    codes: Optional[Sequence[str]] = None,
) -> Dict[int, Dict[str, Any]]:
    """复用 db_core.month_cum_through_many()，按 NUMERATOR_CODES 分组求和。"""
    active_codes = tuple(codes) if codes is not None else NUMERATOR_CODES
    cum_map = db_core.month_cum_through_many(conn, store_ids, as_of)
    out: Dict[int, Dict[str, Any]] = {}
    for sid in store_ids:
        sid_int = int(sid)
        vals = cum_map.get(sid_int) or {}
        n_ai = 0
        n_cut = 0
        n_rebate = 0
        n_gift2g = 0
        n_welcome = 0
        n_other = 0
        detail: Dict[str, int] = {}
        for code in active_codes:
            v = int(vals.get(code, 0) or 0)
            detail[code] = v
            if code == "ai_contract":
                n_ai += v
            elif code in _CUT_CODES:
                n_cut += v
            elif code == "phone_discount":
                n_rebate += v
            elif code == "gift_2g":
                n_gift2g += v
            elif code == "welcome_back":
                n_welcome += v
            else:
                n_other += v
        total = n_ai + n_cut + n_rebate + n_gift2g + n_welcome + n_other
        out[sid_int] = {
            "total": total,
            "n_ai": n_ai,
            "n_cut": n_cut,
            "n_rebate": n_rebate,
            "n_gift2g": n_gift2g,
            "n_welcome": n_welcome,
            "n_other": n_other,
            "detail": detail,
        }
    return out


def build_month_carry(
    conn: sqlite3.Connection,
    month: str,
    *,
    uid: Optional[int] = None,
    only_store_ids: Optional[Sequence[int]] = None,
) -> List[Dict[str, Any]]:
    """对 v5_scheme='V5' 的活跃门店逐店算分并 UPSERT store_month_carry。"""
    parse_month_str(month)
    cur_month = db_core.today_local().strftime("%Y-%m")
    if month > cur_month:
        return []
    if month < v5_score_from(conn):
        return []

    stores = conn.execute(
        """
        SELECT id, code, name, short_name, v5_scheme, v5_category
        FROM stores
        WHERE active=1 AND v5_scheme='V5'
        ORDER BY sort_order, id
        """
    ).fetchall()
    if only_store_ids is not None:
        allow = {int(s) for s in only_store_ids}
        stores = [s for s in stores if int(s["id"]) in allow]
    if not stores:
        return []

    store_ids = [int(s["id"]) for s in stores]
    existing_states = {
        int(r["store_id"]): r["state"]
        for r in conn.execute(
            "SELECT store_id, state FROM store_month_carry WHERE month=?", (month,)
        ).fetchall()
    }
    denom_map = {
        int(r["store_id"]): int(r["net_count"])
        for r in conn.execute(
            "SELECT store_id, net_count FROM store_month_phone_sales WHERE month=?",
            (month,),
        ).fetchall()
    }

    # 本月已有流水入库 → 没手机成交的 V5 店按 0 台计（ZERO_DENOMINATOR，40 分保底）；
    # 只有整月一份流水都没导过，才是真的「待导入分母」。
    imported = has_any_import(conn, month)
    as_of = month_last_day(month)
    num_map = numerator_of_month(conn, store_ids, as_of)
    codes_snap = json.dumps(list(NUMERATOR_CODES), ensure_ascii=False)
    now = db_core._now()

    written: List[Dict[str, Any]] = []
    for st in stores:
        sid = int(st["id"])
        if existing_states.get(sid) == "LOCKED":
            continue
        num = num_map[sid]
        denom = denom_map.get(sid)
        if denom is None and imported:
            denom = 0
        calc = v5_score.carry_score(num["total"], denom)
        db_state = "DRAFT" if calc["state"] == "OK" else calc["state"]
        conn.execute(
            """
            INSERT INTO store_month_carry(
                month, store_id,
                n_ai, n_cut, n_rebate, n_gift2g, n_welcome, n_other, numerator_count,
                denominator_count, carry_rate, score, state,
                scheme_snap, category_snap, numerator_codes_snap, source,
                updated_by, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'DAILY', ?, ?)
            ON CONFLICT(month, store_id) DO UPDATE SET
                n_ai=excluded.n_ai,
                n_cut=excluded.n_cut,
                n_rebate=excluded.n_rebate,
                n_gift2g=excluded.n_gift2g,
                n_welcome=excluded.n_welcome,
                n_other=excluded.n_other,
                numerator_count=excluded.numerator_count,
                denominator_count=excluded.denominator_count,
                carry_rate=excluded.carry_rate,
                score=excluded.score,
                state=excluded.state,
                scheme_snap=excluded.scheme_snap,
                category_snap=excluded.category_snap,
                numerator_codes_snap=excluded.numerator_codes_snap,
                source=excluded.source,
                updated_by=excluded.updated_by,
                updated_at=excluded.updated_at
            """,
            (
                month,
                sid,
                num["n_ai"],
                num["n_cut"],
                num["n_rebate"],
                num["n_gift2g"],
                num["n_welcome"],
                num["n_other"],
                num["total"],
                denom,
                calc["rate"],
                calc["score"],
                db_state,
                st["v5_scheme"],
                st["v5_category"],
                codes_snap,
                uid,
                now,
            ),
        )
        written.append(
            {
                "store_id": sid,
                "code": st["code"],
                "numerator": num["total"],
                "denominator": denom,
                "rate": calc["rate"],
                "score": calc["score"],
                "state": db_state,
            }
        )
    return written


def set_denominator(
    conn: sqlite3.Connection,
    month: str,
    store_id: int,
    net_count: int,
    *,
    uid: Optional[int] = None,
    reason: str,
) -> None:
    """手工补/改分母：以 MANUAL 批次差值写入 B1 明细，再聚合 B2 并写审计。"""
    parse_month_str(month)
    reason_clean = (reason or "").strip()
    if not reason_clean:
        raise ValueError("手工改分母必须填写原因")
    if net_count < 0:
        raise ValueError("净销量不能为负")
    if is_month_locked(conn, month):
        raise ValueError(f"{month} 已锁定，拒绝手工改分母")

    prev = conn.execute(
        "SELECT sales_count, refund_count, net_count FROM store_month_phone_sales WHERE month=? AND store_id=?",
        (month, store_id),
    ).fetchone()
    prev_net = int(prev["net_count"]) if prev else 0
    delta = int(net_count) - prev_net
    now = db_core._now()
    fp = hashlib.sha256(f"MANUAL|{month}|{store_id}|{net_count}|{now}".encode("utf-8")).hexdigest()
    cur = conn.execute(
        """
        INSERT INTO store_carry_import(
            month, kind, filename, sha256,
            rows_read, rows_used, rows_skipped,
            stores_matched, stores_unmatched, unmatch_json,
            imported_by, imported_at
        ) VALUES (?, 'MANUAL', ?, ?, 1, 1, 0, 1, 0, '[]', ?, ?)
        """,
        (month, f"手工调整:{reason_clean[:40]}", fp, uid, now),
    )
    batch_id = db_core.require_lastrowid(cur)
    sales_adj = delta if delta >= 0 else 0
    refund_adj = -delta if delta < 0 else 0
    conn.execute(
        """
        INSERT INTO store_carry_rows(month, batch_id, store_id, sales_count, refund_count, days_json)
        VALUES (?, ?, ?, ?, ?, '[]')
        """,
        (month, batch_id, store_id, sales_adj, refund_adj),
    )
    _recompute_phone_sales(conn, month, [store_id])
    conn.execute(
        """
        INSERT INTO store_carry_audit(month, store_id, action, before_json, after_json, user_id, created_at, reason)
        VALUES (?, ?, 'MANUAL_DENOMINATOR', ?, ?, ?, ?, ?)
        """,
        (
            month,
            store_id,
            json.dumps({"net_count": prev["net_count"] if prev else None}),
            json.dumps({"net_count": int(net_count), "batch_id": batch_id}),
            uid,
            now,
            reason_clean,
        ),
    )
    build_month_carry(conn, month, uid=uid, only_store_ids=[store_id])


def confirm_month(
    conn: sqlite3.Connection, month: str, *, uid: Optional[int] = None
) -> int:
    """将本月全部 V5 行由 DRAFT/ZERO_DENOMINATOR 置为 CONFIRMED；有 NO_DENOMINATOR 时拒绝并点名。"""
    parse_month_str(month)
    if is_month_locked(conn, month):
        raise ValueError(f"{month} 已锁定，无需再确认")

    v5_stores = conn.execute(
        "SELECT id, short_name, name FROM stores WHERE active=1 AND v5_scheme='V5' ORDER BY sort_order, id"
    ).fetchall()
    if not v5_stores:
        return 0
    carry_map = {
        int(r["store_id"]): dict(r)
        for r in conn.execute(
            "SELECT store_id, state FROM store_month_carry WHERE month=?", (month,)
        ).fetchall()
    }
    # 本月流水已导入时，缺行/NO_DENOMINATOR 的店按 0 台重算一次再判（口径见 has_any_import）
    stale = [
        int(st["id"])
        for st in v5_stores
        if (carry_map.get(int(st["id"])) is None
            or carry_map[int(st["id"])]["state"] == "NO_DENOMINATOR")
    ]
    if stale and has_any_import(conn, month):
        build_month_carry(conn, month, uid=uid, only_store_ids=stale)
        carry_map = {
            int(r["store_id"]): dict(r)
            for r in conn.execute(
                "SELECT store_id, state FROM store_month_carry WHERE month=?", (month,)
            ).fetchall()
        }
    missing_names = []
    for st in v5_stores:
        row = carry_map.get(int(st["id"]))
        if row is None or row["state"] == "NO_DENOMINATOR":
            missing_names.append(st["short_name"] or st["name"])
    if missing_names:
        raise ValueError("以下门店分母未导入，无法确认：" + "、".join(missing_names))

    now = db_core._now()
    cur = conn.execute(
        """
        UPDATE store_month_carry
        SET state='CONFIRMED', confirmed_by=?, confirmed_at=?, updated_by=?, updated_at=?
        WHERE month=? AND state IN ('DRAFT', 'ZERO_DENOMINATOR')
          AND store_id IN (SELECT id FROM stores WHERE active=1 AND v5_scheme='V5')
        """,
        (uid, now, uid, now, month),
    )
    return int(cur.rowcount)


def lock_month(
    conn: sqlite3.Connection, month: str, *, uid: Optional[int] = None
) -> int:
    """将本月所有 V5 CONFIRMED 行置为 LOCKED。未确认或缺失分母时拒绝。"""
    parse_month_str(month)
    v5_stores = conn.execute(
        "SELECT id, short_name, name FROM stores WHERE active=1 AND v5_scheme='V5' ORDER BY sort_order, id"
    ).fetchall()
    if not v5_stores:
        return 0
    carry_map = {
        int(r["store_id"]): r["state"]
        for r in conn.execute(
            "SELECT store_id, state FROM store_month_carry WHERE month=?", (month,)
        ).fetchall()
    }
    not_ready = [
        st["short_name"] or st["name"]
        for st in v5_stores
        if carry_map.get(int(st["id"])) not in ("CONFIRMED", "LOCKED")
    ]
    if not_ready:
        raise ValueError("请先确认本月所有 V5 门店后再锁月（未确认：" + "、".join(not_ready) + "）")

    now = db_core._now()
    cur = conn.execute(
        """
        UPDATE store_month_carry
        SET state='LOCKED', locked_by=?, locked_at=?, updated_by=?, updated_at=?
        WHERE month=? AND state='CONFIRMED'
          AND store_id IN (SELECT id FROM stores WHERE active=1 AND v5_scheme='V5')
        """,
        (uid, now, uid, now, month),
    )
    return int(cur.rowcount)


def unlock_month(
    conn: sqlite3.Connection, month: str, *, uid: Optional[int] = None, reason: str
) -> int:
    """admin 专用解锁：LOCKED → CONFIRMED 并写 store_carry_audit(action='UNLOCK')。"""
    parse_month_str(month)
    reason_clean = (reason or "").strip()
    if not reason_clean:
        raise ValueError("解锁必须填写原因")
    locked_rows = conn.execute(
        "SELECT store_id FROM store_month_carry WHERE month=? AND state='LOCKED'",
        (month,),
    ).fetchall()
    if not locked_rows:
        return 0
    now = db_core._now()
    cur = conn.execute(
        """
        UPDATE store_month_carry
        SET state='CONFIRMED', updated_by=?, updated_at=?
        WHERE month=? AND state='LOCKED'
        """,
        (uid, now, month),
    )
    for r in locked_rows:
        conn.execute(
            """
            INSERT INTO store_carry_audit(month, store_id, action, before_json, after_json, user_id, created_at, reason)
            VALUES (?, ?, 'UNLOCK', '{"state":"LOCKED"}', '{"state":"CONFIRMED"}', ?, ?, ?)
            """,
            (month, int(r["store_id"]), uid, now, reason_clean),
        )
    return int(cur.rowcount)


def list_import_batches(conn: sqlite3.Connection, month: str) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT i.*, u.display_name AS importer_name
        FROM store_carry_import i
        LEFT JOIN users u ON u.id = i.imported_by
        WHERE i.month=?
        ORDER BY i.id DESC
        """,
        (month,),
    ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["unmatched"] = json.loads(d.get("unmatch_json") or "[]")
        except ValueError:
            d["unmatched"] = []
        out.append(d)
    return out
AI_ATTACH_JUMP_RATE = 0.40   # V5 §2.1：AI 搭载率 ≥ 40% 触发全月提成跳档



def ai_attach_block(
    eligible: int, ai_units: Optional[int], month_imported: bool
) -> Dict[str, Any]:
    """V5 §2.1 AI 提成跳档判定：只出口径，不出金额。

    口径（V5 定稿 §2.1 / 10 月对账稿）：
      AI 搭载率 = 结算单核定 AI 提成台数（档5+档6） ÷ 可办理机型手机净销量
      ≥ 40% → 全月重算，档5 100 元/台、档6 90 元/台；未达按 60／50 元/台。

    **这里故意不算钱，也绝不代入门店自报台数**：分子必须等结算单核定的档5/档6 台数，
    未传核定台数（`ai_units is None`）时 `rate=None`，页面固定写「待结算单」。
    """
    eligible = max(0, int(eligible or 0))
    if not month_imported:
        state = "NO_IMPORT"
    elif eligible <= 0:
        state = "NO_ELIGIBLE"
    else:
        state = "READY"
    settled = max(0, int(ai_units)) if ai_units is not None else None
    rate = (settled / eligible) if (eligible > 0 and settled is not None) else None
    return {
        "eligible_denominator": eligible if month_imported else None,
        "ai_units_for_tier": settled if eligible > 0 else None,
        "ai_attach_rate": rate,
        "ai_tier": ("jump" if (rate is not None and rate >= AI_ATTACH_JUMP_RATE) else "base")
        if rate is not None
        else "",
        "ai_tier_label": _tier_label(rate, state),
        "ai_attach_state": state,
    }


def _tier_label(rate: Optional[float], state: str) -> str:
    """档位文案：分母为 0 是「无 AI 机型成交」，不是「待结算单」，不能混。"""
    if state == "NO_IMPORT":
        return "未导入流水"
    if state == "NO_ELIGIBLE":
        return "无 AI 机型成交"
    if rate is None:
        return "待结算单"
    return "跳档（档5/档6 100/90）" if rate >= AI_ATTACH_JUMP_RATE else "基准价（档5/档6 60/50）"


def _empty_carry_view(active: bool, score_from: str, total: int) -> Dict[str, Any]:
    """没有可考核 V5 门店时的空视图（口径与正常返回一致，模板不用分支）。"""
    return {
        "active": active,
        "score_from": score_from,
        "seed_configured": v5_seed_configured(),
        "locked": False,
        "updated_at": "",
        "rows": [],
        "by_store_id": {},
        "kpi": {
            "total": total,
            "scored": 0,
            "avg_score": None,
            "full_count": 0,
            "low_count": 0,
            "missing_denom": 0,
        },
    }


def get_month_carry_view(
    conn: sqlite3.Connection,
    month: str,
    *,
    auto_build: bool = True,
    uid: Optional[int] = None,
    only_store_ids: Optional[Iterable[int]] = None,
) -> Dict[str, Any]:
    """供 /incentive 与 incentive.xlsx 读取 V5 搭载率考核数据。

    only_store_ids 传了就只算这些门店（考核页按移动编码 / 地市 / 区域经理筛选时用），
    KPI 分母跟着收窄；不传还是全部 V5 门店，其它调用方行为不变。
    """
    score_from = v5_score_from(conn)
    active_v5 = month >= score_from
    v5_stores = conn.execute(
        """
        SELECT id, code, name, short_name, area_manager, v5_scheme, v5_category, affiliated_to
        FROM stores
        WHERE active=1 AND v5_scheme='V5'
        ORDER BY sort_order, id
        """
    ).fetchall()
    # 本月只要有过流水入库，没卖到手机的店一律按 0 台（见 has_any_import 的说明）
    month_imported = has_any_import(conn, month)
    if not active_v5 or not v5_stores:
        return _empty_carry_view(active_v5, score_from, len(v5_stores))
    # 如果本月还没有任何快照且未锁定且不是未来月，自动构建草稿
    # （构建按全部 V5 门店算，筛选收窄放在构建之后，免得筛选把草稿反复重建）
    if auto_build and not is_month_locked(conn, month):
        existing_cnt = conn.execute(
            "SELECT COUNT(*) FROM store_month_carry WHERE month=?", (month,)
        ).fetchone()[0]
        if existing_cnt < len(v5_stores):
            build_month_carry(conn, month, uid=uid)

    if only_store_ids is not None:
        keep = {int(x) for x in only_store_ids}
        v5_stores = [s for s in v5_stores if int(s["id"]) in keep]
        if not v5_stores:
            return _empty_carry_view(active_v5, score_from, 0)

    carry_rows = {
        int(r["store_id"]): dict(r)
        for r in conn.execute(
            "SELECT * FROM store_month_carry WHERE month=?", (month,)
        ).fetchall()
    }
    sales_rows = {
        int(r["store_id"]): dict(r)
        for r in conn.execute(
            "SELECT * FROM store_month_phone_sales WHERE month=?", (month,)
        ).fetchall()
    }
    # 每家店最新的导入批次来源（用于「分母来源」弹层/导出）
    batch_sources: Dict[int, List[Dict[str, Any]]] = {}
    for r in conn.execute(
        """
        SELECT cr.store_id, ci.id AS batch_id, ci.filename, ci.kind,
               ci.imported_at, u.display_name AS importer_name,
               cr.sales_count, cr.refund_count
        FROM store_carry_rows cr
        JOIN store_carry_import ci ON ci.id = cr.batch_id
        LEFT JOIN users u ON u.id = ci.imported_by
        WHERE cr.month=?
        ORDER BY ci.id DESC
        """,
        (month,),
    ).fetchall():
        batch_sources.setdefault(int(r["store_id"]), []).append(dict(r))

    as_of = month_last_day(month)
    num_detail = numerator_of_month(conn, [int(s["id"]) for s in v5_stores], as_of)

    items: List[Dict[str, Any]] = []
    by_store_id: Dict[int, Dict[str, Any]] = {}
    scores: List[float] = []
    full_count = 0
    low_count = 0
    missing_denom = 0
    locked_any = False
    latest_updated_at = ""

    for st in v5_stores:
        sid = int(st["id"])
        c = carry_rows.get(sid)
        s = sales_rows.get(sid)
        if c and (c.get("updated_at") or "") > latest_updated_at:
            latest_updated_at = c["updated_at"]
        state = c["state"] if c else "NO_DENOMINATOR"
        if state == "LOCKED":
            locked_any = True
        score_val = c["score"] if c else None
        rate_val = c["carry_rate"] if c else None
        denom_val = c["denominator_count"] if c else (s["net_count"] if s else None)
        if denom_val is None and month_imported:
            # 本月流水已导入、这家店没卖到手机 → 0 台，不是「未导入」
            denom_val = 0
            if state == "NO_DENOMINATOR":
                state = "ZERO_DENOMINATOR"
                score_val = v5_score.carry_score(0, 0)["score"]
                rate_val = v5_score.carry_score(0, 0)["rate"]
        if state == "NO_DENOMINATOR" or score_val is None:
            missing_denom += 1
        else:
            scores.append(float(score_val))
            if float(score_val) >= 100.0:
                full_count += 1
            if rate_val is not None and float(rate_val) < 0.15:
                low_count += 1

        srcs = batch_sources.get(sid, [])
        if srcs:
            top = srcs[0]
            source_summary = f"#{top['batch_id']} {top['filename']}" + (
                f" 等{len(srcs)}批" if len(srcs) > 1 else ""
            )
        else:
            # 本月流水已导入但没有这台店的手机成交 → 分母来源写「本月无手机成交」，不写「未导入」
            source_summary = "本月无手机成交" if month_imported else "未导入"

        item = {
            "store_id": sid,
            "code": st["code"],
            "name": st["name"],
            "short_name": st["short_name"] or st["name"],
            "category": st["v5_category"],
            "category_label": CATEGORY_LABELS.get(st["v5_category"], st["v5_category"] or "—"),
            "affiliated_to": st["affiliated_to"] or "",
            "n_ai": c["n_ai"] if c else num_detail[sid]["n_ai"],
            "n_cut": c["n_cut"] if c else num_detail[sid]["n_cut"],
            "n_rebate": c["n_rebate"] if c else num_detail[sid]["n_rebate"],
            "n_gift2g": c["n_gift2g"] if c else num_detail[sid]["n_gift2g"],
            "n_welcome": c["n_welcome"] if c else num_detail[sid]["n_welcome"],
            "n_other": c["n_other"] if c else num_detail[sid]["n_other"],
            "numerator": c["numerator_count"] if c else num_detail[sid]["total"],
            "denominator": denom_val,
            "rate": rate_val,
            "score": score_val,
            "state": state,
            "state_label": STATE_LABELS.get(state, state),
            # V5 §2.1 提成跳档判定：分子须等结算单核定台数，绝不代入门店自报 n_ai
            **ai_attach_block(
                int((sales_rows.get(sid) or {}).get("eligible_count") or 0),
                None,
                month_imported,
            ),
            "detail": num_detail[sid]["detail"],
            "sources": srcs,
            "source_summary": source_summary,
            "days_covered": s["days_covered"] if s else 0,
            "rows_batches": s["rows_batches"] if s else 0,
        }
        items.append(item)
        by_store_id[sid] = item

    # 排序：得分升序（先看最差的，未出分排最前），同分按搭载率升序
    items.sort(
        key=lambda x: (
            0 if x["score"] is None else 1,
            float(x["score"]) if x["score"] is not None else -1.0,
            float(x["rate"]) if x["rate"] is not None else -1.0,
            x["short_name"],
        )
    )
    avg_score = round(sum(scores) / len(scores), 1) if scores else None
    return {
        "active": True,
        "score_from": score_from,
        "seed_configured": v5_seed_configured(),
        "locked": locked_any,
        "updated_at": latest_updated_at,
        "rows": items,
        "by_store_id": by_store_id,
        "kpi": {
            "total": len(v5_stores),
            "scored": len(scores),
            "avg_score": avg_score,
            "full_count": full_count,
            "low_count": low_count,
            "missing_denom": missing_denom,
        },
    }


def store_today_carry_card(
    conn: sqlite3.Connection, store: Any, biz_date: date
) -> Optional[Dict[str, Any]]:
    """供 /today 顶部第 4 张卡使用：V5 门店返回搭载率卡，电信专营返回 hidden，其余返回 None（沿用旧卡）。"""
    month = biz_date.strftime("%Y-%m")
    if month < v5_score_from(conn):
        return None
    keys = store.keys() if hasattr(store, "keys") else ()
    scheme = (store["v5_scheme"] if "v5_scheme" in keys else "") or "NONE"
    cat = (store["v5_category"] if "v5_category" in keys else "") or ""
    if cat == "TELECOM_STORE":
        return {"mode": "hidden"}
    if scheme != "V5":
        return None

    sid = int(store["id"])
    num = numerator_of_month(conn, [sid], biz_date)[sid]
    sales_row = conn.execute(
        "SELECT net_count FROM store_month_phone_sales WHERE month=? AND store_id=?",
        (month, sid),
    ).fetchone()
    denom = int(sales_row["net_count"]) if sales_row is not None else None
    if denom is None and has_any_import(conn, month):
        denom = 0   # 本月流水已导入、本店无手机成交 → 0 台，卡上别写「分母待导」
    calc = v5_score.carry_score(num["total"], denom)
    return {
        "mode": "v5",
        "month": month,
        "total": num["total"],
        "n_ai": num["n_ai"],
        "n_cut": num["n_cut"],
        "n_rebate": num["n_rebate"],
        "n_gift2g": num["n_gift2g"],
        "n_welcome": num["n_welcome"],
        "denominator": denom,
        "rate": calc["rate"],
        "score": calc["score"],
        "state": calc["state"],
        "passed": calc["score"] is not None and float(calc["score"]) >= 100.0,
    }
