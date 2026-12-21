"""补充源导入：OpenQTS / 御定全唐詩 / 维基文库 / Kanripo / 全漢賦 / 外部作者库。

原则：主库 chinese-poetry 正文为基准；补充源只做核对/补充，不自动覆盖主库正文。
通过校验的补充信息写入 raw_json.supplements；主库没有的独立作品允许按体裁新增入库。
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

import httpx
from sqlalchemy import select, text

from .common import (
    AuthorRegistry,
    author_key_part,
    build_base_name,
    build_poem_row,
    clean_title_and_body,
    content_hash_candidates,
    content_hash_of,
    insert_poem_rows,
    load_existing_poem_keys,
    normalize_author_name,
    normalize_dynasty,
    sha1_text,
    truncate_poem_key,
)

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.db import database  # noqa: E402
from app.models.poetry import POEM_TABLE_CODES, POEM_TABLE_MODELS, PoemAuthor  # noqa: E402

POEM_TABLE_NAMES = list(POEM_TABLE_CODES.keys())

WIKISOURCE_WORK_PREFIXES: tuple[str, ...] = (
    "樂府詩集/",
    "昭明文選/",
    "藝文類聚/",
    "古文苑 (四庫全書本)/",
    "初學記/",
    "尚書/",
    "禮記/",
    "周易/",
    "春秋經/",
)

COLLECTION_TABLE_MAP: dict[str, str] = {
    "全唐詩": "poem_tangshi",
    "全唐诗": "poem_tangshi",
    "全宋詞": "poem_songci",
    "全宋词": "poem_songci",
    "樂府詩集": "poem_yuefu",
    "乐府诗集": "poem_yuefu",
    "文選": "poem_anthology",
    "文选": "poem_anthology",
    "玉臺新詠": "poem_anthology",
    "玉台新咏": "poem_anthology",
    "全漢賦": "poem_fu",
    "全汉赋": "poem_fu",
    "古文觀止": "poem_guwen",
    "古文观止": "poem_guwen",
    "昭明文選": "poem_anthology",
    "昭明文选": "poem_anthology",
    "文選": "poem_anthology",
    "文选": "poem_anthology",
    "藝文類聚": "poem_anthology",
    "艺文类聚": "poem_anthology",
    "古文苑": "poem_anthology",
    "初學記": "poem_anthology",
    "初学记": "poem_anthology",
    "玉臺新詠": "poem_anthology",
    "玉台新咏": "poem_anthology",
    "四書五經": "poem_classics",
    "四书五经": "poem_classics",
    "尚書": "poem_classics",
    "尚书": "poem_classics",
    "禮記": "poem_classics",
    "礼记": "poem_classics",
    "周易": "poem_classics",
    "春秋經": "poem_classics",
    "春秋经": "poem_classics",
    "春秋": "poem_classics",
    "詩經": "poem_shijing",
    "诗经": "poem_shijing",
    "楚辭": "poem_chuci",
    "楚辞": "poem_chuci",
}


def _chunks(items: list[Any], size: int) -> Iterable[list[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


async def _load_match_index(session: Any, table_name: str) -> dict[str, list[tuple[int, str, str, str]]]:
    model = POEM_TABLE_MODELS[table_name]
    result = await session.execute(
        select(model.id, model.poem_key, model.title, model.author_name, model.dynasty, model.content_hash)
    )
    index: dict[str, list[tuple[int, str, str, str]]] = {}
    for row in result.all():
        if row[5]:
            index.setdefault(str(row[5]), []).append(
                (int(row[0]), str(row[1]), str(row[2]), str(row[3]))
            )
    return index


async def _apply_supplements(
    session: Any,
    table_name: str,
    supplement_name: str,
    payloads: dict[int, dict[str, Any]],
) -> int:
    if not payloads:
        return 0
    model = POEM_TABLE_MODELS[table_name]
    updated = 0
    ids = list(payloads.keys())
    for chunk in _chunks(ids, 400):
        result = await session.execute(
            select(model.id, model.raw_json).where(model.id.in_(chunk))
        )
        updates: list[dict[str, Any]] = []
        for row in result.all():
            raw = row[1]
            if not isinstance(raw, dict):
                raw = {"raw": raw} if raw is not None else {}
            supplements = raw.get("supplements")
            if not isinstance(supplements, dict):
                supplements = {}
            supplements[supplement_name] = payloads[int(row[0])]
            raw["supplements"] = supplements
            updates.append(
                {"id": int(row[0]), "raw": json.dumps(raw, ensure_ascii=False)}
            )
            updated += 1
        if updates:
            await session.execute(
                text(f"UPDATE `{table_name}` SET raw_json = :raw WHERE id = :id"),
                updates,
            )
    await session.commit()
    return updated


def _new_key(
    table_name: str,
    record: dict[str, Any],
    used_keys: set[str],
    seq: int,
) -> str:
    base = build_base_name(
        table_name,
        str(record.get("title", "") or ""),
        str(record.get("collection", "") or ""),
        str(record.get("section", "") or ""),
        str(record.get("chapter", "") or ""),
        str(record.get("rhythmic", "") or ""),
    )
    author = author_key_part(str(record.get("author_name", "") or ""), str(record.get("dynasty", "") or ""))
    combo = f"{base}|{author}"
    if base not in used_keys:
        key = base
    elif combo not in used_keys:
        key = combo
    else:
        key = f"{combo}|{table_name}:{seq}"
    key = truncate_poem_key(key)
    if key in used_keys:
        suffix = 2
        while truncate_poem_key(f"{key}|{table_name}:{seq}:{suffix}") in used_keys:
            suffix += 1
        key = truncate_poem_key(f"{key}|{table_name}:{seq}:{suffix}")
    used_keys.add(key)
    return key


def _normalize_record(item: dict[str, Any], default_collection: str = "", default_table: str = "") -> dict[str, Any] | None:
    paragraphs_raw = (
        item.get("paragraphs")
        or item.get("poem")
        or item.get("content")
        or item.get("para")
        or []
    )
    if isinstance(paragraphs_raw, str):
        paragraphs = [p.strip() for p in paragraphs_raw.splitlines() if p.strip()]
    elif isinstance(paragraphs_raw, list):
        paragraphs = [str(p).strip() for p in paragraphs_raw if p is not None and str(p).strip() != ""]
    else:
        paragraphs = []
    if not paragraphs:
        text_value = str(item.get("text", "") or "").strip()
        if text_value:
            paragraphs = [p.strip() for p in text_value.splitlines() if p.strip()]
    if not paragraphs:
        return None
    collection = str(item.get("collection", "") or default_collection)
    table = str(item.get("table", "") or default_table)
    if not table:
        genre = str(item.get("genre", "") or "").lower()
        if genre in ("fu", "赋"):
            table = "poem_fu"
        elif genre in ("yuefu", "乐府"):
            table = "poem_yuefu"
        elif genre in ("shi", "诗") and collection in ("文選", "文选", "玉臺新詠", "玉台新咏"):
            table = "poem_anthology"
        else:
            table = COLLECTION_TABLE_MAP.get(collection, "poem_anthology")
    if table not in POEM_TABLE_MODELS:
        table = "poem_anthology"
    clean_title, clean_paragraphs, _title_notes = clean_title_and_body(
        str(item.get("title", "") or ""),
        paragraphs,
        table,
    )
    return {
        "table": table,
        "title": clean_title,
        "author_name": str(item.get("author", "") or item.get("author_name", "") or "佚名"),
        "dynasty": normalize_dynasty(str(item.get("dynasty", "") or "")),
        "collection": collection or table.replace("poem_", ""),
        "volume": str(item.get("volume", "") or ""),
        "section": str(item.get("section", "") or ""),
        "chapter": str(item.get("chapter", "") or ""),
        "rhythmic": str(item.get("rhythmic", "") or ""),
        "paragraphs": clean_paragraphs,
        "raw_item": item,
    }


async def _insert_generic_records(
    records: Iterable[dict[str, Any]],
    supplement_name: str,
    registry: AuthorRegistry,
    session: Any,
    used_keys: set[str],
    allow_new: bool = True,
) -> dict[str, int]:
    stats: Counter[str] = Counter()
    indexes: dict[str, dict[str, list[tuple[int, str, str, str]]]] = {}
    updates: dict[str, dict[int, dict[str, Any]]] = {}
    new_rows: dict[str, list[dict[str, Any]]] = {}
    table_seq: Counter[str] = Counter()

    for item in records:
        record = _normalize_record(item)
        if record is None:
            continue
        table_name = record["table"]
        raw_content = "\n".join(record["paragraphs"])
        content_hash = content_hash_of(raw_content)
        if table_name not in indexes:
            indexes[table_name] = await _load_match_index(session, table_name)
        matches = None
        for candidate_hash in content_hash_candidates(raw_content):
            matches = indexes[table_name].get(candidate_hash)
            if matches:
                break
        if matches:
            matched_id = matches[0][0]
            payload = {
                "source": supplement_name,
                "title": record["title"],
                "author": record["author_name"],
                "dynasty": record["dynasty"],
                "collection": record["collection"],
                "volume": record["volume"],
                "section": record["section"],
                "chapter": record["chapter"],
                "notes": item.get("notes"),
                "variants": item.get("variants"),
                "preface": item.get("preface"),
            }
            updates.setdefault(table_name, {})[matched_id] = payload
            stats[f"{table_name}:matched"] += 1
            continue
        stats[f"{table_name}:unmatched"] += 1
        if not allow_new:
            continue
        table_seq[table_name] += 1
        seq = table_seq[table_name]
        key = _new_key(table_name, record, used_keys, seq)
        author_id = await registry.ensure(session, record["author_name"], record["dynasty"])
        source_uid = f"{supplement_name}:{sha1_text(raw_content)[:40]}"
        row = build_poem_row(
            table_name=table_name,
            poem_key=key,
            source_uid=source_uid,
            title=record["title"],
            author_id=author_id,
            author_name=record["author_name"],
            dynasty=record["dynasty"],
            collection=record["collection"],
            volume=record["volume"],
            section=record["section"],
            chapter=record["chapter"],
            rhythmic=record["rhythmic"],
            paragraphs=record["paragraphs"],
            raw_item=record["raw_item"],
        )
        new_rows.setdefault(table_name, []).append(row)
        indexes[table_name].setdefault(content_hash, []).append(
            (0, key, record["title"], record["author_name"])
        )
        stats[f"{table_name}:added"] += 1

    for table_name, payloads in updates.items():
        await _apply_supplements(session, table_name, supplement_name, payloads)
    for table_name, rows in new_rows.items():
        await insert_poem_rows(table_name, rows, batch_size=300)
    await session.commit()
    return dict(stats)


async def import_openqts(
    source_root: Path,
    dry_run: bool = False,
    allow_new: bool = False,
) -> dict[str, Any]:
    """OpenQTS：全唐诗核对/补充 + 作者权威元数据；不覆盖主库正文。"""
    openqts_root = source_root / "OpenQTS"
    if not openqts_root.exists():
        openqts_root = source_root / "openqts"
    poems_path = openqts_root / "output" / "all_poems.json"
    authors_path = openqts_root / "output" / "authors.json"
    if not poems_path.exists():
        print("[openqts] 未找到 OpenQTS/output/all_poems.json，跳过")
        return {"skipped": True}
    print("[openqts] 读取 OpenQTS ...")
    poems = json.loads(poems_path.read_text(encoding="utf-8"))
    authors_data = json.loads(authors_path.read_text(encoding="utf-8")) if authors_path.exists() else {}
    stats: Counter[str] = Counter()
    async with database.session_factory() as session:
        registry = AuthorRegistry()
        await registry.load(session)
        # 作者权威元数据
        if isinstance(authors_data, dict):
            for name, info in authors_data.items():
                if not isinstance(info, dict):
                    continue
                canonical = str(info.get("canonical", "") or name)
                biographies = info.get("biographies") or []
                bio_texts: list[str] = []
                if isinstance(biographies, list):
                    for bio in biographies[:2]:
                        if isinstance(bio, dict) and bio.get("text"):
                            bio_texts.append(str(bio["text"]))
                registry.register_meta(
                    canonical,
                    "唐",
                    aliases=info.get("recorded_variants") if isinstance(info.get("recorded_variants"), list) else None,
                    biography="\n\n".join(bio_texts) if bio_texts else None,
                    birth_year=info.get("birth_year"),
                    death_year=info.get("death_year"),
                    birth_place=info.get("birth_place"),
                    death_place=info.get("death_place"),
                    occupations=info.get("occupations") if isinstance(info.get("occupations"), list) else None,
                    period=info.get("period"),
                    gender=info.get("gender"),
                    wikidata_id=info.get("wikidata_id"),
                    cbdb_id=info.get("cbdb_id"),
                    viaf_id=info.get("viaf_id"),
                    loc_id=info.get("loc_id"),
                    wikipedia_url=info.get("wikipedia_url"),
                    wikisource_url=info.get("wikisource_url"),
                    image_url=info.get("image_url"),
                    source_uid=str(info.get("wikidata_id", "") or canonical),
                    source_type="openqts",
                    raw_json=info,
                )
        for (name, dynasty), meta in list(registry.meta.items()):
            if meta.get("source_type") == "openqts":
                await registry.ensure(session, name, dynasty)
                await registry.update_author(
                    session,
                    name,
                    dynasty,
                    aliases=meta.get("aliases"),
                    biography=meta.get("biography"),
                    birth_year=meta.get("birth_year"),
                    death_year=meta.get("death_year"),
                    birth_place=meta.get("birth_place"),
                    death_place=meta.get("death_place"),
                    occupations=meta.get("occupations"),
                    period=meta.get("period"),
                    gender=meta.get("gender"),
                    wikidata_id=meta.get("wikidata_id"),
                    cbdb_id=meta.get("cbdb_id"),
                    viaf_id=meta.get("viaf_id"),
                    loc_id=meta.get("loc_id"),
                    wikipedia_url=meta.get("wikipedia_url"),
                    wikisource_url=meta.get("wikisource_url"),
                    image_url=meta.get("image_url"),
                    raw_json=meta.get("raw_json"),
                )
        await session.commit()
        stats["authors_updated"] = len([m for m in registry.meta.values() if m.get("source_type") == "openqts"])

        # 全唐诗匹配索引
        index = await _load_match_index(session, "poem_tangshi")
        used_keys = await load_existing_poem_keys(session)
        payloads: dict[int, dict[str, Any]] = {}
        new_rows: list[dict[str, Any]] = []
        table_seq = 0
        for item in poems:
            if not isinstance(item, dict):
                continue
            poem_lines = item.get("poem") or []
            paragraphs = [str(p) for p in poem_lines]
            raw_content = "\n".join(paragraphs)
            h = content_hash_of(raw_content)
            matches = None
            for candidate_hash in content_hash_candidates(raw_content):
                matches = index.get(candidate_hash)
                if matches:
                    break
            author_info = item.get("author") if isinstance(item.get("author"), dict) else {}
            author_name = str(author_info.get("canonical", "") or author_info.get("recorded", "") or "")
            if matches:
                payloads[matches[0][0]] = {
                    "uid": item.get("uid"),
                    "volume": item.get("volume"),
                    "title": item.get("title"),
                    "author": author_info,
                    "preface": item.get("preface"),
                    "notes": item.get("notes"),
                    "variants": item.get("variants"),
                    "part_index": item.get("part_index"),
                    "total_parts": item.get("total_parts"),
                }
                stats["matched"] += 1
                continue
            stats["unmatched"] += 1
            if not allow_new:
                continue
            table_seq += 1
            record = {
                "title": str(item.get("title", "") or ""),
                "author_name": author_name or "佚名",
                "dynasty": "唐",
                "collection": "全唐诗",
                "paragraphs": paragraphs,
                "raw_item": item,
            }
            key = _new_key("poem_tangshi", record, used_keys, table_seq)
            author_id = await registry.ensure(session, record["author_name"], "唐")
            row = build_poem_row(
                table_name="poem_tangshi",
                poem_key=key,
                source_uid=f"openqts:{item.get('uid') or sha1_text(raw_content)[:40]}",
                title=record["title"],
                author_id=author_id,
                author_name=record["author_name"],
                dynasty="唐",
                collection="全唐诗",
                paragraphs=paragraphs,
                raw_item=item,
            )
            new_rows.append(row)
            stats["added"] += 1
        if not dry_run:
            await _apply_supplements(session, "poem_tangshi", "openqts", payloads)
            if new_rows:
                await insert_poem_rows("poem_tangshi", new_rows, batch_size=300)
            await session.commit()
        else:
            await session.rollback()
    print(f"[openqts] 完成：匹配 {stats['matched']}，未匹配 {stats['unmatched']}，新增 {stats['added']}，作者 {stats['authors_updated']}")
    return dict(stats)


async def import_yuding(source_root: Path, dry_run: bool = False) -> dict[str, Any]:
    """御定全唐詩：全唐诗核对、注释/卷次补充、作者传记补充；不重复导入诗作。"""
    yuding_dir = source_root / "chinese-poetry" / "御定全唐詩" / "json"
    if not yuding_dir.exists():
        print("[yuding] 未找到 御定全唐詩/json，跳过")
        return {"skipped": True}
    print("[yuding] 读取 御定全唐詩 ...")
    stats: Counter[str] = Counter()
    async with database.session_factory() as session:
        registry = AuthorRegistry()
        await registry.load(session)
        index = await _load_match_index(session, "poem_tangshi")
        payloads: dict[int, dict[str, Any]] = {}
        author_bios: dict[str, str] = {}
        for path in sorted(yuding_dir.glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                continue
            for item in data:
                if not isinstance(item, dict):
                    continue
                author = str(item.get("author", "") or "")
                bio = str(item.get("biography", "") or "").strip()
                if author and bio and len(bio) > len(author_bios.get(author, "")):
                    author_bios[author] = bio
                paragraphs = [str(p) for p in (item.get("paragraphs") or [])]
                raw_content = "\n".join(paragraphs)
                h = content_hash_of(raw_content)
                matches = None
                for candidate_hash in content_hash_candidates(raw_content):
                    matches = index.get(candidate_hash)
                    if matches:
                        break
                if matches:
                    payloads[matches[0][0]] = {
                        "volume": item.get("volume"),
                        "no": item.get("no#"),
                        "title": item.get("title"),
                        "author": author,
                        "notes": item.get("notes"),
                        "biography": bio,
                    }
                    stats["matched"] += 1
                else:
                    stats["unmatched"] += 1
        for author, bio in author_bios.items():
            await registry.ensure(session, author, "唐")
            await registry.update_author(
                session,
                author,
                "唐",
                biography=bio,
                source_type="yuding",
            )
            stats["authors_updated"] += 1
        if not dry_run:
            await _apply_supplements(session, "poem_tangshi", "yuding", payloads)
            await session.commit()
        else:
            await session.rollback()
    print(f"[yuding] 完成：匹配 {stats['matched']}，未匹配 {stats['unmatched']}，作者补充 {stats['authors_updated']}")
    return dict(stats)


def _strip_wikitext(text_value: str) -> list[str]:
    value = re.sub(r"<!--.*?-->", "", text_value, flags=re.S)
    value = re.sub(r"-{([^{}]*)}-", r"\1", value)
    # 迭代移除嵌套模板（如 {{*|...{{ProperNoun|...}}...}}）
    previous = None
    while previous != value:
        previous = value
        value = re.sub(r"\{\{[^{}]*\}\}", "", value)
    value = value.replace("{{", "").replace("}}", "")
    value = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", value)
    value = re.sub(r"<ref[^>]*>.*?</ref>", "", value, flags=re.S)
    value = re.sub(r"<[^>]+>", "", value)
    value = value.replace("'''", "").replace("''", "")
    lines: list[str] = []
    for raw_line in value.splitlines():
        line = raw_line.strip().lstrip(":*#").strip()
        line = re.sub(r"^=+\s*|\s*=+$", "", line).strip()
        if line and not line.startswith("{{") and not line.startswith("|"):
            lines.append(line)
    return lines


TITLE_PAREN_RE = re.compile(r"[（(]([^（）()]*)[）)]")
DYNASTY_SET = {
    "漢", "汉", "魏", "晉", "晋", "宋", "齊", "齐", "梁", "陳", "陈", "隋", "唐",
    "周", "後梁", "后梁", "五代", "南北朝", "三國", "三国",
}
GENRE_SUFFIXES = (
    "首", "篇", "章", "曲", "歌", "行", "詞", "词", "賦", "赋", "操", "引", "吟", "怨",
    "樂", "乐", "解", "遍", "煞", "序", "並", "并", "同", "記", "记", "傳", "传",
    "表", "奏", "策", "贊", "赞", "銘", "铭", "頌", "颂", "箴", "誄", "诔", "碑",
    "志", "狀", "状", "檄", "移", "難", "难", "對", "对", "設", "设", "論", "论",
    "連珠", "連", "连", "九", "七", "右", "詩", "诗", "書", "书", "銘", "铭",
)


def _extract_author_from_title(title: str) -> tuple[str, str, str]:
    """从乐府诗集标题括号中提取作者/朝代，并清理标题中的作者括号。"""
    clean_title = title
    author = ""
    dynasty = ""
    for match in TITLE_PAREN_RE.finditer(title):
        content = match.group(1).strip()
        if not content:
            continue
        if content in ("古辭", "古辞"):
            author = content
            clean_title = clean_title.replace(match.group(0), "", 1).strip()
            break
        if content in ("無名氏", "无名氏"):
            author = "佚名"
            clean_title = clean_title.replace(match.group(0), "", 1).strip()
            break
        sep_match = re.match(r"^([\u4e00-\u9fff]{1,4})[·•・]([\u4e00-\u9fff]{1,8})$", content)
        if sep_match and (sep_match.group(1) in DYNASTY_SET or len(sep_match.group(1)) <= 2):
            dynasty = normalize_dynasty(sep_match.group(1))
            author = sep_match.group(2)
            clean_title = clean_title.replace(match.group(0), "", 1).strip()
            break
        if (
            2 <= len(content) <= 6
            and re.fullmatch(r"[\u4e00-\u9fff]+", content)
            and not content.startswith(("一作", "二首", "三首", "四首", "五首", "六首", "七首", "八首", "九首", "十首", "又", "並", "并"))
            and not content.endswith(GENRE_SUFFIXES)
            and not re.fullmatch(r"[一二三四五六七八九十百0-9]+首", content)
        ):
            author = content
            clean_title = clean_title.replace(match.group(0), "", 1).strip()
            break
    return clean_title, author, dynasty


def _parse_wikitext_pages(pages: list[dict[str, Any]], collection: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for page in pages:
        page_title = str(page.get("title", "") or "")
        text_value = str(page.get("text", "") or page.get("wikitext", "") or "")
        if not text_value:
            continue
        page_collection = collection
        page_short_title = page_title
        if "/" in page_title:
            prefix, suffix = page_title.split("/", 1)
            page_collection = prefix or collection
            page_short_title = suffix or page_title
        sections = re.split(r"\n(?=\s*={2,4}\s*[^=\n]+?\s*={2,4}\s*\n)", text_value)
        for section in sections:
            lines = section.splitlines()
            heading = page_short_title
            body = section
            if lines:
                first = lines[0].strip()
                m = re.match(r"^={2,4}\s*(.+?)\s*={2,4}$", first)
                if m:
                    cleaned_heading = _strip_wikitext(m.group(1))
                    heading = cleaned_heading[0] if cleaned_heading else page_short_title
                    body = "\n".join(lines[1:])
            paragraphs = _strip_wikitext(body)
            if not paragraphs:
                continue
            if all(p.strip() in ("__TOC__", "__NOTOC__") for p in paragraphs):
                continue
            if re.fullmatch(r"\d+卷", str(heading or page_short_title).strip()) and any("__TOC__" in p for p in paragraphs):
                continue
            author = ""
            dynasty = ""
            if "樂府" in page_collection or "乐府" in page_collection:
                heading, author, dynasty = _extract_author_from_title(heading or page_short_title)
            records.append(
                {
                    "title": heading or page_short_title,
                    "author": author,
                    "dynasty": dynasty,
                    "collection": page_collection,
                    "paragraphs": paragraphs,
                }
            )
    return records


def _parse_heading_blocks(text_value: str, keep_levels: set[int]) -> list[dict[str, Any]]:
    """按 MediaWiki 标题层级切块，保留 keep_levels 标题对应的正文与上级上下文。"""
    lines = text_value.splitlines()
    stack: dict[int, str] = {}
    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in lines:
        line = raw_line.strip()
        m = re.match(r"^(={1,6})\s*(.+?)\s*\1\s*$", line)
        if m:
            level = len(m.group(1))
            heading_clean = _strip_wikitext(m.group(2))
            heading = heading_clean[0] if heading_clean else m.group(2).strip()
            stack[level] = heading
            for key in list(stack.keys()):
                if key > level:
                    del stack[key]
            if level in keep_levels:
                if current is not None:
                    blocks.append(current)
                current = {
                    "title": heading,
                    "level": level,
                    "context": [stack[k] for k in sorted(stack.keys()) if k < level],
                    "lines": [],
                }
            else:
                # 非保留层级：若低于/等于当前块层级则关闭当前块；若为当前块的子标题则保留当前块继续收集正文
                if current is not None and level <= int(current["level"]):
                    blocks.append(current)
                    current = None
            continue
        if current is not None:
            current["lines"].append(raw_line)
    if current is not None:
        blocks.append(current)
    return blocks


AUTHOR_LINK_RE = re.compile(r"\[\[作者:([^|\]]+)(?:\|([^\]]+))?\]\]")
WENXUAN_MAIN_RE = re.compile(r"\{\{Main\|([^}|]+)(?:\|[^}]*)?\}\}")


def _extract_wenxuan_author(raw_body: str, title: str, paragraphs: list[str]) -> tuple[str, str, list[str]]:
    """从文選正文首行/作者链接/Main 模板提取作者，并从正文移除作者行。"""
    author = ""
    m = AUTHOR_LINK_RE.search(raw_body)
    if m:
        author = (m.group(2) or m.group(1) or "").strip()
    if not author:
        main_match = WENXUAN_MAIN_RE.search(raw_body)
        if main_match:
            main_title = main_match.group(1).strip()
            pm = re.match(r"^(.+?)\s*[（(]([\u4e00-\u9fff]{2,6})[）)]$", main_title)
            if pm:
                author = pm.group(2)
    # 标题末尾括号作者，如“公讌詩 (曹植)”
    tm = re.match(r"^(.+?)\s*[（(]([\u4e00-\u9fff]{2,6})[）)]$", title)
    if tm:
        title = tm.group(1).strip()
        if not author:
            author = tm.group(2)

    body_paragraphs = list(paragraphs)
    if body_paragraphs:
        first = body_paragraphs[0].strip()
        parts = re.split(r"[\s\u3000]+", first)
        cand = parts[0].strip()
        looks_like_author = (
            2 <= len(cand) <= 8
            and re.fullmatch(r"[\u4e00-\u9fff·・]+", cand)
            and (len(body_paragraphs) > 1 or len(parts) > 1 or len(cand) <= 4)
        )
        if looks_like_author and not author:
            author = cand
            body_paragraphs = body_paragraphs[1:]
        elif author and looks_like_author and (
            cand == author or (cand and author and cand[0] == author[0])
        ):
            body_paragraphs = body_paragraphs[1:]
    # 作者行之后的“某某注”行移出正文
    while body_paragraphs and re.fullmatch(r"[\u4e00-\u9fff]{1,8}注", body_paragraphs[0].strip()):
        body_paragraphs = body_paragraphs[1:]
    # 少量作品首行为序言，作者名在序言后（如“五言凡... / 郭景純”）
    if not author and body_paragraphs and len(body_paragraphs[0].strip()) > 30:
        for idx in range(1, min(4, len(body_paragraphs))):
            cand = body_paragraphs[idx].strip()
            if 2 <= len(cand) <= 5 and re.fullmatch(r"[\u4e00-\u9fff]+", cand):
                author = cand
                body_paragraphs = body_paragraphs[:idx] + body_paragraphs[idx + 1 :]
                break
    return author, title, body_paragraphs


def _wenxuan_records_from_blocks(blocks: list[dict[str, Any]], volume: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    context_author: dict[str, str] = {}
    for block in blocks:
        title = str(block["title"] or "").strip()
        if not title or "考異" in title or "考异" in title or "{{" in title:
            continue
        raw_body = "\n".join(block["lines"])
        paragraphs = _strip_wikitext(raw_body)
        author, title, paragraphs = _extract_wenxuan_author(raw_body, title, paragraphs)
        if author:
            context_author[title] = author
            context_author[str(block["title"] or "").strip()] = author
        elif block.get("context"):
            for ctx in reversed(block.get("context", [])):
                inherited = context_author.get(str(ctx).strip())
                if inherited:
                    author = inherited
                    break
        context = " ".join(str(x) for x in block.get("context", []))
        if not author:
            # 文選中少量作品作者未在标题/正文出现，按篇目所属组诗/卷次补全
            if "古詩一十九首" in context:
                author = ""  # 古詩十九首本即佚名
            elif "史述贊" in context or (
                "京都上" in context and title in {"兩都賦序", "西都賦", "東都賦", "明堂詩", "辟雍詩", "靈臺詩", "寶鼎詩", "白雉詩"}
            ):
                author = "班固"
            elif any(key in context for key in ("九歌", "九章", "離騷", "九辯", "招魂")):
                author = "屈原"
        if not paragraphs:
            continue
        if any(key in context for key in ("賦", "骚", "騷", "七")):
            table = "poem_fu"
        elif "樂府" in context or "乐府" in context:
            table = "poem_yuefu"
        elif "詩" in context or "诗" in context:
            table = "poem_anthology"
        else:
            table = "poem_guwen"
        records.append(
            {
                "title": title,
                "author": author or "",
                "collection": "昭明文選",
                "volume": volume,
                "section": context,
                "table": table,
                "paragraphs": paragraphs,
            }
        )
    return records


def _parse_wenxuan_page(page: dict[str, Any]) -> list[dict[str, Any]]:
    page_title = str(page.get("title", "") or "")
    text_value = str(page.get("text", "") or page.get("wikitext", "") or "")
    volume = page_title.split("/", 1)[1] if "/" in page_title else page_title
    if text_value.strip().lower().startswith("#redirect"):
        return []
    records = _wenxuan_records_from_blocks(_parse_heading_blocks(text_value, {3, 4}), volume)
    if not records:
        records = _wenxuan_records_from_blocks(_parse_heading_blocks(text_value, {2}), volume)
    if not records:
        paragraphs = _strip_wikitext(text_value)
        if paragraphs:
            records.append(
                {
                    "title": volume,
                    "collection": "昭明文選",
                    "volume": volume,
                    "table": "poem_guwen",
                    "paragraphs": paragraphs,
                }
            )
    return records


def _parse_yiwenleiju_page(page: dict[str, Any]) -> list[dict[str, Any]]:
    page_title = str(page.get("title", "") or "")
    text_value = str(page.get("text", "") or page.get("wikitext", "") or "")
    volume = page_title.split("/", 1)[1] if "/" in page_title else page_title
    blocks = _parse_heading_blocks(text_value, {2})
    records: list[dict[str, Any]] = []
    for block in blocks:
        paragraphs = _strip_wikitext("\n".join(block["lines"]))
        if not paragraphs:
            continue
        records.append(
            {
                "title": f"{volume}·{block['title']}",
                "collection": "藝文類聚",
                "volume": volume,
                "section": str(block["title"]),
                "table": "poem_anthology",
                "paragraphs": paragraphs,
            }
        )
    if not records:
        paragraphs = _strip_wikitext(text_value)
        if paragraphs:
            records.append(
                {
                    "title": volume,
                    "collection": "藝文類聚",
                    "volume": volume,
                    "table": "poem_anthology",
                    "paragraphs": paragraphs,
                }
            )
    return records


def _parse_chuxueji_page(page: dict[str, Any]) -> list[dict[str, Any]]:
    page_title = str(page.get("title", "") or "")
    text_value = str(page.get("text", "") or page.get("wikitext", "") or "")
    volume = page_title.split("/", 1)[1] if "/" in page_title else page_title
    blocks = _parse_heading_blocks(text_value, {2})
    records: list[dict[str, Any]] = []
    for block in blocks:
        paragraphs = _strip_wikitext("\n".join(block["lines"]))
        if not paragraphs:
            continue
        records.append(
            {
                "title": f"{volume}·{block['title']}",
                "collection": "初學記",
                "volume": volume,
                "section": str(block["title"]),
                "table": "poem_anthology",
                "paragraphs": paragraphs,
            }
        )
    if not records:
        paragraphs = _strip_wikitext(text_value)
        if paragraphs:
            records.append(
                {
                    "title": volume,
                    "collection": "初學記",
                    "volume": volume,
                    "table": "poem_anthology",
                    "paragraphs": paragraphs,
                }
            )
    return records


def _parse_guwenyuan_page(page: dict[str, Any]) -> list[dict[str, Any]]:
    """古文苑（四库本）：SK anchor 交替标记作者与篇名，按上下文还原作者/标题/正文。"""
    page_title = str(page.get("title", "") or "")
    text_value = str(page.get("text", "") or page.get("wikitext", "") or "")
    text_value = re.sub(r"<!--.*?-->", "", text_value, flags=re.S)
    volume = page_title.split("/", 1)[1] if "/" in page_title else page_title
    records: list[dict[str, Any]] = []
    current_author = ""
    current_title = ""
    current_paragraphs: list[str] = []

    def flush() -> None:
        nonlocal current_author, current_title, current_paragraphs
        paragraphs = list(current_paragraphs)
        if not current_author and paragraphs:
            cand = paragraphs[0].strip()
            if (
                2 <= len(cand) <= 4
                and re.fullmatch(r"[\u4e00-\u9fff]+", cand)
                and (len(paragraphs) > 1 or cand.endswith(("舒", "固", "雄", "炎", "瑗", "粲", "融", "衡")))
            ):
                current_author = cand
                paragraphs = paragraphs[1:]
        if current_title and paragraphs:
            records.append(
                {
                    "title": current_title,
                    "author": current_author,
                    "collection": "古文苑",
                    "volume": volume,
                    "section": current_title,
                    "table": "poem_anthology",
                    "paragraphs": paragraphs,
                }
            )
        current_title = ""
        current_paragraphs = []

    def is_author_anchor(anchor: str) -> bool:
        value = anchor.strip()
        if not value or len(value) > 4:
            return False
        if re.search(r"[，。！？；：、]", value):
            return False
        if value.startswith(("右", "其", "第", "卷", "古文苑")):
            return False
        if value.endswith(GENRE_SUFFIXES):
            return False
        return bool(re.fullmatch(r"[\u4e00-\u9fff·・]+", value))

    skip_line_re = re.compile(r"^(欽定四庫全書|古文苑[巻卷]|.*章樵.*|.*註箴.*|.*注箴.*)$")
    anchor_re = re.compile(r"(\{\{SK anchor\|[^}]+\}\})")
    for raw_line in text_value.splitlines():
        for part in anchor_re.split(raw_line):
            if not part:
                continue
            anchor_match = re.fullmatch(r"\{\{SK anchor\|([^}]+)\}\}", part.strip())
            if anchor_match:
                anchor = anchor_match.group(1).strip()
                if re.fullmatch(r"右[一二三四五六七八九十]+", anchor):
                    continue
                if is_author_anchor(anchor):
                    flush()
                    current_author = anchor
                    continue
                if anchor.endswith(GENRE_SUFFIXES) or len(anchor) <= 4:
                    flush()
                    current_title = anchor
                    continue
                if current_title:
                    current_paragraphs.append(anchor)
                continue
            cleaned = _strip_wikitext(part)
            for line in cleaned:
                line = line.strip()
                if not line or skip_line_re.match(line) or line.startswith("Category:"):
                    continue
                if not current_title:
                    current_title = line
                else:
                    current_paragraphs.append(line)
    flush()
    if not records:
        paragraphs = _strip_wikitext(text_value)
        if paragraphs:
            records.append(
                {
                    "title": volume,
                    "collection": "古文苑",
                    "volume": volume,
                    "table": "poem_anthology",
                    "paragraphs": paragraphs,
                }
            )
    return records


def _records_from_pages(pages: list[dict[str, Any]], collection: str = "") -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for page in pages:
        title = str(page.get("title", "") or "")
        if title.startswith("昭明文選/"):
            records.extend(_parse_wenxuan_page(page))
        elif title.startswith("藝文類聚/"):
            records.extend(_parse_yiwenleiju_page(page))
        elif title.startswith("初學記/"):
            records.extend(_parse_chuxueji_page(page))
        elif title.startswith("古文苑"):
            records.extend(_parse_guwenyuan_page(page))
        else:
            records.extend(_parse_wikitext_pages([page], collection or title.split("/", 1)[0]))
    return records


async def _curl_json(url: str) -> dict[str, Any] | None:
    """优先用系统 curl 拉取 JSON（兼容本机代理环境），失败回退 httpx。"""
    curl_bin = shutil.which("curl.exe") or shutil.which("curl")
    if curl_bin:
        try:
            proc = await asyncio.create_subprocess_exec(
                curl_bin,
                "-k",
                "--ssl-no-revoke",
                "-s",
                "--max-time",
                "30",
                url,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _stderr = await proc.communicate()
            if stdout:
                return json.loads(stdout.decode("utf-8", errors="ignore"))
        except Exception:  # noqa: BLE001
            pass
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True, verify=False) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.json()
    except Exception:  # noqa: BLE001
        return None


async def _fetch_wikisource_pages(titles: list[str], cache_dir: Path) -> list[dict[str, Any]]:
    """批量拉取维基文库页面正文（每批 10 个标题），已缓存页面直接复用。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    missing: list[str] = []
    for title in titles:
        cache_file = cache_dir / f"{sha1_text(title)}.json"
        if not cache_file.exists():
            missing.append(title)
    for chunk in _chunks(missing, 10):
        params = {
            "action": "query",
            "prop": "revisions",
            "rvprop": "content",
            "rvslots": "main",
            "titles": "|".join(chunk),
            "format": "json",
            "formatversion": "2",
        }
        url = "https://zh.wikisource.org/w/api.php?" + urllib.parse.urlencode(params)
        data: dict[str, Any] | None = None
        for attempt in range(3):
            data = await _curl_json(url)
            if data is not None:
                break
            await asyncio.sleep(3.0 * (attempt + 1))
        if data is None:
            print(f"[wikisource] 批量拉取失败（已重试 3 次）：{chunk[:2]}...")
            continue
        for page in (data.get("query") or {}).get("pages", []):
            if not isinstance(page, dict):
                continue
            title = str(page.get("title", "") or "")
            revisions = page.get("revisions") or []
            if not title or not revisions:
                continue
            rev = revisions[0]
            slots = rev.get("slots") or {}
            main = slots.get("main") or {}
            text_value = main.get("content") or rev.get("content") or ""
            if not text_value:
                continue
            cache_file = cache_dir / f"{sha1_text(title)}.json"
            cache_file.write_text(
                json.dumps([{"title": title, "text": text_value}], ensure_ascii=False),
                encoding="utf-8",
            )
        await asyncio.sleep(1.0)
    pages: list[dict[str, Any]] = []
    for title in titles:
        cache_file = cache_dir / f"{sha1_text(title)}.json"
        if cache_file.exists():
            try:
                pages.extend(json.loads(cache_file.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
    return pages


async def _list_wikisource_prefix(prefix: str, limit: int = 120) -> list[str]:
    titles: list[str] = []
    cont = ""
    while len(titles) < limit:
        params = {
            "action": "query",
            "list": "allpages",
            "apprefix": prefix,
            "aplimit": "50",
            "format": "json",
            "formatversion": "2",
        }
        if cont:
            params["apcontinue"] = cont
        url = "https://zh.wikisource.org/w/api.php?" + urllib.parse.urlencode(params)
        data = await _curl_json(url)
        if data is None:
            break
        query = data.get("query") or {}
        pages = query.get("allpages") or []
        for page in pages:
            if isinstance(page, dict) and page.get("title"):
                titles.append(str(page["title"]))
        cont = str(data.get("continue", {}).get("apcontinue", "") or "")
        if not cont or not pages:
            break
        await asyncio.sleep(0.15)
    return titles[:limit]


async def import_wikisource(
    source_root: Path,
    cache_dir: Path,
    online: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """维基文库补充：优先读取本地 JSON/wikitext 缓存，online=True 时按配置批量拉取。"""
    wikisource_dir = source_root / "wikisource"
    records: list[dict[str, Any]] = []
    if wikisource_dir.exists():
        for path in sorted(wikisource_dir.glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            collection = path.stem
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict):
                        if "pages" in item:
                            records.extend(_records_from_pages(item["pages"], collection))
                        else:
                            item.setdefault("collection", collection)
                            records.append(item)
            elif isinstance(data, dict) and "pages" in data:
                records.extend(_records_from_pages(data["pages"], collection))
    cached_dir = cache_dir / "wikisource"
    if online:
        # 一次性覆盖缺失的乐府/经部/总集/类书源；已缓存页面不重复请求
        prefixes = [
            ("樂府詩集", 120),
            ("昭明文選", 80),
            ("藝文類聚", 120),
            ("古文苑 (四庫全書本)", 40),
            ("初學記", 40),
            ("尚書", 120),
            ("禮記", 120),
            ("周易", 120),
            ("春秋經", 40),
        ]
        for prefix, limit in prefixes:
            titles = await _list_wikisource_prefix(prefix + "/", limit)
            titles = [
                t for t in titles
                if "全覽" not in t and not t.endswith("/序") and not t.endswith("/後序") and not t.endswith("/目録")
            ]
            if not titles:
                continue
            await _fetch_wikisource_pages(titles, cached_dir)
    def _load_cache_pages() -> list[dict[str, Any]]:
        loaded: list[dict[str, Any]] = []
        if not cached_dir.exists():
            return loaded
        for path in sorted(cached_dir.glob("*.json")):
            try:
                pages_in_file = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(pages_in_file, list):
                for page in pages_in_file:
                    if isinstance(page, dict):
                        loaded.append(page)
        return loaded

    cached_pages = _load_cache_pages()
    if online:
        # 处理 {{:子页面}} 嵌入：补抓被嵌入页面并最多解析两轮
        for _ in range(2):
            by_title = {str(p.get("title", "")): str(p.get("text", "")) for p in cached_pages}
            targets: list[str] = []
            for page in cached_pages:
                text_value = str(page.get("text", "") or "")
                m = re.match(r"^\s*\{\{:\s*([^}]+?)\s*\}\}\s*$", text_value)
                if m:
                    target = m.group(1).strip()
                    if target and target not in by_title and target not in targets:
                        targets.append(target)
            if not targets:
                break
            await _fetch_wikisource_pages(targets, cached_dir)
            cached_pages = _load_cache_pages()
    page_text_by_title = {
        str(p.get("title", "")): str(p.get("text", "")) for p in cached_pages
    }
    for page in cached_pages:
        title = str(page.get("title", "") or "")
        # 只解析配置的作品前缀；被嵌入抓取来的子页面（如 清華大學藏戰國竹簡/厚父）仅用于替换正文
        if not any(title.startswith(prefix) for prefix in WIKISOURCE_WORK_PREFIXES):
            continue
        effective = page
        text_value = str(page.get("text", "") or "")
        m = re.match(r"^\s*\{\{:\s*([^}]+?)\s*\}\}\s*$", text_value)
        if m and m.group(1).strip() in page_text_by_title:
            effective = {"title": page.get("title", ""), "text": page_text_by_title[m.group(1).strip()]}
        records.extend(_records_from_pages([effective]))
    if not records:
        print("[wikisource] 无可用本地数据（可放入 source_dir/wikisource/*.json 或加 --online）")
        return {"records": 0}
    async with database.session_factory() as session:
        registry = AuthorRegistry()
        await registry.load(session)
        used_keys = await load_existing_poem_keys(session)
        stats = await _insert_generic_records(records, "wikisource", registry, session, used_keys, allow_new=True)
    print(f"[wikisource] 完成：{stats}")
    return stats


def _parse_tei_file(path: Path, collection: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        tree = ET.parse(path)
    except ET.ParseError:
        return records
    root = tree.getroot()
    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        if tag != "div":
            continue
        div_type = elem.attrib.get("type", "")
        if div_type not in ("chapter", "section", "poem", "juan", ""):
            continue
        title = ""
        paragraphs: list[str] = []
        for child in list(elem):
            child_tag = child.tag.split("}")[-1]
            if child_tag == "head" and not title:
                title = "".join(child.itertext()).strip()
            elif child_tag in ("p", "l", "lg"):
                text_value = "".join(child.itertext()).strip()
                if text_value:
                    paragraphs.append(text_value)
        if paragraphs:
            records.append(
                {
                    "title": title or path.stem,
                    "collection": collection,
                    "chapter": title,
                    "paragraphs": paragraphs,
                }
            )
    return records


async def import_kanripo(source_root: Path, dry_run: bool = False) -> dict[str, Any]:
    """Kanripo 补充：解析本地 kanripo 目录下 JSON / TEI XML / TXT。"""
    kanripo_dir = source_root / "kanripo"
    if not kanripo_dir.exists():
        print("[kanripo] 未找到 source_dir/kanripo，跳过")
        return {"records": 0}
    records: list[dict[str, Any]] = []
    for path in sorted(kanripo_dir.rglob("*")):
        if not path.is_file():
            continue
        collection = path.parent.name or path.stem
        if path.suffix.lower() == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict):
                        item.setdefault("collection", collection)
                        records.append(item)
            elif isinstance(data, dict):
                data.setdefault("collection", collection)
                records.append(data)
        elif path.suffix.lower() == ".xml":
            records.extend(_parse_tei_file(path, collection))
        elif path.suffix.lower() in (".txt", ".md"):
            paragraphs = [line.strip() for line in path.read_text(encoding="utf-8", errors="ignore").splitlines() if line.strip()]
            if paragraphs:
                records.append(
                    {
                        "title": paragraphs[0][:80] or path.stem,
                        "collection": collection,
                        "paragraphs": paragraphs[1:] or paragraphs,
                    }
                )
    if not records:
        print("[kanripo] 无可用本地记录")
        return {"records": 0}
    async with database.session_factory() as session:
        registry = AuthorRegistry()
        await registry.load(session)
        used_keys = await load_existing_poem_keys(session)
        stats = await _insert_generic_records(records, "kanripo", registry, session, used_keys, allow_new=True)
    print(f"[kanripo] 完成：{stats}")
    return stats


QUANHANFU_WIKISOURCE_TITLES: list[str] = [
    "子虛賦",
    "上林賦",
    "長門賦",
    "歸田賦",
    "登樓賦",
    "洛神賦",
    "風賦",
    "高唐賦",
    "神女賦",
    "弔屈原賦",
    "鵩鳥賦",
    "蕪城賦",
    "別賦",
    "恨賦",
]

NON_HAN_FU_TITLES = {"洛神賦", "登樓賦", "蕪城賦", "別賦", "恨賦"}


def _parse_fu_page(page: dict[str, Any]) -> dict[str, Any] | None:
    title = str(page.get("title", "") or "")
    text_value = str(page.get("text", "") or page.get("wikitext", "") or "")
    if not text_value:
        return None
    m = re.search(r"\|\s*author\s*=\s*([^\n|]+)", text_value)
    author = normalize_author_name(m.group(1).strip()) if m else ""
    paragraphs = [p for p in _strip_wikitext(text_value) if p != title]
    if not paragraphs:
        return None
    is_han = title not in NON_HAN_FU_TITLES
    return {
        "title": title,
        "author": author,
        "dynasty": "汉" if is_han else "",
        "collection": "全漢賦" if is_han else "赋",
        "table": "poem_fu",
        "paragraphs": paragraphs,
    }


async def import_quanhanfu(
    source_root: Path,
    cache_dir: Path | None = None,
    online: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """全漢賦/赋：读取本地类书辑录 JSON/TXT，并可在 online 时从维基文库补抓赋作。"""
    dir_path = source_root / "quanhanfu"
    records: list[dict[str, Any]] = []
    if dir_path.exists():
        for path in sorted(dir_path.rglob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            items = data if isinstance(data, list) else [data]
            for item in items:
                if isinstance(item, dict):
                    item.setdefault("collection", "全漢賦")
                    item.setdefault("table", "poem_fu")
                    records.append(item)
        for path in sorted(dir_path.rglob("*.txt")):
            paragraphs = [line.strip() for line in path.read_text(encoding="utf-8", errors="ignore").splitlines() if line.strip()]
            if paragraphs:
                records.append(
                    {
                        "title": paragraphs[0][:80] or path.stem,
                        "collection": "全漢賦",
                        "table": "poem_fu",
                        "paragraphs": paragraphs[1:] or paragraphs,
                    }
                )
    fu_cache = (cache_dir or (BACKEND_ROOT / "logs" / "poetry_cache")) / "quanhanfu"
    pages: list[dict[str, Any]] = []
    if online:
        pages = await _fetch_wikisource_pages(QUANHANFU_WIKISOURCE_TITLES, fu_cache)
    elif fu_cache.exists():
        for cache_file in sorted(fu_cache.glob("*.json")):
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(cached, list):
                pages.extend(p for p in cached if isinstance(p, dict))
    if pages:
        online_records: list[dict[str, Any]] = []
        for page in pages:
            rec = _parse_fu_page(page)
            if rec is not None:
                online_records.append(rec)
        if online_records:
            records = online_records
    if not records:
        print("[quanhanfu] 未找到 source_dir/quanhanfu 类书辑录数据，跳过")
        return {"records": 0}
    async with database.session_factory() as session:
        registry = AuthorRegistry()
        await registry.load(session)
        used_keys = await load_existing_poem_keys(session)
        stats = await _insert_generic_records(records, "quanhanfu", registry, session, used_keys, allow_new=True)
    print(f"[quanhanfu] 完成：{stats}")
    return stats


async def import_external_authors(
    source_root: Path,
    cache_dir: Path,
    online: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """外部作者库：读取 Wikidata/CBDB 本地缓存，online=True 时用 Wikidata API 补充实体标签。"""
    stats: Counter[str] = Counter()
    external: list[dict[str, Any]] = []
    for candidate in (
        source_root / "authors_external.json",
        source_root / "wikidata" / "authors.json",
        source_root / "cbdb" / "authors.json",
    ):
        if candidate.exists():
            data = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(data, list):
                external.extend([x for x in data if isinstance(x, dict)])
            elif isinstance(data, dict):
                external.extend([v for v in data.values() if isinstance(v, dict)])

    async with database.session_factory() as session:
        registry = AuthorRegistry()
        await registry.load(session)
        for item in external:
            name = str(item.get("name", "") or item.get("canonical", "") or "")
            if not name:
                continue
            dynasty = normalize_dynasty(str(item.get("dynasty", "") or ""))
            await registry.ensure(session, name, dynasty)
            await registry.update_author(
                session,
                name,
                dynasty,
                aliases=item.get("aliases"),
                biography=item.get("biography"),
                birth_year=item.get("birth_year"),
                death_year=item.get("death_year"),
                birth_place=item.get("birth_place"),
                death_place=item.get("death_place"),
                occupations=item.get("occupations"),
                period=item.get("period"),
                gender=item.get("gender"),
                wikidata_id=item.get("wikidata_id"),
                cbdb_id=item.get("cbdb_id"),
                viaf_id=item.get("viaf_id"),
                loc_id=item.get("loc_id"),
                wikipedia_url=item.get("wikipedia_url"),
                wikisource_url=item.get("wikisource_url"),
                image_url=item.get("image_url"),
                source_uid=str(item.get("wikidata_id", "") or name),
                source_type=str(item.get("source_type", "external")),
                raw_json=item,
            )
            stats["local_updated"] += 1

        # Wikidata 元数据：在线补抓缺失 QID，离线/缓存命中时复用本地缓存
        result = await session.execute(
            select(PoemAuthor.id, PoemAuthor.name, PoemAuthor.dynasty, PoemAuthor.wikidata_id)
            .where(PoemAuthor.wikidata_id != "")
        )
        rows = result.all()
        qids = sorted({str(r[3]) for r in rows if str(r[3]).startswith("Q")})
        cache_path = cache_dir / "wikidata_entities.json"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cached: dict[str, Any] = {}
        if cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cached = {}
        missing = [q for q in qids if q not in cached]
        if online and missing:
            for chunk in _chunks(missing, 50):
                params = {
                    "action": "wbgetentities",
                    "ids": "|".join(chunk),
                    "props": "labels|descriptions|sitelinks",
                    "languages": "zh|en",
                    "sitefilter": "zhwiki|zhwikisource",
                    "format": "json",
                }
                url = "https://www.wikidata.org/w/api.php?" + urllib.parse.urlencode(params)
                data = await _curl_json(url)
                if data is None:
                    print("[authors] Wikidata 批量请求失败")
                    continue
                entities = data.get("entities") or {}
                cached.update(entities)
                await asyncio.sleep(0.15)
            cache_path.write_text(json.dumps(cached, ensure_ascii=False), encoding="utf-8")
        if cached:
            for row in rows:
                qid = str(row[3])
                entity = cached.get(qid)
                if not isinstance(entity, dict):
                    continue
                labels = entity.get("labels") or {}
                descriptions = entity.get("descriptions") or {}
                sitelinks = entity.get("sitelinks") or {}
                en_label = ((labels.get("en") or {}).get("value") or "") if isinstance(labels, dict) else ""
                zh_desc = ((descriptions.get("zh") or {}).get("value") or "") if isinstance(descriptions, dict) else ""
                wikipedia_url = ""
                wikisource_url = ""
                if isinstance(sitelinks, dict):
                    zhwiki = sitelinks.get("zhwiki") or {}
                    if isinstance(zhwiki, dict) and zhwiki.get("title"):
                        wikipedia_url = "https://zh.wikipedia.org/wiki/" + urllib.parse.quote(str(zhwiki["title"]))
                    zhws = sitelinks.get("zhwikisource") or {}
                    if isinstance(zhws, dict) and zhws.get("title"):
                        wikisource_url = "https://zh.wikisource.org/wiki/" + urllib.parse.quote(str(zhws["title"]))
                await registry.update_author(
                    session,
                    str(row[1]),
                    str(row[2]),
                    wikipedia_url=wikipedia_url or None,
                    wikisource_url=wikisource_url or None,
                    raw_json={"wikidata_label_en": en_label, "wikidata_description_zh": zh_desc, "wikidata_qid": qid},
                )
                stats["wikidata_enriched"] += 1
            await session.commit()
        if dry_run:
            await session.rollback()
        else:
            await session.commit()
    print(f"[authors] 完成：本地外部作者 {stats['local_updated']}，Wikidata 补充 {stats['wikidata_enriched']}")
    return dict(stats)


# 供外部调用时避免未使用警告
__all__ = [
    "import_openqts",
    "import_yuding",
    "import_wikisource",
    "import_kanripo",
    "import_quanhanfu",
    "import_external_authors",
    "POEM_TABLE_NAMES",
]
