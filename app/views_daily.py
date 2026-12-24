"""今日填报、成交播报（填一单/删除/记录分页）。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, List

from flask import (
    Response,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

from . import broadcast, db, db_decl, db_imei, deal, policy
from .helpers import (
    admin_required,
    broadcast_compact_sections,
    broadcast_store_name,
    login_required,
    pagination,
    parse_date,
    parse_days,
    parse_int,
    pick_store,
    request_scope,
    store_forecast,
    values_for_broadcast,
    with_close_rate,
    xlsx_bytes,
    xlsx_response,
)
from .metrics_seed import (
    AUX_QUERY_CODE,
    KPI_TARGETS,
    SECTIONS,
    format_display,
    format_stored,
    from_stored,
    is_decimal_metric,
    metric_step,
    rollup_pair,
    to_stored,
)

# render_deal 认的字段（串码不进群播报，避免泄露；imei_model 只是页面回显用）
_DEAL_RENDER_KEYS = (
    "model",
    "phone",
    "spend",
    "hall_query",
    "recommend",
    "closed",
    "student",
    "show_phone",
    "opener",
    "note",
)


def register_daily(app) -> None:
    @app.route("/today", methods=["GET", "POST"])
    @login_required
    def today():
        with db.get_db() as conn:
            store, stores = pick_store(conn, request.values.get("store_id"))
            if store is None:
                if not stores:
                    flash("还没有可填的门店，管理员先建店", "error")
                return render_template("empty.html")
            biz_date = parse_date(request.values.get("date"))
            today = db.today_local()
            metrics = db.list_metrics(conn)
            if request.method == "POST":
                role = g.user["role"]
                filler_month = db.get_setting(conn, "filler_edit_month", "0") == "1"
                gate = policy.daily_edit_gate(
                    role,
                    biz_date,
                    today,
                    filler_month=filler_month,
                    locked=db.is_locked(biz_date),
                )
                if not gate.allowed:
                    flash(gate.reason, "error")
                    if role == "readonly":
                        return redirect(url_for("report", store_id=store["id"]))
                    return redirect(url_for("today", store_id=store["id"], date=biz_date.isoformat()))
                existing = db.get_report(conn, store["id"], biz_date)
                if existing and existing["submitted_by"] and existing["submitted_by"] != g.user["id"] and role not in ("admin", "city"):
                    flash("该日已有其他人提交，覆盖前与对方确认", "error")
                    return redirect(url_for("today", store_id=store["id"], date=biz_date.isoformat()))
                values = {}
                for m in metrics:
                    values[m["code"]] = max(0, to_stored(m["code"], request.form.get(f"m_{m['code']}", "0")))
                compact_sections = broadcast_compact_sections(conn)
                note = (request.form.get("note") or "").strip()
                before = db.day_values(conn, store["id"], biz_date)
                auto_cal = db.save_daily(
                    conn,
                    store_id=store["id"],
                    biz_date=biz_date,
                    values=values,
                    user_id=g.user["id"],
                    compact=bool(compact_sections),
                    note=note,
                )
                # 今日业辅查询跟服务通报的「业辅查询登记」是同一处：写 aux_queries，不进 daily_facts
                if f"m_{AUX_QUERY_CODE}" in request.form:
                    db.set_aux(
                        conn,
                        store_id=store["id"],
                        biz_date=biz_date,
                        n=max(0, parse_int(request.form.get(f"m_{AUX_QUERY_CODE}"), 0)),
                        user_id=g.user["id"],
                    )
                if existing:
                    db.record_edit(
                        conn,
                        biz_date=biz_date,
                        store_id=store["id"],
                        user_id=g.user["id"],
                        before=before,
                        after=(dict(values, phone_sales=auto_cal[1]) if auto_cal else values),
                        note="覆盖保存",
                    )
                flash("已保存，累计已按本月重算", "ok")
                if auto_cal:
                    flash(
                        f"手机销量已按当天 POS 流水校准：{auto_cal[0]} → {auto_cal[1]} 台",
                        "ok",
                    )
                # 先提交放写锁：企微播报的网络调用慢，不能拖住其他店的保存
                conn.commit()
                from . import wecom

                if wecom.get_webhook(conn, store):
                    try:
                        broadcast_pairs = values_for_broadcast(conn, store["id"], biz_date)
                        broadcast_text = broadcast.render_broadcast(
                            broadcast_store_name(store),
                            biz_date,
                            broadcast_pairs,
                            compact=bool(compact_sections),
                            compact_sections=compact_sections,
                        )
                        wecom.send_text(conn, store, broadcast_text, source="daily")
                    except Exception:  # noqa: BLE001
                        current_app.logger.exception("wecom daily broadcast failed")
                return redirect(
                    url_for(
                        "today",
                        store_id=store["id"],
                        date=biz_date.isoformat(),
                        copied=1,
                    )
                    + "#broadcast"
                )

            day_vals = db.day_values(conn, store["id"], biz_date)
            pairs = values_for_broadcast(conn, store["id"], biz_date)
            # 业辅查询不是日报指标，当日格子的值从 aux_queries 来（pairs 里已经带着它）
            day_vals[AUX_QUERY_CODE] = int(pairs.get(AUX_QUERY_CODE, (0, 0))[0] or 0)
            kpi_targets = db.list_kpi_targets(conn)
            filler_month = db.get_setting(conn, "filler_edit_month", "0") == "1"
            report = db.get_report(conn, store["id"], biz_date)
            compact_sections = broadcast_compact_sections(conn)
            text = broadcast.render_broadcast(
                broadcast_store_name(store),
                biz_date,
                pairs,
                compact=bool(compact_sections),
                compact_sections=compact_sections,
            )
            grouped = []
            for section in SECTIONS:
                items = []
                for code, name, hint in section["metrics"]:
                    day, cum = pairs.get(code, (0, 0))
                    items.append(
                        {
                            "code": code,
                            "name": name,
                            "hint": hint,
                            "day": from_stored(code, day_vals.get(code, 0)),
                            "day_text": format_stored(code, day_vals.get(code, 0)),
                            "cum": from_stored(code, cum),
                            "cum_text": format_stored(code, cum),
                            "step": metric_step(code),
                            "decimal": is_decimal_metric(code),
                            "target": 0,
                        }
                    )
                grouped.append({**section, "rows": items})
            kpi_cards = []
            for code, name, note in KPI_TARGETS:
                if code == "ai_contract":
                    day, cum = pairs.get("ai_contract", (0, 0))
                else:
                    day, cum = rollup_pair(pairs, code, biz_date)
                target = kpi_targets.get(code, 0)
                scale = "bisuan" if code == "bisuan_total" else code
                day_disp = from_stored(scale, day)
                cum_disp = from_stored(scale, cum)
                kpi_cards.append(
                    {
                        "code": code,
                        "name": name,
                        "note": note,
                        "day": day_disp,
                        "cum": cum_disp,
                        "day_text": format_display(scale, day_disp),
                        "cum_text": format_display(scale, cum_disp),
                        "target": target,
                        "target_text": format_display(scale, target) if target else "",
                        "progress": (cum_disp / target * 100) if target else None,
                    }
                )
            from . import db_carry

            carry_card = db_carry.store_today_carry_card(conn, store, biz_date)
            forecast = None if carry_card is not None else store_forecast(conn, store, biz_date)
            return render_template(
                "today.html",
                store=store,
                stores=stores,
                biz_date=biz_date,
                is_today=biz_date == today,
                filler_month=filler_month,
                can_edit=policy.daily_edit_gate(
                    g.user["role"],
                    biz_date,
                    today,
                    filler_month=filler_month,
                    locked=db.is_locked(biz_date),
                ).allowed,
                grouped=grouped,
                report=report,
                broadcast_text=text,
                compact=bool(compact_sections),
                kpi_cards=kpi_cards,
                forecast=forecast,
                carry_card=carry_card,
                is_admin=g.user["role"] == "admin",
            )

    @app.route("/deal", methods=["GET", "POST"])
    @login_required
    def deal_page():
        with db.get_db() as conn:
            store, stores = pick_store(conn, request.values.get("store_id"))
            if store is None:
                if not stores:
                    flash("还没有可填的门店，管理员先建店", "error")
                return render_template("empty.html")
            values = deal.form_values(
                request.form if request.method == "POST" else None,
                posted=request.method == "POST",
            )
            text = ""
            today_d = db.today_local()
            editable = True

            def _render_deal(text_out: str, *, editable_flag: bool = True) -> str:
                # 尾部和「拦下不落库」两处共用同一套模板参数，计数口径只有一份
                month_first = today_d.replace(day=1)
                store_ids = [s["id"] for s in stores]
                today_counts = db.deal_counts(conn, store_ids, today_d, today_d)
                month_counts = db.deal_counts(conn, store_ids, month_first, today_d)
                return render_template(
                    "deal.html",
                    store=store,
                    stores=stores,
                    form=values,
                    imei_options=imei_options,
                    biz_choices=db_decl.BIZ_SET + (db_decl.BIZ_OTHER,),
                    deal_text=text_out,
                    is_admin=g.user["role"] == "admin",
                    mine_today=with_close_rate(
                        today_counts.get(store["id"], {"total": 0, "closed": 0})
                    ),
                    mine_month=with_close_rate(
                        month_counts.get(store["id"], {"total": 0, "closed": 0})
                    ),
                    editable=editable_flag,
                )
            # 触客页「顺差串码」下拉：本店库存登记的在库顺差机（只读，不写库）
            imei_options: List[Dict[str, Any]] = []
            if editable and db_imei.user_in_imei_scope(conn, g.user):
                imei_options = db_imei.pool_picker(conn, store["id"])
            if request.method == "GET":
                raw_deal_id = request.args.get("deal_id") or ""
                edit_id = parse_int(raw_deal_id, None)
                if edit_id:
                    row = db.get_deal_post(conn, edit_id, store["id"])
                    if row:
                        values = deal.form_from_row(row)
                        text = row["text"] or deal.render_deal(
                            broadcast_store_name(store),
                            **{k: v for k, v in values.items() if k in _DEAL_RENDER_KEYS},
                        )
                        editable = deal.is_today_deal(row, today_d)
                if not values["opener"]:
                    advisor = ""
                    if store is not None and "advisor_name" in store.keys():
                        advisor = (store["advisor_name"] or "").strip()
                    values["opener"] = advisor or (g.user["display_name"] or "").strip()
            if request.method == "POST":
                if g.user["role"] in ("readonly", "city"):
                    flash("只读账号不能填触客播报", "error")
                    return redirect(url_for("deal_records", store_id=store["id"]))
                deal_id = request.form.get("deal_id") or values.get("deal_id") or ""
                deal_id_int = parse_int(deal_id, None)
                existing = (
                    db.get_deal_post(conn, deal_id_int, store["id"]) if deal_id_int else None
                )
                if existing is not None and not deal.is_today_deal(existing, today_d):
                    flash("往日触客只能查看，不能改", "error")
                    return redirect(
                        url_for("deal_page", store_id=store["id"], deal_id=deal_id_int)
                    )
                if deal_id_int is None and values.get("phone"):
                    dup = db.find_latest_deal_by_phone(conn, store["id"], today_d, values["phone"])
                    if dup is not None and int(dup["user_id"] or 0) != int(g.user["id"]):
                        flash("同日同号已有一条记录（他人填的），提交后按规则覆盖", "warn")
                # 成交时填了串码：只认池子里还在的那台（尾号 6 位也认）。
                # 池子里没有就不记垫资，但触客照常保存——条数是 KPI，不能因为串码丢记录。
                raw_imei = (values.get("imei") or "").strip()
                biz_type = db_decl.norm_biz(values.get("biz_type") or "")
                # 下拉选的（没手填串码）→ 机型和颜色一律按串码台账回填到「机型」那栏
                picked_from_list = bool(
                    (request.form.get("imei_pick") or "").strip() and not raw_imei
                )
                # 顺差让利成交＝马上要生成钱行，号码就是付款对象。这一步店员正对着客户，
                # 是拿号码最自然的时点；留到垫资页再补就变成管理员的事了。
                if (
                    deal.yn(values["closed"], "1", "0") == "1"
                    and db_decl.biz_gets_rebate(biz_type)
                    and not (values.get("phone") or "").strip()
                ):
                    flash(
                        "顺差让利成交要填客户手机号码 —— 垫资就付到这个号，没号这笔钱没人可付。"
                        "号码还没拿到就先按「未成交」存，拿到号再回来改成成交。",
                        "error",
                    )
                    preview = deal.render_deal(
                        broadcast_store_name(store),
                        **{k: v for k, v in values.items() if k in _DEAL_RENDER_KEYS},
                    )
                    return _render_deal(preview)
                if raw_imei:
                    found = db_imei.find_stock_imei(
                        conn, raw_imei, cities=db_imei.user_cities(conn, g.user)
                    )
                    if found is None:
                        suffix = "，也不会记让利垫资" if db_decl.biz_gets_rebate(biz_type) else ""
                        # 4–5 位尾号会撞车（生产 938 台里有 65 个尾号对应 2–3 台），
                        # 这不是「没有这台」，得让人回查询框里挑，不能含糊过去
                        hits = (
                            db_imei.search_pool(
                                conn, raw_imei, cities=db_imei.user_cities(conn, g.user)
                            )
                            if raw_imei.isdigit()
                            else []
                        )
                        if len(hits) > 1:
                            flash(
                                f"尾号「{raw_imei}」命中 {len(hits)} 台，请用查询结果里点一台，"
                                f"这次先按不关联保存{suffix}",
                                "warn",
                            )
                        else:
                            flash(
                                f"池子里没有「{raw_imei}」这台（可能已卖出或不在最新清单），"
                                f"这条触客照常保存{suffix}",
                                "warn",
                            )
                        values["imei"] = ""
                    else:
                        values["imei"] = found["imei"]
                        if picked_from_list or not values["model"].strip():
                            values["model"] = str(found["model"] or "")
                        values["imei_model"] = str(found["model"] or "")
                text = deal.render_deal(
                    broadcast_store_name(store),
                    **{k: v for k, v in values.items() if k in _DEAL_RENDER_KEYS},
                )
                try:
                    saved_id = db.record_deal_post(
                        conn,
                        store_id=store["id"],
                        user_id=g.user["id"],
                        closed=deal.yn(values["closed"], "1", "0") == "1",
                        model=values["model"],
                        phone=values["phone"],
                        spend=values["spend"],
                        hall_query=deal.yn(values["hall_query"], "1", "0") == "1",
                        recommend=values["recommend"],
                        student=deal.yn(values["student"], "1", "0") == "1",
                        opener=values["opener"],
                        note=values["note"],
                        text=text,
                        imei=values.get("imei", ""),
                        biz_type=biz_type,
                        deal_id=deal_id_int,
                        biz_date=today_d,
                    )
                except ValueError as exc:
                    if str(exc) == "deal_phone_dup":
                        flash("同日同号已有另一条记录，号码不能改成当天已填过的", "error")
                    else:
                        flash("这条触客记录不存在或已删除，刷新后重试", "error")
                    return redirect(url_for("deal_records", store_id=store["id"]))
                values["deal_id"] = saved_id
                editable = True
                if values.get("imei"):
                    decl = db_decl.deal_decl(conn, saved_id)
                    if decl is None:
                        flash("这台串码已被别家声明卖出，本条触客照常记，但没生成垫资", "warn")
                    elif int(decl["rebate_cents"] or 0) > 0:
                        flash(
                            "已记让利垫资待核 "
                            f"{db_decl.cents_text(decl['rebate_cents'])} 元（管理员确认后进兑付）",
                            "ok",
                        )
                    else:
                        flash(
                            f"已记「{decl['biz_type'] or '其他'}」，这台串码出池；"
                            "这种业务不记让利垫资",
                            "ok",
                        )
                # 先提交放写锁，企微播报的网络调用不拖住其他店保存
                conn.commit()
                from . import wecom

                if wecom.get_webhook(conn, store):
                    wecom.send_text(conn, store, text, source="deal")
            return _render_deal(text, editable_flag=editable)

    @app.route("/deal/delete", methods=["POST"])
    @admin_required
    def deal_delete():
        store_id = request.form.get("store_id") or ""
        deal_id = request.form.get("deal_id") or ""
        try:
            sid = int(store_id)
            did = int(deal_id)
        except (TypeError, ValueError):
            return Response("bad request", status=400)
        with db.get_db() as conn:
            if not db.user_can_access_store(conn, g.user, sid):
                return Response("forbidden", status=403)
            row = db.get_deal_post(conn, did, sid)
            if row is None:
                flash("这条记录不存在，或已删除", "error")
            elif not deal.is_today_deal(row, db.today_local()):
                flash("往日触客只能查看，不能删", "error")
            elif db.delete_deal_post(conn, did, sid, user_id=g.user["id"]):
                flash("已删除该触客记录", "ok")
            else:
                flash("这条记录不存在，或已删除", "error")
        return redirect(url_for("deal_records", store_id=sid))

    @app.route("/deal/records")
    @login_required
    def deal_records():
        """成交播报记录页。管理员默认定看今天全店；店员仍看本店近几天。"""
        with db.get_db() as conn:
            is_admin = g.user["role"] == "admin"
            raw_sid = (request.args.get("store_id") or "").strip()
            all_stores = is_admin and raw_sid in ("", "all")
            store, stores = pick_store(conn, None if all_stores else raw_sid)
            if store is None:
                return render_template("empty.html")
            scope = request_scope(stores)
            today_d = db.today_local()
            default_days = "1" if all_stores else "7"
            days_int = parse_days(request.args.get("days", default_days), default=int(default_days))
            start = today_d - timedelta(days=days_int - 1)
            sid = None if all_stores else store["id"]
            scoped_ids = None if (not all_stores or not scope["active"]) else scope["ids"]
            total = db.count_deal_posts(conn, sid, start, today_d, store_ids=scoped_ids)
            page, pages = pagination(request.args.get("page"), total)
            rows = db.list_deal_posts(
                conn, sid, start, today_d, limit=50, offset=(page - 1) * 50, store_ids=scoped_ids
            )
            month_start = today_d.replace(day=1)
            kpi_ids = [store["id"]] if not all_stores else (scope["ids"] if scope["active"] else [s["id"] for s in stores])
            today_counts = db.deal_counts(conn, kpi_ids, today_d, today_d)
            month_counts = db.deal_counts(conn, kpi_ids, month_start, today_d)
            if all_stores:
                mine_today = with_close_rate({
                    "total": sum(v["total"] for v in today_counts.values()),
                    "closed": sum(v["closed"] for v in today_counts.values()),
                })
                mine_month = with_close_rate({
                    "total": sum(v["total"] for v in month_counts.values()),
                    "closed": sum(v["closed"] for v in month_counts.values()),
                })
            else:
                mine_today = with_close_rate(today_counts.get(store["id"], {"total": 0, "closed": 0}))
                mine_month = with_close_rate(month_counts.get(store["id"], {"total": 0, "closed": 0}))
            return render_template(
                "deal_records.html",
                store=store,
                stores=stores,
                all_stores=all_stores,
                is_admin=is_admin,
                rows=rows,
                days=days_int,
                page=page,
                pages=pages,
                total=total,
                start=start,
                end=today_d,
                today=today_d.isoformat(),
                mine_today=mine_today,
                mine_month=mine_month,
                scope=scope,
            )

    @app.route("/deal/export")
    @admin_required
    def deal_export():
        """管理员导出全部门店指定区间内的成交记录。"""
        today_d = db.today_local()
        days_int = parse_days(request.args.get("days", "7"))
        start = today_d - timedelta(days=days_int - 1)
        with db.get_db() as conn:
            rows = db.list_all_deal_posts(conn, start, today_d)
        header = ["日期", "门店", "机型", "号码", "办理的终端业务", "消费", "推荐套餐", "开口/导购", "结果", "备注"]
        data_rows = [
            [
                (r["biz_date"] or ""),
                r["store_short"] or r["store_name"] or "",
                r["model"] or "",
                r["phone"] or "",
                (r["biz_type"] or "") if "biz_type" in r.keys() else "",
                r["spend"] or "",
                r["recommend"] or "",
                r["opener"] or r["submitter_name"] or "",
                "成交" if r["closed"] else "未成交",
                r["note"] or "",
            ]
            for r in rows
        ]
        filename = f"deal_export_{start.isoformat()}_{today_d.isoformat()}.xlsx"
        return xlsx_response(
            xlsx_bytes(header, data_rows, sheet="触客记录"),
            filename,
        )

