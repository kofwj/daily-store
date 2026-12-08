# -*- coding: utf-8 -*-
"""采购网商品编码 ↔ 机型（型号）的匹配表（首次建表灌库用，之后以库中维护为准）。

来源：
- 2026-12-08 用户提供的 `docs/型号匹配.xlsx`（88 行，采购网商品编码 / 商品(SKU)）；
- 2026-12-08 用户补的 17 个型号 `docs/data/采购网编码_缺失型号_20261208.csv`。

**按型号对，不按整串 SKU 对**（2026-12-08 用户指出）：
采购网那串编码是 `vivoV2609AGSC[白-512G-12G]` —— 前半段 `vivoV2609AGSC`
同一个型号只有一个，方括号里只是「颜色-容量-内存」。所以 88 行 SKU 其实是
**19 个型号**，同型号的 256G / 512G、白 / 黑 / 灰 共用同一个基础码（已逐行验证零冲突）。

台账里的机型是「商品(SKU)」全串（`X500全网通(12+512G) 晴天`），取「全网通」之前
那段就是这个表的键。这样新颜色、新容量的机器上线当天就有编码，不用等表格更新。
`Y60i AI版` / `Y600i AI版` / `Y500s AI版` 等「AI版」是**不同的机型串**（用户 2026-12-08 拍板），
各有各的码，不做后缀归一。

写码格式目前两种（都原样存，不改、不猜）：
- 老 19 条带厂商前缀：`vivoV2609AGSC` / `iQOOV2606AGSC`；
- 新补 17 条只有 V 段：`V2573AGSC`（用户直接给的）。
注意 iQOO Z11 / Z11S / Z11i / Z11x 在老表里是 `vivo` 前缀、iQOO 16 / Neo12 是 `iQOO` 前缀，
所以**不能按机型名推断前缀**，要统一得由人给准。

维护方式：拿到新的采购网商品列表后跑脚本 upsert，**不用改这个文件**：

    python3 scripts/import_purchase_codes.py --xlsx 型号匹配.xlsx
    python3 scripts/import_purchase_codes.py 采购网编码_缺失型号_20261208.csv

这个种子只在「表刚建出来」时灌一次；库里已有数据就不再覆盖，
免得把后来在库里补的映射回滚成旧版。
"""

# 键 = 型号（台账机型取「全网通」之前的段，如 `X500 Pro Max`）
# 值 = 采购网商品编码的基础码（去掉 `[颜色-容量-内存]` 后缀）
PCODE_SEED = {
    'S60': 'V2571AGSC',
    'S60 元气版': 'vivoV2572AGSC',
    'S60t': 'vivoV2620AGSC',
    'X Fold6': 'vivoV2545AGSC',
    'X300 E': 'vivoV2612A-GSC',
    'X300 Ultra': 'V2547A-GSC',
    'X300s': 'V2548A-GSC',
    'X500': 'vivoV2609AGSC',
    'X500 Pro': 'vivoV2608AGSC',
    'X500 Pro Max': 'vivoV2602AGSC',
    'X500 Pro Max 卫星通信版': 'vivoV2602DAFGSC',
    'Y500s': 'V2531AS-GSC',
    'Y500s AI版': 'V2531ASGAISC',
    'Y60 AI版': 'V2559AGAISC',
    'Y600': 'vivoV2607AGSC',
    'Y600 Pro': 'vivoV2561A-GSC',
    'Y600 Pro AI版': 'V2561AG-AISC',
    'Y600i': 'vivoV2617AGSC',
    'Y600i AI版': 'V2617GAISC',
    'Y600s Pro': 'vivoV2561SA-GSC',
    'Y60e': 'V2542EA-GSC',
    'Y60e AI版': 'V2542EAISC',
    'Y60i': 'vivoV2542AGSC',
    'Y60i AI版': 'V2542GAISC',
    'Y60s AI版': 'V2559GAISC',
    'iQOO 15': 'V2505AGSC',
    'iQOO 15 Ultra': 'V2546AGSC',
    'iQOO 15T': 'V2564AGSC',
    'iQOO 16': 'iQOOV2606AGSC',
    'iQOO Neo11 至尊版': 'V2573AGSC',
    'iQOO Neo12': 'iQOOV2618AGSC',
    'iQOO Z11': 'vivoV2551AGSC',
    'iQOO Z11 Turbo': 'V2536AGSC',
    'iQOO Z11S': 'vivoV2603AGSC',
    'iQOO Z11i': 'vivoV2559UAGSC',
    'iQOO Z11x': 'vivoV2532AGSC',
}
