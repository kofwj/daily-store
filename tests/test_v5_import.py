"""V5 交易流水导入、批次替换、聚合、锁月拒绝与 dimension 错标测试（规格书 §8.3）。"""

from __future__ import annotations

import io
import zipfile
from datetime import date

import openpyxl
import pytest

from app import db, db_carry


def _make_tx_xlsx(rows: list[tuple], *, bad_dimension: bool = False) -> bytes:
    """生成符合运营商交易流水列位的测试 xlsx（col0=单据类型, col3=完成日期, col11=门店名称, col44=品类,
    col63=销量；可选 col5=订单备注、col46=四级分类，用于演示机出库用例）。"""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    header = [""] * 64
    header[0] = "单据类型"
    header[3] = "完成日期"
    header[6] = "订单备注"
    header[11] = "门店名称"
    header[44] = "品类"
    header[46] = "四级分类"
    header[63] = "销量"
    ws.append(header)
    for row in rows:
        doctype, finish_dt, store_name, cat, qty = row[:5]
        note = row[5] if len(row) > 5 else ""
        cat4 = row[6] if len(row) > 6 else ""
        r = [""] * 64
        r[0] = doctype
        r[3] = finish_dt
        r[6] = note
        r[11] = store_name
        r[44] = cat
        r[46] = cat4
        r[63] = qty
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    raw = buf.getvalue()
    if not bad_dimension:
        return raw
    # 注入 <dimension ref="A1"/> 模拟运营商错标导出
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zin, zipfile.ZipFile(out, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                text = data.decode("utf-8")
                import re

                text = re.sub(r'<dimension ref="[^"]+"\s*/>', '<dimension ref="A1"/>', text)
                data = text.encode("utf-8")
            zout.writestr(item, data)
    return out.getvalue()


def _enable_sample_v5(conn):
    conn.execute("UPDATE stores SET v5_scheme='V5', v5_category='MAIN_STORE', v5_from_month='2026-11' WHERE code='store-alpha'")
    conn.execute("UPDATE stores SET v5_scheme='V5', v5_category='MAIN_STORE', v5_from_month='2026-11' WHERE code='store-beta'")
    a = conn.execute("SELECT id, name FROM stores WHERE code='store-alpha'").fetchone()
    b = conn.execute("SELECT id, name FROM stores WHERE code='store-beta'").fetchone()
    return dict(a), dict(b)


def test_parse_and_net(tmp_db):
    """20 行小样本：2 台退货、3 行配件、1 家未建档店，断言净销量、跳过计数、unmatched 命中。"""
    with db.get_db() as conn:
        a, _ = _enable_sample_v5(conn)
        rows = (
            [("零售单", "2026/11/05", a["name"], "手机", 1) for _ in range(12)]
            + [("零售退货", "2026/11/06", a["name"], "手机", 1) for _ in range(2)]
            + [("零售单", "2026/11/06", a["name"], "配件", 1) for _ in range(3)]
            + [("调拨单", "2026/11/06", a["name"], "手机", 1)]
            + [("零售单", "2026/11/07", "未知未建档体验店", "手机", 2)]
            + [("零售单", "2026/10/31", a["name"], "手机", 1)]
        )
        data = _make_tx_xlsx(rows)
        res = db_carry.import_transaction_file(conn, "2026-11", "tx_11.xlsx", data, uid=None)
        assert res["rows_read"] == 20
        assert res["rows_used"] == 15
        assert res["skipped_category"] == 3
        assert res["skipped_doctype"] == {"调拨单": 1}
        assert res["skipped_month"] == 1
        assert res["stores_matched"] == 1
        assert res["stores_unmatched"] == 1
        assert res["unmatched"] == [{"name": "未知未建档体验店", "qty": 2}]
        ps = conn.execute(
            "SELECT sales_count, refund_count, net_count FROM store_month_phone_sales WHERE month='2026-11' AND store_id=?",
            (a["id"],),
        ).fetchone()
        assert (ps["sales_count"], ps["refund_count"], ps["net_count"]) == (12, 2, 10)


def test_demo_machine_excluded(tmp_db):
    """演示机出库不进终端销量：备注「演示机出库」与四级分类「陈列演示用机」两道闸都要拦住。"""
    with db.get_db() as conn:
        a, _ = _enable_sample_v5(conn)
        data = _make_tx_xlsx(
            [
                ("零售单", "2026-12-09", a["name"], "手机", 1),
                ("零售单", "2026-12-09", a["name"], "手机", 1),
                ("零售单", "2026-12-09", a["name"], "手机", 1, "演示机出库"),
                ("零售单", "2026-12-09", a["name"], "手机", 1, "演示机出库"),
                ("零售单", "2026-12-09", a["name"], "手机", 1, "", "X300 Pro全网通(16+512G) 陈列演示用机"),
            ]
        )
        res = db_carry.import_transaction_file(conn, "2026-12", "demo.xlsx", data)
        assert res["rows_used"] == 2
        assert res["skipped_demo"] == 3
        ps = conn.execute(
            "SELECT sales_count, net_count FROM store_month_phone_sales WHERE month='2026-12' AND store_id=?",
            (a["id"],),
        ).fetchone()
        assert (ps["sales_count"], ps["net_count"]) == (2, 2)


def test_idempotent_by_sha(tmp_db):
    """同文件导两次 → 第二次被拒、库内数字不翻倍。"""
    with db.get_db() as conn:
        a, _ = _enable_sample_v5(conn)
        data = _make_tx_xlsx([("零售单", "2026-11-10", a["name"], "手机", 3)])
        db_carry.import_transaction_file(conn, "2026-11", "dup.xlsx", data)
        with pytest.raises(db_carry.DuplicateImportError):
            db_carry.import_transaction_file(conn, "2026-11", "dup.xlsx", data)
        net = conn.execute(
            "SELECT net_count FROM store_month_phone_sales WHERE month='2026-11' AND store_id=?",
            (a["id"],),
        ).fetchone()["net_count"]
        assert net == 3


def test_refund_month_shift(tmp_db):
    """完成日期在目标月外的行被跳过。"""
    with db.get_db() as conn:
        a, _ = _enable_sample_v5(conn)
        data = _make_tx_xlsx(
            [
                ("零售单", "2026-11-30", a["name"], "手机", 2),
                ("零售退货", "2026-12-01", a["name"], "手机", 1),
            ]
        )
        res = db_carry.import_transaction_file(conn, "2026-11", "shift.xlsx", data)
        assert res["skipped_month"] == 1
        net = conn.execute(
            "SELECT net_count FROM store_month_phone_sales WHERE month='2026-11' AND store_id=?",
            (a["id"],),
        ).fetchone()["net_count"]
        assert net == 2


def test_locked_month_reject(tmp_db):
    """锁定月导入报错、库不变；解锁后可改并留审计。"""
    with db.get_db() as conn:
        a, b = _enable_sample_v5(conn)
        data = _make_tx_xlsx(
            [
                ("零售单", "2026-11-10", a["name"], "手机", 10),
                ("零售单", "2026-11-10", b["name"], "手机", 10),
            ]
        )
        db_carry.import_transaction_file(conn, "2026-11", "base.xlsx", data)
        db_carry.confirm_month(conn, "2026-11")
        db_carry.lock_month(conn, "2026-11")

        data2 = _make_tx_xlsx([("零售单", "2026-11-11", a["name"], "手机", 5)])
        with pytest.raises(ValueError, match="已锁定"):
            db_carry.import_transaction_file(conn, "2026-11", "more.xlsx", data2, force=True)

        # 解锁必须填原因并写审计
        with pytest.raises(ValueError, match="原因"):
            db_carry.unlock_month(conn, "2026-11", reason="")
        unlocked = db_carry.unlock_month(conn, "2026-11", reason="测试解锁")
        assert unlocked == 2
        audits = conn.execute(
            "SELECT action, reason FROM store_carry_audit WHERE month='2026-11' AND action='UNLOCK'"
        ).fetchall()
        assert len(audits) == 2


def test_reset_dimensions(tmp_db):
    """带 <dimension ref='A1'/> 的错标样本也能读全。"""
    with db.get_db() as conn:
        a, _ = _enable_sample_v5(conn)
        data = _make_tx_xlsx([("零售单", "2026-11-12", a["name"], "手机", 4)], bad_dimension=True)
        res = db_carry.import_transaction_file(conn, "2026-11", "bad_dim.xlsx", data)
        assert res["rows_used"] == 1
        assert res["matched"][0]["net"] == 4


def test_batch_replace_only(tmp_db):
    """同月先导 A 文件、再导 B 文件，对 B 勾 force=1 重导：A 的台数还在，B 不翻倍。"""
    with db.get_db() as conn:
        a, _ = _enable_sample_v5(conn)
        file_a = _make_tx_xlsx([("零售单", "2026-11-01", a["name"], "手机", 10)])
        file_b = _make_tx_xlsx([("零售单", "2026-11-02", a["name"], "手机", 6)])
        db_carry.import_transaction_file(conn, "2026-11", "day1.xlsx", file_a)
        db_carry.import_transaction_file(conn, "2026-11", "day2.xlsx", file_b)
        # 重导同文件 B（同 sha256）
        db_carry.import_transaction_file(conn, "2026-11", "day2.xlsx", file_b, force=True)
        ps = conn.execute(
            "SELECT net_count, rows_batches, days_covered FROM store_month_phone_sales WHERE month='2026-11' AND store_id=?",
            (a["id"],),
        ).fetchone()
        assert (ps["net_count"], ps["rows_batches"], ps["days_covered"]) == (16, 2, 2)
        # 重导同名改内容的文件 B（不同 sha256，同名覆盖）
        file_b_v2 = _make_tx_xlsx([("零售单", "2026-11-02", a["name"], "手机", 8)])
        db_carry.import_transaction_file(conn, "2026-11", "day2.xlsx", file_b_v2, force=True)
        ps2 = conn.execute(
            "SELECT net_count, rows_batches FROM store_month_phone_sales WHERE month='2026-11' AND store_id=?",
            (a["id"],),
        ).fetchone()
        assert (ps2["net_count"], ps2["rows_batches"]) == (18, 2)


def test_aggregate_from_rows(tmp_db):
    """表 B2 的 net_count / days_covered / rows_batches 由 B1 聚合得出。"""
    with db.get_db() as conn:
        a, _ = _enable_sample_v5(conn)
        f1 = _make_tx_xlsx(
            [
                ("零售单", "2026-11-01", a["name"], "手机", 5),
                ("零售退货", "2026-11-02", a["name"], "手机", 1),
            ]
        )
        f2 = _make_tx_xlsx([("零售单", "2026-11-03", a["name"], "手机", 4)])
        db_carry.import_transaction_file(conn, "2026-11", "f1.xlsx", f1)
        db_carry.import_transaction_file(conn, "2026-11", "f2.xlsx", f2)
        b1 = conn.execute(
            "SELECT SUM(sales_count) s, SUM(refund_count) r, COUNT(*) c FROM store_carry_rows WHERE month='2026-11' AND store_id=?",
            (a["id"],),
        ).fetchone()
        b2 = conn.execute(
            "SELECT sales_count, refund_count, net_count, days_covered, rows_batches FROM store_month_phone_sales WHERE month='2026-11' AND store_id=?",
            (a["id"],),
        ).fetchone()
        assert b2["sales_count"] == b1["s"] == 9
        assert b2["refund_count"] == b1["r"] == 1
        assert b2["net_count"] == 8
        assert b2["rows_batches"] == b1["c"] == 2
        assert b2["days_covered"] == 3


def test_incentive_sales_web_and_xlsx_v5_columns(tmp_db, admin_client):
    """网页 /incentive/sales 上传 + /incentive 展示 V5 分 + /incentive.xlsx 右侧 4 列写死数值。"""
    with db.get_db() as conn:
        a, _ = _enable_sample_v5(conn)
        uid = int(conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"])
        db.save_daily(
            conn,
            store_id=a["id"],
            biz_date=date(2026, 11, 20),
            user_id=uid,
            values={"ai_contract": 10, "welcome_back": 14},
            note="",
        )
    data = _make_tx_xlsx([("零售单", "2026-11-20", a["name"], "手机", 72)])
    resp = admin_client.post(
        "/incentive/sales",
        data={"month": "2026-11", "files": (io.BytesIO(data), "nov20.xlsx")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "已导入 nov20.xlsx" in resp.get_data(as_text=True)

    page = admin_client.get("/incentive?month=2026-11").get_data(as_text=True)
    assert "地市店长运营商绩效考核数据" in page
    assert "33.3%" in page
    assert "94.9" in page

    xlsx_resp = admin_client.get("/incentive.xlsx?month=2026-11")
    assert xlsx_resp.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.get_data()))
    ws = wb["移动接入"]
    assert ws["T3"].value == "搭载率"
    assert ws["U3"].value == "得分"
    # 找到甲店所在行，确认 T/U 为写死数值（非公式）
    found = False
    for r in range(5, ws.max_row + 1):
        if ws[f"B{r}"].value == a["name"]:
            assert ws[f"S{r}"].value is None  # V5 门店不再写入作废的旧奖罚金额
            assert ws[f"T{r}"].value == 0.333
            assert ws[f"U{r}"].value == 94.9
            assert not str(ws[f"U{r}"].value).startswith("=")
            found = True
            break
    assert found


def test_overlapping_files_dedup_by_order_no(tmp_db):
    """日期重叠的两份流水（如 11-01~07 与 11-01~08）按单据编码+IMEI 跨文件去重，不翻倍。"""
    def _make_with_orders(items):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        header = [""] * 64
        header[0] = "单据类型"
        header[1] = "单据编码"
        header[3] = "完成日期"
        header[11] = "门店名称"
        header[44] = "品类"
        header[59] = "IMEI"
        header[63] = "销量"
        ws.append(header)
        for doctype, order_no, dt, store_name, imei, qty in items:
            r = [""] * 64
            r[0] = doctype
            r[1] = order_no
            r[3] = dt
            r[11] = store_name
            r[44] = "手机"
            r[59] = imei
            r[63] = qty
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    with db.get_db() as conn:
        a, _ = _enable_sample_v5(conn)
        f1 = _make_with_orders([
            ("零售单", "RL001", "2026/11/01", a["name"], "8600001", 1),
            ("零售退货", "RR002", "2026/11/04", a["name"], "8600001", -1),
            ("零售单", "RL003", "2026/11/05", a["name"], "8600002", 1),
        ])
        f2 = _make_with_orders([
            ("零售单", "RL001", "2026/11/01", a["name"], "8600001", 1),
            ("零售退货", "RR002", "2026/11/04", a["name"], "8600001", -1),
            ("零售单", "RL003", "2026/11/05", a["name"], "8600002", 1),
            ("零售单", "RL004", "2026/11/08", a["name"], "8600003", 1),
        ])
        db_carry.import_transaction_file(conn, "2026-11", "tx_1107.xlsx", f1)
        db_carry.import_transaction_file(conn, "2026-11", "tx_1109.xlsx", f2)
        ps = conn.execute(
            "SELECT sales_count, refund_count, net_count FROM store_month_phone_sales WHERE month='2026-11' AND store_id=?",
            (a["id"],),
        ).fetchone()
        # 应为 3 零售 - 1 退货 = 2 净销，绝不是 5 - 2 = 3
        assert (ps["sales_count"], ps["refund_count"], ps["net_count"]) == (3, 1, 2)


def test_today_carry_card_v5_hidden_and_legacy(tmp_db, admin_client):
    """/today 第 4 张卡：V5 店显示搭载率（不露店长得分），电信专营隐藏，旧口径店保留预计考核。"""
    with db.get_db() as conn:
        a, b = _enable_sample_v5(conn)
        conn.execute(
            "UPDATE stores SET v5_scheme='NONE', v5_category='TELECOM_STORE' WHERE code='store-gamma'"
        )
        gamma_id = int(conn.execute("SELECT id FROM stores WHERE code='store-gamma'").fetchone()["id"])
        delta_id = int(conn.execute("SELECT id FROM stores WHERE code='store-delta'").fetchone()["id"])
        uid = int(conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"])
        db.save_daily(
            conn,
            store_id=a["id"],
            biz_date=date(2026, 11, 20),
            user_id=uid,
            values={"ai_contract": 10, "welcome_back": 14},
            note="",
        )
        data = _make_tx_xlsx([("零售单", "2026-11-20", a["name"], "手机", 72)])
        db_carry.import_transaction_file(conn, "2026-11", "nov.xlsx", data)

    # 1. V5 门店（有分母）：显示搭载率 33.3%，不显示店长考核分 94.9
    h_v5 = admin_client.get(f"/today?store_id={a['id']}&date=2026-11-20").get_data(as_text=True)
    assert "业务搭载率" in h_v5
    assert "33.3%" in h_v5
    assert "94.9 分" not in h_v5
    assert "预计考核" not in h_v5

    # 2. V5 门店（本月有流水、本店一台没卖）：按 0 台计（2026-12-02 拍板），不再写「分母待导」
    h_v5_empty = admin_client.get(f"/today?store_id={b['id']}&date=2026-11-20").get_data(as_text=True)
    assert "业务搭载率" in h_v5_empty
    assert "净销 0" in h_v5_empty
    assert "分母待导" not in h_v5_empty

    # 3. 电信专营（圆融同类）：第 4 张卡隐藏
    h_tel = admin_client.get(f"/today?store_id={gamma_id}&date=2026-11-20").get_data(as_text=True)
    assert "业务搭载率" not in h_tel
    assert "预计考核" not in h_tel

    # 4. 非 V5 门店 & 历史月份：仍显示旧预计考核
    h_leg = admin_client.get(f"/today?store_id={delta_id}&date=2026-11-20").get_data(as_text=True)
    assert "预计考核" in h_leg
    h_oct = admin_client.get(f"/today?store_id={a['id']}&date=2026-10-20").get_data(as_text=True)
    assert "预计考核" in h_oct


def test_carry_import_cli_skip_dup(tmp_db, tmp_path):
    """scripts/carry_import.py --skip-dup 重复导入同文件返回 0 不报错。"""
    import importlib.util

    with db.get_db() as conn:
        a, _ = _enable_sample_v5(conn)
    f = tmp_path / "cli_dup.xlsx"
    f.write_bytes(_make_tx_xlsx([("零售单", "2026-11-15", a["name"], "手机", 3)]))

    spec = importlib.util.spec_from_file_location("carry_import", "scripts/carry_import.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.main(["--month", "2026-11", str(f)]) == 0
    assert mod.main(["--month", "2026-11", str(f)]) == 1
    assert mod.main(["--month", "2026-11", "--skip-dup", str(f)]) == 0


def test_mixed_empty_order_no_not_dropped(tmp_db):
    """同一份流水里混有带单据编码与空单据编码的行，空编码行不得被静默漏计。"""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    header = [""] * 64
    header[0], header[1], header[3], header[11], header[44], header[59], header[63] = (
        "单据类型", "单据编码", "完成日期", "门店名称", "品类", "IMEI", "销量"
    )
    ws.append(header)
    with db.get_db() as conn:
        a, _ = _enable_sample_v5(conn)
        for doctype, order_no, imei, qty in [
            ("零售单", "RL1001", "8600010", 1),
            ("零售单", "", "8600011", 1),
            ("零售单", "", "8600012", 1),
            ("零售退货", "", "8600011", -1),
        ]:
            r = [""] * 64
            r[0], r[1], r[3], r[11], r[44], r[59], r[63] = (
                doctype, order_no, "2026/11/18", a["name"], "手机", imei, qty
            )
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        db_carry.import_transaction_file(conn, "2026-11", "mixed.xlsx", buf.getvalue())
        ps = conn.execute(
            "SELECT sales_count, refund_count, net_count FROM store_month_phone_sales WHERE month='2026-11' AND store_id=?",
            (a["id"],),
        ).fetchone()
        assert (ps["sales_count"], ps["refund_count"], ps["net_count"]) == (3, 1, 2)


def test_zero_sales_counts_as_zero_not_missing(tmp_db):
    """本月已导流水但该店没有手机成交 → 分母按 0 台计（40 分保底），不是 NO_DENOMINATOR。

    2026-12-02 用户拍板：手机销量为 0 就计入 0，别挂「待导入分母」卡住整月确认。
    """
    with db.get_db() as conn:
        a, b = _enable_sample_v5(conn)          # a 有成交、b 一台没卖
        data = _make_tx_xlsx([("零售单", "2026-11-20", a["name"], "手机", 10)])
        db_carry.import_transaction_file(conn, "2026-11", "nov.xlsx", data)

        view = db_carry.get_month_carry_view(conn, "2026-11")
        row_b = view["by_store_id"][b["id"]]
        assert row_b["denominator"] == 0
        assert row_b["score"] == 40.0
        assert row_b["state"] == "ZERO_DENOMINATOR"
        assert row_b["source_summary"] == "本月无手机成交"
        # 没卖手机的店不再计入「分母未导入」KPI
        assert view["kpi"]["missing_denom"] == 0

        # 整月可以正常确认，不会被 b 卡住
        cnt = db_carry.confirm_month(conn, "2026-11")
        assert cnt == 2
        assert conn.execute(
            "SELECT state FROM store_month_carry WHERE month='2026-11' AND store_id=?",
            (b["id"],),
        ).fetchone()["state"] == "CONFIRMED"


def test_no_import_keeps_no_denominator(tmp_db):
    """整月一份流水都没导过 → 仍是「待导入分母」，不凭空记 0。"""
    with db.get_db() as conn:
        a, b = _enable_sample_v5(conn)
        view = db_carry.get_month_carry_view(conn, "2026-11")
        row_b = view["by_store_id"][b["id"]]
        assert row_b["denominator"] is None
        assert row_b["state"] == "NO_DENOMINATOR"
        assert row_b["source_summary"] == "未导入"
        with pytest.raises(ValueError, match="分母未导入"):
            db_carry.confirm_month(conn, "2026-11")


def test_ai_attach_block_tiers(tmp_db):
    """V5 §2.1 提成跳档判定：只出档位不出金额；没导流水 / 没 AI 机型成交要分开报。"""
    with db.get_db() as conn:
        a, _ = _enable_sample_v5(conn)
        # 1. 本月没导流水 → NO_IMPORT，分母不下结论
        blk = db_carry.ai_attach_block(0, 0, False)
        assert blk["ai_attach_state"] == "NO_IMPORT"
        assert blk["eligible_denominator"] is None
        assert blk["ai_tier_label"] == "未导入流水"

        # 2. 导了流水但这店没卖 AI 机型 → NO_ELIGIBLE，不能算成 0% 基准价
        blk = db_carry.ai_attach_block(0, 0, True)
        assert blk["ai_attach_state"] == "NO_ELIGIBLE"
        assert blk["eligible_denominator"] == 0
        assert blk["ai_tier_label"] == "无 AI 机型成交"

        # 3. 有分母但未传入结算单核定台数（None）→ 必须写「待结算单」，不得代入门店自报数
        blk = db_carry.ai_attach_block(10, None, True)
        assert blk["ai_attach_state"] == "READY"
        assert blk["ai_attach_rate"] is None
        assert blk["ai_tier"] == ""
        assert blk["ai_tier_label"] == "待结算单"

        # 4. 传入结算单核定台数：≥40% 跳档、<40% 基准价
        blk = db_carry.ai_attach_block(10, 5, True)
        assert blk["ai_tier"] == "jump" and blk["ai_attach_state"] == "READY"
        assert abs(blk["ai_attach_rate"] - 0.5) < 1e-9
        blk = db_carry.ai_attach_block(10, 3, True)
        assert blk["ai_tier"] == "base"
        assert "基准价" in blk["ai_tier_label"]

        # 5. get_month_carry_view 不得把门店自报 n_ai 代入判档
        uid = int(conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"])
        db.save_daily(
            conn, store_id=a["id"], biz_date=date(2026, 12, 1), user_id=uid,
            values={"ai_contract": 10}, note="",
        )
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        hdr = [""] * 64
        hdr[0], hdr[1], hdr[3], hdr[11], hdr[44], hdr[48], hdr[59], hdr[63] = (
            "单据类型", "单据编码", "完成日期", "门店名称", "品类", "商品名称", "IMEI", "销量"
        )
        ws.append(hdr)
        r = [""] * 64
        r[0], r[1], r[3], r[11], r[44], r[48], r[59], r[63] = (
            "零售单", "RL9901", "2026/12/01", a["name"], "手机", "X500全网通(12+256G)", "869901", 1
        )
        ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        db_carry.import_transaction_file(conn, "2026-12", "dec1.xlsx", buf.getvalue())
        row_a = db_carry.get_month_carry_view(conn, "2026-12")["by_store_id"][a["id"]]
        assert row_a["eligible_denominator"] == 1
        assert row_a["ai_tier_label"] == "待结算单"


def test_model_ok_uses_sales_day_not_today(tmp_db):
    """机型有效期按「销售日」判：11-14 之前卖的老机型不能算进可办理机型销量。"""
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM ai_model_whitelist").fetchone()["n"] > 0
        # S60 的有效期到 2026-11-14（之后退市），X500 从 11-14 起才有效
        assert db_carry.model_ok(conn, "X500", "2026-12-01") is True
        assert db_carry.model_ok(conn, "X500", "2026-11-01") is False
        assert db_carry.model_ok(conn, "S60", "2026-11-01") is True
        assert db_carry.model_ok(conn, "S60", "2026-12-01") is False
        # 不在白名单的机型一律不计
        assert db_carry.model_ok(conn, "iQOO 16", "2026-12-01") is False
        # 老数据没有完成日期：只判白名单，宁可算进分母也不悄悄漏
        assert db_carry.model_ok(conn, "X500", "") is True


def test_settlement_legacy_net_kept_before_v5_month(tmp_db, admin_client):
    """V5 之前的历史月份导出底稿：那会儿就是按旧奖罚结算，不能被抹成空白。

    回归点：`is_v5` 原来只判 `v5_scheme`，2026-10 的底稿也会把旧金额清空，
    等于把已经发过的钱抹掉。必须按 `v5_from_month` 卡月份。
    """
    with db.get_db() as conn:
        a, _ = _enable_sample_v5(conn)   # v5_from_month = 2026-11
        uid = int(conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"])
        # 10 月做满 AI＋直降，按旧规则应得奖（旧 net 非 0）
        db.save_daily(
            conn, store_id=a["id"], biz_date=date(2026, 10, 20), user_id=uid,
            values={"ai_contract": 12, "new_cut": 2}, note="",
        )

    wb = openpyxl.load_workbook(io.BytesIO(
        admin_client.get("/incentive.xlsx?month=2026-10").get_data()
    ))
    ws = wb["移动接入"]
    row = None
    for r in range(5, ws.max_row + 1):
        if ws[f"B{r}"].value == a["name"]:
            row = r
            break
    assert row is not None
    # 10 月还没上 V5 → 旧奖罚金额必须照旧写进 S 列
    assert ws[f"S{row}"].value is not None

    # 11 月（V5 生效月起）才改成「按 V5 计」清空旧金额
    wb2 = openpyxl.load_workbook(io.BytesIO(
        admin_client.get("/incentive.xlsx?month=2026-11").get_data()
    ))
    ws2 = wb2["移动接入"]
    row2 = None
    for r in range(5, ws2.max_row + 1):
        if ws2[f"B{r}"].value == a["name"]:
            row2 = r
            break
    assert row2 is not None
    assert ws2[f"S{row2}"].value is None
