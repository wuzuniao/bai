"""
货币数据导出脚本（bai → auth 迁移第一步，只读本库，不跨库）
--------------------------------------------------------------------------
用法（在 bai backend 目录执行）：
    python scripts/export_coins.py --output-dir <输出目录>

输出文件：
- coin_accounts.jsonl   ：coin_accounts 全量行（含原时间戳）
- coin_transactions.jsonl：coin_transactions 全量行（按 created_at, id 升序）
- manifest.json         ：导出元数据 + 校验报告（账实差异清单）

说明：
- 使用原生 SQL 读取旧表，不依赖将被删除的 ORM 模型
- 仅导出数据与校验报告，不做任何写操作；导入成功后由 auth 侧导入脚本删除临时文件
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.db import database  # noqa: E402

BATCH_SIZE = 1000


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    return str(value)


async def export_data(output_dir: Path) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    accounts_path = output_dir / "coin_accounts.jsonl"
    transactions_path = output_dir / "coin_transactions.jsonl"
    manifest_path = output_dir / "manifest.json"

    accounts: list[dict[str, Any]] = []
    last_id = 0
    async with database.engine.connect() as conn:
        while True:
            rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT id, user_id, copper, silver, gold, created_at, updated_at "
                            "FROM coin_accounts WHERE id > :last_id ORDER BY id LIMIT :limit"
                        ),
                        {"last_id": last_id, "limit": BATCH_SIZE},
                    )
                )
                .mappings()
                .all()
            )
            if not rows:
                break
            for row in rows:
                accounts.append(
                    {
                        "id": int(row["id"]),
                        "user_id": int(row["user_id"]),
                        "copper": int(row["copper"]),
                        "silver": int(row["silver"]),
                        "gold": int(row["gold"]),
                        "created_at": _iso(row["created_at"]),
                        "updated_at": _iso(row["updated_at"]),
                    }
                )
            last_id = int(rows[-1]["id"])

        transactions_count = 0
        ledger_sums: dict[int, dict[int, int]] = {}
        with transactions_path.open("w", encoding="utf-8") as tx_file:
            last_tx_key: tuple[str, int] | None = None
            last_tx_created: str | None = None
            last_tx_id = 0
            while True:
                if last_tx_key is None:
                    rows = (
                        (
                            await conn.execute(
                                text(
                                    "SELECT id, user_id, coin_type, amount, source, source_id, remark, "
                                    "created_at FROM coin_transactions "
                                    "ORDER BY created_at, id LIMIT :limit"
                                ),
                                {"limit": BATCH_SIZE},
                            )
                        )
                        .mappings()
                        .all()
                    )
                else:
                    rows = (
                        (
                            await conn.execute(
                                text(
                                    "SELECT id, user_id, coin_type, amount, source, source_id, remark, "
                                    "created_at FROM coin_transactions "
                                    "WHERE created_at > :created_at "
                                    "OR (created_at = :created_at AND id > :last_id) "
                                    "ORDER BY created_at, id LIMIT :limit"
                                ),
                                {
                                    "created_at": last_tx_created,
                                    "last_id": last_tx_id,
                                    "limit": BATCH_SIZE,
                                },
                            )
                        )
                        .mappings()
                        .all()
                    )
                if not rows:
                    break
                for row in rows:
                    created_iso = _iso(row["created_at"]) or ""
                    item = {
                        "id": int(row["id"]),
                        "user_id": int(row["user_id"]),
                        "coin_type": int(row["coin_type"]),
                        "amount": int(row["amount"]),
                        "source": str(row["source"]),
                        "source_id": str(row["source_id"] or ""),
                        "remark": str(row["remark"] or ""),
                        "created_at": created_iso,
                    }
                    tx_file.write(json.dumps(item, ensure_ascii=False) + "\n")
                    transactions_count += 1
                    sums = ledger_sums.setdefault(item["user_id"], {0: 0, 1: 0, 2: 0})
                    if item["coin_type"] in sums:
                        sums[item["coin_type"]] += item["amount"]
                    last_tx_key = (created_iso, item["id"])
                    last_tx_created = created_iso
                    last_tx_id = item["id"]
                if len(rows) < BATCH_SIZE:
                    break

    with accounts_path.open("w", encoding="utf-8") as acc_file:
        for item in accounts:
            acc_file.write(json.dumps(item, ensure_ascii=False) + "\n")

    # 校验报告：每用户各币种「流水汇总 vs 账户余额」差异（导入时以账户余额为准并补 migration_adjust）
    accounts_by_user = {item["user_id"]: item for item in accounts}
    discrepancies: list[dict[str, Any]] = []
    all_user_ids = sorted(set(accounts_by_user) | set(ledger_sums))
    for uid in all_user_ids:
        acc = accounts_by_user.get(uid)
        sums = ledger_sums.get(uid, {0: 0, 1: 0, 2: 0})
        for coin_type, name in ((0, "copper"), (1, "silver"), (2, "gold")):
            balance = int(acc[name]) if acc else 0
            ledger = int(sums.get(coin_type, 0))
            if balance != ledger:
                discrepancies.append(
                    {
                        "user_id": uid,
                        "coin_type": coin_type,
                        "coin_name": name,
                        "balance": balance,
                        "ledger_sum": ledger,
                        "diff": balance - ledger,
                    }
                )

    total_gold = sum(int(a["gold"]) for a in accounts)
    total_silver = sum(int(a["silver"]) for a in accounts)
    total_copper = sum(int(a["copper"]) for a in accounts)
    manifest = {
        "exported_at": datetime.now().isoformat(sep=" ", timespec="seconds"),
        "accounts_count": len(accounts),
        "transactions_count": transactions_count,
        "account_totals": {
            "gold": total_gold,
            "silver": total_silver,
            "copper": total_copper,
            "value_in_copper": total_gold * 10000 + total_silver * 100 + total_copper,
        },
        "discrepancies": discrepancies,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


async def main() -> None:
    parser = argparse.ArgumentParser(description="导出 bai 货币账户与流水（JSONL）")
    parser.add_argument(
        "--output-dir",
        required=True,
        help="导出目录（临时目录，导入成功后删除）",
    )
    args = parser.parse_args()
    output_dir = Path(args.output_dir).resolve()
    try:
        manifest = await export_data(output_dir)
    finally:
        await database.engine.dispose()
    print(f"导出完成：{output_dir}")
    print(
        f"账户 {manifest['accounts_count']} 行，流水 {manifest['transactions_count']} 行；"
        f"余额合计 金 {manifest['account_totals']['gold']} / "
        f"银 {manifest['account_totals']['silver']} / "
        f"铜 {manifest['account_totals']['copper']}"
    )
    discrepancies = manifest["discrepancies"]
    print(f"账实差异 {len(discrepancies)} 项（导入时以 coin_accounts 余额为准并补调整流水）")
    for item in discrepancies[:20]:
        print(
            f"  user_id={item['user_id']} {item['coin_name']}: "
            f"余额 {item['balance']} / 流水汇总 {item['ledger_sum']} / 差额 {item['diff']}"
        )
    if len(discrepancies) > 20:
        print(f"  ...其余 {len(discrepancies) - 20} 项见 manifest.json")


if __name__ == "__main__":
    asyncio.run(main())
