"""运营商月度结算底稿。

系统自动填：区域经理 / 门店 / 类别 / 酬金目标 / AI 目标 / 本月直降 / 本月 AI / 系统奖惩。
开票取上月酬金申请（8 月考核对 7 月开票）；垫资、AI、奖惩用本月。
公式按已确认口径：
- 实际酬金 = 上月开票 + 房补 − 本月垫资
   ↑ 这里的「提成」是酬金档超额提取，与 V5 单笔业务提成（档5/档6 等）不是一回事
- A 类提成按 4000 档 30/35/40%；B 类按 1000 档同样比例
- 考核奖惩：V5 门店已废止旧奖罚金额，改看搭载率得分 + AI 提成档（V5 §2.1）；
  泰州 LEGACY_TAIZHOU 等其余门店仍用系统规则（正数奖、负数罚）
- 搭载率目标默认 15%，实际搭载率空着等你另填
"""

from __future__ import annotations

from datetime import date
from io import BytesIO
from typing import Any, Dict, Iterable, List, Sequence

import openpyxl
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from .helpers import incentive_rules, store_forecasts


def prev_month_start(as_of: date) -> date:
    """考核月的上月 1 号：8 月考核对应 7 月酬金开票。"""
    if as_of.month == 1:
        return date(as_of.year - 1, 12, 1)
    return date(as_of.year, as_of.month - 1, 1)


COMMISSION_TARGET = {"A": 4000, "B": 1000}
CARRY_TARGET = 0.15
HEADER_FILL = PatternFill("solid", fgColor="1F4E79")
INPUT_FILL = PatternFill("solid", fgColor="FFF2CC")
TOTAL_FILL = PatternFill("solid", fgColor="E2EFDA")
THIN = Border(
    left=Side(style="thin", color="B0B0B0"),
    right=Side(style="thin", color="B0B0B0"),
    top=Side(style="thin", color="B0B0B0"),
    bottom=Side(style="thin", color="B0B0B0"),
)
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
LEFT = Alignment(horizontal="left", vertical="center")


def grade_of(store) -> str:
    raw = ""
    if hasattr(store, "keys") and "store_grade" in store.keys():
        raw = store["store_grade"] or ""
    return (raw or "A").strip().upper()[:1] or "A"


def ai_target_of(store) -> int:
    if hasattr(store, "keys") and "ai_target" in store.keys():
        try:
            return max(0, int(store["ai_target"] or 0))
        except (TypeError, ValueError):
            return 0
    return 0


def commission_target(grade: str) -> int:
    return COMMISSION_TARGET.get(grade, COMMISSION_TARGET["A"])


def focus_score_formula(cell: str, grade: str) -> str:
    """重点业务得分：按本月 AI 台数分档。"""
    if grade == "B":
        return (
            f'IFS({cell}>=4,150,{cell}>=2,100,{cell}>=1,50,{cell}=0,0)'
        )
    return (
        f'IFS({cell}>=10,150,{cell}>=8,120,{cell}>=5,100,{cell}>=3,70,{cell}>=1,60,{cell}=0,0)'
    )


def bonus_formula(actual_cell: str, grade: str) -> str:
    """运营商奖励：A 按 4000，B 按 1000；超额 30/35/40%。"""
    base = commission_target(grade)
    t120 = int(base * 1.2)
    t150 = int(base * 1.5)
    return (
        f"IFS({actual_cell}<{base},0,"
        f"{actual_cell}<={t120},({actual_cell}-{base})*0.3,"
        f"{actual_cell}<={t150},({actual_cell}-{base})*0.35,"
        f"{actual_cell}>{t150},({actual_cell}-{base})*0.4)"
    )


def build_settlement_rows(conn, stores: Iterable[Any], as_of: date) -> List[Dict[str, Any]]:
    from . import db

    stores = list(stores)
    rules = incentive_rules(conn)
    store_ids = [s["id"] for s in stores]
    advances = db.advance_month_totals(conn, store_ids, as_of)
    invoice_month = prev_month_start(as_of)
    invoices = db.list_invoice_months(conn, store_ids, invoice_month.strftime("%Y-%m"))
    # V5 门店（v5_scheme='V5'）的旧奖罚金额已废止，底稿改看 V5 口径：
    # 搭载率得分 + 可办理机型净销量 + AI 提成档位（金额等结算单核台数）。
    from . import db_carry

    carry_view = db_carry.get_month_carry_view(
        conn, as_of.strftime("%Y-%m"), auto_build=False
    )
    judged_map = store_forecasts(conn, stores, as_of, rules)
    out = []
    for store in stores:
        judged = judged_map[store["id"]]
        grade = grade_of(store)
        adv = advances.get(store["id"], {"total": 0.0})
        inv = invoices.get(int(store["id"])) or {}
        # V5 门店：旧奖罚金额不再采信（V5 已取代奖罚口径），改出 V5 值与提成档位。
        # 但只在 V5 生效月份之后才算「取代」：导出 2026-10 这类 V5 之前的历史月，
        # 那会儿本来就按旧奖罚结算，抹成空白等于把已发过的钱抹掉。
        # 其它口径（泰州 LEGACY_TAIZHOU）始终保留旧 net，不动历史。
        scheme = (store["v5_scheme"] if "v5_scheme" in store.keys() else "") or ""
        v5_from = (store["v5_from_month"] if "v5_from_month" in store.keys() else "") or ""
        is_v5 = scheme == "V5" and as_of.strftime("%Y-%m") >= (v5_from or "2026-11")
        cv = carry_view["by_store_id"].get(int(store["id"])) if is_v5 else None
        legacy_net = judged["net"]
        out.append(
            {
                "store": store,
                "is_v5": is_v5,
                "carry": cv,
                "legacy_net": legacy_net,
                "legacy_label": judged["label"],
                "grade": grade,
                "commission_target": commission_target(grade),
                "ai_target": ai_target_of(store) or (10 if grade == "A" else 2),
                "ai": judged["ai"],
                "new_cut": judged["new_cut"],
                "net": judged["net"],
                "label": judged["label"],
                "money_text": judged["money_text"],
                "reported": judged.get("reported", True),
                "advance": float(adv.get("total") or 0),
                "invoice_total": float(inv.get("invoice_total") or 0),
                "housing": float(inv.get("housing") or 0),
                "invoice_month": invoice_month,
            }
        )
    return out


def group_rows(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按区域经理把结算行分组，保持原顺序。"""
    groups: List[Dict[str, Any]] = []
    index: Dict[str, int] = {}
    for row in rows:
        manager = (row["store"]["area_manager"] or "").strip() or "未分经理"
        if manager not in index:
            index[manager] = len(groups)
            groups.append({"manager": manager, "stores": []})
        groups[index[manager]]["stores"].append(row)
    return groups


def build_settlement_xlsx(
    conn,
    stores: Sequence[Any],
    as_of: date,
    carry_by_store: Dict[int, Dict[str, Any]] | None = None,
) -> bytes:
    rows = build_settlement_rows(conn, stores, as_of)
    groups = group_rows(rows)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "移动接入"
    title = f"{as_of.month}月门店运营中心运营商绩效"
    ws.merge_cells("A1:W1")
    ws["A1"] = title
    ws["A1"].font = Font(bold=True, size=16, color="FFFFFF")
    ws["A1"].fill = HEADER_FILL
    ws["A1"].alignment = CENTER
    ws.row_dimensions[1].height = 28

    for col in range(1, 24):
        for row in range(2, 5):
            cell = ws.cell(row, col)
            cell.fill = HEADER_FILL
            cell.font = Font(bold=True, color="FFFFFF")
            cell.alignment = CENTER
            cell.border = THIN

    ws.merge_cells("A2:A4")
    ws.merge_cells("B2:B4")
    ws.merge_cells("C2:C4")
    ws.merge_cells("D2:D4")
    ws.merge_cells("E2:J2")
    ws.merge_cells("K2:N2")
    ws.merge_cells("O2:Q2")
    ws.merge_cells("R2:R4")
    ws.merge_cells("S2:S4")
    ws.merge_cells("T2:W2")
    ws["A2"] = "区域经理"
    ws["B2"] = "门店名称"
    ws["C2"] = "门店类别"
    ws["D2"] = "得分"
    ws["E2"] = "酬金（50%）"
    ws["K2"] = "重点业务（30%）"
    ws["O2"] = "业务搭载率（20%）"
    ws["R2"] = "运营商奖励"
    ws["S2"] = "考核奖惩"
    ws["T2"] = "V5 搭载率考核（数值）"

    mid = {
        "E3": "酬金目标",
        "F3": "开票金额",
        "G3": "到账房补/调整金额",
        "H3": "垫资",
        "I3": "实际酬金",
        "J3": "酬金得分",
        "K3": "AI手机&直降目标",
        "N3": "得分",
        "O3": "搭载率目标",
        "P3": "实际搭载率",
        "Q3": "得分",
        "T3": "搭载率",
        "U3": "得分",
        "V3": "分母来源",
        "W3": "状态",
    }
    for coord, text in mid.items():
        ws[coord] = text
    ws.merge_cells("E3:E4")
    ws.merge_cells("F3:F4")
    ws.merge_cells("G3:G4")
    ws.merge_cells("H3:H4")
    ws.merge_cells("I3:I4")
    ws.merge_cells("J3:J4")
    ws.merge_cells("K3:K4")
    ws.merge_cells("L3:M3")
    ws.merge_cells("N3:N4")
    ws.merge_cells("O3:O4")
    ws.merge_cells("P3:P4")
    ws.merge_cells("Q3:Q4")
    ws.merge_cells("T3:T4")
    ws.merge_cells("U3:U4")
    ws.merge_cells("V3:V4")
    ws.merge_cells("W3:W4")
    ws["L3"] = "完成"
    ws["L4"] = "直降"
    ws["M4"] = "AI手机"

    current = 5
    subtotal_rows: List[int] = []
    all_store_rows: List[int] = []
    carry_map = carry_by_store or {}
    for group in groups:
        start = current
        for data in group["stores"]:
            _write_store_row(ws, current, group["manager"], data, carry_map.get(int(data["store"]["id"])))
            all_store_rows.append(current)
            current += 1
        end = current - 1
        _write_total_row(ws, current, "小计", start, end)
        subtotal_rows.append(current)
        current += 1
    if all_store_rows:
        _write_sum_row(ws, current, "合计", all_store_rows)
        current += 1

    ws.freeze_panes = "A5"
    ws.auto_filter.ref = f"A4:W{max(4, current - 1)}"
    widths = {
        "A": 12, "B": 36, "C": 8, "D": 8, "E": 12, "F": 12, "G": 16, "H": 10,
        "I": 12, "J": 10, "K": 14, "L": 8, "M": 8, "N": 8, "O": 10, "P": 12,
        "Q": 8, "R": 12, "S": 12, "T": 10, "U": 10, "V": 24, "W": 12,
    }
    for col_letter, width in widths.items():
        ws.column_dimensions[col_letter].width = width
    ws.row_dimensions[2].height = 20
    ws.row_dimensions[3].height = 20
    ws.row_dimensions[4].height = 20

    note = wb.create_sheet("口径")
    note["A1"] = "结算口径（系统生成，勿改公式列）"
    note["A1"].font = Font(bold=True, size=14)
    lines = [
        ("实际酬金", "开票金额 + 到账房补 − 垫资"),
        ("酬金得分", "实际酬金 / 酬金目标 × 100，封顶 100"),
        ("总分", "酬金未满分：酬金50% + 重点30% + 搭载20%；酬金满分则总分 100"),
        ("A 类酬金目标", "4000；提成：未达 0，100%-120% 超额×30%，121%-150%×35%，150%以上×40%"),
        ("B 类酬金目标", "1000；提成档位同比（1200 / 1500）"),
        ("重点业务得分", "按本月 AI 台数分档（A：10/8/5/3/1；B：4/2/1）"),
        ("考核奖惩", "V5 门店（v5_scheme=V5）不再用旧奖罚金额：改看搭载率得分与 AI 提成档。"
                     "泰州 LEGACY_TAIZHOU 等其余门店仍用系统月度考核规则（有顾问看合计，无顾问看双破 0），正数奖、负数罚"),
        ("V5 可办理机型销量", "品类手机、机型在 AI 白名单、且销售日落在机型有效期内，零售 +1 / 退货 −1"),
        ("V5 AI 提成档", "分子须结算单核定档5+档6 台数才判；≥40% 跳档（100/90 元每台），未达基准价（60/50）。"
                       "门店自报 AI 台数不得代入——与结算单口径不同"),
        ("垫资", "来自垫资台账本月合计；没有流水则留空，仍可手改"),
        ("开票", "取上月酬金开票申请的服务费+手续费。8 月考核对 7 月开票"),
        ("黄色格子", "开票/房补来自上月开票申请；没填仍可手改。实际搭载率另填；垫资有流水则系统回填"),
        ("搭载率", "目标默认 15%，实际搭载率由你另填"),
    ]
    note["A3"] = "项"
    note["B3"] = "规则"
    for i, (k, v) in enumerate(lines, start=4):
        note[f"A{i}"] = k
        note[f"B{i}"] = v
    note.column_dimensions["A"].width = 16
    note.column_dimensions["B"].width = 80

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _write_store_row(
    ws,
    row: int,
    manager: str,
    data: Dict[str, Any],
    carry: Dict[str, Any] | None = None,
) -> None:
    store = data["store"]
    grade = data["grade"]
    ws[f"A{row}"] = manager
    ws[f"B{row}"] = store["name"]
    ws[f"C{row}"] = grade
    ws[f"E{row}"] = data["commission_target"]
    invoice_total = float(data.get("invoice_total") or 0)
    housing = float(data.get("housing") or 0)
    ws[f"F{row}"] = invoice_total or None
    ws[f"G{row}"] = housing or None
    ws[f"P{row}"] = None
    for col_letter in ("F", "G", "P"):
        ws[f"{col_letter}{row}"].fill = INPUT_FILL
    advance = float(data.get("advance") or 0)
    if advance:
        ws[f"H{row}"] = advance
    else:
        ws[f"H{row}"] = None
    ws[f"H{row}"].fill = INPUT_FILL
    ws[f"I{row}"] = f"=F{row}+G{row}-H{row}"
    # 实际酬金可能为负（垫资大于开票+房补），得分不给负数
    ws[f"J{row}"] = f'=IF(E{row}=0,0,MAX(0,MIN(100,IF(I{row}/E{row}>=1,100,I{row}/E{row}*100))))'
    ws[f"K{row}"] = data["ai_target"]
    ws[f"L{row}"] = data["new_cut"]
    ws[f"M{row}"] = data["ai"]
    ws[f"N{row}"] = f"={focus_score_formula(f'M{row}', grade)}"
    ws[f"O{row}"] = CARRY_TARGET
    ws[f"Q{row}"] = f'=IF(OR(O{row}=0,P{row}=""),0,P{row}/O{row}*100)'
    ws[f"D{row}"] = (
        f"=MAX(0,MIN(100,IF(J{row}<100,J{row}*0.5+N{row}*0.3+Q{row}*0.2,100)))"
    )
    ws[f"R{row}"] = f"={bonus_formula(f'I{row}', grade)}"
    if data.get("is_v5"):
        ws[f"S{row}"] = None
        ws[f"S{row}"].comment = Comment("V5 门店已取代旧奖罚口径，不计旧金额", "store-daily")
    else:
        ws[f"S{row}"] = data["net"]
        ws[f"S{row}"].comment = Comment(f"{data['label']} · {data['money_text']}", "store-daily")
    # V5 搭载率考核 4 列（写死数值，不用 Excel 公式）
    if carry:
        ws[f"T{row}"] = carry["rate"]
        ws[f"U{row}"] = carry["score"]
        ws[f"V{row}"] = carry["source_summary"]
        ws[f"W{row}"] = carry["state_label"]
    else:
        ws[f"T{row}"] = None
        ws[f"U{row}"] = None
        ws[f"V{row}"] = ""
        ws[f"W{row}"] = ""
    for col in range(1, 24):
        cell = ws.cell(row, col)
        cell.border = THIN
        cell.alignment = LEFT if col in (2, 22) else CENTER
        if col in (6, 7, 8, 16):
            cell.fill = INPUT_FILL
            cell.number_format = "0.00"
        if col in (5, 9, 18, 19):
            cell.number_format = "0.00"
        if col in (4, 10, 14, 17, 21):
            cell.number_format = "0.0"
        if col == 15:
            cell.number_format = "0%"
        if col == 20 and cell.value is not None:
            cell.number_format = "0.0%"


def _write_total_row(ws, row: int, label: str, start: int, end: int) -> None:
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=3)
    ws[f"A{row}"] = label
    for col, letter in enumerate(["E", "F", "G", "H", "I", "K", "L", "M", "R", "S"], start=1):
        ws[f"{letter}{row}"] = f"=SUM({letter}{start}:{letter}{end})"
    for col in range(1, 24):
        cell = ws.cell(row, col)
        cell.border = THIN
        cell.fill = TOTAL_FILL
        cell.font = Font(bold=True)
        cell.alignment = CENTER


def _write_sum_row(ws, row: int, label: str, store_rows: Sequence[int]) -> None:
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=3)
    ws[f"A{row}"] = label
    for letter in ("E", "F", "G", "H", "I", "K", "L", "M", "R", "S"):
        joined = "+".join(f"{letter}{r}" for r in store_rows)
        ws[f"{letter}{row}"] = "=" + joined
    for col in range(1, 24):
        cell = ws.cell(row, col)
        cell.border = THIN
        cell.fill = TOTAL_FILL
        cell.font = Font(bold=True)
        cell.alignment = CENTER
