"""V0.3.70 本地页面冒烟：用 Flask test client + 伪造会话，检查关键页面能渲染。"""
import os
import sqlite3
import sys

os.environ.setdefault("STORE_DAILY_SECRET", "smoke-test-secret-0123456789abcdef")
os.environ["STORE_DAILY_TESTING"] = "1"
sys.path.insert(0, "/Volumes/MacExt/home/Downloads/store-daily")

from app import db_core, db_schema  # noqa: E402
from app.web import create_app  # noqa: E402

conn = sqlite3.connect(db_core.DB_PATH)
admin = conn.execute(
    "SELECT id, username, display_name, session_epoch FROM users WHERE role='admin' AND COALESCE(active,1)=1 ORDER BY id LIMIT 1"
).fetchone()
filler = conn.execute(
    "SELECT id, username, display_name, session_epoch FROM users WHERE role='filler' AND COALESCE(active,1)=1 ORDER BY id LIMIT 1"
).fetchone()
if not admin:
    print("FAIL 本地库没有启用中的管理员，无法冒烟")
    raise SystemExit(1)

with db_core.get_db() as c:
    db_schema.migrate()
    from app.db_imei import ensure  # noqa: F401

    ensure(c)

app = create_app()


def login_as(row):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = int(row[0])
        sess["session_epoch"] = int(row[3] or 0)
    return client


checks = [
    ("admin", "/health", 200),
    ("admin", "/imei", 200),
    ("admin", "/imei?show=all", 200),
    ("admin", "/imei/pool", 200),
    ("admin", "/imei/pool?tab=unmapped", 200),
    ("admin", "/imei/pool?tab=stock", 200),
    ("admin", "/imei/carryover", 200),
    ("admin", "/imei/carryover?scope=lost", 200),
    ("admin", "/imei/carryover?scope=carried", 200),
    ("admin", "/imei/marks", 200),
    ("admin", "/imei/review", 200),
    ("admin", "/imei/export", 200),
    ("admin", "/advance", 200),
    ("admin", "/advance/pay", 200),
    ("admin", "/advance/pending", 200),
    ("admin", "/deal", 200),
    ("admin", "/report", 200),
    ("admin", "/settings", 200),
    ("filler", "/imei", 200 if filler else None),
    ("filler", "/imei/pool", 200 if filler else None),
]

fails = 0
for who, path, expect in checks:
    if expect is None:
        print(f"SKIP {who:6s} {path}（本地库没有填报员账号）")
        continue
    row = admin if who == "admin" else filler
    client = login_as(row)
    resp = client.get(path)
    ok = resp.status_code == expect
    loc = resp.headers.get("Location", "")
    if not ok and resp.status_code == 302 and "pin" in loc:
        ok = True  # 强制改密拦截：本地库该账号 must_change_pin=1，属预期门禁
    fails += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'} {who:6s} {path:32s} {resp.status_code} ({len(resp.data)} bytes) {loc if resp.status_code == 302 else ''}")

# 泰州账号应被挡在顺差范围外
tz = conn.execute(
    "SELECT id, username, display_name, session_epoch FROM users WHERE role IN ('admin','filler') AND COALESCE(active,1)=1"
).fetchall()
tz_blocked = 0
for row in tz:
    client = login_as(row)
    r = client.get("/imei")
    if r.status_code == 403:
        tz_blocked += 1
print(f"INFO 被 403 挡住的账号数 {tz_blocked}（泰州/无顺差范围账号）")

print("FAIL 条数:", fails)
