#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V0.3.69 手动结转演练（只在生产库副本上跑，绝不碰生产）。

做什么：
1. 把生产 V0.3.68 快照复制一份到临时文件。
2. 用真实 `app.db_imei.ensure()` 建 `imei_carry_log`（老库懒建），快照改动前状态。
3. 「今天」冻到 2026-11-17（宽限后），跑真实 `carryover_rows` 四 scope 计数。
4. 用真实 `db_imei.carry_over()` 把 grace 范围整批结转（is_admin=True），
   再 `undo_carry()` 撤销一台，最后再全部撤销回原状。
5. 每步校验：`imei_todo` 全行全列哈希不变（结转不写清单表）、审计行数与动作符合预期、
   grace/carried 行集互斥且与审计一致、integrity ok。

口径：结转只写 `imei_carry_log` 审计快照；不改 `state/seen/remain_days/rule_ver`，
不删行，门店仍可补报，可撤销。脚本只打印计数，不打印完整串码清单。
"""
import hashlib
import os
import shutil
import sqlite3
import sys
from datetime import date

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = "/tmp/v69"  # 演练库含真实串码，只放本机临时目录，不进仓库
PROD_COPY = "/tmp/v69/prod_v68_2206.db"
WORK_DB = os.path.join(OUT_DIR, "rehearse_carry.db")
TODAY = date(2026, 11, 17)

sys.path.insert(0, REPO)

from app import db_imei  # noqa: E402


def snap(conn):
    """清单表全行全列哈希：结转不允许改动 imei_todo 任何一格。"""
    h = hashlib.sha256()
    rows = conn.execute("SELECT * FROM imei_todo ORDER BY imei").fetchall()
    for row in rows:
        h.update(repr(tuple(row)).encode("utf-8"))
    return {
        "total": len(rows),
        "rows_hash": h.hexdigest(),
        "seen": {
            r["seen"]: r["n"]
            for r in conn.execute("SELECT seen, COUNT(*) n FROM imei_todo GROUP BY seen")
        },
        "state": {
            r["state"]: r["n"]
            for r in conn.execute("SELECT state, COUNT(*) n FROM imei_todo GROUP BY state")
        },
        "integrity": conn.execute("PRAGMA integrity_check").fetchone()[0],
    }


def counts(conn):
    ids = [r["id"] for r in conn.execute("SELECT id FROM stores")]
    out = {}
    for scope in ("all", "lost", "grace", "carried"):
        out[scope] = db_imei.carryover_rows(conn, ids, include_unmapped=True, scope=scope)
    return out


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    assert os.path.exists(PROD_COPY), f"缺生产副本：{PROD_COPY}"
    shutil.copyfile(PROD_COPY, WORK_DB)
    conn = sqlite3.connect(WORK_DB)
    conn.row_factory = sqlite3.Row

    # 只拨「今天」，不改任何业务代码；演练完不影响 app
    db_imei.today_local = lambda: TODAY

    before = snap(conn)
    db_imei.ensure(conn)  # 老库懒建 imei_carry_log（新表，不动 imei_todo）
    c0 = counts(conn)
    print("== 结转前 ==")
    print("  today:", TODAY, "grace_active:", db_imei.grace_active(TODAY))
    print("  all/lost/grace/carried:", *(len(c0[s]) for s in ("all", "lost", "grace", "carried")))
    print("  all = lost + grace + carried + 其余:", len(c0["all"]),
          "=", len(c0["lost"]), "+", len(c0["grace"]), "+", len(c0["carried"]),
          "+", len(c0["all"]) - len(c0["lost"]) - len(c0["grace"]) - len(c0["carried"]))
    assert not set(r["imei"] for r in c0["grace"]) & set(r["imei"] for r in c0["carried"])

    # ---- 1) 整批结转 grace ----
    grace_imeis = [r["imei"] for r in c0["grace"]]
    res = db_imei.carry_over(
        conn, grace_imeis, include_unmapped=True, is_admin=True, user_id=1
    )
    conn.commit()
    c1 = counts(conn)
    print("== 整批结转 ==")
    print("  carried:", res["carried"], "skipped:", res["skipped"])
    print("  all/lost/grace/carried:", *(len(c1[s]) for s in ("all", "lost", "grace", "carried")))
    assert res["carried"] == len(grace_imeis) and res["skipped"] == 0
    assert c1["grace"] == [] and len(c1["carried"]) == len(grace_imeis)
    mid = snap(conn)
    for key in ("total", "rows_hash", "seen", "state", "integrity"):
        assert before[key] == mid[key], f"imei_todo 被改了：{key}"

    logs = conn.execute("SELECT * FROM imei_carry_log ORDER BY id").fetchall()
    assert len(logs) == len(grace_imeis)
    assert {log["action"] for log in logs} == {"结转"}
    by_imei = {r["imei"]: r for r in c0["grace"]}
    for log in logs:
        src = by_imei[log["imei"]]
        assert log["store_id"] == src["store_id"]
        assert log["remain_days"] == src["remain_days"]
        assert log["state"] == src["state"]
        assert log["rule_ver"] == src["rule_ver"]
        assert log["seen"] == src["seen"]
    print("  审计快照逐行对上源行：", len(logs), "条")

    # ---- 2) 撤销一台：回到 grace ----
    one = grace_imeis[0]
    undo = db_imei.undo_carry(
        conn, [one], include_unmapped=True, is_admin=True, user_id=1
    )
    conn.commit()
    c2 = counts(conn)
    print("== 撤销一台 ==")
    print("  undone:", undo["undone"], " grace:", len(c2["grace"]), " carried:", len(c2["carried"]))
    assert {r["imei"] for r in c2["grace"]} == {one}
    assert len(c2["carried"]) == len(grace_imeis) - 1
    assert snap(conn) == before

    # ---- 3) 全部撤销：回到演练前 ----
    undo_all = db_imei.undo_carry(
        conn, grace_imeis, include_unmapped=True, is_admin=True, user_id=1
    )
    conn.commit()
    c3 = counts(conn)
    print("== 全部撤销 ==")
    print("  undone:", undo_all["undone"], "skipped:", undo_all["skipped"])
    print("  all/lost/grace/carried:", *(len(c3[s]) for s in ("all", "lost", "grace", "carried")))
    assert undo_all["undone"] == len(grace_imeis) - 1
    assert {r["imei"] for r in c3["grace"]} == set(grace_imeis)
    assert c3["carried"] == []
    final = snap(conn)
    for key in ("total", "rows_hash", "seen", "state", "integrity"):
        assert before[key] == final[key], f"imei_todo 被改了：{key}"
    actions = [r["action"] for r in conn.execute("SELECT action FROM imei_carry_log ORDER BY id")]
    assert actions.count("结转") == len(grace_imeis) and actions.count("撤销") == len(grace_imeis)
    print("  审计累计：结转", actions.count("结转"), "条 / 撤销", actions.count("撤销"), "条（历史不删）")

    print("== 守恒 ==")
    for key in ("total", "rows_hash", "seen", "state", "integrity"):
        print(f"  {key}: {'SAME' if before[key] == final[key] else 'CHANGED'}")
    print("  PASS")
    conn.close()


if __name__ == "__main__":
    main()
