from datetime import date

from app.incentive import DEFAULTS, judge, judge_with_advisor, judge_without_advisor, money_text
from app.metrics_seed import rollup_amount
from app.settlement import prev_month_start


def test_with_advisor_table():
    """未达标按接近度分两档：总量差 ≤4 算差一点（6–9），差得远 ≤5。"""
    assert judge_with_advisor(3, 7)["store_reward"] == 500
    assert judge_with_advisor(2, 8)["store_reward"] == 200
    row = judge_with_advisor(0, 10)
    assert row["store_reward"] == 0
    assert row["advisor_penalty"] == 100
    # AI≥5：顾问免责；差一点 50，差得远 100
    row = judge_with_advisor(5, 1)  # 总量 6 → 差一点
    assert row["store_penalty"] == 50
    assert row["advisor_penalty"] == 0
    row = judge_with_advisor(5, 0)  # 总量 5 → 差得远
    assert row["store_penalty"] == 100
    assert row["advisor_penalty"] == 0
    # AI 1-4：差一点 50/50，差得远 100/50
    row = judge_with_advisor(2, 7)  # 总量 9
    assert row["store_penalty"] == 50
    assert row["advisor_penalty"] == 50
    row = judge_with_advisor(2, 3)  # 总量 5
    assert row["store_penalty"] == 100
    assert row["advisor_penalty"] == 50
    # AI=0：顾问一律 100；差一点门店 100，差得远门店 200
    row = judge_with_advisor(0, 6)  # 总量 6 → 差一点
    assert row["store_penalty"] == 100
    assert row["advisor_penalty"] == 100
    row = judge_with_advisor(0, 4)  # 总量 4 → 差得远
    assert row["store_penalty"] == 200
    assert row["advisor_penalty"] == 100


def test_near_miss_gap_configurable():
    rules = dict(DEFAULTS)
    rules["near_miss_gap"] = 1  # 只有差 1 分算差一点
    row = judge_with_advisor(5, 2, rules)  # 总量 7，差 3 → 差得远
    assert row["store_penalty"] == 100
    rules["near_miss_gap"] = 5  # 差 5 以内都算差一点
    row = judge_with_advisor(2, 4, rules)  # 总量 6，差 4 → 差一点
    assert row["store_penalty"] == 50
    assert row["advisor_penalty"] == 50


def test_near_miss_effective_from_september():
    """生效月守卫：9 月前的考核月走旧阶梯，不回头改当月数字。"""
    from datetime import date

    from app.incentive import NEAR_MISS_FROM

    before = date(2026, 8, 31)
    # 8 月：AI5+直降2 仍按旧档罚门店 200
    row = judge(True, 5, 2, as_of=before)
    assert row["store_penalty"] == 200
    row = judge(True, 2, 3, as_of=before)
    assert row["store_penalty"] == 100
    row = judge(True, 0, 8, as_of=before)
    assert row["advisor_penalty"] == 100
    # 9 月起走新阶梯：差一点 6–9，差得远 ≤5
    row = judge(True, 5, 2, as_of=NEAR_MISS_FROM)  # 总量 7 → 差一点
    assert row["store_penalty"] == 50
    row = judge(True, 2, 3, as_of=NEAR_MISS_FROM)  # 总量 5 → 差得远
    assert row["store_penalty"] == 100
    row = judge(True, 0, 8, as_of=NEAR_MISS_FROM)  # 总量 8 → 差一点，顾问不减责
    assert row["store_penalty"] == 100
    assert row["advisor_penalty"] == 100


def test_without_advisor_table():
    assert judge_without_advisor(1, 1)["store_reward"] == 200
    assert judge_without_advisor(2, 0)["store_penalty"] == 50
    assert judge_without_advisor(0, 3)["store_penalty"] == 50
    assert judge_without_advisor(0, 0)["store_penalty"] == 100


def test_custom_rules_change_threshold():
    rules = dict(DEFAULTS)
    rules["total_threshold"] = 12
    rules["reward_best"] = 800
    assert judge(True, 3, 7, rules)["passed"] is False
    assert judge(True, 5, 7, rules)["store_reward"] == 800


def test_coin_cut_caliber_switches_in_october():
    """金币直降口径：9 月及以前四项（含芝麻免充），10 月期起含低销迎回、芝麻免充下线。

    全球通优惠、老用户直降、小天才直降都不进考核。
    """
    month_vals = {
        "coin_cut_new_recharge": 2,
        "coin_cut_new_sesame": 1,
        "coin_cut_new_savings": 3,
        "coin_cut_new_full": 4,
        "welcome_back": 5,
        "coin_cut_old_cmcc": 6,
        "coin_cut_old": 7,
        "coin_cut_xtc": 2,
    }
    # 9 月：2 + 1 + 3 + 4 = 10
    assert rollup_amount(month_vals, "coin_cut", date(2026, 9, 30)) == 10
    # 10 月期：2 + 3 + 4 + 5（低销迎回）= 14；芝麻免充 1 不算
    assert rollup_amount(month_vals, "coin_cut", date(2026, 10, 1)) == 14
    # 播报合成行另含老用户直降、小天才直降
    assert rollup_amount(month_vals, "coin_cut_all", date(2026, 10, 1)) == 14 + 7 + 2

    new_cut = rollup_amount(month_vals, "coin_cut", date(2026, 10, 1))
    row = judge(False, 1, new_cut)
    assert row["new_cut"] == 14
    assert row["passed"] is True
    assert row["goal"] == "AI、金币直降均破 0"
    assert judge(True, 0, 10)["label"] == "总量靠直降"


def test_money_text():
    assert money_text(judge(True, 3, 7)) == "奖门店 500"
    assert money_text(judge(False, 0, 0)) == "罚门店 100"
    assert "罚门店 50" in money_text(judge(True, 2, 7))  # 差一点的欠佳档
    assert "罚顾问 50" in money_text(judge(True, 2, 7))


def test_settlement_formulas_follow_confirmed_rules():
    from app.settlement import bonus_formula, commission_target, focus_score_formula

    assert commission_target("A") == 4000
    assert commission_target("B") == 1000
    assert "I5" in bonus_formula("I5", "A") and "4000" in bonus_formula("I5", "A")
    assert "1000" in bonus_formula("I6", "B") and "1200" in bonus_formula("I6", "B")
    assert "M5>=10" in focus_score_formula("M5", "A")
    assert "M6>=4" in focus_score_formula("M6", "B")


def test_settlement_invoice_uses_previous_month():
    assert prev_month_start(date(2026, 8, 18)) == date(2026, 7, 1)
    assert prev_month_start(date(2026, 1, 5)) == date(2025, 12, 1)


def test_incentive_xlsx_exports_draft(tmp_db, admin_client):
    from io import BytesIO

    import openpyxl

    c = admin_client
    r = c.get("/incentive.xlsx")
    assert r.status_code == 200
    assert "filename=settlement_" in r.headers.get("Content-Disposition", "")
    wb = openpyxl.load_workbook(BytesIO(r.get_data()))
    ws = wb["移动接入"]
    assert "运营商绩效" in (ws["A1"].value or "")
    assert ws["E2"].value == "酬金（50%）"
    assert ws["S2"].value == "考核奖惩"
    # 第一家店：实际酬金公式统一为 开票+房补-垫资
    assert ws["I5"].value == "=F5+G5-H5"
    # 导出门店用官方全称，不用短名
    assert ws["B5"].value == "示例市甲街vivo体验店"
    # 黄色手填格
    assert ws["F5"].fill.fgColor.rgb[-6:] == "FFF2CC"
    # 口径页
    assert "口径" in wb.sheetnames


def test_unreported_store_is_not_penalized(tmp_db, admin_client):
    """本月没交过日报的店不参与考核，奖惩记 0。"""
    from datetime import date

    from app import db as _db
    from app.helpers import store_forecast
    c = admin_client
    with _db.get_db() as conn:
        store = conn.execute("SELECT * FROM stores WHERE code='store-epsilon'").fetchone()
        judged = store_forecast(conn, store, date.today())
        assert judged["reported"] is False
        assert judged["label"] == "本月未交"
        assert judged["net"] == 0
        assert judged["store_penalty"] == 0
    page = c.get("/incentive").get_data(as_text=True)
    assert "本月未交" in page
    assert "邻市戊路vivo体验店" in page


def test_without_advisor_uses_gt_zero_not_ai_pass():
    rules = dict(DEFAULTS)
    rules["ai_pass"] = 10_000  # 管理员调高的 ai_pass 不应影响“破 0”口径
    row = judge_without_advisor(50, 50, rules)
    assert row["store_reward"] == DEFAULTS["reward_no_advisor"]



def test_incentive_hides_stores_without_mobile_code(tmp_db, admin_client):
    """考核只列门店档案里配了移动编码的移动接入店；补上编码就自动回到考核里。"""
    from app import db as _db

    c = admin_client
    page = c.get("/incentive").get_data(as_text=True)
    # 示例丙店（store-gamma）没配移动编码 → 不进考核；甲店有编码 → 在，且页面上带编码
    assert "示例市丙路vivo体验店" not in page
    assert "示例市甲街vivo体验店" in page
    assert "10000001" in page
    # 地市下拉也按同一口径，没编码的店不会把地市塞进来
    with _db.get_db() as conn:
        conn.execute("UPDATE stores SET mobile_code='10000007' WHERE code='store-gamma'")
    page2 = c.get("/incentive").get_data(as_text=True)
    assert "示例市丙路vivo体验店" in page2
    assert "10000007" in page2


def test_incentive_filters_by_city(tmp_db, admin_client):
    """考核页能按地市筛选（和通报表一样的筛选条）。"""
    c = admin_client
    page = c.get("/incentive?city=邻市").get_data(as_text=True)
    assert "邻市戊路vivo体验店" in page
    assert "示例市甲街vivo体验店" not in page


def test_carry_view_only_store_ids_narrows_kpi(tmp_db):
    """搭载率表按门店范围收窄时 KPI 分母跟着收窄，不是只把行藏起来。"""
    from app import db as _db
    from app import db_carry

    with _db.get_db() as conn:
        conn.execute(
            "UPDATE stores SET v5_scheme='V5', v5_category='MAIN_STORE', v5_from_month='2026-11' "
            "WHERE code='store-alpha'"
        )
        sid = int(conn.execute("SELECT id FROM stores WHERE code='store-alpha'").fetchone()["id"])
        full = db_carry.get_month_carry_view(conn, "2026-11")
        assert full["kpi"]["total"] == 1
        narrowed = db_carry.get_month_carry_view(conn, "2026-11", only_store_ids=[sid + 999])
        assert narrowed["rows"] == []
        assert narrowed["by_store_id"] == {}
        assert narrowed["kpi"]["total"] == 0


def test_copy_image_button_only_when_carry_rows(tmp_db, admin_client):
    """复制图片只截搭载率表：没有 V5 计分门店时不出按钮，页面上也不放截图区。"""
    page = admin_client.get("/incentive").get_data(as_text=True)
    assert 'id="btnCopyShot"' not in page
    assert 'id="incentiveShot"' not in page
    # 结算底稿和奖罚判定照常在页面上，只是不进图
    assert "结算底稿预览" in page


def test_v5_store_without_mobile_code_is_hidden_and_named(tmp_db, admin_client):
    """没配移动编码就不显示——V5 名单里的店也一样；页面点名提示去哪补，补上就回来。"""
    from app import db as _db

    with _db.get_db() as conn:
        # 示例丙店（store-gamma）没配移动编码，把它划进 V5 名单
        conn.execute(
            "UPDATE stores SET v5_scheme='V5', v5_category='AFFILIATED_STORE', v5_from_month='2026-11' "
            "WHERE code='store-gamma'"
        )
    page = admin_client.get("/incentive").get_data(as_text=True)
    # 表格里不出现，但提示里点名，让你知道该去补哪家
    assert "示例市丙路vivo体验店" not in page
    assert "示例丙店" in page
    assert "没配移动编码" in page
    # 补上编码就自动出现
    with _db.get_db() as conn:
        conn.execute("UPDATE stores SET mobile_code='10000007' WHERE code='store-gamma'")
    page2 = admin_client.get("/incentive").get_data(as_text=True)
    assert "示例市丙路vivo体验店" in page2


def test_incentive_head_shows_data_through_last_report(tmp_db, admin_client):
    """抬头写「日报数据到 X」而不是写今天：日报当晚才填，白天今天通常还是空的。"""
    from datetime import timedelta

    from app import db as _db

    today = _db.today_local()
    yesterday = today - timedelta(days=1)
    with _db.get_db() as conn:
        sid = int(conn.execute("SELECT id FROM stores WHERE code='store-alpha'").fetchone()["id"])
        uid = int(conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()["id"])
        assert _db.last_report_date(conn, [sid], today.replace(day=1), today) is None
        _db.save_daily(
            conn,
            store_id=sid,
            biz_date=yesterday if yesterday >= today.replace(day=1) else today,
            user_id=uid,
            values={"ai_contract": 1},
            note="",
        )
        expected = _db.last_report_date(conn, [sid], today.replace(day=1), today)
    assert expected is not None
    page = admin_client.get("/incentive").get_data(as_text=True)
    assert f"日报数据到 {expected.isoformat()}" in page


def test_carry_table_drops_state_column(tmp_db, admin_client):
    """状态列去掉：分母状态在「手机净销量」格子里，月份状态看标题栏徽标。"""
    from app import db as _db

    with _db.get_db() as conn:
        conn.execute(
            "UPDATE stores SET v5_scheme='V5', v5_category='MAIN_STORE', v5_from_month='2026-11' "
            "WHERE code='store-alpha'"
        )
    page = admin_client.get("/incentive").get_data(as_text=True)
    assert "地市店长运营商绩效考核数据" in page
    assert "待导入分母" not in page
    assert "<th>状态</th>" not in page


def test_carry_table_mirrors_bulletin_profile_columns(tmp_db, admin_client):
    """搭载率表的门店概况照通报表：大区 / 地市 / 门店名称 / 移动编码 / 区域经理 / 店长 各占一列。"""
    from app import db as _db

    with _db.get_db() as conn:
        conn.execute(
            "UPDATE stores SET v5_scheme='V5', v5_category='MAIN_STORE', v5_from_month='2026-11' "
            "WHERE code='store-alpha'"
        )
    page = admin_client.get("/incentive").get_data(as_text=True)
    assert '<th colspan="6" class="g-profile">门店概况</th>' in page
    for head in ("大区", "地市", "移动编码", "区域经理", "店长"):
        assert f"<th>{head}</th>" in page, head
    assert '<th class="store-name">门店名称</th>' in page
    # 编码单独一列，不再塞在门店名下面
    assert '<td class="incentive-store-code">10000001</td>' in page


def test_carry_rows_sorted_by_area_manager(tmp_db, admin_client):
    """搭载率表按区域经理排序：同一经理的店连在一起，没填经理的排最后。"""
    from app import db as _db

    with _db.get_db() as conn:
        # 甲店属张管理，丁 / 戊店属刘经理：刘经理那一组要先出现
        conn.execute(
            "UPDATE stores SET v5_scheme='V5', v5_category='MAIN_STORE', v5_from_month='2026-11' "
            "WHERE code IN ('store-alpha','store-delta','store-epsilon')"
        )
    page = admin_client.get("/incentive").get_data(as_text=True)
    tbl = page.split('aria-label="V5 搭载率考核明细"', 1)[1].split("</table>", 1)[0]
    # 每行第 5 列是区域经理：验证按经理分组且升序
    order = []
    for chunk in tbl.split("<tr>")[1:]:
        cells = chunk.split("<td")[1:]
        if len(cells) < 5:
            continue
        order.append(cells[4].split(">", 1)[1].split("</td>", 1)[0].strip())
    assert order, "没抓到区域经理列"
    assert order == sorted(order), order
    assert order[0] == "刘经理"


def test_incentive_names_coded_store_missing_from_v5_list(tmp_db, admin_client):
    """有移动编码但不在 V5 名单的店：页面点名说明，免得以为数据漏了。"""
    from app import db as _db

    with _db.get_db() as conn:
        conn.execute(
            "UPDATE stores SET v5_scheme='V5', v5_category='MAIN_STORE', v5_from_month='2026-11' "
            "WHERE code='store-alpha'"
        )
    page = admin_client.get("/incentive").get_data(as_text=True)
    assert "不在 V5 考核名单里" in page
    hint = page.split("不在 V5 考核名单里", 1)[1].split("</p>", 1)[0]
    assert "示例乙店" in hint       # 有编码、不在名单 → 点名
    assert "示例甲店" not in hint    # 已在名单里，不该被点名
