#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V0.3.70（P3 一期：待建店池子跨店代办）演练——只在生产库**副本**上跑，生产零写入。

用法：
    cd /Volumes/MacExt/home/Downloads/store-daily
    cp <生产快照> /tmp/v70/prod_v69.db
    .venv/bin/python V0.3.70_池子演练/rehearse_pool.py /tmp/v70/prod_v69.db \
        ~/.hob/jobs/t-ftn3/work/run20261108/参考_7天内到期_待建店_未导入_20261108.csv

校验顺序：
1. 导入前：建 imei_pool_lock（懒建）+ 旧 91 行全列哈希基线 + summary 基线；
2. 导入 22 行（mark_seen=False, rule_ver=2）→ 旧行哈希变化数必须 0；
3. 池子行数 = `seen=1 AND status='已售' AND store_id IS NULL AND 未办`（无日期门）；
   池子里 remain_eff<0 的行数也要 >0，且**照样能提交**（数据层无门）；
4. 页面层（真实 Flask + session 直填）：/imei/pool?tab=unmapped 行数=SQL、
   /imei 页 KPI 计数、代办 POST → 锁 +1 / 自报 +1 / imei_todo.store_id 仍 NULL；
5. 冲突：第二家店抢同一台 → ValueError（带店简称 + 时间，不回显报告内容）；
6. 释放锁（仅 admin）→ 可再抢，历史行不删；CSV 导出多「原售出店 / 是否本店代办」；
7. 断言全程 `imei_todo` 全行全列哈希只在导入那一步增加行、旧行 0 变化。
"""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from datetime import date

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

if len(sys.argv) < 3:
    print(__doc__)
    sys.exit(2)

PROD_COPY = sys.argv[1]
CSV_PATH = os.path.expanduser(sys.argv[2])
ASOF = sys.argv[3] if len(sys.argv) > 3 else "2026-11-09"
WORK_DIR = "/tmp/v70"
WORK_DB = os.path.join(WORK_DIR, "rehearse_pool.db")
os.makedirs(WORK_DIR, exist_ok=True)
shutil.copyfile(PROD_COPY, WORK_DB)
os.environ["STORE_DAILY_DB"] = WORK_DB
os.environ["STORE_DAILY_DATA"] = WORK_DIR
os.environ["STORE_DAILY_TESTING"] = "1"
os.environ.setdefault("STORE_DAILY_SECRET", "rehearsal-" + "z" * 48)
os.environ["STORE_DAILY_SUPPRESS_INSECURE_WARNING"] = "1"

from app import db_imei  # noqa: E402
from app.web import create_app  # noqa: E402

db_imei.today_local = lambda: date(2026, 11, 10)

conn = sqlite3.connect(WORK_DB)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA foreign_keys=ON")
COLS = [r[1] for r in conn.execute("PRAGMA table_info(imei_todo)")]

fail = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        fail.append(name)


def snap():
    return {
        r["imei"]: hashlib.sha256(
            json.dumps([r[c] for c in COLS], ensure_ascii=False, default=str).encode()
        ).hexdigest()
        for r in conn.execute("SELECT * FROM imei_todo")
    }


def todo_total():
    return conn.execute("SELECT COUNT(*) FROM imei_todo").fetchone()[0]


# ---- 1) 懒建 + 基线 -----------------------------------------------------------
db_imei.ensure(conn)
conn.commit()
objs = sorted(
    r[0]
    for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE name IN "
        "('imei_pool_lock','uniq_imei_pool_lock_open','idx_imei_pool_lock_store')"
    )
)
check("懒建 imei_pool_lock + 2 索引（老库不漏建）", len(objs) == 3, str(objs))
check("锁表初始 0 行", conn.execute("SELECT COUNT(*) FROM imei_pool_lock").fetchone()[0] == 0)

n0 = todo_total()
before = snap()
ids = [r["id"] for r in conn.execute("SELECT id FROM stores WHERE city='南通市' AND active=1")]
s0 = db_imei.summary(conn, ids)
print("summary 前:", {k: s0[k] for k in ("open", "overdue", "unmapped", "pool_unmapped", "pool", "claimed")})
check("导入前 unmapped=0（生产 14 台待建店被挡在库外）", s0["unmapped"] == 0)
check("pool 与 pool_unmapped 未混（库存池仍 0）", s0["pool"] == 0 and s0["pool_unmapped"] == 0)

# ---- 2) 导入 22 行 ------------------------------------------------------------
data = open(CSV_PATH, "rb").read()
res = db_imei.import_rows(conn, data, asof=ASOF, mark_seen=False, rule_ver=2)
conn.commit()
after = snap()
changed = sum(1 for i in before if before[i] != after.get(i))
added = len([i for i in after if i not in before])
print(f"导入: 读 {res['rows']} 行 入库 {res['written']} 台 mode={res['mode']} "
      f"未匹配店 {len(res['unmatched'])} 家")
check("旧行全列哈希 0 变化", changed == 0, f"changed={changed}")
check("新增行数 = 导入台数", added == res["written"] == 22, f"added={added} written={res['written']}")
check("总行数 = 前 + 新增", todo_total() == n0 + added)

seen0 = conn.execute("SELECT COUNT(*) FROM imei_todo WHERE seen=0").fetchone()[0]
check("seen=0 不变（13）", seen0 == 13, f"seen0={seen0}")

# ---- 3) 池子口径（无日期门） ---------------------------------------------------
pool_sql = conn.execute(
    """
    WITH latest_r AS (
      SELECT imei, action FROM imei_reports
      WHERE id IN (SELECT MAX(id) FROM imei_reports GROUP BY imei)
    )
    SELECT COUNT(*) FROM imei_todo t
    LEFT JOIN latest_r r ON r.imei = t.imei
    WHERE t.seen=1 AND t.status='已售' AND t.store_id IS NULL
      AND t.state NOT IN ('已办','已退货')
      AND COALESCE(r.action,'') NOT IN ('已办','已退货')
    """
).fetchone()[0]
rows = db_imei.pool_rows(conn, source="unmapped")
s1 = db_imei.summary(conn, ids)
print("summary 后:", {k: s1[k] for k in ("open", "overdue", "unmapped", "pool_unmapped", "pool", "claimed")})
check("SQL 池行数 = 22", pool_sql == 22, f"sql={pool_sql}")
check("pool_rows(unmapped) 行数 = SQL", len(rows) == pool_sql, f"{len(rows)}")
check("summary.unmapped == pool_unmapped == 22",
      s1["unmapped"] == s1["pool_unmapped"] == 22, f"{s1['unmapped']}/{s1['pool_unmapped']}")
check("open 不变（待建店不进 open）", s1["open"] == s0["open"], f"{s1['open']}")
check("overdue 不变（NULL 行不计 summary.overdue）", s1["overdue"] == s0["overdue"], f"{s1['overdue']}")
overdue_rows = [r for r in rows if r["remain_eff"] < 0]
check("池子里有超期行且照常列出（no date gate）", len(overdue_rows) > 0, f"{len(overdue_rows)} 台 remain<0")
check("超期行不因超期被过滤：池行 = 22 含超期", len(rows) == 22)
groups = db_imei.pool_summary(conn, source="unmapped")
check("按 dispatch_store 分组（非空店数 > 1）", len(groups) > 1, f"{len(groups)} 组")
check("分组台数合计 = 池行数", sum(g["n"] for g in groups) == len(rows),
      f"{sum(g['n'] for g in groups)}")

# 未映射行 sold_day 不能空（源 CSV 列名要对得上）
bad = conn.execute(
    "SELECT COUNT(*) FROM imei_todo WHERE store_id IS NULL AND seen=1 AND (sold_day IS NULL OR sold_day='')"
).fetchone()[0]
check("待建店行 sold_day 全有值", bad == 0, f"空 sold_day={bad}")

flagged = [r for r in rows if r.get("data_flag")]
check("带数据标记的行仍在池子里（只展示不筛选）", len(flagged) > 0, f"{len(flagged)} 台带标记")

# ---- 4) 页面层 ----------------------------------------------------------------
app = create_app(testing=True)
client = app.test_client()
admin = conn.execute("SELECT * FROM users WHERE role='admin' AND active=1").fetchone()
with client.session_transaction() as sess:
    sess["user_id"] = int(admin["id"])
    sess["session_epoch"] = int(admin["session_epoch"] or 0)


def page_imeis(html):
    return re.findall(r'<td class="num">(\d{15})</td>', html)


# 池子页默认是全池分组视图（只列店名 + 台数），逐行清单要点进某一家店看
html_all = client.get("/imei/pool?tab=unmapped").get_data(as_text=True)
m_total = re.search(r"共\s*(\d+)\s*台", html_all)
check("池子页页头台数 = SQL 池行数", bool(m_total) and int(m_total.group(1)) == pool_sql,
      m_total.group(0) if m_total else "无")
check("池子页有「已过 7 天窗口」提示（只提示不拦）", "已过 7 天窗口" in html_all)
check("池子页小字「照常能办」", "照常能办" in html_all)

store_name = rows[0]["dispatch_store"]
html = client.get("/imei/pool", query_string={"tab": "unmapped", "store": store_name}).get_data(as_text=True)
listed = set(page_imeis(html))
expect = {r["imei"] for r in rows if r["dispatch_store"] == store_name}
check(f"逐店视图列出串码 = 该店池行（{store_name}）", listed == expect, f"page={len(listed)} sql={len(expect)}")
check("行上「照常可以办」小字", "照常可以办" in html)
check("提交按钮可用（不 disabled）", '<button type="submit">提交</button>' in html)
check("超期行带「已过 7 天窗口」chip", "已过 7 天窗口" in html and any(
    r["dispatch_store"] == store_name and r["remain_eff"] < 0 for r in rows))

flag_store = flagged[0]["dispatch_store"]
html_flag = client.get(
    "/imei/pool", query_string={"tab": "unmapped", "store": flag_store}
).get_data(as_text=True)
check(f"逐店视图出现数据标记 chip（{flag_store}）",
      flagged[0]["data_flag"] in html_flag)

stock = client.get("/imei/pool").get_data(as_text=True)
stock_imeis = set(page_imeis(stock))
check("默认 tab 仍是库存池，不混池子行", not (stock_imeis & {r["imei"] for r in rows}),
      f"重叠={len(stock_imeis & {r['imei'] for r in rows})}")

page = client.get("/imei").get_data(as_text=True)
m = re.search(r"待建店待办\s*(\d+)", page)
print("页头「待建店待办」抓到:", m.group(0) if m else "无")
check("/imei 页头出现「待建店待办 22 台」", bool(m) and int(m.group(1)) == pool_sql)

# ---- 5) 代办一票（走真实路由） -------------------------------------------------
target = rows[0]
claim_store = conn.execute(
    "SELECT id, short_name, name FROM stores WHERE city='南通市' AND active=1 ORDER BY id LIMIT 1"
).fetchone()
filler = conn.execute(
    "SELECT * FROM users WHERE role='filler' AND active=1 ORDER BY id LIMIT 1"
).fetchone()
with client.session_transaction() as sess:
    sess["user_id"] = int(filler["id"])
    sess["session_epoch"] = int(filler["session_epoch"] or 0)
# filler 绑定的店
bound = conn.execute(
    "SELECT s.id, s.short_name FROM user_stores us JOIN stores s ON s.id=us.store_id WHERE us.user_id=? LIMIT 1",
    (filler["id"],),
).fetchone()
if bound is None:
    bound = claim_store
resp = client.post(
    "/imei/report",
    data={
        "imei": target["imei"],
        "action": "已办",
        "biz_type": "直降合约",
        "target_store_id": str(bound["id"]),
    },
    follow_redirects=True,
)
print("代办 POST:", resp.status_code, "命中本店代办提示:", "本店代办" in resp.get_data(as_text=True))
check("代办 POST 200 且页面提示「本店代办」", resp.status_code == 200 and "本店代办" in resp.get_data(as_text=True))

lock = conn.execute("SELECT * FROM imei_pool_lock WHERE imei=?", (target["imei"],)).fetchone()
check("锁表 1 行，claim_store_id = 代办店", lock is not None and lock["claim_store_id"] == bound["id"])
check("锁行 report_id 已回填", lock is not None and lock["report_id"] is not None)
rep = conn.execute(
    "SELECT store_id, action, biz_type FROM imei_reports WHERE id=?", (lock["report_id"],)
).fetchone() if lock and lock["report_id"] else None
check("自报门店 = 代办店", rep is not None and rep["store_id"] == bound["id"])
still_null = conn.execute(
    "SELECT store_id FROM imei_todo WHERE imei=?", (target["imei"],)
).fetchone()["store_id"]
check("imei_todo.store_id 仍 NULL（不写回，防被下份清单覆盖）", still_null is None)
s2 = db_imei.summary(conn, ids)
check("池子 -1（已办移出池）", s2["pool_unmapped"] == pool_sql - 1, f"{s2['pool_unmapped']}")
check("summary.claimed = 1（代办单独计，不改 reported 口径）",
      s2["claimed"] == 1 and s2["reported"] == s0["reported"], f"claimed={s2['claimed']}")

claims = db_imei.pool_claims(conn, [bound["id"]])
check("pool_claims 能看到本店代办的这台", len(claims) == 1 and claims[0]["imei"] == target["imei"])
page2 = client.get("/imei").get_data(as_text=True)
check("/imei 页出现「本店代办（其他店售出）」区", "本店代办（其他店售出）" in page2)

# ---- 6) 冲突 / 释放 -----------------------------------------------------------
other = conn.execute(
    "SELECT id, short_name FROM stores WHERE city='南通市' AND active=1 AND id<>? ORDER BY id LIMIT 1",
    (bound["id"],),
).fetchone()
try:
    db_imei.claim_pool_row(conn, imei="860670083342393", claim_store_id=other["id"])
    db_imei.claim_pool_row(conn, imei=target["imei"], claim_store_id=other["id"])
    conflict = ""
except ValueError as exc:
    conflict = str(exc)
conn.rollback()
print("冲突提示:", conflict)
check("别店再抢 → ValueError", bool(conflict))
check("提示里有代办店简称（不回显全名）",
      bool(conflict) and (bound["short_name"] or "") in conflict and (bound["short_name"] or "") != "")
check("提示里没有对方报告内容（无 biz_type）", "直降合约" not in conflict)

conn.execute("UPDATE imei_pool_lock SET released_at=NULL WHERE imei=?", (target["imei"],))
conn.commit()
try:
    db_imei.release_pool_lock(conn, imei=target["imei"], is_admin=False)
    forbidden = False
except PermissionError:
    forbidden = True
conn.rollback()
check("非 admin 释放锁被拒", forbidden)
db_imei.release_pool_lock(conn, imei=target["imei"], is_admin=True, user_id=int(admin["id"]))
conn.commit()
n_lock1 = conn.execute("SELECT COUNT(*) FROM imei_pool_lock WHERE imei=?", (target["imei"],)).fetchone()[0]
check("释放不删行（仍 1 行 + released_at）", n_lock1 == 1)

# ---- 7) CSV 导出（admin 才有权限） --------------------------------------------
with client.session_transaction() as sess:
    sess["user_id"] = int(admin["id"])
    sess["session_epoch"] = int(admin["session_epoch"] or 0)
resp_csv = client.get("/imei/export")
check("/imei/export 200", resp_csv.status_code == 200, str(resp_csv.status_code))
csv_body = resp_csv.get_data().decode("utf-8-sig")
head = csv_body.splitlines()[0]
check("自报导出多「原售出店 / 是否本店代办」", head.endswith("原售出店,是否本店代办"), head)
check("导出首行含 BOM 处理正确（去 BOM 后解析）", head.startswith("imei"))

# ---- 8) 收尾：旧行没被别的路径改动 ---------------------------------------------
final = snap()
changed_final = sum(1 for i in before if before[i] != final.get(i))
check("全程结束后旧 91 行全列哈希仍 0 变化", changed_final == 0, f"changed={changed_final}")

conn.close()
print()
print("FAIL 条数:", len(fail))
sys.exit(1 if fail else 0)
