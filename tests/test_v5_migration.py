"""V5 迁移 22 幂等性、回填口径与示例种子安全测试（规格书 §8.3）。"""

from __future__ import annotations

from app import db, db_core, db_schema


def test_idempotent(tmp_db):
    """连跑两次 migrate() 不报错，schema_migrations 只有一条 22。"""
    db_schema.migrate()
    db_schema.migrate()
    with db.get_db() as conn:
        rows = conn.execute("SELECT version, name FROM schema_migrations WHERE version=22").fetchall()
        assert len(rows) == 1
        assert rows[0]["name"] == "v5_carry_score"
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for tbl in (
            "store_carry_import",
            "store_carry_rows",
            "store_month_phone_sales",
            "store_month_carry",
            "store_carry_audit",
        ):
            assert tbl in tables


def test_sample_seed_safe(tmp_db):
    """STORE_DAILY_SAMPLE_SEED=1 时迁移不炸，示例店 v5_scheme 仍 NONE。"""
    with db.get_db() as conn:
        rows = conn.execute("SELECT code, v5_scheme FROM stores").fetchall()
        assert len(rows) >= 6
        assert all(r["v5_scheme"] == "NONE" for r in rows)


def test_scheme_backfill(tmp_path, monkeypatch):
    """12 主力 + 3 挂靠 = V5；圆融 = NONE；泰州 10 家 = LEGACY_TAIZHOU；示例店不被改动。"""
    monkeypatch.setenv("STORE_DAILY_SAMPLE_SEED", "0")
    db_file = tmp_path / "real_like.db"
    monkeypatch.setattr(db_core, "DB_PATH", db_file)
    monkeypatch.setattr(db, "DB_PATH", db_file)

    db.init_db()
    with db.get_db() as conn:
        by_code = {
            r["code"]: dict(r)
            for r in conn.execute(
                "SELECT code, name, city, v5_scheme, v5_category, affiliated_to FROM stores"
            ).fetchall()
        }
        v5_main = [k for k, v in by_code.items() if v["v5_scheme"] == "V5" and v["v5_category"] == "MAIN_STORE"]
        v5_aff = [k for k, v in by_code.items() if v["v5_scheme"] == "V5" and v["v5_category"] == "AFFILIATED_STORE"]
        taizhou = [k for k, v in by_code.items() if v["v5_scheme"] == "LEGACY_TAIZHOU"]

        assert len(v5_main) == 12
        assert len(v5_aff) == 3
        assert len(taizhou) == 10
        # 圆融标记 NONE + TELECOM_STORE
        assert by_code["yuanrong"]["v5_scheme"] == "NONE"
        assert by_code["yuanrong"]["v5_category"] == "TELECOM_STORE"
        # 中南大有镜已补建且 affiliated_to 存母店 code
        assert "zhongnan-dayoujing" in by_code
        assert by_code["zhongnan-dayoujing"]["name"] == "TZ南通中南大有镜vivo体验店"
        assert by_code["zhongnan-dayoujing"]["affiliated_to"] == "nt-kaifaqu"
        assert by_code["zhongnan-dayoujing"]["city"] == "南通市"
