#!/usr/bin/env python3
"""V5 交易流水净销量命令行导入工具（与网页 /incentive/sales 共用 db_carry）。

用法：
    python3 scripts/carry_import.py --month 2026-11 --dry-run 交易流水_202611*.xlsx
    python3 scripts/carry_import.py --month 2026-11 交易流水_202611*.xlsx

退出码：
    0 - 正常完成，无未建档门店
    2 - 完成但存在未建档门店（需人工核对）
    1 - 参数错误 / 重复导入 / 锁月拒绝等异常
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db, db_carry  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导入运营商交易流水手机净销量（V5 搭载率分母）")
    parser.add_argument("--month", required=True, help="目标月份，格式 YYYY-MM（如 2026-11）")
    parser.add_argument("--dry-run", action="store_true", help="只解析并打印结果，不写库")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的同月同文件批次")
    parser.add_argument("--skip-dup", action="store_true", help="同月同指纹已导入时跳过并继续（定时日更幂等用）")
    parser.add_argument("files", nargs="+", help="交易流水 xlsx 文件路径（可多个）")
    args = parser.parse_args(argv)

    db.init_db()
    has_unmatched = False

    with db.get_db() as conn:
        for file_str in args.files:
            path = Path(file_str)
            if not path.is_file():
                print(f"[ERROR] 文件不存在: {path}", file=sys.stderr)
                return 1
            content = path.read_bytes()
            try:
                res = db_carry.import_transaction_file(
                    conn,
                    args.month,
                    path.name,
                    content,
                    uid=None,
                    force=args.force,
                    dry_run=args.dry_run,
                )
            except db_carry.DuplicateImportError as exc:
                print(f"[SKIP] {path.name}: {exc}", file=sys.stderr)
                if args.skip_dup:
                    continue
                return 1
            except ValueError as exc:
                print(f"[ERROR] {path.name}: {exc}", file=sys.stderr)
                return 1

            mode = "DRY-RUN" if args.dry_run else f"BATCH #{res['batch_id']}"
            print(
                f"[{mode}] {path.name}: 读取 {res['rows_read']} 行, 有效 {res['rows_used']} 行, "
                f"跳过 {res['rows_skipped']} 行（非手机 {res['skipped_category']}, "
                f"其他单据 {sum(res['skipped_doctype'].values())}, 非目标月 {res['skipped_month']}）, "
                f"匹配门店 {res['stores_matched']}, 未建档 {res['stores_unmatched']}"
            )
            if res["skipped_doctype"]:
                print(f"  其他单据类型: {res['skipped_doctype']}")
            if res["qty_fallback_rows"]:
                print(f"  销量空/0 按 1 台兜底: {res['qty_fallback_rows']} 行")
            for m in res["matched"]:
                print(f"    {m['code']:22s} 零售 {m['sales']:3d} - 退货 {m['refund']:2d} = 净 {m['net']:3d}")
            if res["unmatched"]:
                has_unmatched = True
                print("  [WARN] 未建档门店:")
                for u in res["unmatched"]:
                    print(f"    {u['name']} (净销量 {u['qty']})")

    return 2 if has_unmatched else 0


if __name__ == "__main__":
    raise SystemExit(main())
