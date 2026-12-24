"""SQLite 备份 / 恢复。备份文件放在 data/backups。"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from secrets import token_hex
from typing import List, Optional

from . import db_auth, db_core, db_schema

BACKUP_DIR_NAME = "backups"
BACKUP_PREFIX = "store_daily_"
MAX_KEEP = 20
REQUIRED_TABLES = ("stores", "users", "metrics", "daily_reports", "daily_facts", "advance_posts")
# V0.4.01 之后的表：备份里**有就校验结构，没有不算缺**。
# 为什么不像上面那样硬要求：升级前的备份本来就没有这张表，硬要求会让老备份
# 直接恢复不了；而那些备份里本来也没有声明，不存在丢数据的可能。
OPTIONAL_TABLES = {
    "imei_decl": {"id", "imei", "store_id", "biz_date", "rebate_cents", "state"},
    "store_carry_import": {"id", "month", "sha256", "imported_at"},
    "store_carry_rows": {"id", "month", "batch_id", "store_id", "sales_count"},
    "store_month_phone_sales": {"month", "store_id", "net_count"},
    "store_month_carry": {"month", "store_id", "score", "state"},
    "store_carry_audit": {"id", "month", "action", "created_at"},
    "pos_phone_sales": {"biz_date", "store_id", "qty"},
}
MAX_RESTORE_BYTES = 32 * 1024 * 1024
FINGERPRINT_NAME = ".last_offsite_fp"


def backup_dir() -> Path:
    path = Path(db_core.DATA_DIR) / BACKUP_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _stat_part(path: Path) -> str:
    if not path.is_file():
        return f"{path.name}:0:0"
    st = path.stat()
    return f"{path.name}:{st.st_size}:{int(getattr(st, 'st_mtime_ns', int(st.st_mtime * 1_000_000_000)))}"


def live_fingerprint(db_path: Optional[Path] = None, env_path: Optional[Path] = None) -> str:
    """库 + WAL + .env 的轻量指纹。有写入就会变，用来跳过重复机外拷贝。"""
    path = Path(db_path or db_core.DB_PATH)
    parts = [_stat_part(path), _stat_part(Path(str(path) + "-wal")), _stat_part(Path(str(path) + "-shm"))]
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            data_ver = con.execute("PRAGMA data_version").fetchone()[0]
            page_count = con.execute("PRAGMA page_count").fetchone()[0]
            parts.append(f"dv:{data_ver}:pc:{page_count}")
        finally:
            con.close()
    except sqlite3.Error:
        parts.append("dv:0:pc:0")
    env = Path(env_path) if env_path is not None else path.parent.parent / ".env"
    if env_path is None and not env.is_file():
        env = path.parent / ".env"
    parts.append(_stat_part(env))
    return "|".join(parts)


def fingerprint_path() -> Path:
    return backup_dir() / FINGERPRINT_NAME


def last_offsite_fingerprint() -> str:
    dest = fingerprint_path()
    if not dest.is_file():
        return ""
    return dest.read_text(encoding="utf-8").strip()


def save_offsite_fingerprint(value: str) -> None:
    dest = fingerprint_path()
    dest.write_text(value.strip() + "\n", encoding="utf-8")


def is_offsite_clean(db_path: Optional[Path] = None, env_path: Optional[Path] = None) -> bool:
    last = last_offsite_fingerprint()
    return bool(last) and last == live_fingerprint(db_path, env_path)


def _stamp() -> str:
    return datetime.now(db_core.TZ).strftime("%Y%m%d_%H%M%S")


def snapshot(tag: str = "manual") -> Path:
    """把当前库拷一份到 backups，返回文件路径。

    snapshot 会先 _prune 一次，保证总数不超过 MAX_KEEP。
    """
    dest = backup_dir() / f"{BACKUP_PREFIX}{tag}_{_stamp()}_{token_hex(4)}.db"
    src = sqlite3.connect(str(db_core.DB_PATH))
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    _prune()
    return dest


def _prune() -> None:
    files = sorted(backup_dir().glob(f"{BACKUP_PREFIX}*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[MAX_KEEP:]:
        try:
            old.unlink()
        except OSError:
            pass


def prune() -> None:
    """启动时清一次，把每天/异机写进来的备份压回 MAX_KEEP 份。"""
    _prune()


def list_backups() -> List[dict]:
    items = []
    for path in sorted(backup_dir().glob(f"{BACKUP_PREFIX}*.db"), key=lambda p: p.stat().st_mtime, reverse=True):
        items.append(
            {
                "name": path.name,
                "size": path.stat().st_size,
                "mtime": datetime.fromtimestamp(path.stat().st_mtime, db_core.TZ).strftime("%Y-%m-%d %H:%M"),
            }
        )
    return items


def is_sqlite(data: bytes) -> bool:
    return data[:16] == b"SQLite format 3\x00"


def restore_bytes(data: bytes) -> Path:
    if len(data) > MAX_RESTORE_BYTES:
        raise ValueError("备份文件不能超过 32 MiB")
    if not is_sqlite(data):
        raise ValueError("这不是 SQLite 备份文件")
    if len(data) < 4096:
        raise ValueError("备份文件太小，不像完整库")
    tmp = backup_dir() / f"_incoming_{_stamp()}_{token_hex(8)}.db"
    tmp.write_bytes(data)
    try:
        probe = sqlite3.connect(str(tmp))
        try:
            probe.execute("PRAGMA trusted_schema = OFF")
            names = {
                row[0]
                for row in probe.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            missing = [name for name in REQUIRED_TABLES if name not in names]
            if missing:
                raise ValueError("备份里缺表：" + "、".join(missing))
            if probe.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("备份完整性校验失败")
            users_cols = {row[1] for row in probe.execute("PRAGMA table_info(users)")}
            if not {"id", "username", "pin_hash", "role"} <= users_cols:
                raise ValueError("备份表结构不完整：users")
            advance_cols = {row[1] for row in probe.execute("PRAGMA table_info(advance_posts)")}
            if not {"id", "store_id", "biz_date", "paid"} <= advance_cols:
                raise ValueError("备份表结构不完整：advance_posts")
            for table, need in OPTIONAL_TABLES.items():
                if table not in names:
                    continue
                cols = {row[1] for row in probe.execute(f"PRAGMA table_info({table})")}
                if not need <= cols:
                    raise ValueError(f"备份表结构不完整：{table}")
        except sqlite3.DatabaseError as exc:
            # 魔数对但页损坏/加密/截断的文件会在这里炸，转成预期错误给用户看
            raise ValueError("备份文件损坏，读不出来") from exc
        finally:
            probe.close()
        # Validation is complete: only now preserve live state and replace it.
        safety = snapshot("before_restore")
        dest = Path(db_core.DB_PATH)
        dest.parent.mkdir(parents=True, exist_ok=True)
        # 恢复用 backup API 整库替换：WAL 模式下它自带写锁串行化——
        # 恢复期间其它 worker 的写会按 busy_timeout 等待/失败，不会混入旧数据；
        # 并发读者按快照语义各读各的，同样安全。
        # 不要删 -wal/-shm：别的 worker 可能还开着连接，运行中删除属于未定义行为。
        dst = sqlite3.connect(str(dest), timeout=30)
        try:
            # 先探写锁：若别的连接卡着长写事务，这里等 30s 后抛可读的错误，
            # 免得 backup() 在锁上无限重试把请求挂死。
            try:
                dst.execute("BEGIN IMMEDIATE")
                dst.commit()
            except sqlite3.OperationalError as exc:
                raise ValueError("数据库被其它操作占用，稍等几秒重试") from exc
            src = sqlite3.connect(str(tmp))
            try:
                src.backup(dst)
            finally:
                src.close()
        finally:
            dst.close()
        # 旧备份可能缺新列/表，恢复后补上，避免当场把登录或懒建表页面打挂
        with db_core.get_db() as conn:
            conn.executescript(db_schema.SCHEMA)
            db_schema._ensure_store_columns(conn)
            db_schema._ensure_user_columns(conn)
            db_auth._ensure_login_attempts(conn)
            db_auth._ensure_auth_events(conn)
            db_schema._ensure_advance_edits(conn)
            db_schema._ensure_advance_sesame(conn)
            db_schema._ensure_sesame_orders(conn)
            from .db_imei import ensure as _ensure_imei
            from .db_invoice import _ensure_invoice_tables

            _ensure_invoice_tables(conn)
            _ensure_imei(conn)
        # 旧备份可能停在更早的 schema 版本，恢复后再补索引/金额单位
        db_schema.migrate()
        with db_core.get_db() as conn:
            db_schema._ensure_user_columns(conn)
            db_schema._add_must_change_pin(conn)
            db_core.bump_all_session_epochs(conn)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return safety


def restored_admin_names() -> List[str]:
    """恢复后活库里的启用中管理员账号，给确认提示用。"""
    with db_core.get_db() as conn:
        rows = conn.execute(
            "SELECT username FROM users WHERE role='admin' AND COALESCE(active,1)=1 ORDER BY id"
        ).fetchall()
    return [str(row["username"] or "") for row in rows if row["username"]]


def restore_named(name: str) -> Path:
    safe = Path(name).name
    if not safe.startswith(BACKUP_PREFIX) or not safe.endswith(".db"):
        raise ValueError("备份文件名不对")
    path = backup_dir() / safe
    if not path.is_file():
        raise ValueError("找不到这份备份")
    return restore_bytes(path.read_bytes())
