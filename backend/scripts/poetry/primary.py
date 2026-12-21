"""第 1 轮主库导入：chinese-poetry 结构化集合 + 四书五经/论语/蒙学。"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import bindparam, text

from .common import (
    AuthorRegistry,
    author_key_part,
    build_base_name,
    build_poem_row,
    clean_title_and_body,
    content_hash_of,
    insert_poem_rows,
    normalize_author_name,
    normalize_dynasty,
    reset_poetry_tables,
    sha1_text,
    truncate_poem_key,
)

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.db import database  # noqa: E402
from app.models.poetry import POEM_TABLE_CODES  # noqa: E402

POEM_TABLE_NAMES = list(POEM_TABLE_CODES.keys())


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _split_author_dynasty(value: str, default_dynasty: str) -> tuple[str, str]:
    raw = (value or "").strip()
    for sep in ("：", ":"):
        if sep in raw:
            dyn, name = raw.split(sep, 1)
            return normalize_author_name(name), normalize_dynasty(dyn) or default_dynasty
    return normalize_author_name(raw), normalize_dynasty(default_dynasty)


def _source_uid(item: dict[str, Any], table: str, collection: str, title: str, author: str, raw: str) -> str:
    source_id = item.get("id")
    if source_id:
        return str(source_id)
    return sha1_text(f"{table}|{collection}|{title}|{author}|{raw}")


def _record(
    *,
    table: str,
    title: str,
    author_name: str,
    dynasty: str,
    collection: str,
    paragraphs: list[str],
    raw_item: dict[str, Any],
    volume: str = "",
    section: str = "",
    chapter: str = "",
    rhythmic: str = "",
    source_uid: str = "",
) -> dict[str, Any]:
    clean_author = normalize_author_name(author_name) or "佚名"
    clean_dynasty = normalize_dynasty(dynasty)
    clean_title, clean_paragraphs, _title_notes = clean_title_and_body(
        str(title or ""),
        [str(p) for p in paragraphs if p is not None and str(p).strip() != ""],
        table,
    )
    raw_content = "\n".join(clean_paragraphs)
    uid = source_uid or _source_uid(raw_item, table, collection, clean_title, clean_author, raw_content)
    return {
        "table": table,
        "source_uid": uid,
        "title": clean_title,
        "author_name": clean_author,
        "dynasty": clean_dynasty,
        "collection": collection,
        "volume": volume,
        "section": section,
        "chapter": chapter,
        "rhythmic": rhythmic,
        "paragraphs": clean_paragraphs,
        "raw_item": raw_item,
    }


def _iter_poet_files(root: Path, pattern: str, table: str, dynasty: str, collection: str) -> Iterator[dict[str, Any]]:
    for path in sorted((root / "全唐诗").glob(pattern)):
        data = _read_json(path)
        if not isinstance(data, list):
            continue
        for item in data:
            if not isinstance(item, dict):
                continue
            paragraphs = item.get("paragraphs") or []
            yield _record(
                table=table,
                title=str(item.get("title", "")),
                author_name=str(item.get("author", "")),
                dynasty=dynasty,
                collection=collection,
                paragraphs=[str(p) for p in paragraphs],
                raw_item=item,
            )


def _iter_songci(root: Path) -> Iterator[dict[str, Any]]:
    for path in sorted((root / "宋词").glob("ci.song.*.json")):
        data = _read_json(path)
        if not isinstance(data, list):
            continue
        for item in data:
            if not isinstance(item, dict):
                continue
            rhythmic = str(item.get("rhythmic", "") or "")
            title = rhythmic or str(item.get("title", "") or "")
            yield _record(
                table="poem_songci",
                title=title,
                author_name=str(item.get("author", "")),
                dynasty="宋",
                collection="全宋词",
                paragraphs=[str(p) for p in (item.get("paragraphs") or [])],
                raw_item=item,
                rhythmic=rhythmic,
            )


def _iter_wudaici(root: Path) -> Iterator[dict[str, Any]]:
    huajian_dir = root / "五代诗词" / "huajianji"
    if huajian_dir.exists():
        for path in sorted(huajian_dir.glob("*.json")):
            data = _read_json(path)
            if not isinstance(data, list):
                continue
            for item in data:
                if not isinstance(item, dict):
                    continue
                yield _record(
                    table="poem_wudaici",
                    title=str(item.get("title", "") or item.get("rhythmic", "")),
                    author_name=str(item.get("author", "")),
                    dynasty="五代",
                    collection="花间集",
                    paragraphs=[str(p) for p in (item.get("paragraphs") or [])],
                    raw_item=item,
                    rhythmic=str(item.get("rhythmic", "") or ""),
                )
    nantang_path = root / "五代诗词" / "nantang" / "poetrys.json"
    if nantang_path.exists():
        data = _read_json(nantang_path)
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                rhythmic = str(item.get("rhythmic", "") or "")
                yield _record(
                    table="poem_wudaici",
                    title=str(item.get("title", "") or rhythmic),
                    author_name=str(item.get("author", "")),
                    dynasty="五代",
                    collection="南唐二主词",
                    paragraphs=[str(p) for p in (item.get("paragraphs") or [])],
                    raw_item=item,
                    rhythmic=rhythmic,
                )


def _iter_yuanqu(root: Path) -> Iterator[dict[str, Any]]:
    path = root / "元曲" / "yuanqu.json"
    if not path.exists():
        return
    data = _read_json(path)
    if not isinstance(data, list):
        return
    for item in data:
        if not isinstance(item, dict):
            continue
        yield _record(
            table="poem_yuanqu",
            title=str(item.get("title", "")),
            author_name=str(item.get("author", "")),
            dynasty="元",
            collection="元曲",
            paragraphs=[str(p) for p in (item.get("paragraphs") or [])],
            raw_item=item,
        )


def _iter_shijing(root: Path) -> Iterator[dict[str, Any]]:
    path = root / "诗经" / "shijing.json"
    if not path.exists():
        return
    data = _read_json(path)
    if not isinstance(data, list):
        return
    for item in data:
        if not isinstance(item, dict):
            continue
        chapter = str(item.get("chapter", "") or "")
        section = str(item.get("section", "") or "")
        full_section = f"{chapter}·{section}" if chapter and section else (chapter or section)
        yield _record(
            table="poem_shijing",
            title=str(item.get("title", "")),
            author_name="佚名",
            dynasty="先秦",
            collection="诗经",
            paragraphs=[str(p) for p in (item.get("content") or [])],
            raw_item=item,
            section=full_section,
            chapter=chapter,
        )


def _iter_chuci(root: Path) -> Iterator[dict[str, Any]]:
    path = root / "楚辞" / "chuci.json"
    if not path.exists():
        return
    data = _read_json(path)
    if not isinstance(data, list):
        return
    han_authors = {"淮南小山", "东方朔", "刘向", "王逸", "严忌", "贾谊", "刘安"}
    for item in data:
        if not isinstance(item, dict):
            continue
        author = str(item.get("author", "") or "佚名")
        dynasty = "汉" if author in han_authors else "先秦"
        yield _record(
            table="poem_chuci",
            title=str(item.get("title", "")),
            author_name=author,
            dynasty=dynasty,
            collection="楚辞",
            paragraphs=[str(p) for p in (item.get("content") or [])],
            raw_item=item,
            section=str(item.get("section", "") or ""),
        )


def _iter_anthology(root: Path) -> Iterator[dict[str, Any]]:
    nalan_path = root / "纳兰性德" / "纳兰性德诗集.json"
    if nalan_path.exists():
        data = _read_json(nalan_path)
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                paragraphs = item.get("paragraphs") or item.get("para") or []
                yield _record(
                    table="poem_anthology",
                    title=str(item.get("title", "")),
                    author_name=str(item.get("author", "") or "纳兰性德"),
                    dynasty="清",
                    collection="纳兰性德",
                    paragraphs=[str(p) for p in paragraphs],
                    raw_item=item,
                )
    caocao_path = root / "曹操诗集" / "caocao.json"
    if caocao_path.exists():
        data = _read_json(caocao_path)
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                yield _record(
                    table="poem_anthology",
                    title=str(item.get("title", "")),
                    author_name="曹操",
                    dynasty="汉",
                    collection="曹操诗集",
                    paragraphs=[str(p) for p in (item.get("paragraphs") or [])],
                    raw_item=item,
                )
    return


def _iter_guwen(root: Path) -> Iterator[dict[str, Any]]:
    path = root / "蒙学" / "guwenguanzhi.json"
    if not path.exists():
        return
    data = _read_json(path)
    if not isinstance(data, dict):
        return
    for volume in data.get("content") or []:
        if not isinstance(volume, dict):
            continue
        volume_title = str(volume.get("title", "") or "")
        for article in volume.get("content") or []:
            if not isinstance(article, dict):
                continue
            author_name, dynasty = _split_author_dynasty(str(article.get("author", "") or ""), "先秦")
            raw_item = dict(article)
            raw_item["_volume"] = volume_title
            yield _record(
                table="poem_guwen",
                title=str(article.get("chapter", "") or ""),
                author_name=author_name or "佚名",
                dynasty=dynasty or "先秦",
                collection="古文观止",
                paragraphs=[str(p) for p in (article.get("paragraphs") or [])],
                raw_item=raw_item,
                volume=volume_title,
                section=str(article.get("source", "") or ""),
                chapter=str(article.get("chapter", "") or ""),
            )


def _iter_classics(root: Path) -> Iterator[dict[str, Any]]:
    lunyu_path = root / "论语" / "lunyu.json"
    if lunyu_path.exists():
        data = _read_json(lunyu_path)
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                chapter = str(item.get("chapter", "") or "")
                yield _record(
                    table="poem_classics",
                    title=chapter,
                    author_name="孔子弟子及再传弟子",
                    dynasty="先秦",
                    collection="论语",
                    paragraphs=[str(p) for p in (item.get("paragraphs") or [])],
                    raw_item=item,
                    chapter=chapter,
                )
    for filename, collection, author in (
        ("daxue.json", "大学", "曾子"),
        ("zhongyong.json", "中庸", "子思"),
    ):
        path = root / "四书五经" / filename
        if not path.exists():
            continue
        item = _read_json(path)
        if isinstance(item, dict):
            chapter = str(item.get("chapter", "") or collection)
            yield _record(
                table="poem_classics",
                title=chapter,
                author_name=author,
                dynasty="先秦",
                collection=collection,
                paragraphs=[str(p) for p in (item.get("paragraphs") or [])],
                raw_item=item,
                chapter=chapter,
            )
    mengzi_path = root / "四书五经" / "mengzi.json"
    if mengzi_path.exists():
        data = _read_json(mengzi_path)
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                chapter = str(item.get("chapter", "") or "")
                yield _record(
                    table="poem_classics",
                    title=chapter,
                    author_name="孟子",
                    dynasty="先秦",
                    collection="孟子",
                    paragraphs=[str(p) for p in (item.get("paragraphs") or [])],
                    raw_item=item,
                    chapter=chapter,
                )


def _iter_mengxue(root: Path) -> Iterator[dict[str, Any]]:
    meng_dir = root / "蒙学"
    if not meng_dir.exists():
        return
    simple_books = [
        ("sanzijing-traditional.json", "三字经", "王應麟", "宋"),
        ("baijiaxing.json", "百家姓", "佚名", "宋"),
        ("qianziwen.json", "千字文", "周興嗣", "南北朝"),
        ("zhuzijiaxun.json", "朱子家训", "朱柏廬", "清"),
    ]
    for filename, collection, author, dynasty in simple_books:
        path = meng_dir / filename
        if not path.exists():
            continue
        item = _read_json(path)
        if isinstance(item, dict):
            yield _record(
                table="poem_mengxue",
                title=str(item.get("title", "") or collection),
                author_name=str(item.get("author", "") or author),
                dynasty=dynasty,
                collection=collection,
                paragraphs=[str(p) for p in (item.get("paragraphs") or [])],
                raw_item=item,
            )
    dizigui_path = meng_dir / "dizigui.json"
    if dizigui_path.exists():
        item = _read_json(dizigui_path)
        if isinstance(item, dict):
            author = str(item.get("author", "") or "李毓秀")
            for chapter in item.get("content") or []:
                if not isinstance(chapter, dict):
                    continue
                chapter_name = str(chapter.get("chapter", "") or "")
                yield _record(
                    table="poem_mengxue",
                    title=chapter_name,
                    author_name=author,
                    dynasty="清",
                    collection="弟子规",
                    paragraphs=[str(p) for p in (chapter.get("paragraphs") or [])],
                    raw_item=chapter,
                    chapter=chapter_name,
                )
    nested_books = [
        ("shenglvqimeng.json", "声律启蒙", "車萬育", "清"),
        ("youxueqionglin.json", "幼学琼林", "程登吉", "明"),
        ("zengguangxianwen.json", "增广贤文", "佚名", "明"),
    ]
    for filename, collection, default_author, dynasty in nested_books:
        path = meng_dir / filename
        if not path.exists():
            continue
        item = _read_json(path)
        if not isinstance(item, dict):
            continue
        author = str(item.get("author", "") or default_author)
        volumes = item.get("content") or []
        if volumes and isinstance(volumes[0], dict) and "content" in volumes[0]:
            for volume in volumes:
                if not isinstance(volume, dict):
                    continue
                volume_title = str(volume.get("title", "") or "")
                for chapter in volume.get("content") or []:
                    if not isinstance(chapter, dict):
                        continue
                    chapter_name = str(chapter.get("chapter", "") or "")
                    yield _record(
                        table="poem_mengxue",
                        title=chapter_name,
                        author_name=author,
                        dynasty=dynasty,
                        collection=collection,
                        paragraphs=[str(p) for p in (chapter.get("paragraphs") or [])],
                        raw_item=chapter,
                        volume=volume_title,
                        chapter=chapter_name,
                    )
        else:
            for chapter in volumes:
                if not isinstance(chapter, dict):
                    continue
                chapter_name = str(chapter.get("chapter", "") or "")
                yield _record(
                    table="poem_mengxue",
                    title=chapter_name,
                    author_name=author,
                    dynasty=dynasty,
                    collection=collection,
                    paragraphs=[str(p) for p in (chapter.get("paragraphs") or [])],
                    raw_item=chapter,
                    chapter=chapter_name,
                )
    wenzimengqiu_path = meng_dir / "wenzimengqiu.json"
    if wenzimengqiu_path.exists():
        item = _read_json(wenzimengqiu_path)
        if isinstance(item, dict):
            author = str(item.get("author", "") or "王筠")
            # 作者字段含生平说明，取首句姓名作为作者名
            author_name = normalize_author_name(author.split("，")[0].split("（")[0])
            for chapter in item.get("content") or []:
                if not isinstance(chapter, dict):
                    continue
                title = str(chapter.get("title", "") or "")
                yield _record(
                    table="poem_mengxue",
                    title=title,
                    author_name=author_name or "王筠",
                    dynasty="清",
                    collection="文字蒙求",
                    paragraphs=[str(p) for p in (chapter.get("paragraphs") or [])],
                    raw_item=chapter,
                    chapter=title,
                )


def iter_primary_records(root: Path) -> Iterator[dict[str, Any]]:
    """按固定顺序产出主库全部记录（分表顺序与 POEM_TABLE_CODES 一致）。"""
    yield from _iter_poet_files(root, "poet.tang.*.json", "poem_tangshi", "唐", "全唐诗")
    yield from _iter_poet_files(root, "poet.song.*.json", "poem_songshi", "宋", "全宋诗")
    yield from _iter_songci(root)
    yield from _iter_wudaici(root)
    yield from _iter_yuanqu(root)
    yield from _iter_shijing(root)
    yield from _iter_chuci(root)
    yield from _iter_anthology(root)
    yield from _iter_guwen(root)
    yield from _iter_classics(root)
    yield from _iter_mengxue(root)


def _record_key_parts(record: dict[str, Any]) -> tuple[str, str, str]:
    base = build_base_name(
        record["table"],
        record["title"],
        record["collection"],
        record["section"],
        record["chapter"],
        record["rhythmic"],
    )
    author = author_key_part(record["author_name"], record["dynasty"])
    return base, author, f"{base}|{author}"


def _scan_key_counts(root: Path) -> tuple[Counter[str], Counter[str], int]:
    base_counts: Counter[str] = Counter()
    author_counts: Counter[str] = Counter()
    total = 0
    for record in iter_primary_records(root):
        base, _author, combo = _record_key_parts(record)
        base_counts[base] += 1
        author_counts[combo] += 1
        total += 1
    return base_counts, author_counts, total


async def import_primary(root: Path, reset: bool = True) -> dict[str, Any]:
    """主库导入：重置表、两遍扫描生成全局唯一 poem_key、流式批量写入。"""
    print("[primary] 扫描主库 key 计数 ...")
    base_counts, author_counts, total_scanned = _scan_key_counts(root)
    print(f"[primary] 源记录总数 {total_scanned}，唯一名称 {len(base_counts)}，名称+作者 {len(author_counts)}")

    if reset:
        print("[primary] 清空 poem_* 与 poem_authors ...")
        await reset_poetry_tables()

    registry = AuthorRegistry()
    # 预载作者元数据
    for filename, dynasty in (("authors.tang.json", "唐"), ("authors.song.json", "宋")):
        path = root / "全唐诗" / filename
        if path.exists():
            for item in _read_json(path) or []:
                if isinstance(item, dict):
                    registry.register_meta(
                        str(item.get("name", "")),
                        dynasty,
                        biography=item.get("desc"),
                        source_uid=str(item.get("id", "") or ""),
                        source_type="chinese_poetry",
                        raw_json=item,
                    )
    songci_author_path = root / "宋词" / "author.song.json"
    if songci_author_path.exists():
        for item in _read_json(songci_author_path) or []:
            if isinstance(item, dict):
                name = str(item.get("name", "") or "")
                if "：" in name:
                    name = name.split("：", 1)[0]
                registry.register_meta(
                    name,
                    "宋",
                    biography=item.get("description") or item.get("short_description"),
                    source_type="chinese_poetry",
                    raw_json=item,
                )
    nantang_author_path = root / "五代诗词" / "nantang" / "authors.json"
    if nantang_author_path.exists():
        for item in _read_json(nantang_author_path) or []:
            if isinstance(item, dict):
                registry.register_meta(
                    str(item.get("name", "")),
                    "五代",
                    biography=item.get("desc"),
                    source_type="chinese_poetry",
                    raw_json=item,
                )
    # 其他已知作者
    known_authors = [
        ("纳兰性德", "清"), ("曹操", "汉"), ("屈原", "先秦"), ("宋玉", "先秦"),
        ("曾子", "先秦"), ("子思", "先秦"), ("孟子", "先秦"), ("孔子弟子及再传弟子", "先秦"),
        ("王應麟", "宋"), ("周興嗣", "南北朝"), ("李毓秀", "清"), ("車萬育", "清"),
        ("程登吉", "明"), ("朱柏廬", "清"), ("王筠", "清"), ("佚名", ""),
    ]
    for name, dynasty in known_authors:
        registry.register_meta(name, dynasty, source_type="chinese_poetry")

    existing_keys: set[str] = set()
    if not reset:
        from app.core.db import database as db

        async with db.session_factory() as session:
            from .common import load_existing_poem_keys

            existing_keys = await load_existing_poem_keys(session)
    used_keys: set[str] = set(existing_keys)

    stats: dict[str, int] = Counter()
    skipped_duplicates = 0
    interchange_hashes: set[str] = set()
    seen_content: dict[str, set[str]] = {}
    table_seq: Counter[str] = Counter()
    batch: list[tuple[str, dict[str, Any]]] = []
    BATCH_SIZE = 500

    async with database.session_factory() as author_session:
        await registry.load(author_session)
        for record in iter_primary_records(root):
            table_name = record["table"]
            table_seq[table_name] += 1
            seq = table_seq[table_name]
            base, author_part, combo = _record_key_parts(record)
            if base_counts.get(base, 0) <= 1:
                key = base
            elif author_counts.get(combo, 0) <= 1:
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

            raw_content = "\n".join(
                str(p) for p in record["paragraphs"] if p is not None and str(p).strip() != ""
            )
            content_hash = content_hash_of(raw_content)
            author_identity = f"{record['author_name']}|{record['dynasty']}"
            interchange_group = ""
            if content_hash in seen_content:
                authors_seen = seen_content[content_hash]
                if author_identity in authors_seen:
                    skipped_duplicates += 1
                    stats[f"{table_name}:dedup_skipped"] += 1
                    continue
                authors_seen.add(author_identity)
                interchange_group = content_hash
                interchange_hashes.add(content_hash)
            else:
                seen_content[content_hash] = {author_identity}

            author_id = await registry.ensure(author_session, record["author_name"], record["dynasty"])
            row = build_poem_row(
                table_name=table_name,
                poem_key=key,
                source_uid=record["source_uid"],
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
                interchange_group=interchange_group,
            )
            batch.append((table_name, row))
            stats[f"{table_name}:inserted"] += 1

            if len(batch) >= BATCH_SIZE:
                await _flush_batch(batch)
                batch = []
            if stats[f"{table_name}:inserted"] % 20000 == 0:
                await author_session.commit()
                print(f"[primary] {table_name} 已处理 {stats[f'{table_name}:inserted']}")
        if batch:
            await _flush_batch(batch)
        await author_session.commit()

    # 互见诗分组回填（含先插入的同内容不同作者行）
    if interchange_hashes:
        print(f"[primary] 回填互见诗分组 {len(interchange_hashes)} 组 ...")
        hashes = sorted(interchange_hashes)
        async with database.engine.begin() as conn:
            for table_name in POEM_TABLE_NAMES:
                for i in range(0, len(hashes), 300):
                    chunk = hashes[i : i + 300]
                    stmt = text(
                        f"UPDATE `{table_name}` SET interchange_group = content_hash "
                        f"WHERE content_hash IN :hashes AND interchange_group = ''"
                    ).bindparams(bindparam("hashes", expanding=True))
                    await conn.execute(stmt, {"hashes": chunk})

    print(f"[primary] 完成：写入 {sum(v for k, v in stats.items() if k.endswith(':inserted'))} 条，去重跳过 {skipped_duplicates} 条")
    return {
        "scanned": total_scanned,
        "inserted": sum(v for k, v in stats.items() if k.endswith(":inserted")),
        "dedup_skipped": skipped_duplicates,
        "interchange_groups": len(interchange_hashes),
        "per_table": {k: v for k, v in sorted(stats.items()) if k.endswith(":inserted")},
    }


async def _flush_batch(batch: list[tuple[str, dict[str, Any]]]) -> None:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for table_name, row in batch:
        grouped.setdefault(table_name, []).append(row)
    for table_name, rows in grouped.items():
        await insert_poem_rows(table_name, rows, batch_size=len(rows))
