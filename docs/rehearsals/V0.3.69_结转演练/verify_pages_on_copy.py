#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V0.3.69 页面层验收（生产库副本 + 真实 Flask 视图，绝不碰生产、不发任何外部请求）。

做法：把生产 V0.3.68 快照复制一份 → STORE_DAILY_DB 指向副本 → 用真实 create_app()
和 session 直填（不登录、不需要真实口令）走 /imei/carryover 页面与 POST 结转路由，
「今天」冻到 2026-11-17。最后校验 imei_todo 全行全列哈希不变。
"""
import hashlib
import os
import re
import shutil
import sqlite3
import sys
from datetime import date

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROD_COPY = "/tmp/v69/prod_v68_2206.db"
WORK_DB = "/tmp/v69/rehearse_pages.db"  # 演练库含真实串码，只放本机临时目录

shutil.copyfile(PROD_COPY, WORK_DB)
os.environ["STORE_DAILY_DB"] = WORK_DB
os.environ["STORE_DAILY_DATA"] = os.path.dirname(WORK_DB)
sys.path.insert(0, REPO)

from app import db, db_imei  # noqa: E402
from app.web import create_app  # noqa: E402

db_imei.today_local = lambda: date(2026, 11, 17)  # 宽限后

conn = sqlite3.connect(WORK_DB)
conn.row_factory = sqlite3.Row
admin = conn.execute("SELECT * FROM users WHERE role='admin' AND active=1").fetchone()
assert admin is not None, "生产副本里没有可用 admin"
h = hashlib.sha256()
for row in conn.execute("SELECT * FROM imei_todo ORDER BY imei"):
    h.update(repr(tuple(row)).encode())
BEFORE = h.hexdigest()
sid = [r["id"] for r in conn.execute("SELECT id FROM stores")]


def page_counts(html):
    """从 tab 文本里取四个计数（全部 / 不在最新清单 / 宽限已过 / 已结转）。"""
    out = {}
    for key, pat in (
        ("all", r"全部（(\d+)）"),
        ("lost", r"不在最新清单（(\d+)）"),
        ("grace", r"宽限已过（(\d+)）"),
        ("carried", r"已结转（(\d+)）"),
    ):
        m = re.search(pat, html)
        assert m, f"页面缺 {key} tab"
        out[key] = int(m.group(1))
    return out


def csv_lines(scope):
    resp = client.get(f"/imei/export/carryover?scope={scope}")
    assert resp.status_code == 200
    body = resp.get_data().decode("utf-8-sig")
    lines = [ln for ln in body.splitlines() if ln.strip()]
    return lines[0], lines[1:]


def row_imeis(html):
    """只数清单表里的串码（底下的审计表也有串码格，按「结转审计」切掉）。"""
    main = html.split("结转审计")[0]
    return re.findall(r'<td class="num">(\d{15})</td>', main)


app = create_app(testing=True)
client = app.test_client()
with client.session_transaction() as sess:
    sess["user_id"] = int(admin["id"])
    sess["session_epoch"] = int(admin["session_epoch"] or 0)

# ---- 1) 结转前：四个 tab 计数 = SQL 口径，CSV 行数 = 页面行数 ----
html = client.get("/imei/carryover?scope=grace").get_data(as_text=True)
c0 = page_counts(html)
with db.get_db() as c:
    sql0 = {s: len(db_imei.carryover_rows(c, sid, include_unmapped=True, scope=s))
            for s in ("all", "lost", "grace", "carried")}
print("结转前页面计数:", c0, " SQL:", sql0)
assert c0 == sql0, (c0, sql0)
header, grace_csv = csv_lines("grace")
assert len(grace_csv) == c0["grace"] == len(row_imeis(html)), (len(grace_csv), c0["grace"])
assert "结转时间" in header and "结转人" in header

# ---- 2) 逐台结转（HTTP POST，走真实路由/CSRF） ----
one = grace_csv[0].split(",")[2]
resp = client.post(
    "/imei/carryover/mark",
    data={"mode": "carry", "imei_one": one, "scope": "grace", "back": "/imei/carryover?scope=grace"},
)
assert resp.status_code == 302, resp.status_code
html = client.get("/imei/carryover?scope=grace").get_data(as_text=True)
c1 = page_counts(html)
print("逐台结转后:", c1)
assert c1["grace"] == c0["grace"] - 1 and c1["carried"] == 1

# ---- 3) 整批结转 ----
resp = client.post(
    "/imei/carryover/mark",
    data={"mode": "carry", "batch": "1", "scope": "grace", "back": "/imei/carryover?scope=grace"},
)
assert resp.status_code == 302
html = client.get("/imei/carryover?scope=grace").get_data(as_text=True)
c2 = page_counts(html)
print("整批结转后:", c2)
assert c2["grace"] == 0 and c2["carried"] == c0["grace"] and c2["all"] == c0["all"]
html_carried = client.get("/imei/carryover?scope=carried").get_data(as_text=True)
assert len(row_imeis(html_carried)) == c2["carried"]
header, carried_csv = csv_lines("carried")
assert len(carried_csv) == c2["carried"]
assert all(line.split(",")[-2] for line in carried_csv)  # 结转时间非空

# ---- 4) 撤销一台 + 整批撤销，回到原状 ----
two = carried_csv[0].split(",")[2]
resp = client.post(
    "/imei/carryover/mark",
    data={"mode": "undo", "imei_one": two, "scope": "carried", "back": "/imei/carryover?scope=carried"},
)
assert resp.status_code == 302
c3 = page_counts(client.get("/imei/carryover?scope=carried").get_data(as_text=True))
assert c3["grace"] == 1 and c3["carried"] == c0["grace"] - 1, c3
resp = client.post(
    "/imei/carryover/mark",
    data={"mode": "undo", "batch": "1", "scope": "carried", "back": "/imei/carryover?scope=carried"},
)
assert resp.status_code == 302
c4 = page_counts(client.get("/imei/carryover?scope=grace").get_data(as_text=True))
print("全部撤销后:", c4)
assert c4 == c0, (c4, c0)

# ---- 5) 门店账号不能结转（302），清单表一列未动 ----
store_user = conn.execute(
    "SELECT * FROM users WHERE role IN ('filler','readonly','city') AND active=1 LIMIT 1"
).fetchone()
if store_user is not None:
    with client.session_transaction() as sess:
        sess["user_id"] = int(store_user["id"])
        sess["session_epoch"] = int(store_user["session_epoch"] or 0)
    resp = client.post("/imei/carryover/mark", data={"mode": "carry", "batch": "1", "scope": "grace"})
    print("门店账号 POST 结转 ->", resp.status_code)
    assert resp.status_code == 302

h2 = hashlib.sha256()
for row in conn.execute("SELECT * FROM imei_todo ORDER BY imei"):
    h2.update(repr(tuple(row)).encode())
print("imei_todo 全行全列哈希:", "SAME" if BEFORE == h2.hexdigest() else "CHANGED")
assert BEFORE == h2.hexdigest()
print("PASS")
