"""古诗词统一导入入口（多轮 Python 导入脚本）。

用法（在 backend 目录执行）：
    python scripts/import_poetry.py --round all --source-dir D:/wuzuniao/poetry_sources
    python scripts/import_poetry.py --round primary --source-dir ... --reset
    python scripts/import_poetry.py --round openqts --source-dir ...
    python scripts/import_poetry.py --round yuding --source-dir ...
    python scripts/import_poetry.py --round wikisource --source-dir ... [--online]
    python scripts/import_poetry.py --round kanripo --source-dir ...
    python scripts/import_poetry.py --round quanhanfu --source-dir ...
    python scripts/import_poetry.py --round authors --source-dir ... [--online]
    python scripts/import_poetry.py --round audit
    python scripts/import_poetry.py --round migrate-notes --key-migrations <json>

说明：
- 所有数据导入/补充/审计通过本脚本及 scripts/poetry/ 模块执行；SQL 只做 DDL
- 批量纠错、去重、合并、互见标记在导入脚本内完成
- 笔记迁移逻辑在后端 app/services/poetry_service.py；本脚本只作为调用入口
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from pypinyin import Style, lazy_pinyin  # noqa: E402
from sqlalchemy import text as sql_text  # noqa: E402

from app.core.db import database  # noqa: E402
from app.models.poetry import POEM_TABLE_MODELS  # noqa: E402
from app.services.poetry_service import poetry_service  # noqa: E402
from scripts.poetry.common import (  # noqa: E402
    CJK_RE,
    PINYIN_SOURCE,
    PINYIN_VERSION,
    load_pinyin_fallback,
    split_sentences,
)
from scripts.poetry.primary import import_primary  # noqa: E402
from scripts.poetry.supplements import (  # noqa: E402
    import_external_authors,
    import_kanripo,
    import_openqts,
    import_quanhanfu,
    import_wikisource,
    import_yuding,
)

LOGS_DIR = BACKEND_ROOT / "logs"

# 拼音准确性抽检用例：覆盖常见多音字/古诗文历史专名（需与 common.PINYIN_OVERRIDE_PHRASES 一致）
PINYIN_ACCURACY_CASES: list[tuple[str, list[str]]] = [
    ("床前明月光", ["chuáng", "qián", "míng", "yuè", "guāng"]),
    ("可汗大点兵", ["kè", "hán", "dà", "diǎn", "bīng"]),
    ("单于夜遁逃", ["chán", "yú", "yè", "dùn", "táo"]),
    ("参差荇菜", ["cēn", "cī", "xìng", "cài"]),
    ("窈窕淑女", ["yǎo", "tiǎo", "shū", "nǚ"]),
    ("龟兹", ["qiū", "cí"]),
    ("月氏", ["ròu", "zhī"]),
    ("大宛", ["dà", "yuān"]),
    ("阏氏", ["yān", "zhī"]),
    ("樊於期", ["fán", "wū", "jī"]),
    ("谷蠡", ["lù", "lí"]),
    ("休屠", ["xiū", "chú"]),
    ("女红", ["nǚ", "gōng"]),
]


async def run_pinyin_backfill() -> dict[str, Any]:
    """按当前拼音规则（pypinyin 词组消歧 + 历史专名覆盖 + 字典兜底）重算全部行字级拼音。"""
    fallback_count = await load_pinyin_fallback()
    updated = 0
    async with database.engine.begin() as conn:
        for table_name in POEM_TABLE_MODELS.keys():
            last_id = 0
            while True:
                rows = (
                    await conn.execute(
                        sql_text(
                            f"SELECT id, raw_content FROM `{table_name}` "
                            f"WHERE id > :last_id ORDER BY id LIMIT 1000"
                        ),
                        {"last_id": last_id},
                    )
                ).all()
                if not rows:
                    break
                updates: list[dict[str, Any]] = []
                for row_id, raw_content in rows:
                    last_id = int(row_id)
                    lines = split_sentences(str(raw_content or ""))
                    updates.append(
                        {
                            "id": int(row_id),
                            "lines": json.dumps(lines, ensure_ascii=False),
                            "src": PINYIN_SOURCE,
                            "ver": PINYIN_VERSION,
                        }
                    )
                await conn.execute(
                    sql_text(
                        f"UPDATE `{table_name}` SET lines_json = :lines, "
                        f"pinyin_source = :src, pinyin_version = :ver WHERE id = :id"
                    ),
                    updates,
                )
                updated += len(updates)
    print(f"[pinyin] 完成：字典兜底 {fallback_count} 字，重算 {updated} 行，版本 {PINYIN_VERSION}")
    return {"updated": updated, "fallback_chars": fallback_count, "pinyin_version": PINYIN_VERSION}


def _pinyin_accuracy_report() -> dict[str, Any]:
    passed = 0
    failed: list[dict[str, Any]] = []
    for text_value, expected in PINYIN_ACCURACY_CASES:
        actual = lazy_pinyin(text_value, style=Style.TONE, errors="default")
        if actual == expected:
            passed += 1
        else:
            failed.append({"text": text_value, "expected": expected, "actual": actual})
    total = len(PINYIN_ACCURACY_CASES)
    return {
        "total": total,
        "passed": passed,
        "accuracy_percent": round(passed / total * 100, 2) if total else 100.0,
        "failed": failed,
    }


async def run_audit() -> dict[str, Any]:
    """全量审计：条目数、poem_key 全局唯一性、互见分组、拼音覆盖抽样。"""
    report: dict[str, Any] = {"tables": {}, "key_duplicates": [], "interchange_groups": 0}
    all_keys: set[str] = set()
    duplicate_keys: set[str] = set()
    total_rows = 0
    total_cjk = 0
    total_missing_cjk = 0
    async with database.session_factory() as session:
        for table_name, model in POEM_TABLE_MODELS.items():
            from sqlalchemy import func, select, text

            count_result = await session.execute(select(func.count()).select_from(model))
            count = int(count_result.scalar_one())
            total_rows += count
            key_result = await session.execute(select(model.poem_key))
            for row in key_result.all():
                key = str(row[0])
                if key in all_keys:
                    duplicate_keys.add(key)
                all_keys.add(key)
            interchange_result = await session.execute(
                select(func.count()).select_from(model).where(model.interchange_group != "")
            )
            interchange = int(interchange_result.scalar_one())
            report["interchange_groups"] += interchange
            # 全量拼音覆盖：仅统计汉字（非汉字标点/符号不计入分母）
            cjk_chars = 0
            missing_cjk = 0
            rows_with_missing = 0
            last_id = 0
            while True:
                rows = (
                    await session.execute(
                        sql_text(
                            f"SELECT id, lines_json FROM `{table_name}` "
                            f"WHERE id > :last_id ORDER BY id LIMIT 1000"
                        ),
                        {"last_id": last_id},
                    )
                ).all()
                if not rows:
                    break
                for row_id, raw_lines in rows:
                    last_id = int(row_id)
                    lines = raw_lines if isinstance(raw_lines, list) else json.loads(raw_lines or "[]")
                    row_missing = 0
                    for line in lines or []:
                        if not isinstance(line, dict):
                            continue
                        for unit in line.get("chars") or []:
                            if not isinstance(unit, dict):
                                continue
                            ch = str(unit.get("char", ""))
                            if not CJK_RE.fullmatch(ch):
                                continue
                            cjk_chars += 1
                            if not str(unit.get("pinyin", "")).strip():
                                missing_cjk += 1
                                row_missing += 1
                    if row_missing:
                        rows_with_missing += 1
            total_cjk += cjk_chars
            total_missing_cjk += missing_cjk
            coverage = round((cjk_chars - missing_cjk) / cjk_chars * 100, 4) if cjk_chars else 100.0
            report["tables"][table_name] = {
                "rows": count,
                "interchange_marked": interchange,
                "pinyin_cjk_chars": cjk_chars,
                "pinyin_missing_cjk": missing_cjk,
                "pinyin_coverage_percent": coverage,
                "pinyin_rows_with_missing": rows_with_missing,
            }
        author_result = await session.execute(text("SELECT COUNT(*) FROM poem_authors"))
        report["authors"] = int(author_result.scalar_one())
    report["total_rows"] = total_rows
    report["key_duplicates"] = sorted(duplicate_keys)[:50]
    report["key_duplicate_count"] = len(duplicate_keys)
    report["pinyin_total_cjk_chars"] = total_cjk
    report["pinyin_total_missing_cjk"] = total_missing_cjk
    report["pinyin_total_coverage_percent"] = (
        round((total_cjk - total_missing_cjk) / total_cjk * 100, 4) if total_cjk else 100.0
    )
    report["pinyin_accuracy"] = _pinyin_accuracy_report()
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    (LOGS_DIR / "poetry_audit.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("[audit] 审计完成：")
    for table_name, info in report["tables"].items():
        print(
            f"  {table_name}: {info['rows']} 行，互见标记 {info['interchange_marked']}，"
            f"拼音覆盖 {info['pinyin_coverage_percent']}%（缺 {info['pinyin_missing_cjk']}/{info['pinyin_cjk_chars']}）"
        )
    print(
        f"  作者 {report['authors']}，总行数 {total_rows}，重复 poem_key {report['key_duplicate_count']}，"
        f"互见标记 {report['interchange_groups']}，总拼音覆盖 {report['pinyin_total_coverage_percent']}%"
    )
    acc = report["pinyin_accuracy"]
    print(f"  拼音准确性抽检：{acc['passed']}/{acc['total']}（{acc['accuracy_percent']}%）")
    return report


async def run_migrate_notes(path: Path) -> int:
    """读取旧→新 poem_key 映射，调用后端 service 迁移云端 reading_notes.book_id。"""
    items = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(items, list):
        raise ValueError("key migrations 文件必须是 JSON 列表")
    migrated = 0
    async with database.session_factory() as session:
        for item in items:
            if not isinstance(item, dict):
                continue
            table_code = int(item.get("table_code", 0))
            old_key = str(item.get("old_key", "") or "")
            new_key = str(item.get("new_key", "") or "")
            if table_code <= 0 or not old_key or not new_key:
                continue
            count = await poetry_service.migrate_poem_key_notes(session, table_code, old_key, new_key)
            migrated += count
            print(f"[migrate] {old_key} -> {new_key}：{count} 条笔记")
    print(f"[migrate] 完成，共迁移 {migrated} 条笔记")
    return migrated


async def async_main(args: argparse.Namespace) -> None:
    source_dir = Path(args.source_dir).resolve()
    cache_dir = Path(args.cache_dir).resolve()
    online_enabled = not args.offline
    fallback_count = await load_pinyin_fallback()
    print(f"[pinyin] 已加载字典单字兜底 {fallback_count} 个")
    rounds = [args.round]
    if args.round == "all":
        rounds = [
            "primary",
            "openqts",
            "yuding",
            "wikisource",
            "kanripo",
            "quanhanfu",
            "authors",
            "pinyin",
            "audit",
        ]
    for round_name in rounds:
        started = time.time()
        print(f"\n========== 开始 round: {round_name} ==========")
        if round_name == "primary":
            result = await import_primary(source_dir / "chinese-poetry", reset=args.reset)
        elif round_name == "openqts":
            result = await import_openqts(source_dir, dry_run=args.dry_run, allow_new=False)
        elif round_name == "yuding":
            result = await import_yuding(source_dir, dry_run=args.dry_run)
        elif round_name == "wikisource":
            result = await import_wikisource(
                source_dir,
                cache_dir,
                online=online_enabled,
                dry_run=args.dry_run,
            )
        elif round_name == "kanripo":
            result = await import_kanripo(source_dir, dry_run=args.dry_run)
        elif round_name == "quanhanfu":
            result = await import_quanhanfu(
                source_dir,
                cache_dir=cache_dir,
                online=online_enabled,
                dry_run=args.dry_run,
            )
        elif round_name == "authors":
            result = await import_external_authors(
                source_dir, cache_dir, online=online_enabled, dry_run=args.dry_run
            )
        elif round_name == "pinyin":
            result = await run_pinyin_backfill()
        elif round_name == "audit":
            result = await run_audit()
        elif round_name == "migrate-notes":
            if not args.key_migrations:
                raise ValueError("migrate-notes 需要 --key-migrations <json>")
            result = {"migrated": await run_migrate_notes(Path(args.key_migrations))}
        else:
            raise ValueError(f"未知 round: {round_name}")
        print(f"========== 完成 round: {round_name}，耗时 {time.time() - started:.1f}s ==========")
        if args.round != "all" and result:
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    await database.engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="古诗词统一导入脚本")
    parser.add_argument(
        "--round",
        default="all",
        choices=[
            "all",
            "primary",
            "openqts",
            "yuding",
            "wikisource",
            "kanripo",
            "quanhanfu",
            "authors",
            "pinyin",
            "audit",
            "migrate-notes",
        ],
        help="执行轮次（all=按顺序执行全部）",
    )
    parser.add_argument("--source-dir", default=r"D:\wuzuniao\poetry_sources", help="数据源根目录")
    parser.add_argument("--cache-dir", default=str(BACKEND_ROOT / "logs" / "poetry_cache"), help="缓存目录")
    parser.add_argument("--reset", action="store_true", default=True, help="主库导入前清空 poem_* 表（默认）")
    parser.add_argument("--no-reset", dest="reset", action="store_false", help="主库导入不清空表")
    parser.add_argument("--dry-run", action="store_true", help="只校验不写库")
    parser.add_argument("--online", action="store_true", default=True, help="允许在线拉取维基文库/Wikidata（默认开启）")
    parser.add_argument("--offline", action="store_true", help="仅使用本地缓存/本地源，不发起网络请求")
    parser.add_argument("--no-add-missing", action="store_true", help="补充源不新增主库没有的作品")
    parser.add_argument("--key-migrations", default="", help="旧→新 poem_key 映射 JSON 文件")
    args = parser.parse_args()
    asyncio.run(async_main(args))


if __name__ == "__main__":
    main()
