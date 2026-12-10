"""V5 搭载率考核路由：交易流水导入页、批次删除、未建档导出、重算/确认/锁月/解锁/手工分母。"""

from __future__ import annotations

import csv
import io
import json
from datetime import date

from flask import Response, flash, g, redirect, render_template, request, url_for

from . import db, db_carry, settlement
from .helpers import admin_required, parse_date


def _default_sales_month() -> str:
    today_d = db.today_local()
    prev = settlement.prev_month_start(today_d)
    return prev.strftime("%Y-%m")


def _parse_month_param(raw: str | None, fallback: str) -> str:
    val = (raw or "").strip()
    if not val:
        return fallback
    try:
        db_carry.parse_month_str(val)
        return val
    except ValueError:
        d = parse_date(val, date.fromisoformat(fallback + "-01"))
        return d.strftime("%Y-%m")


def register_carry(app) -> None:
    @app.route("/incentive/sales", methods=["GET", "POST"])
    @admin_required
    def incentive_sales_page():
        month = _parse_month_param(request.values.get("month"), _default_sales_month())
        with db.get_db() as conn:
            if request.method == "POST":
                files = [f for f in request.files.getlist("files") if f and f.filename]
                force = request.form.get("force") == "1"
                if not files:
                    flash("请至少选择一份交易流水 xlsx 文件", "error")
                    return redirect(url_for("incentive_sales_page", month=month))

                ok_count = 0
                all_days = set()
                days_in_month = 0
                skipped_doctypes: dict[str, int] = {}
                unmatched_total = 0

                for f in files:
                    fname = f.filename or ""
                    content = f.read()
                    try:
                        res = db_carry.import_transaction_file(
                            conn,
                            month,
                            fname,
                            content,
                            uid=g.user["id"],
                            force=force,
                        )
                    except db_carry.DuplicateImportError as exc:
                        flash(f"{fname}：{exc}", "warn")
                        continue
                    except ValueError as exc:
                        flash(f"{fname}：{exc}", "error")
                        continue

                    ok_count += 1
                    days_in_month = res["days_in_month"]
                    all_days.update(res["days_seen"])
                    unmatched_total += res["stores_unmatched"]
                    for k, v in (res["skipped_doctype"] or {}).items():
                        skipped_doctypes[k] = skipped_doctypes.get(k, 0) + v
                    msg = (
                        f"已导入 {f.filename}（批次 #{res['batch_id']}）："
                        f"有效 {res['rows_used']} 行，匹配 {res['stores_matched']} 店"
                    )
                    if res["replaced_batch_id"]:
                        msg += f"，已覆盖旧批次 #{res['replaced_batch_id']}"
                    if res["qty_fallback_rows"]:
                        msg += f"，销量空/0 按 1 计 {res['qty_fallback_rows']} 行"
                    if res.get("skipped_demo"):
                        msg += f"，已剔除演示机出库 {res['skipped_demo']} 行（不进终端销量与考核）"
                    flash(msg, "ok")

                if ok_count:
                    if skipped_doctypes:
                        detail = "、".join(f"{k}:{v}" for k, v in skipped_doctypes.items())
                        flash(f"发现非零售/退货单据已忽略：{detail}", "warn")
                    if unmatched_total:
                        flash(
                            f"有 {unmatched_total} 家未建档门店未能匹配，请在下方批次列表中查看或导出 CSV",
                            "warn",
                        )
                    if days_in_month and len(all_days) < days_in_month:
                        flash(
                            f"本批文件只覆盖 {len(all_days)}/{days_in_month} 天（仅供完整性提示，不影响已导入分母）",
                            "warn",
                        )
                return redirect(url_for("incentive_sales_page", month=month))

            batches = db_carry.list_import_batches(conn, month)
            locked = db_carry.is_month_locked(conn, month)
            sales_rows = conn.execute(
                """
                SELECT s.code, s.short_name, s.name, s.v5_scheme,
                       p.sales_count, p.refund_count, p.net_count,
                       p.days_covered, p.rows_batches, p.updated_at
                FROM store_month_phone_sales p
                JOIN stores s ON s.id = p.store_id
                WHERE p.month=?
                ORDER BY s.sort_order, s.id
                """,
                (month,),
            ).fetchall()
            return render_template(
                "incentive_sales.html",
                month=month,
                locked=locked,
                batches=batches,
                sales_rows=sales_rows,
            )

    @app.route("/incentive/sales/delete", methods=["POST"])
    @admin_required
    def incentive_sales_delete():
        month = _parse_month_param(request.form.get("month"), _default_sales_month())
        raw_id = (request.form.get("batch_id") or "").strip()
        if not raw_id.isdigit():
            flash("批次号无效", "error")
            return redirect(url_for("incentive_sales_page", month=month))
        with db.get_db() as conn:
            try:
                info = db_carry.delete_import_batch(conn, int(raw_id), uid=g.user["id"])
                flash(
                    f"已删除批次 #{info['batch_id']}（{info['filename']}），重算 {info['affected']} 家门店",
                    "ok",
                )
            except ValueError as exc:
                flash(str(exc), "error")
        return redirect(url_for("incentive_sales_page", month=month))

    @app.route("/incentive/sales/unmatched.csv")
    @admin_required
    def incentive_sales_unmatched_csv():
        raw_id = (request.args.get("batch_id") or "").strip()
        if not raw_id.isdigit():
            return Response("invalid batch_id", status=400)
        with db.get_db() as conn:
            row = conn.execute(
                "SELECT month, filename, unmatch_json FROM store_carry_import WHERE id=?",
                (int(raw_id),),
            ).fetchone()
        if row is None:
            return Response("not found", status=404)
        items = json.loads(row["unmatch_json"] or "[]")
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["门店名称", "手机净销量"])
        for it in items:
            writer.writerow([it.get("name", ""), it.get("qty", 0)])
        data = ("\ufeff" + buf.getvalue()).encode("utf-8")
        fname = f"unmatched_{row['month']}_batch{raw_id}.csv"
        return Response(
            data,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    @app.route("/incentive/carry/action", methods=["POST"])
    @admin_required
    def incentive_carry_action():
        month = _parse_month_param(request.form.get("month"), db.today_local().strftime("%Y-%m"))
        action = (request.form.get("action") or "").strip()
        with db.get_db() as conn:
            try:
                if action == "recalc":
                    rows = db_carry.build_month_carry(conn, month, uid=g.user["id"])
                    flash(f"已重算 {month}：{len(rows)} 家未锁定 V5 门店已更新", "ok")
                elif action == "confirm":
                    cnt = db_carry.confirm_month(conn, month, uid=g.user["id"])
                    flash(f"已确认 {month}：{cnt} 家 V5 门店变为已确认", "ok")
                elif action == "lock":
                    cnt = db_carry.lock_month(conn, month, uid=g.user["id"])
                    flash(f"已锁定 {month}：{cnt} 家 V5 门店已锁月（只读）", "ok")
                elif action == "unlock":
                    reason = (request.form.get("reason") or "").strip()
                    cnt = db_carry.unlock_month(conn, month, uid=g.user["id"], reason=reason)
                    flash(f"已解锁 {month}：{cnt} 家门店恢复为已确认（已记审计）", "ok")
                elif action == "manual_denom":
                    sid_raw = (request.form.get("store_id") or "").strip()
                    net_raw = (request.form.get("net_count") or "").strip()
                    reason = (request.form.get("reason") or "").strip()
                    if not sid_raw.isdigit() or not net_raw.lstrip("-").isdigit():
                        raise ValueError("门店或净销量格式不正确")
                    db_carry.set_denominator(
                        conn, month, int(sid_raw), int(net_raw), uid=g.user["id"], reason=reason
                    )
                    flash("已手工更新分母并重算得分（已记审计）", "ok")
                else:
                    flash("未知操作", "error")
            except ValueError as exc:
                flash(str(exc), "error")
        return redirect(url_for("incentive_page", month=month))
