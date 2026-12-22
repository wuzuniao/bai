"""古诗词随机读取与首页诗词笔记迁移服务。"""

from __future__ import annotations

import random
import re
import time
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.poetry_identity import is_home_poem_book_id, poem_book_id_for
from app.models.poetry import POEM_TABLE_CODES, POEM_TABLE_MODELS, PoemColumnsMixin
from app.models.reading import ReadingNote

from .dictionary_service import dictionary_service  # 模块级单例实例（勿导入模块本身）


class PoetryService:
    """首页随机诗词与 poem_key 变更时的笔记迁移。"""

    # 全量随机池按表、行号缓存；数据表本身不落随机字段
    _POOL_TTL_SECONDS = 300.0
    _pool_cache: dict[str, list[int]] = {}
    _pool_loaded_at: float = 0.0
    # 虚拟书 id → 打包定位（表编号 << 40 | 行 id）反查索引：懒构建、进程内常驻
    # （正文表数据静态，导入新数据后重启后端生效；避免每次按 id 反向解析重扫全部正文表）
    _INDEX_ROW_BITS = 40
    _INDEX_ROW_MASK = (1 << _INDEX_ROW_BITS) - 1
    _TABLE_NAME_BY_CODE: dict[int, str] = {
        code: name for name, code in POEM_TABLE_CODES.items()
    }

    def __init__(self) -> None:
        self._book_id_index: dict[int, int] | None = None

    # 首页卡片版式分类（只影响展示，不落库）：诗体按句换行，流式按语义分片连续折行
    _VERSE_TABLES = {"poem_tangshi", "poem_songshi", "poem_shijing", "poem_chuci", "poem_yuefu"}
    _PROSE_PARAGRAPH_TABLES = {"poem_guwen", "poem_classics", "poem_fu"}
    _MENGXUE_PROSE_COLLECTIONS = {"幼学琼林", "文字蒙求"}
    _ANTHOLOGY_CI_COLLECTIONS = {"纳兰性德"}
    _ANTHOLOGY_VERSE_COLLECTIONS = {"曹操诗集"}
    _SENTENCE_END = set("。！？!?．.")
    _CLAUSE_PUNCT = set("，,；;、")
    _CLOSING_QUOTES = set("”’」』）】》〉\"")
    # 无句读的短段视为结构性标签行（作者名、篇名、卦名、栏目标题等）：单起一行且不缩进
    _PROSE_LABEL_MAX_CHARS = 40
    _DECIMAL_DOT_RE = re.compile(r"(?<=\d)\.(?=\d)")
    # 与 scripts/poetry/common.py 的 split_sentences 同口径：用于还原 raw_content 段落对应的 lines 下标
    _SENTENCE_RE = re.compile(r"[^，。！？；：、,.!?;:]+[，。！？；：、,.!?;:]*")
    _TRAILING_PUNCT_RE = re.compile(r"[，。！？；：、,.!?;:]+$")

    def clear_random_pool_cache(self) -> None:
        self._pool_cache = {}
        self._pool_loaded_at = 0.0

    async def _ensure_pool(self, db: AsyncSession) -> dict[str, list[int]]:
        now = time.monotonic()
        if self._pool_cache and now - self._pool_loaded_at < self._POOL_TTL_SECONDS:
            return self._pool_cache
        pool: dict[str, list[int]] = {}
        for table_name, model in POEM_TABLE_MODELS.items():
            result = await db.execute(select(model.id))
            pool[table_name] = [int(row[0]) for row in result.all()]
        self._pool_cache = pool
        self._pool_loaded_at = now
        return pool

    async def random_poem(self, db: AsyncSession) -> dict[str, Any] | None:
        """表间均等 + 表内等概率，从 13 张正文表全量行中随机取一首。"""
        pool = await self._ensure_pool(db)
        non_empty_tables = [name for name, ids in pool.items() if ids]
        if not non_empty_tables:
            return None
        table_name = random.choice(non_empty_tables)
        row_id = random.choice(pool[table_name])
        model = POEM_TABLE_MODELS[table_name]
        result = await db.execute(select(model).where(model.id == row_id))
        poem = result.scalar_one_or_none()
        if poem is None:
            self.clear_random_pool_cache()
            return await self.random_poem(db)
        return self._serialize_poem(table_name, poem)

    def _serialize_poem(self, table_name: str, poem: PoemColumnsMixin) -> dict[str, Any]:
        table_code = POEM_TABLE_CODES[table_name]
        lines = self._normalize_lines(poem.lines_json)
        mode, starts, breaks, indent_starts = self._display_layout(table_name, poem, lines)
        # 卡片原文的繁简字体（按全文特征字多数判定，供首页简繁切换按钮显示目标字体与切换方向）
        script_text = f"{poem.title}{poem.author_name}{poem.dynasty}" + "".join(
            "".join(str(c.get("char") or "") for c in line.get("chars") or [])
            for line in lines
        )
        return {
            "poem_key": poem.poem_key,
            "poem_book_id": poem_book_id_for(table_code, poem.poem_key),
            "title": poem.title,
            "author": poem.author_name,
            "dynasty": poem.dynasty,
            "collection": poem.collection,
            "rhythmic": poem.rhythmic,
            "table": table_name,
            "script": dictionary_service.detect_script_majority(script_text),
            "lines": lines,
            "display_mode": mode,
            "display_starts": starts,
            "display_breaks": breaks,
            "display_indent_starts": indent_starts,
        }

    def _display_layout(
        self,
        table_name: str,
        poem: PoemColumnsMixin,
        lines: list[dict[str, Any]],
    ) -> tuple[str, list[int], list[int], list[int]]:
        """返回 (display_mode, display_starts, display_breaks, display_indent_starts)：
        verse=诗体按句换行；flow=按 starts 分段连续折行；breaks 为段内强制换行行下标；
        indent_starts 为首行缩进两字的行下标（文章段落为真，诗词曲为空）。"""
        if not lines:
            return "verse", [], [], []
        if table_name in self._VERSE_TABLES:
            return "verse", [], [], []
        if table_name == "poem_mengxue":
            if poem.collection in self._MENGXUE_PROSE_COLLECTIONS:
                if poem.collection == "文字蒙求":
                    return self._ziyuan_layout(poem.raw_content, lines)
                return self._prose_layout(poem.raw_content, lines)
            return "verse", [], [], []
        if table_name in self._PROSE_PARAGRAPH_TABLES:
            return self._prose_layout(poem.raw_content, lines)
        if table_name == "poem_yuanqu":
            return "flow", [0], [], []
        if table_name == "poem_anthology":
            if poem.collection in self._ANTHOLOGY_CI_COLLECTIONS:
                return "flow", self._ci_stanza_starts(lines), [], []
            if poem.collection in self._ANTHOLOGY_VERSE_COLLECTIONS:
                return "verse", [], [], []
            return self._prose_layout(poem.raw_content, lines)
        if table_name in ("poem_songci", "poem_wudaici"):
            # 花间集首条为全书序文（非词作），按源段落分段展示
            if table_name == "poem_wudaici" and poem.title == "花间集" and poem.collection == "花间集":
                return self._prose_layout(poem.raw_content, lines)
            return "flow", self._ci_stanza_starts(lines), [], []
        return "verse", [], [], []

    def _prose_layout(
        self,
        raw_content: str,
        lines: list[dict[str, Any]],
    ) -> tuple[str, list[int], list[int], list[int]]:
        """文章流式版式：正文段首缩进两字；无句读短段（作者名/篇名/栏目标题/元数据等）单起一行不缩进。"""
        ranges = self._paragraph_ranges(raw_content, lines)
        if not ranges:
            return "flow", [0], [], [0]
        labels = [self._paragraph_is_label(s, e, lines) for s, e in ranges]
        starts = [0]
        for idx in range(1, len(ranges)):
            if labels[idx - 1]:
                continue
            prev_start, prev_end = ranges[idx - 1]
            if self._paragraph_breaks(prev_start, prev_end, lines):
                starts.append(ranges[idx][0])
        breaks: list[int] = []
        for idx in range(1, len(ranges)):
            if labels[idx] or labels[idx - 1]:
                breaks.append(ranges[idx][0])
        starts_set = set(starts)
        break_set = set(breaks)
        indent_starts: list[int] = []
        for idx, (start, _end) in enumerate(ranges):
            if labels[idx]:
                continue
            if idx == 0 or start in starts_set or start in break_set:
                indent_starts.append(start)
        return "flow", starts, breaks, indent_starts

    def _paragraph_is_label(
        self,
        start: int,
        end: int,
        lines: list[dict[str, Any]],
    ) -> bool:
        """无句末/句读标点的短段视为结构性标签（作者、篇名、栏目、元数据），不并入正文也不缩进。"""
        char_count = 0
        parts: list[str] = []
        for i in range(start, end):
            chars = [str(c.get("char") or "") for c in lines[i].get("chars") or []]
            char_count += len(chars)
            parts.append("".join(chars) + str(lines[i].get("punct") or ""))
        text = self._DECIMAL_DOT_RE.sub("", "".join(parts))
        for ch in text:
            if ch in self._SENTENCE_END or ch in self._CLAUSE_PUNCT:
                return False
        return char_count <= self._PROSE_LABEL_MAX_CHARS

    def _ziyuan_layout(
        self,
        raw_content: str,
        lines: list[dict[str, Any]],
    ) -> tuple[str, list[int], list[int], list[int]]:
        """《文字蒙求》字头与释文分行：每一源段落另起一行，字头/标题不缩进，释文首行缩进。"""
        ranges = self._paragraph_ranges(raw_content, lines)
        if not ranges:
            return "flow", [0], [], [0]
        starts = [0]
        for idx in range(1, len(ranges)):
            prev_start, prev_end = ranges[idx - 1]
            if self._paragraph_breaks(prev_start, prev_end, lines):
                starts.append(ranges[idx][0])
        breaks = [r[0] for r in ranges[1:]]
        indent_starts: list[int] = []
        for start, end in ranges:
            if self._ziyuan_body(start, end, lines):
                indent_starts.append(start)
        return "flow", starts, breaks, indent_starts

    def _ziyuan_body(self, start: int, end: int, lines: list[dict[str, Any]]) -> bool:
        """《文字蒙求》源段落是否为释文正文（短字头/小标题不缩进）：含句末标点或达到段落长度。"""
        char_count = sum(len(lines[i].get("chars") or []) for i in range(start, end))
        if char_count >= 10:
            return True
        for i in range(start, end):
            punct = str(lines[i].get("punct") or "")
            if punct in self._SENTENCE_END:
                return True
            text = "".join(str(c.get("char") or "") for c in lines[i].get("chars") or [])
            if text and text[-1] in self._SENTENCE_END:
                return True
        return False

    @classmethod
    def _count_sentence_segments(cls, paragraph: str) -> int:
        line = paragraph.strip()
        if not line:
            return 0
        segments = cls._SENTENCE_RE.findall(line) or [line]
        count = 0
        for segment in segments:
            seg = segment.strip()
            if not seg:
                continue
            match = cls._TRAILING_PUNCT_RE.search(seg)
            body = (seg[: match.start()] if match else seg).strip()
            if body:
                count += 1
        return count

    def _paragraph_ranges(
        self,
        raw_content: str,
        lines: list[dict[str, Any]],
    ) -> list[tuple[int, int]]:
        """把 raw_content 的每个源段落映射为 lines 下标区间 [start, end)；映射失败返回空表。"""
        text = (raw_content or "").replace("\r\n", "\n").replace("\r", "\n")
        paragraphs = [p for p in text.split("\n") if p.strip()]
        ranges: list[tuple[int, int]] = []
        cursor = 0
        for para in paragraphs:
            count = self._count_sentence_segments(para)
            if count <= 0:
                continue
            start = cursor
            cursor += count
            if start >= len(lines) or cursor > len(lines):
                return []
            ranges.append((start, cursor))
        if cursor != len(lines) or not ranges:
            return []
        return ranges

    def _paragraph_breaks(
        self,
        start: int,
        end: int,
        lines: list[dict[str, Any]],
    ) -> bool:
        """段落是否真正结束：末句为句末/冒号标点，或整段无标点但足够长（如古文苑原文）。"""
        for i in range(end - 1, start - 1, -1):
            punct = str(lines[i].get("punct") or "")
            if punct:
                return punct in self._SENTENCE_END or punct in "：:"
            chars = [str(c.get("char") or "") for c in lines[i].get("chars") or []]
            text = "".join(chars).strip()
            if text and all(ch in self._CLOSING_QUOTES for ch in text):
                continue
            if text and text[len(text) - 1] in self._SENTENCE_END:
                return True
            break
        char_count = sum(len(lines[i].get("chars") or []) for i in range(start, end))
        return char_count >= 16

    def _ci_stanza_starts(self, lines: list[dict[str, Any]]) -> list[int]:
        """词作按上下片切分：句末标点处取字数最接近对半的边界，偶数句优先对称结构。"""
        n = len(lines)
        total = sum(len(item.get("chars") or []) for item in lines)
        if n < 4 or total < 34:
            return [0]
        lens = [len(item.get("chars") or []) for item in lines]
        prefix = [0] * (n + 1)
        for i in range(n):
            prefix[i + 1] = prefix[i] + lens[i]
        best_k = -1
        best_score = 1e9
        for k in range(1, n):
            punct = str(lines[k - 1].get("punct") or "")
            if punct in self._SENTENCE_END:
                penalty = 0.0
            elif punct == "":
                penalty = 0.06
            else:
                continue
            before = prefix[k]
            if before < total * 0.28 or before > total * 0.72:
                continue
            score = abs(before - (total - before)) / total + penalty
            if n % 2 == 0 and k == n // 2:
                half = n // 2
                diffs = sum(abs(lens[i] - lens[i + half]) for i in range(half))
                score -= 0.12 * (1 - min(1.0, diffs / max(1, total)))
            if score < best_score:
                best_score = score
                best_k = k
        if best_k < 0:
            return [0]
        return [0, best_k]

    @staticmethod
    def _normalize_lines(raw: Any) -> list[dict[str, Any]]:
        """把 lines_json 规范为前端可直接消费的 [{chars:[{char,pinyin}], punct}]。"""
        if not isinstance(raw, list):
            return []
        lines: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            chars: list[dict[str, str]] = []
            raw_chars = item.get("chars")
            if isinstance(raw_chars, list):
                for unit in raw_chars:
                    if isinstance(unit, dict):
                        chars.append(
                            {
                                "char": str(unit.get("char", "")),
                                "pinyin": str(unit.get("pinyin", "")),
                            }
                        )
                    else:
                        chars.append({"char": str(unit), "pinyin": ""})
            punct = item.get("punct", "")
            lines.append({"chars": chars, "punct": str(punct) if punct is not None else ""})
        return lines

    async def _ensure_book_id_index(self, db: AsyncSession) -> dict[int, int]:
        """懒构建虚拟书 id → 打包定位反查索引（表编号 << 40 | 行 id；仅进程内缓存）"""
        if self._book_id_index is not None:
            return self._book_id_index
        index: dict[int, int] = {}
        for table_name, model in POEM_TABLE_MODELS.items():
            code = POEM_TABLE_CODES[table_name]
            rows = await db.execute(select(model.id, model.poem_key))
            for row_id, poem_key in rows.fetchall():
                index[poem_book_id_for(code, poem_key)] = (code << self._INDEX_ROW_BITS) | int(
                    row_id
                )
        self._book_id_index = index
        return index

    async def poem_briefs_by_book_ids(
        self, db: AsyncSession, book_ids: list[int]
    ) -> dict[int, dict[str, str]]:
        """按虚拟书 id 批量解析诗词展示信息（标题/作者/朝代；默认《无题》固定返回）。

        找不到对应诗词的 id（历史 hash 或脏数据）不出现在结果中，由调用方兜底。
        """
        out: dict[int, dict[str, str]] = {}
        pending: list[int] = []
        for bid in book_ids:
            if bid == 0:
                out[0] = {"title": "无题", "author": "无足鸟", "dynasty": ""}
            elif is_home_poem_book_id(bid):
                pending.append(bid)
        if not pending:
            return out
        index = await self._ensure_book_id_index(db)
        groups: dict[str, list[tuple[int, int]]] = {}
        for bid in pending:
            packed = index.get(bid)
            if packed is None:
                continue
            table_name = self._TABLE_NAME_BY_CODE.get(packed >> self._INDEX_ROW_BITS)
            if table_name is None:
                continue
            groups.setdefault(table_name, []).append((bid, packed & self._INDEX_ROW_MASK))
        for table_name, items in groups.items():
            model = POEM_TABLE_MODELS[table_name]
            row_to_bid = {row_id: bid for bid, row_id in items}
            result = await db.execute(
                select(model.id, model.title, model.author_name, model.dynasty).where(
                    model.id.in_(list(row_to_bid.keys()))
                )
            )
            for row_id, title, author_name, dynasty in result.fetchall():
                bid = row_to_bid.get(int(row_id))
                if bid is not None:
                    out[bid] = {
                        "title": title or "无题",
                        "author": author_name or "",
                        "dynasty": dynasty or "",
                    }
        return out

    async def poem_by_book_id(self, db: AsyncSession, book_id: int) -> dict[str, Any] | None:
        """按虚拟书 id 还原首页诗词完整数据（0 为内置《无题》无正文表行，返回 None）"""
        if book_id == 0:
            return None
        index = await self._ensure_book_id_index(db)
        packed = index.get(book_id)
        if packed is None:
            return None
        table_name = self._TABLE_NAME_BY_CODE.get(packed >> self._INDEX_ROW_BITS)
        if table_name is None:
            return None
        model = POEM_TABLE_MODELS[table_name]
        result = await db.execute(
            select(model).where(model.id == (packed & self._INDEX_ROW_MASK))
        )
        poem = result.scalar_one_or_none()
        if poem is None:
            return None
        return self._serialize_poem(table_name, poem)

    async def migrate_poem_key_notes(
        self,
        db: AsyncSession,
        table_code: int,
        old_poem_key: str,
        new_poem_key: str,
    ) -> int:
        """poem_key 纠错变化时，迁移云端 reading_notes.book_id（旧虚拟书→新虚拟书）。"""
        if not old_poem_key or not new_poem_key or old_poem_key == new_poem_key:
            return 0
        old_book_id = poem_book_id_for(table_code, old_poem_key)
        new_book_id = poem_book_id_for(table_code, new_poem_key)
        if old_book_id == new_book_id:
            return 0
        result = await db.execute(
            update(ReadingNote)
            .where(ReadingNote.book_id == old_book_id)
            .values(book_id=new_book_id)
        )
        await db.commit()
        return int(result.rowcount or 0)


poetry_service = PoetryService()
