#!/usr/bin/env python3
"""采购网商品编码 ↔ 型号 对照表导入（写 `imei_model_pcode`，串码待办机型下面那行小字）。

编码形如 `vivoV2609AGSC[白-512G-12G]`：**前半段同一个型号只有一个**，方括号里只是
「颜色-容量-内存」。所以源表 88 行（每种颜色/容量一行）导进来只落 19 条型号记录，
同型号的新颜色、新容量上线当天就有编码，不用等表格更新。

用法：
    # 先看一眼会改什么，不写库
    python3 scripts/import_purchase_codes.py --dry-run 型号匹配.xlsx

    # 真写（可反复跑，幂等：只动基础码变了的型号）
    python3 scripts/import_purchase_codes.py 型号匹配.xlsx

    # 顺便看看库里还有哪些在办型号没编码（补表清单，按台数排）
    python3 scripts/import_purchase_codes.py --missing 30 型号匹配.xlsx

表头要求：能认出「采购网商品编码」+「商品(SKU)」这两列（顺序随意，多出来的列忽略）。
认不出来就报错退出，**不按列序硬猜** —— 猜反了就是把编码写到 SKU 上，页面全错。
同一个型号在源表里出现两个不同基础码 = 源表自相矛盾，整批拒绝导入，不做选择。

在服务器上跑（容器里也挂着同一份代码和库）：
    docker exec -i store-daily-app-1 python3 scripts/import_purchase_codes.py \
        --dry-run /app/data/tmp/型号匹配.xlsx

退出码：
    0 - 正常完成
    1 - 参数 / 文件 / 表头错误，或源表同一型号对应多个基础码
    2 - 完成，但库里仍有在办型号没编码（需要继续补表）
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db, db_imei  # noqa: E402

CODE_HEADERS = ("采购网商品编码", "采购网编码", "商品编码")
# 名字列：给整串 SKU（带颜色/容量）或直接给型号都认 —— 都只取型号那一段
SKU_HEADERS = ("商品(SKU)", "商品（SKU）", "商品SKU", "SKU", "型号", "机型")


def _pick_col(header: list, names: tuple) -> int | None:
    """按表头名找列：去空白后精确比对，找不到返回 None（不做模糊匹配）。"""
    flat = [str(h or "").strip() for h in header]
    for name in names:
        if name in flat:
            return flat.index(name)
    return None


def _iter_rows(path: Path):
    """按后缀读表，返回 (表头, 数据行列表)。只认 .xlsx / .csv。"""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            try:
                header = next(reader)
            except StopIteration as exc:
                raise ValueError(f"{path.name} 是空表") from exc
            return header, [r for r in reader if r]
    if suffix in (".xlsx", ".xlsm"):
        try:
            import openpyxl
        except ImportError as exc:  # pragma: no cover - 依赖缺失时才走到
            raise ValueError(f"缺 openpyxl：{exc}") from exc
        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
        rows = [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
        if not rows:
            raise ValueError(f"{path.name} 是空表")
        return rows[0], [r for r in rows[1:] if any(x not in (None, "") for x in r)]
    raise ValueError(f"只认 .xlsx / .csv，拿到的是 {path.name}（老的 .xls 请另存为 xlsx）")


def read_pairs(path: Path) -> list:
    """读表 → [(商品(SKU) 或 型号, 采购网商品编码)]。表头认不出就抛 ValueError。

    认「采购网商品编码」+「商品(SKU) / 型号」两列，顺序随意、多余列忽略；
    认不出就报错，**不按列序硬猜**（猜反了就是把编码写到型号上，页面全错）。
    """
    header, rows = _iter_rows(path)
    ci = _pick_col(header, CODE_HEADERS)
    si = _pick_col(header, SKU_HEADERS)
    if ci is None or si is None:
        raise ValueError(
            "认不出表头：需要「采购网商品编码」和「商品(SKU)」或「型号」两列，实际表头 = %s"
            % [str(h or "").strip() for h in header if str(h or "").strip()]
        )
    pairs = []
    for row in rows:
        code = row[ci] if ci < len(row) else None
        name = row[si] if si < len(row) else None
        if code is None and name is None:
            continue
        pairs.append((str(name or ""), str(code or "")))
    return pairs


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="导入采购网商品编码对照表（imei_model_pcode）")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只解析并对比，不写库（表还没建时会先把表建出来灌种子）",
    )
    parser.add_argument(
        "--missing",
        nargs="?",
        type=int,
        const=20,
        default=0,
        metavar="N",
        help="列出的未编码型号条数（默认 20；跑完仍缺就返回 2）",
    )
    parser.add_argument("xlsx", help="对照表：.xlsx（采购网商品编码 / 商品(SKU)）或 .csv（采购网商品编码 / 型号）")
    args = parser.parse_args(argv)

    path = Path(args.xlsx)
    if not path.is_file():
        print(f"[ERROR] 文件不存在: {path}", file=sys.stderr)
        return 1
    try:
        pairs = read_pairs(path)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    if not pairs:
        print(f"[ERROR] {path.name} 里没有数据行", file=sys.stderr)
        return 1

    # 先归到型号级：同一型号多个颜色/容量 → 一条；自相矛盾就整批拒绝
    mapping, conflicts, skipped = db_imei.norm_pcode_pairs(pairs)
    if conflicts:
        print("[ERROR] 同一型号对应多个基础码，先把源表改对再导：", file=sys.stderr)
        for c in conflicts:
            print("  " + c, file=sys.stderr)
        return 1
    if not mapping:
        print(f"[ERROR] {path.name} 里没有可用的「SKU → 编码」行", file=sys.stderr)
        return 1

    db.init_db()
    with db.get_db() as conn:
        before = db_imei.pcode_map(conn)
        if args.dry_run:
            stat = {"inserted": 0, "updated": 0, "unchanged": 0, "skipped": skipped}
            for model, code in mapping.items():
                if model not in before:
                    stat["inserted"] += 1
                elif before[model] != code:
                    stat["updated"] += 1
                else:
                    stat["unchanged"] += 1
            total = len(before) + stat["inserted"]
        else:
            stat = db_imei.upsert_pcodes(conn, pairs)
            total = len(db_imei.pcode_map(conn))

        mode = "DRY-RUN" if args.dry_run else "已写入"
        print(
            f"[{mode}] {path.name}: 读到 {len(pairs)} 行 → 收敛成 {len(mapping)} 个型号；"
            f"新增 {stat['inserted']}, 改编码 {stat['updated']}, "
            f"没变 {stat['unchanged']}, 跳过 {stat['skipped']}"
        )
        print(f"  对照表当前共 {total} 条（型号级）")

        remain = db_imei.pcode_missing_models(conn, args.missing or 20)
        if remain:
            print("  库里还没编码的在办型号（按台数排，补表用）:")
            for r in remain:
                print(f"    {r['n']:4d} 台  {r['model']}")
            return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
