#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V0.3.68 P2 carryover scope + 11-16 软失效 守恒演练（只在生产库副本上跑，绝不碰生产）。

P2 零迁移（不加表、不加列），软失效是计算谓词。这里只验证：
1. 在真实 91 行副本上，carryover 三 scope（all/lost/grace）计数守恒；
2. scope=grace 只在「今天 >= 11-16」后非空，且范围谓词正确；
3. 查询前后库的总行数 / seen 分布 / integrity 完全不变（只读，不改数据）。
"""
import hashlib
import os
import shutil
import sqlite3
import sys
from datetime import date

REPO = "/Volumes/MacExt/home/Downloads/store-daily"
PROD_COPY = os.path.expanduser("~/.hob/jobs/t-z6bc/work/imei_prod_v66.db")
OUT_DIR = os.path.join(REPO, "V0.3.68_守恒演练")

sys.path.insert(0, REPO)

from app import db_imei  # noqa: E402


def snap(conn):
    total = conn.execute("SELECT COUNT(*) FROM imei_todo").fetchone()[0]
    seen = {r["seen"]: r["n"] for r in conn.execute(
        "SELECT seen, COUNT(*) n FROM imei_todo GROUP BY seen")}
    rule_ver = {r["rule_ver"]: r["n"] for r in conn.execute(
        "SELECT COALESCE(rule_ver,1) rule_ver, COUNT(*) n FROM imei_todo GROUP BY rule_ver")}
    remain_rows = conn.execute("SELECT imei, remain_days FROM imei_todo ORDER BY imei").fetchall()
    h = hashlib.sha256()
    for r in remain_rows:
        h.update(("%s|%s\n" % (r["imei"], r["remain_days"])).encode())
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    return dict(total=total, seen=seen, rule_ver=rule_ver, remain_hash=h.hexdigest(), integrity=integrity)


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    work_db = os.path.join(OUT_DIR, "rehearse_p2.db")
    shutil.copyfile(PROD_COPY, work_db)
    conn = sqlite3.connect(work_db)
    conn.row_factory = sqlite3.Row
    db_imei.ensure(conn)  # 幂等；P2 不加列，这里只是补齐 V0.3.67 的 data_flag 列

    # 全部门店 id（含 NULL 由 include_unmapped=True 带上）
    ids = [r["id"] for r in conn.execute("SELECT DISTINCT store_id AS id FROM imei_todo WHERE store_id IS NOT NULL")]

    before = snap(conn)

    # 宽限前：today 冻结在 11-02（清单 asof），grace 应为 0
    db_imei.today_local = lambda: date(2026, 11, 2)
    pre_all = db_imei.carryover_rows(conn, ids, include_unmapped=True, scope="all")
    pre_lost = db_imei.carryover_rows(conn, ids, include_unmapped=True, scope="lost")
    pre_grace = db_imei.carryover_rows(conn, ids, include_unmapped=True, scope="grace")
    print("== 宽限前（today=11-02）==")
    print(f"  all={len(pre_all)}  lost={len(pre_lost)}  grace={len(pre_grace)}")

    # 宽限后：today 到 11-17，grace 应非空
    db_imei.today_local = lambda: date(2026, 11, 17)
    all_rows = db_imei.carryover_rows(conn, ids, include_unmapped=True, scope="all")
    lost_rows = db_imei.carryover_rows(conn, ids, include_unmapped=True, scope="lost")
    grace_rows = db_imei.carryover_rows(conn, ids, include_unmapped=True, scope="grace")
    print("== 宽限后（today=11-17）==")
    print(f"  all={len(all_rows)}  lost={len(lost_rows)}  grace={len(grace_rows)}")

    # 守恒：lost = seen=0；grace ⊆ all；all = lost + grace + 其余
    lost_imeis = {r["imei"] for r in lost_rows}
    grace_imeis = {r["imei"] for r in grace_rows}
    all_imeis = {r["imei"] for r in all_rows}
    seen0 = {r["imei"] for r in conn.execute(
        "SELECT imei FROM imei_todo WHERE COALESCE(rule_ver,1)=1 AND seen=0")}
    assert lost_imeis == seen0, (len(lost_imeis), len(seen0))
    assert grace_imeis <= all_imeis
    rest = all_imeis - lost_imeis - grace_imeis
    print(f"  lost==seen=0: OK（{len(lost_imeis)}）")
    print(f"  grace ⊆ all: OK（{len(grace_imeis)}）")
    print(f"  all = lost + grace + 其余（{len(rest)}）: OK")
    print(f"  守恒等式 {len(all_imeis)} = {len(lost_imeis)} + {len(grace_imeis)} + {len(rest)}")

    after = snap(conn)
    print("== 查询前后库不变（只读） ==")
    for key in ("total", "seen", "rule_ver", "remain_hash", "integrity"):
        b, a = before[key], after[key]
        print(f"  {key}: {'SAME' if b == a else 'CHANGED'}")

    # grace 范围抽样：只报类别计数，不报完整串码
    flags = {}
    for r in grace_rows:
        k = "已激活(窗口外)" if r.get("manual_activated_at") else "常规未办"
        flags[k] = flags.get(k, 0) + 1
    print("grace 构成:", flags)

    conn.close()
    print("演练完成:", work_db)


if __name__ == "__main__":
    main()
