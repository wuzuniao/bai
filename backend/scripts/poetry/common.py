"""古诗词导入公共工具：文本拆分、拼音、poem_key、去重 hash、批量写入与作者注册。"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import pypinyin
from opencc import OpenCC
from pypinyin import Style, lazy_pinyin, load_phrases_dict
from sqlalchemy import delete, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.db import database  # noqa: E402
from app.models.poetry import (  # noqa: E402
    POEM_TABLE_CODES,
    POEM_TABLE_MODELS,
    PoemAuthor,
)

CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    r"\U00020000-\U000323af\U0002f800-\U0002fa1f]"
)
PUNCT_CHARS = "，。！？；：、,.!?;:"
SENTENCE_RE = re.compile(rf"[^{PUNCT_CHARS}]+[{PUNCT_CHARS}]*")
TRAILING_PUNCT_RE = re.compile(rf"[{PUNCT_CHARS}]+$")
DYNASTY_PREFIX_RE = re.compile(r"^[\u4e00-\u9fff]{1,6}[：:]\s*")
WHITESPACE_RE = re.compile(r"\s+")

PYPINYIN_VERSION = f"pypinyin-{getattr(pypinyin, '__version__', 'unknown')}"
PINYIN_OVERRIDE_VERSION = "poetry-override-2026-12-21"
PINYIN_VERSION = f"{PYPINYIN_VERSION}+{PINYIN_OVERRIDE_VERSION}"
PINYIN_SOURCE = "pypinyin"

# 古诗文常见历史专名/多音词覆盖（pypinyin 默认词库会读错，统一在导入期纠正）
PINYIN_OVERRIDE_PHRASES: dict[str, list[list[str]]] = {
    "月氏": [["ròu"], ["zhī"]],
    "大宛": [["dà"], ["yuān"]],
    "谷蠡": [["lù"], ["lí"]],
    "阏氏": [["yān"], ["zhī"]],
    "樊於期": [["fán"], ["wū"], ["jī"]],
    "身毒": [["yuān"], ["dú"]],
    "休屠": [["xiū"], ["chú"]],
    "康居": [["kāng"], ["qú"]],
}
try:
    load_phrases_dict(PINYIN_OVERRIDE_PHRASES)
except Exception:  # noqa: BLE001
    pass

_DICT_PINYIN: dict[str, str] = {}
_S2T = OpenCC("s2t")


async def load_pinyin_fallback() -> int:
    """加载现有字典单字读音，作为 pypinyin 未覆盖汉字的兜底。"""
    from sqlalchemy import text as sql_text

    loaded = 0
    async with database.session_factory() as session:
        result = await session.execute(
            sql_text(
                "SELECT e.word, p.pinyin FROM dict_entries e "
                "JOIN dict_pronunciations p ON p.entry_id = e.id "
                "WHERE e.word_type = 0 ORDER BY e.id, p.sort_order"
            )
        )
        for word, pinyin in result.all():
            w = str(word or "").strip()
            py = str(pinyin or "").strip()
            if len(w) == 1 and py and w not in _DICT_PINYIN:
                _DICT_PINYIN[w] = py.split()[0]
                loaded += 1
    return loaded


def lookup_dictionary_pinyin(ch: str) -> str:
    if not ch:
        return ""
    for candidate in (ch, _T2S.convert(ch), _S2T.convert(ch)):
        py = _DICT_PINYIN.get(candidate, "")
        if py:
            return py
    return ""


def normalize_dynasty(dynasty: str) -> str:
    value = (dynasty or "").strip()
    mapping = {
        "唐代": "唐",
        "宋代": "宋",
        "元代": "元",
        "明代": "明",
        "清代": "清",
        "五代十国": "五代",
        "五代": "五代",
        "先秦": "先秦",
        "两汉": "汉",
        "汉代": "汉",
        "魏晋": "魏晋",
        "南北朝": "南北朝",
        "隋代": "隋",
        "隋": "隋",
    }
    return mapping.get(value, value)


def normalize_author_name(name: str) -> str:
    value = (name or "").strip()
    value = DYNASTY_PREFIX_RE.sub("", value).strip()
    return value


def normalize_key_part(value: str) -> str:
    value = (value or "").strip()
    value = WHITESPACE_RE.sub(" ", value)
    value = value.replace("|", "｜")
    return value


def author_key_part(author_name: str, dynasty: str) -> str:
    author = normalize_author_name(author_name)
    dyn = normalize_dynasty(dynasty)
    if not author:
        author = "佚名"
    if dyn and author != "佚名":
        return f"{dyn}·{author}"
    return author


def build_base_name(
    table_name: str,
    title: str,
    collection: str,
    section: str,
    chapter: str,
    rhythmic: str,
) -> str:
    title = normalize_key_part(title)
    collection = normalize_key_part(collection)
    section = normalize_key_part(section)
    chapter = normalize_key_part(chapter)
    rhythmic = normalize_key_part(rhythmic)

    if table_name == "poem_songci":
        base = rhythmic or title
    elif table_name in ("poem_shijing", "poem_chuci"):
        base = f"{section}·{title}" if section and title else (title or section)
    elif table_name == "poem_guwen":
        base = f"古文观止·{title}" if title else "古文观止"
    elif table_name == "poem_classics":
        name = chapter or title
        base = f"{collection}·{name}" if collection and name else (name or collection)
    elif table_name == "poem_mengxue":
        base = f"{collection}·{title}" if collection and title else (title or collection)
    elif table_name in ("poem_wudaici", "poem_anthology", "poem_fu", "poem_yuefu"):
        base = f"{collection}·{title}" if collection and title else (title or collection)
    else:
        base = title or rhythmic
    return base or "无题"


TITLE_SENTENCE_PUNCT_RE = re.compile(r"[，。！？；：]")
TITLE_TRAILING_PUNCT_RE = re.compile(r"[，。！？；：、,.;:!?]+$")
PAREN_RE = re.compile(r"[（(]([^（）()]*)[）)]")
FOOTNOTE_RE = re.compile(r"\[[一二三四五六七八九十0-9]+\]")
EDITORIAL_NOTE_RE = re.compile(
    r"一作|本作|作「|作“|作『|京本|辛本|川本|一本|○|校|案|據|据|補|辑|輯|"
    r"全唐詩|全唐诗|全宋詩|全宋诗|樂府|乐府|卷|第.{0,4}首|原注|題下|并序|幷序|有序|"
    r"見《|见《|原卷|伯[一二三四五六七八九十○〇零0-9]+|斯[一二三四五六七八九十○〇零0-9]+|"
    r"敦煌|下同|疑|當作|当作|應作|应作|脫|脱|缺字|失名|按|注曰|云「|云“|曰「|曰“|"
    r"此詩|此诗|僞托|伪托|後人|后人"
)


def _strip_editorial_parentheses(title: str, remove_all: bool = False) -> tuple[str, list[str]]:
    notes: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        content = match.group(1).strip()
        if remove_all or EDITORIAL_NOTE_RE.search(content) or (len(content) >= 30 and re.search(r"[，。；]", content)):
            notes.append(content)
            return ""
        return match.group(0)

    previous = None
    current = title
    while previous != current:
        previous = current
        current = PAREN_RE.sub(_replace, current)
    # 处理源数据中未闭合的校注括号（如“（久視二年。見《...》...”）
    for open_ch, close_ch in (("（", "）"), ("(", ")")):
        idx = current.rfind(open_ch)
        if idx != -1 and current.find(close_ch, idx + 1) == -1:
            tail = current[idx + 1 :].strip()
            if tail and (remove_all or EDITORIAL_NOTE_RE.search(tail) or len(tail) >= 20):
                notes.append(tail)
                current = current[:idx].strip()
    return current, notes


def clean_title_and_body(
    title: str,
    paragraphs: list[str],
    table_name: str,
) -> tuple[str, list[str], list[str]]:
    """清理源数据中误并入标题的正文/校注，返回 (title, paragraphs, notes)。

    重点处理：
    1. 全唐诗/全宋诗标题中的校勘、敦煌卷号、原注等括号内容；
    2. 元曲源数据把曲文拼进 title（如“秃厮儿・粉汗湿...”）时拆回正文；
    3. tab/换行分隔的标题与题注；
    4. 标题尾部残留标点。
    """
    notes: list[str] = []
    raw_title = (title or "").replace("\r", "\n")
    if "\t" in raw_title or "\n" in raw_title:
        parts = re.split(r"[\t\r\n]+", raw_title, maxsplit=1)
        raw_title = parts[0]
        if len(parts) > 1 and parts[1].strip():
            notes.append(parts[1].strip())
    raw_title = FOOTNOTE_RE.sub("", raw_title)
    if table_name != "poem_yuanqu":
        raw_title, paren_notes = _strip_editorial_parentheses(
            raw_title,
            remove_all=table_name in ("poem_tangshi", "poem_songshi"),
        )
        notes.extend(paren_notes)
    raw_title = raw_title.strip()

    body_prefix = ""
    if table_name == "poem_yuanqu":
        sep = "・" if "・" in raw_title else ("·" if "·" in raw_title else "")
        if sep:
            left, right = raw_title.split(sep, 1)
            if not left.strip() or TITLE_SENTENCE_PUNCT_RE.search(right):
                raw_title = left.strip() or "无题"
                body_prefix = right.strip()
        elif TITLE_SENTENCE_PUNCT_RE.search(raw_title):
            m = re.match(r"^[（(]([^）)]+)[）)]\s*(.+)$", raw_title)
            if m:
                raw_title = m.group(1).strip()
                body_prefix = m.group(2).strip()
            else:
                m2 = TITLE_SENTENCE_PUNCT_RE.search(raw_title)
                if m2 and m2.start() >= 2:
                    body_prefix = raw_title[m2.start() + 1 :].strip()
                    raw_title = raw_title[: m2.start()].strip()
    elif table_name == "poem_tangshi":
        # 仅处理“短标题 + 空格 + 多句正文”的明显误并标题（至少两个句号）
        m = re.match(r"^([^\s，。！？；：]{1,10})\s+(.+)$", raw_title)
        if m and m.group(2).count("。") >= 2:
            raw_title = m.group(1).strip()
            body_prefix = m.group(2).strip()

    raw_title = TITLE_TRAILING_PUNCT_RE.sub("", raw_title).strip()
    if not raw_title:
        raw_title = "无题"
    cleaned_paragraphs = list(paragraphs)
    if body_prefix:
        cleaned_paragraphs = [body_prefix] + cleaned_paragraphs
    return raw_title, cleaned_paragraphs, notes


def truncate_poem_key(key: str) -> str:
    """限制 poem_key 长度，超长时截断并追加稳定 hash 后缀。"""
    if len(key) <= 400:
        return key
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    return f"{key[:380]}#{digest}"


def sha1_text(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()


_T2S = OpenCC("t2s")


def content_hash_of(raw_content: str) -> str:
    cjk = "".join(CJK_RE.findall(raw_content or ""))
    normalized = cjk if cjk else WHITESPACE_RE.sub("", raw_content or "")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def match_hash_of(raw_content: str) -> str:
    """跨繁简匹配用内容 hash：先转简体再取汉字。"""
    simplified = _T2S.convert(raw_content or "")
    cjk = "".join(CJK_RE.findall(simplified))
    normalized = cjk if cjk else WHITESPACE_RE.sub("", simplified)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def content_hash_candidates(raw_content: str) -> set[str]:
    return {content_hash_of(raw_content), match_hash_of(raw_content)}


def split_sentences(text: str) -> list[dict[str, Any]]:
    """按中文标点拆句，生成字级拼音结构：chars:[{char,pinyin}] + punct。"""
    lines: list[dict[str, Any]] = []
    for raw_line in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        segments = SENTENCE_RE.findall(line)
        if not segments:
            segments = [line]
        for segment in segments:
            seg = segment.strip()
            if not seg:
                continue
            m = TRAILING_PUNCT_RE.search(seg)
            if m:
                body = seg[: m.start()].strip()
                punct = seg[m.start() : m.start() + 1]
            else:
                body = seg.strip()
                punct = ""
            if not body:
                continue
            pinyins = lazy_pinyin(body, style=Style.TONE, errors="default")
            if len(pinyins) != len(body):
                pinyins = []
                for ch in body:
                    single = lazy_pinyin(ch, style=Style.TONE, errors="default")
                    pinyins.append(single[0] if single else "")
            chars: list[dict[str, str]] = []
            for idx, ch in enumerate(body):
                py = pinyins[idx] if idx < len(pinyins) else ""
                if not CJK_RE.fullmatch(ch):
                    py = ""
                if not str(py or "").strip() and CJK_RE.fullmatch(ch):
                    py = lookup_dictionary_pinyin(ch)
                chars.append({"char": ch, "pinyin": str(py or "")})
            lines.append({"chars": chars, "punct": punct, "text": body + punct})
    return lines


def json_safe(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except (TypeError, ValueError):
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def build_poem_row(
    *,
    table_name: str,
    poem_key: str,
    source_uid: str,
    title: str,
    author_id: int | None,
    author_name: str,
    dynasty: str,
    collection: str = "",
    volume: str = "",
    section: str = "",
    chapter: str = "",
    rhythmic: str = "",
    paragraphs: list[str],
    raw_item: dict[str, Any] | None,
    interchange_group: str = "",
) -> dict[str, Any]:
    raw_content = "\n".join(str(p) for p in paragraphs if p is not None and str(p).strip() != "")
    lines = split_sentences(raw_content)
    return {
        "poem_key": truncate_poem_key(poem_key),
        "source_uid": source_uid[:128],
        "title": (title or "")[:255],
        "author_id": author_id,
        "author_name": normalize_author_name(author_name)[:128],
        "dynasty": normalize_dynasty(dynasty)[:32],
        "collection": (collection or "")[:64],
        "volume": (volume or "")[:64],
        "section": (section or "")[:255],
        "chapter": (chapter or "")[:255],
        "rhythmic": (rhythmic or "")[:128],
        "raw_content": raw_content,
        "lines_json": lines,
        "pinyin_source": PINYIN_SOURCE,
        "pinyin_version": PINYIN_VERSION,
        "raw_json": json_safe(raw_item) if raw_item is not None else None,
        "content_hash": content_hash_of(raw_content),
        "interchange_group": interchange_group[:64],
    }


async def insert_poem_rows(
    table_name: str,
    rows: list[dict[str, Any]],
    batch_size: int = 400,
) -> int:
    if not rows:
        return 0
    model = POEM_TABLE_MODELS[table_name]
    table = model.__table__
    async with database.engine.begin() as conn:
        for i in range(0, len(rows), batch_size):
            batch = rows[i : i + batch_size]
            await conn.execute(insert(table), batch)
    return len(rows)


async def reset_poetry_tables() -> None:
    async with database.engine.begin() as conn:
        for table_name in list(POEM_TABLE_CODES.keys()):
            await conn.execute(text(f"TRUNCATE TABLE `{table_name}`"))
        await conn.execute(text("TRUNCATE TABLE `poem_authors`"))


async def load_existing_poem_keys(session: AsyncSession) -> set[str]:
    keys: set[str] = set()
    for model in POEM_TABLE_MODELS.values():
        result = await session.execute(select(model.poem_key))
        keys.update(str(row[0]) for row in result.all() if row[0])
    return keys


class AuthorRegistry:
    """作者表缓存与 get_or_create；元数据来自各源文件与补充源。"""

    def __init__(self) -> None:
        self.by_key: dict[tuple[str, str], int] = {}
        self.meta: dict[tuple[str, str], dict[str, Any]] = {}

    @staticmethod
    def _key(name: str, dynasty: str) -> tuple[str, str]:
        return normalize_author_name(name), normalize_dynasty(dynasty)

    def register_meta(self, name: str, dynasty: str = "", **fields: Any) -> None:
        key = self._key(name, dynasty)
        if not key[0]:
            return
        target = self.meta.setdefault(key, {})
        for field, value in fields.items():
            if value in (None, "", [], {}):
                continue
            if field in ("aliases", "occupations") and isinstance(value, list):
                existing = target.get(field) or []
                merged = list(existing)
                for item in value:
                    if item not in merged:
                        merged.append(item)
                target[field] = merged
            elif field == "raw_json" and isinstance(value, dict):
                existing = target.get(field) or {}
                merged_dict = dict(existing)
                merged_dict.update(value)
                target[field] = merged_dict
            else:
                target[field] = value

    async def load(self, session: AsyncSession) -> None:
        result = await session.execute(select(PoemAuthor))
        for author in result.scalars().all():
            key = (author.name, author.dynasty)
            self.by_key[key] = int(author.id)
            self.meta.setdefault(key, {})

    async def ensure(self, session: AsyncSession, name: str, dynasty: str = "") -> int | None:
        clean_name, clean_dynasty = self._key(name, dynasty)
        if not clean_name:
            return None
        key = (clean_name, clean_dynasty)
        existing_id = self.by_key.get(key)
        if existing_id is not None:
            return existing_id
        meta = self.meta.get(key, {})
        author = PoemAuthor(
            name=clean_name,
            dynasty=clean_dynasty,
            aliases=meta.get("aliases"),
            courtesy_name=str(meta.get("courtesy_name", "") or ""),
            art_name=str(meta.get("art_name", "") or ""),
            birth_year=meta.get("birth_year"),
            death_year=meta.get("death_year"),
            birth_place=str(meta.get("birth_place", "") or ""),
            death_place=str(meta.get("death_place", "") or ""),
            biography=meta.get("biography"),
            occupations=meta.get("occupations"),
            period=str(meta.get("period", "") or ""),
            gender=str(meta.get("gender", "") or ""),
            wikidata_id=str(meta.get("wikidata_id", "") or ""),
            cbdb_id=str(meta.get("cbdb_id", "") or ""),
            viaf_id=str(meta.get("viaf_id", "") or ""),
            loc_id=str(meta.get("loc_id", "") or ""),
            wikipedia_url=str(meta.get("wikipedia_url", "") or ""),
            wikisource_url=str(meta.get("wikisource_url", "") or ""),
            image_url=str(meta.get("image_url", "") or ""),
            source_uid=str(meta.get("source_uid", "") or ""),
            source_type=str(meta.get("source_type", "") or ""),
            raw_json=meta.get("raw_json"),
        )
        session.add(author)
        await session.flush()
        author_id = int(author.id)
        self.by_key[key] = author_id
        return author_id

    async def update_author(self, session: AsyncSession, name: str, dynasty: str, **fields: Any) -> None:
        clean_name, clean_dynasty = self._key(name, dynasty)
        key = (clean_name, clean_dynasty)
        author_id = self.by_key.get(key)
        if author_id is None:
            await self.ensure(session, name, dynasty)
            author_id = self.by_key.get(key)
        if author_id is None:
            return
        result = await session.execute(select(PoemAuthor).where(PoemAuthor.id == author_id))
        author = result.scalar_one_or_none()
        if author is None:
            return
        for field, value in fields.items():
            if value in (None, "", [], {}):
                continue
            current = getattr(author, field, None)
            if field in ("aliases", "occupations") and isinstance(value, list):
                merged = list(current or [])
                for item in value:
                    if item not in merged:
                        merged.append(item)
                setattr(author, field, merged)
            elif field == "raw_json" and isinstance(value, dict):
                merged_dict = dict(current or {})
                merged_dict.update(value)
                setattr(author, field, merged_dict)
            elif field == "biography":
                if not current or len(str(value)) > len(str(current)):
                    setattr(author, field, value)
            elif not current or field in ("wikidata_id", "cbdb_id", "viaf_id", "loc_id"):
                setattr(author, field, value)


