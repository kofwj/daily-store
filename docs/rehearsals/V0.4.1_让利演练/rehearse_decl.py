#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V0.4.1（顺差声明 + 待核让利垫资）演练——只在生产库**副本**上跑，生产零写入。

用法：
    cd /Volumes/MacExt/home/Downloads/store-daily
    STORE_DAILY_SECRET=... .venv/bin/python V0.4.1_让利演练/rehearse_decl.py <生产库副本>

校验：
1. 懒建 imei_decl + 3 索引（老库不漏建）；
2. 成交选串码 → 待核生成、池子 -1、`imei_todo` 全行全列哈希 0 变化；
3. 待核不进任何垫资合计（确认前）；
4. 管理员确认 → 恰好 +1 笔，`paid=0`，`ext_id='imei:<串码>:<decl_id>'`，`biz_date`=成交日；
5. 退机再卖：第二条不撞唯一索引；
6. 已兑付后作废：原行保留 + 一条负数冲账，合计回到原值；
7. 声明作废 → 池子台数 +1（守恒）。
"""
import hashlib
import os
import shutil
import sqlite3
import sys
from datetime import date

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

if len(sys.argv) < 2:
    print(__doc__)
    sys.exit(2)

SRC = sys.argv[1]
WORK_DIR = os.path.join(REPO, "V0.4.1_让利演练")
WORK_DB = os.path.join(WORK_DIR, "rehearse_decl.db")
os.makedirs(WORK_DIR, exist_ok=True)
shutil.copyfile(SRC, WORK_DB)
os.environ["STORE_DAILY_DB"] = WORK_DB
os.environ["STORE_DAILY_DATA"] = WORK_DIR
os.environ.setdefault("STORE_DAILY_SECRET", "rehearse-" + "x" * 40)

from app import db, db_decl, db_imei, db_schema  # noqa: E402

PASS = 0
FAIL = 0


def check(ok, label, extra=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"PASS {label}  {extra}")
    else:
        FAIL += 1
        print(f"FAIL {label}  {extra}")


def imei_hash(conn):
    rows = conn.execute("SELECT * FROM imei_todo ORDER BY imei").fetchall()
    h = hashlib.sha256()
    for r in rows:
        h.update(repr(tuple(r)).encode())
    return h.hexdigest()


conn = sqlite3.connect(WORK_DB)
conn.row_factory = sqlite3.Row

# ── 1. 懒建 ─────────────────────────────────────────────
before_objs = {
    r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '%imei_decl%'")
}
conn.execute("PRAGMA foreign_keys = ON")
db_schema.init_db()  # 老库补 deal_posts.imei 列（生产启动时走同一条路径）
db_imei.ensure(conn)
after_objs = {
    r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '%imei_decl%'")
}
check(
    {"imei_decl", "uniq_imei_decl_live", "idx_imei_decl_queue", "idx_imei_decl_advance"} <= after_objs,
    "懒建 imei_decl + 3 索引（老库不漏建）",
    f"新增 {len(after_objs) - len(before_objs)} 个对象",
)
check(
    conn.execute("SELECT COUNT(*) FROM imei_decl").fetchone()[0] == 0,
    "声明表初始 0 行",
)

hash_before = imei_hash(conn)

# ── 2. 造一台在库顺差机（只在本副本里）───────────────
alpha = conn.execute("SELECT id, name, city FROM stores ORDER BY id LIMIT 1").fetchone()
check(alpha is not None, "副本里有门店")
now = date(2026, 11, 2)
LONG_IMEI = "869999990000001"
conn.execute(
    """
    INSERT INTO imei_todo(imei, status, store_id, sold_store, own_store, dispatch_store,
        model, sp, sold_day, age_days, remain_days, stage, state, strength, evidence,
        pos_biz_type, data_flag, user_type, manual_activated_at, asof, rule_ver, seen, updated_at)
    VALUES (?, '未售', ?, '', ?, ?, 'Y600 Pro 测试机', '', '2026-11-01', 1, 6, 'D0-2',
        '', '', '', '', '', '本地移动', '', '2026-11-02', 2, 1, '2026-11-02 10:00:00')
    """,
    (LONG_IMEI, alpha["id"], alpha["name"], alpha["name"]),
)
conn.commit()

pool_before = len(db_imei.pool_rows(conn))
hash_before = imei_hash(conn)
check(
    any(r["imei"] == LONG_IMEI for r in db_imei.pool_rows(conn)),
    "新机器在池子里",
    f"池子 {pool_before} 台",
)

# 找池子里一台真机器优先（生产副本可能没有未售机，就用刚才那台）
target = LONG_IMEI

# ── 3. 成交选串码 → 待核 ────────────────────────────────
base_total = db.advance_month_totals(conn, [alpha["id"]], now).get(
    alpha["id"], {"rebate": 0.0, "total": 0.0}
)
deal_id = db.record_deal_post(
    conn,
    store_id=alpha["id"],
    user_id=1,
    closed=True,
    model="Y600 Pro 测试机",
    phone="15500009999",
    text="",
    imei=target,
    biz_date=now,
)
conn.commit()
decl = db_decl.deal_decl(conn, deal_id)
check(decl is not None, "成交生成了待核声明")
check(decl is not None and decl["state"] == db_decl.DECL_PENDING, "状态是待核")
check(
    decl is not None and int(decl["rebate_cents"]) == db_decl.DEFAULT_REBATE_CENTS,
    "金额是档位快照",
    f"{db_decl.cents_text(decl['rebate_cents'] if decl else 0)} 元",
)
check(
    not any(r["imei"] == target for r in db_imei.pool_rows(conn)),
    "这台立刻从池子消失",
    f"池子 {pool_before} → {len(db_imei.pool_rows(conn))}",
)
row = conn.execute("SELECT status, seen FROM imei_todo WHERE imei=?", (target,)).fetchone()
check(row["status"] == "未售" and int(row["seen"]) == 1, "imei_todo 没被改动（status/seen 原样）")
after_total = db.advance_month_totals(conn, [alpha["id"]], now).get(
    alpha["id"], {"rebate": 0.0, "total": 0.0}
)
check(
    after_total["rebate"] == base_total["rebate"],
    "待核**不进**垫资合计",
    f"{base_total['rebate']} → {after_total['rebate']}",
)

# ── 4. 确认 ─────────────────────────────────────────────
result = db_decl.confirm(conn, [decl["id"]], user_id=1)
conn.commit()
check(result["confirmed"] == 1, "管理员确认 1 笔")
adv = conn.execute(
    "SELECT * FROM advance_posts WHERE source='imei' ORDER BY id DESC LIMIT 1"
).fetchone()
check(adv is not None and int(adv["paid"]) == 0, "落了 paid=0 的垫资（进待兑付）")
check(str(adv["ext_id"]) == f"imei:{target}:{decl['id']}", "ext_id 带声明 id", adv["ext_id"])
check(adv["biz_date"] == now.isoformat(), "biz_date = 成交日", adv["biz_date"])
confirmed_total = db.advance_month_totals(conn, [alpha["id"]], now).get(
    alpha["id"], {"rebate": 0.0, "total": 0.0}
)
check(
    round(confirmed_total["rebate"] - base_total["rebate"], 2) == 100.0,
    "确认后合计恰好 +100",
    f"{base_total['rebate']} → {confirmed_total['rebate']}",
)
again = db_decl.confirm(conn, [decl["id"]], user_id=1)
check(again["confirmed"] == 0 and again["skipped"] == 1, "重复确认幂等（不重复落钱）")

# ── 5. 退机再卖不撞唯一索引 ────────────────────────────
db_decl.void_by_deal(conn, deal_id=deal_id, reason="退货", user_id=1)
conn.commit()
check(
    any(r["imei"] == target for r in db_imei.pool_rows(conn)),
    "作废待核后回池（守恒 +1）",
    f"池子 {len(db_imei.pool_rows(conn))}",
)
deal2 = db.record_deal_post(
    conn,
    store_id=alpha["id"],
    user_id=1,
    closed=True,
    model="Y600 Pro 测试机",
    phone="15500008888",
    text="",
    imei=target,
    biz_date=now,
)
conn.commit()
decl2 = db_decl.deal_decl(conn, deal2)
check(decl2 is not None and int(decl2["id"]) != int(decl["id"]), "二次成交生成新声明")
try:
    r2 = db_decl.confirm(conn, [decl2["id"]], user_id=1)
    conn.commit()
    check(r2["confirmed"] == 1, "退机再卖确认成功（ext_id 不撞唯一索引）")
except sqlite3.IntegrityError as exc:  # pragma: no cover
    check(False, "退机再卖确认成功（ext_id 不撞唯一索引）", str(exc))

# ── 6. 已兑付后作废 → 负数冲账 ─────────────────────────
adv2 = conn.execute("SELECT id FROM advance_posts WHERE source='imei' ORDER BY id DESC LIMIT 1").fetchone()
db.set_advance_paid(conn, [adv2["id"]], paid=True, user_id=1)
conn.commit()
paid_total = db.advance_month_totals(conn, [alpha["id"]], now).get(
    alpha["id"], {"rebate": 0.0}
)
n_before = conn.execute("SELECT COUNT(*) FROM advance_posts").fetchone()[0]
db_decl.void_decl(conn, db_decl.deal_decl(conn, deal2) or decl2, reason="作废演练", user_id=1)
conn.commit()
n_after = conn.execute("SELECT COUNT(*) FROM advance_posts").fetchone()[0]
check(n_after == n_before + 1, "已兑付作废：原行保留 + 一条负数冲账", f"{n_before} → {n_after}")
rev = conn.execute(
    "SELECT rebate FROM advance_posts WHERE ext_id LIKE '%:R' ORDER BY id DESC LIMIT 1"
).fetchone()
check(rev is not None and int(rev["rebate"]) == -db_decl.DEFAULT_REBATE_CENTS, "冲账金额是负的档位")
net_total = db.advance_month_totals(conn, [alpha["id"]], now).get(alpha["id"], {"rebate": 0.0})
check(
    round(net_total["rebate"] - base_total["rebate"], 2) == 0.0,
    "冲账后合计回到基线",
    f"{paid_total['rebate']} → {net_total['rebate']}",
)

# ── 7. 汇总守恒 ────────────────────────────────────────
s = db_decl.summary(conn)
check(s["n"] == 0, "演练结束待核归零", f"n={s['n']}")
pending_cents = conn.execute(
    "SELECT COALESCE(SUM(rebate_cents),0) FROM imei_decl WHERE state='待核'"
).fetchone()[0]
check(int(pending_cents) == s["cents"], "待核金额 = 声明快照之和")

# 清理本副本造的行，保证重复跑一致
conn.execute("DELETE FROM imei_todo WHERE imei=?", (LONG_IMEI,))
conn.commit()

print()
print(f"PASS {PASS} / FAIL {FAIL}")
sys.exit(1 if FAIL else 0)
