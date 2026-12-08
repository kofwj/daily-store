#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V0.3.67 P1-2 data_flag 回填演练（只在生产库副本上跑，绝不碰生产）。

流程：
1. 从生产库副本 imei_prod_v66.db 复制一份到临时文件。
2. 用 app.db_imei.ensure() 补 data_flag 列（老库懒建），并快照回填前状态。
3. 用 store_daily_csv.py 的 compute_flags / load_sale_history（同一套口径）对
   副本里全部 91 台 IMEI 计算「数据标记」。
4. 用 app.db_imei.update_data_flags() 独立回填（只 SET data_flag，不碰其它列）。
5. 校验守恒关系：总行数 / seen 分布 / rule_ver 分布 / remain_days 逐行哈希不变，
   只有 data_flag 变。打印结果，不打印完整串码清单。
"""
import collections
import csv
import hashlib
import os
import shutil
import sqlite3
import sys

REPO = "/Volumes/MacExt/home/Downloads/store-daily"
RUN = os.path.expanduser("~/.hob/jobs/t-76nh/work")
ROOT = "/Volumes/MacExt/home/Downloads/work"
PROD_COPY = os.path.expanduser("~/.hob/jobs/t-z6bc/work/imei_prod_v66.db")
OUT_DIR = os.path.join(REPO, "V0.3.67_回填演练")
ASOF = "2026-11-08"
MONTHS = ["202607", "202608", "202609", "202610", "202611"]

sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "..", "work", "tools"))  # store_daily_csv.py 所在
sys.path.insert(0, RUN)  # offline_ledger.py 所在

import store_daily_csv as sdc  # noqa: E402

from app import db_imei  # noqa: E402


def main():
    ol = sdc._import_ledger(RUN)

    # ---- 1. 复制生产库副本 ----
    work_db = os.path.join(OUT_DIR, "rehearse_imei_v67.db")
    shutil.copyfile(PROD_COPY, work_db)
    conn = sqlite3.connect(work_db)
    conn.row_factory = sqlite3.Row

    # ---- 2. ensure() 补列 ----
    db_imei.ensure(conn)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(imei_todo)")]
    assert "data_flag" in cols, "ensure() 后仍无 data_flag 列"
    print("data_flag 列已就绪；imei_todo 列数 =", len(cols))

    # 回填前快照
    before = snapshot(conn)

    # ---- 3. 计算数据标记（与 store_daily_csv.py 同口径） ----
    sales, _a1, _b, _ret, _rd, _warn, _fstat = ol.load_flows(ROOT, MONTHS, ASOF)
    _used, seen, _latest, _latest_day, sstat = ol.load_snapshots(ROOT, ASOF)
    sale_days = sdc.load_sale_history(ol, ROOT, MONTHS, ASOF)
    snap_days = [d for _fn, d in sstat["files"] if d]
    first_snap_day = min(snap_days) if snap_days else ""

    rows = conn.execute("SELECT imei, seen, sold_day, rule_ver, remain_days FROM imei_todo ORDER BY imei").fetchall()
    pairs = []
    flag_stats = collections.Counter()
    for r in rows:
        imei = r["imei"]
        sale = sales.get(imei)
        sale_day = sale["day"] if sale else r["sold_day"]
        flags = sdc.compute_flags(imei, sale_day, imei in seen, sale_days.get(imei, set()), first_snap_day)
        flag = "；".join(flags)
        flag_stats[flag] += 1
        pairs.append((imei, flag))

    print("数据标记分布（共 %d 台）:" % len(pairs))
    for k, v in sorted(flag_stats.items(), key=lambda x: -x[1]):
        print("  %r -> %d 台" % (k, v))

    # ---- 4. 独立回填 ----
    res = db_imei.update_data_flags(conn, pairs)
    print("回填结果:", res)
    assert res == {"updated": len(pairs), "missed": 0}, res

    # ---- 5. 守恒校验 ----
    after = snapshot(conn)
    print()
    print("== 守恒校验（回填前 -> 回填后） ==")
    for key in ("total", "seen_dist", "rule_ver_dist", "remain_hash", "asof_dist", "status_dist"):
        b, a = before[key], after[key]
        ok = "OK" if b == a else "MISMATCH"
        print(f"  {key}: {'SAME' if b==a else 'CHANGED'} [{ok}]")
        if b != a:
            print("    前:", b)
            print("    后:", a)
    # data_flag 前后
    print(f"  data_flag 非空行数: {before['flag_nonempty']} -> {after['flag_nonempty']}")

    # 逐 IMEI：除 data_flag 外所有列必须一致
    diff = compare_rows(conn, before["rows"])
    print("  逐 IMEI 校验（除 data_flag 外无变化）:", "OK" if not diff else f"DIFF {diff}")

    # 导出回填后的清单 CSV（imei + 数据标记 + seen + asof），只写少量必要列
    out_csv = os.path.join(OUT_DIR, "回填_数据标记_91台.csv")
    with open(out_csv, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["imei", "seen", "asof", "数据标记"])
        for r in conn.execute("SELECT imei, seen, asof, data_flag FROM imei_todo ORDER BY imei"):
            w.writerow([r["imei"], r["seen"], r["asof"], r["data_flag"]])
    print("已写回填清单:", out_csv)

    # 抽查：非空标记的 IMEI 数（只报数，不报串码）
    nonempty = conn.execute("SELECT COUNT(*) n FROM imei_todo WHERE data_flag <> ''").fetchone()["n"]
    print("回填后 data_flag 非空:", nonempty, "/", len(pairs))

    conn.commit()
    conn.close()
    print("演练完成：", work_db)


def snapshot(conn):
    total = conn.execute("SELECT COUNT(*) FROM imei_todo").fetchone()[0]
    seen_dist = tuple(conn.execute("SELECT seen, COUNT(*) FROM imei_todo GROUP BY seen ORDER BY seen").fetchall())
    seen_dist = {r["seen"]: r["COUNT(*)"] for r in seen_dist}
    rule_ver_dist = {r["rule_ver"]: r["n"] for r in conn.execute(
        "SELECT COALESCE(rule_ver,1) rule_ver, COUNT(*) n FROM imei_todo GROUP BY rule_ver")}
    asof_dist = {r["asof"]: r["n"] for r in conn.execute(
        "SELECT asof, COUNT(*) n FROM imei_todo GROUP BY asof")}
    status_dist = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) n FROM imei_todo GROUP BY status")}
    remain_rows = conn.execute("SELECT imei, remain_days FROM imei_todo ORDER BY imei").fetchall()
    h = hashlib.sha256()
    for r in remain_rows:
        h.update(("%s|%s\n" % (r["imei"], r["remain_days"])).encode())
    rows = {r["imei"]: {k: r[k] for k in r.keys() if k != "data_flag"} for r in
            conn.execute("SELECT * FROM imei_todo ORDER BY imei").fetchall()}
    flag_nonempty = conn.execute("SELECT COUNT(*) FROM imei_todo WHERE data_flag <> ''").fetchone()[0]
    return dict(total=total, seen_dist=seen_dist, rule_ver_dist=rule_ver_dist,
                asof_dist=asof_dist, status_dist=status_dist, remain_hash=h.hexdigest(),
                rows=rows, flag_nonempty=flag_nonempty)


def compare_rows(conn, before_rows):
    diff = []
    after_rows = {r["imei"]: {k: r[k] for k in r.keys() if k != "data_flag"} for r in
                  conn.execute("SELECT * FROM imei_todo ORDER BY imei").fetchall()}
    for imei, b in before_rows.items():
        a = after_rows.get(imei)
        if b != a:
            diff.append(imei)
    return diff[:5]


if __name__ == "__main__":
    main()
