"""
字典查询服务（划词查询：切分提取、去重、跨字体多字典卡片排序）
--------------------------------------------------------------------------
- 只读服务：字典数据由 backend/scripts/import_dictionary.py 导入，与业务同库 wuzuniao_bai
- 提取规则：只提取歇后语/谚语/惯用语/成语（word_type 2~5），剩余按单字（word_type 0）；
  普通词语（word_type 1）不参与多字提取
- 动态规划最长匹配（优先级：歇后语 > 谚语 > 惯用语 > 成语 > 单字），歇后语允许跨标点匹配
- 每个 segment 汇总所有字典卡片：简体组（次要→主）在前、繁体组（主→次要）在后；
  默认卡片由输入文本字体决定（简体默认简体主卡=简体组最后一张，繁体默认繁体主卡=繁体组第一张）
- 所有字典查询均批量 IN 预取，避免 N+1
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from opencc import OpenCC
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.dictionary import DictAlias, DictEntry, DictGlyph, DictPronunciation, DictSense, DictSource


@dataclass
class _EntryInfo:
    """词条 + 所属来源（排序与卡片输出共用）"""

    entry: DictEntry
    source: DictSource


class DictionaryService:
    """字典查询业务（模块级单例 dictionary_service 对外暴露）"""

    #: 词条类型
    WORD_TYPE_CHAR = 0
    WORD_TYPE_WORD = 1
    WORD_TYPE_IDIOM = 2
    WORD_TYPE_XIEHOUYU = 3
    WORD_TYPE_PROVERB = 4
    WORD_TYPE_HABITUAL = 5
    #: 参与多字提取的类型（成语/歇后语/谚语/惯用语；普通词语不提取）
    EXTRACT_TYPES: tuple[int, ...] = (2, 3, 4, 5)
    #: 多字匹配优先级（数值越大越优先）
    TYPE_PRIORITY: dict[int, int] = {3: 4, 4: 3, 5: 2, 2: 1}
    TYPE_NAMES: dict[int, str] = {0: "单字", 1: "词语", 2: "成语", 3: "歇后语", 4: "谚语", 5: "惯用语"}
    #: 单次查询最大汉字数/最大多字词长/最大返回词条数
    MAX_TEXT_LEN = 200
    MAX_TERM_LEN = 20
    MAX_SEGMENTS = 200
    #: 数据库 IN 批量大小
    IN_BATCH = 500
    #: 仅 CJK 汉字（匹配键归一化用；不含标点/空白；含扩展 B~I 与兼容表意文字补充区）
    CJK_RE = re.compile(
        r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
        r"\U00020000-\U000323af\U0002f800-\U0002fa1f]"
    )

    #: 拼音音节（纯拉丁字母含声调/ü；用于同音字播报文本切分，其余符号原样保留）
    PINYIN_TOKEN_RE = re.compile(r"^[a-züāáǎàēéěèīíǐìōóǒòūúǔùǖǘǚǜ]+$", re.IGNORECASE)

    def __init__(self) -> None:
        # OpenCC 用于判断输入文本字体（仅判断，不转换展示文本）
        self._s2t = OpenCC("s2t")
        self._t2s = OpenCC("t2s")
        # 单字读音 → 同音汉字映射（TTS 播报文本用，懒加载缓存）
        self._homophone_map: dict[str, str] | None = None

    # ==================== 基础工具 ====================

    @classmethod
    def _cjk_only(cls, text: str) -> str:
        """仅保留 CJK 汉字（匹配键归一化；与导入脚本口径一致）"""
        return "".join(ch for ch in text if cls.CJK_RE.match(ch))

    @classmethod
    def _chunks(cls, items: list[Any], size: int) -> list[list[Any]]:
        """列表分批（IN 查询批量）"""
        return [items[i : i + size] for i in range(0, len(items), size)]

    @classmethod
    def _normalize_pinyin(cls, pinyin: str) -> str:
        """拼音归一化：去首尾空白，新华字典来源的拉丁小写字母 ɡ（U+0261）归一为 g"""
        return (pinyin or "").strip().replace("\u0261", "g")

    def _detect_script(self, text: str) -> str:
        """判断输入文本字体：首字繁体→zh-Hant，首字简体→zh-Hans；首字无差异时按全文是否含繁体"""
        cjk = self._cjk_only(text)
        if not cjk:
            return "zh-Hans"
        first = cjk[0]
        if self._t2s.convert(first) != first:
            return "zh-Hant"
        if self._s2t.convert(first) != first:
            return "zh-Hans"
        for ch in cjk:
            if self._t2s.convert(ch) != ch:
                return "zh-Hant"
        return "zh-Hans"

    def detect_script_majority(self, text: str) -> str:
        """按全文繁/简特征字数量判断文本字体（首页诗词卡片简繁切换用；与首字口径 _detect_script 区分）"""
        trad = 0
        simp = 0
        for ch in text:
            if not self.CJK_RE.match(ch):
                continue
            if self._t2s.convert(ch) != ch:
                trad += 1
            elif self._s2t.convert(ch) != ch:
                simp += 1
        return "zh-Hant" if trad > simp else "zh-Hans"

    def convert_script(self, text: str, target: str) -> str:
        """繁简转换查询（与字典卡片 simplified/traditional 同源 OpenCC 口径；只读，不改任何数据）"""
        if target == "zh-Hans":
            return self._t2s.convert(text)
        return self._s2t.convert(text)

    @classmethod
    def _build_norm_map(
        cls, text: str
    ) -> tuple[list[str], list[int], list[bool]]:
        """
        建立「归一化汉字序列 → 原文下标」映射
        :return: (norm_chars, orig_indices, boundary_after)
                 boundary_after[i] 表示 norm_chars[i] 与 norm_chars[i+1] 之间原文含非汉字分隔符
        """
        norm_chars: list[str] = []
        orig_indices: list[int] = []
        for idx, ch in enumerate(text):
            if cls.CJK_RE.match(ch):
                norm_chars.append(ch)
                orig_indices.append(idx)
        boundary: list[bool] = []
        for i in range(len(norm_chars) - 1):
            boundary.append(orig_indices[i + 1] > orig_indices[i] + 1)
        return norm_chars, orig_indices, boundary

    # ==================== 数据库批量查询 ====================

    async def _load_sources(self, db: AsyncSession) -> list[DictSource]:
        """启用的字典来源（按登记顺序返回；帮助卡片按此分节展示）"""
        result = await db.execute(
            select(DictSource)
            .where(DictSource.enabled.is_(True))
            .order_by(DictSource.id.asc())
        )
        return list(result.scalars().all())

    async def _load_multi_entries(
        self, db: AsyncSession, candidates: set[str]
    ) -> dict[str, list[_EntryInfo]]:
        """批量取多字词条（match_key/word/alias 命中候选串），返回 候选串 → 词条列表"""
        term_map: dict[str, list[_EntryInfo]] = {}
        if not candidates:
            return term_map
        cand_list = list(candidates)
        seen_by_term: dict[str, set[int]] = {}

        def add(term: str, entry: DictEntry, source: DictSource) -> None:
            if term not in candidates:
                return
            bucket = term_map.get(term)
            if bucket is None:
                bucket = []
                term_map[term] = bucket
                seen_by_term[term] = set()
            if entry.id in seen_by_term[term]:
                return
            seen_by_term[term].add(entry.id)
            bucket.append(_EntryInfo(entry=entry, source=source))

        for batch in self._chunks(cand_list, self.IN_BATCH):
            rows = (
                await db.execute(
                    select(DictEntry, DictSource)
                    .join(DictSource, DictEntry.source_code == DictSource.source_code)
                    .where(
                        DictSource.enabled.is_(True),
                        DictEntry.word_type.in_(self.EXTRACT_TYPES),
                        or_(DictEntry.match_key.in_(batch), DictEntry.word.in_(batch)),
                    )
                )
            ).all()
            for entry, source in rows:
                add(entry.match_key, entry, source)
                add(entry.word, entry, source)

            alias_rows = (
                await db.execute(
                    select(DictEntry, DictSource, DictAlias.alias)
                    .join(DictAlias, DictAlias.entry_id == DictEntry.id)
                    .join(DictSource, DictEntry.source_code == DictSource.source_code)
                    .where(
                        DictSource.enabled.is_(True),
                        DictEntry.word_type.in_(self.EXTRACT_TYPES),
                        DictAlias.alias.in_(batch),
                    )
                )
            ).all()
            for entry, source, alias in alias_rows:
                add(alias, entry, source)
        return term_map

    async def _load_char_entries(
        self, db: AsyncSession, chars: set[str]
    ) -> dict[str, list[_EntryInfo]]:
        """批量取单字词条（word/match_key/alias 命中单字），返回 字 → 词条列表"""
        char_map: dict[str, list[_EntryInfo]] = {}
        if not chars:
            return char_map
        char_list = list(chars)
        seen_by_char: dict[str, set[int]] = {}

        def add(term: str, entry: DictEntry, source: DictSource) -> None:
            if term not in chars:
                return
            bucket = char_map.get(term)
            if bucket is None:
                bucket = []
                char_map[term] = bucket
                seen_by_char[term] = set()
            if entry.id in seen_by_char[term]:
                return
            seen_by_char[term].add(entry.id)
            bucket.append(_EntryInfo(entry=entry, source=source))

        for batch in self._chunks(char_list, self.IN_BATCH):
            rows = (
                await db.execute(
                    select(DictEntry, DictSource)
                    .join(DictSource, DictEntry.source_code == DictSource.source_code)
                    .where(
                        DictSource.enabled.is_(True),
                        DictEntry.word_type == self.WORD_TYPE_CHAR,
                        or_(DictEntry.word.in_(batch), DictEntry.match_key.in_(batch)),
                    )
                )
            ).all()
            for entry, source in rows:
                add(entry.word, entry, source)
                add(entry.match_key, entry, source)

            alias_rows = (
                await db.execute(
                    select(DictEntry, DictSource, DictAlias.alias)
                    .join(DictAlias, DictAlias.entry_id == DictEntry.id)
                    .join(DictSource, DictEntry.source_code == DictSource.source_code)
                    .where(
                        DictSource.enabled.is_(True),
                        DictEntry.word_type == self.WORD_TYPE_CHAR,
                        DictAlias.alias.in_(batch),
                    )
                )
            ).all()
            for entry, source, alias in alias_rows:
                add(alias, entry, source)
        return char_map

    async def _ensure_homophones(self, db: AsyncSession) -> dict[str, str]:
        """单字读音 → 同音汉字映射（TTS 播报文本用；懒加载并缓存于服务实例）。

        选字口径：同源单字词条只有唯一读音（读音集合按归一化拼音去重）且该读音等于目标音节，
        使字符在任意语音引擎下默认读音就是目标音；同音字按「来源覆盖数 > 释义条数 > 简体字优先 >
        码点」排序（来源越多、释义越多越常用）。库排序规则忽略声调，读音集合与匹配均不做 SQL 比较。
        """
        if self._homophone_map is not None:
            return self._homophone_map
        pron_rows = (
            await db.execute(
                select(
                    DictEntry.id,
                    DictEntry.word,
                    DictEntry.source_code,
                    DictPronunciation.pinyin,
                )
                .join(DictPronunciation, DictPronunciation.entry_id == DictEntry.id)
                .where(DictEntry.word_type == self.WORD_TYPE_CHAR)
            )
        ).all()
        sense_rows = (
            await db.execute(
                select(DictPronunciation.entry_id, func.count(DictSense.id))
                .join(DictSense, DictSense.pronunciation_id == DictPronunciation.id)
                .join(DictEntry, DictEntry.id == DictPronunciation.entry_id)
                .where(DictEntry.word_type == self.WORD_TYPE_CHAR)
                .group_by(DictPronunciation.entry_id)
            )
        ).all()
        sense_counts: dict[int, int] = {entry_id: count for entry_id, count in sense_rows}
        entry_prons: dict[int, set[str]] = {}
        entry_meta: dict[int, tuple[str, str]] = {}
        for entry_id, word, source_code, pinyin in pron_rows:
            normalized = self._normalize_pinyin(pinyin)
            bucket = entry_prons.setdefault(entry_id, set())
            if normalized:
                bucket.add(normalized)
            entry_meta[entry_id] = (word, source_code)
        # 同音字统计：音节 → 字 → [来源集合, 释义总数]
        candidates: dict[str, dict[str, list[Any]]] = {}
        for entry_id, (word, source_code) in entry_meta.items():
            pinyins = entry_prons.get(entry_id, set())
            if len(pinyins) != 1 or len(word) != 1:
                continue
            syllable = next(iter(pinyins))
            by_word = candidates.setdefault(syllable, {})
            stat = by_word.get(word)
            if stat is None:
                stat = [set(), 0]
                by_word[word] = stat
            stat[0].add(source_code)
            stat[1] += sense_counts.get(entry_id, 0)
        mapping: dict[str, str] = {}
        for syllable, by_word in candidates.items():
            best_word = ""
            best_score: tuple[int, int, int, int] | None = None
            for word, stat in by_word.items():
                is_simplified = 1 if self._s2t.convert(word) != word else 0
                score = (len(stat[0]), int(stat[1]), is_simplified, -ord(word))
                if best_score is None or score > best_score:
                    best_score = score
                    best_word = word
            mapping[syllable] = best_word
        self._homophone_map = mapping
        return mapping

    def _speak_text_for(self, pinyin: str, homophones: dict[str, str]) -> str:
        """读音拼音 → 中文播报文本（逐个音节替换为同音汉字；有音节缺失映射时返回空串由前端回退字头原文）"""
        normalized = self._normalize_pinyin(pinyin)
        if not normalized:
            return ""
        parts: list[str] = []
        mapped_any = False
        for token in re.split(r"([\s，、；;]+)", normalized):
            if not token or token.isspace() or token in ("，", "、", "；", ";"):
                continue
            if self.PINYIN_TOKEN_RE.match(token):
                mapped = homophones.get(token)
                if mapped is None:
                    return ""
                parts.append(mapped)
                mapped_any = True
            else:
                parts.append(token)
        return "".join(parts) if mapped_any else ""

    async def _load_senses(
        self, db: AsyncSession, entry_ids: list[int]
    ) -> dict[int, list[dict[str, Any]]]:
        """批量取词条的读音+义项（两批查询，按 entry_id 组装）"""
        if not entry_ids:
            return {}
        pron_map: dict[int, list[DictPronunciation]] = {}
        for batch in self._chunks(entry_ids, self.IN_BATCH):
            pron_rows = (
                await db.execute(
                    select(DictPronunciation)
                    .where(DictPronunciation.entry_id.in_(batch))
                    .order_by(DictPronunciation.entry_id.asc(), DictPronunciation.sort_order.asc())
                )
            ).scalars().all()
            for p in pron_rows:
                pron_map.setdefault(p.entry_id, []).append(p)
        if not pron_map:
            return {}

        pron_ids = [p.id for plist in pron_map.values() for p in plist]
        sense_map: dict[int, list[DictSense]] = {}
        for batch in self._chunks(pron_ids, self.IN_BATCH):
            sense_rows = (
                await db.execute(
                    select(DictSense)
                    .where(DictSense.pronunciation_id.in_(batch))
                    .order_by(DictSense.pronunciation_id.asc(), DictSense.sort_order.asc())
                )
            ).scalars().all()
            for s in sense_rows:
                sense_map.setdefault(s.pronunciation_id, []).append(s)

        homophones = await self._ensure_homophones(db)
        result: dict[int, list[dict[str, Any]]] = {}
        for entry_id, plist in pron_map.items():
            pronunciations: list[dict[str, Any]] = []
            for p in plist:
                senses = [
                    {
                        "pos": s.pos,
                        "definition": s.definition,
                        "examples": s.examples or [],
                        "quotes": s.quotes or [],
                        "synonyms": s.synonyms,
                        "antonyms": s.antonyms,
                    }
                    for s in sense_map.get(p.id, [])
                ]
                pronunciations.append(
                    {
                        "pinyin": p.pinyin,
                        "zhuyin": p.zhuyin,
                        "speak": self._speak_text_for(p.pinyin, homophones),
                        "senses": senses,
                    }
                )
            result[entry_id] = pronunciations
        return result

    # ==================== 对外业务 ====================

    async def analyze(self, db: AsyncSession, text: str) -> dict[str, Any]:
        """
        划词分析：提取多字词/单字 → 去重 → 汇总多字典卡片
        :param db: 请求级数据库会话
        :param text: 已清洗的选区文本（最多 MAX_TEXT_LEN 字）
        :return: {"segments": [...]}
        """
        text = text[: self.MAX_TEXT_LEN]
        norm_chars, orig_indices, boundary = self._build_norm_map(text)
        n = len(norm_chars)
        if n == 0:
            return {"segments": []}

        norm_text = "".join(norm_chars)
        # 1. 生成候选多字串（长度 2..MAX_TERM_LEN）
        candidates: set[str] = set()
        for i in range(n):
            max_len = min(self.MAX_TERM_LEN, n - i)
            for length in range(2, max_len + 1):
                candidates.add(norm_text[i : i + length])
        term_map = await self._load_multi_entries(db, candidates)

        # 2. 生成起点匹配表（非歇后语不得跨标点/空白；歇后语允许跨连接符/标点）
        matches: list[list[tuple[int, list[_EntryInfo], int]]] = [[] for _ in range(n)]
        for i in range(n):
            max_len = min(self.MAX_TERM_LEN, n - i)
            for length in range(2, max_len + 1):
                sub = norm_text[i : i + length]
                entries = term_map.get(sub)
                if not entries:
                    continue
                crossed = any(boundary[k] for k in range(i, i + length - 1))
                if crossed:
                    entries = [e for e in entries if e.entry.word_type == self.WORD_TYPE_XIEHOUYU]
                    if not entries:
                        continue
                priority = max(self.TYPE_PRIORITY.get(e.entry.word_type, 0) for e in entries)
                matches[i].append((i + length, entries, priority))

        # 3. 动态规划最长匹配：先最大化覆盖字数，再最小化段数（避免把整条歇后语拆成谜面+成语），
        #    最后按类型优先级；单字段同样计 1 段（每段扣减 1000，类型优先级 ×10）
        best = [0] * (n + 1)
        choice: list[tuple[int, list[_EntryInfo] | None]] = [(i + 1, None) for i in range(n + 1)]
        for i in range(n - 1, -1, -1):
            best_score = 1_000_000 - 1_000 + best[i + 1]
            best_choice: tuple[int, list[_EntryInfo] | None] = (i + 1, None)
            for end, entries, priority in matches[i]:
                score = (end - i) * 1_000_000 - 1_000 + priority * 10 + best[end]
                if score > best_score:
                    best_score = score
                    best_choice = (end, entries)
            best[i] = best_score
            choice[i] = best_choice

        # 4. 还原 segment 并按文本去重（保留首次出现顺序）
        raw_segments: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        i = 0
        while i < n and len(raw_segments) < self.MAX_SEGMENTS:
            end, entries = choice[i]
            if entries is not None:
                key = norm_text[i:end]
                if key in seen_keys:
                    i = end
                    continue
                seen_keys.add(key)
                type_code = max(
                    entries,
                    key=lambda e: (self.TYPE_PRIORITY.get(e.entry.word_type, 0), -e.entry.id),
                ).entry.word_type
                raw_segments.append(
                    {
                        "text": text[orig_indices[i] : orig_indices[end - 1] + 1],
                        "match_key": key,
                        "type": type_code,
                        "entries": entries,
                    }
                )
                i = end
            else:
                ch = norm_chars[i]
                if ch in seen_keys:
                    i += 1
                    continue
                seen_keys.add(ch)
                raw_segments.append(
                    {
                        "text": text[orig_indices[i]],
                        "match_key": ch,
                        "type": self.WORD_TYPE_CHAR,
                        "entries": None,
                    }
                )
                i += 1

        # 5. 单字 segment 批量取词条
        char_texts = {s["match_key"] for s in raw_segments if s["type"] == self.WORD_TYPE_CHAR}
        char_entries = await self._load_char_entries(db, char_texts)
        for seg in raw_segments:
            if seg["entries"] is None:
                seg["entries"] = char_entries.get(seg["match_key"], [])

        # 6. 批量取读音/义项
        all_entry_ids: list[int] = []
        seen_entry_ids: set[int] = set()
        for seg in raw_segments:
            for info in seg["entries"]:
                if info.entry.id not in seen_entry_ids:
                    seen_entry_ids.add(info.entry.id)
                    all_entry_ids.append(info.entry.id)
        senses_map = await self._load_senses(db, all_entry_ids)

        # 7. 组装卡片并排序
        segments: list[dict[str, Any]] = []
        for seg in raw_segments:
            entries: list[_EntryInfo] = seg["entries"]
            if not entries:
                continue
            hans = [e for e in entries if e.source.lang == "zh-Hans"]
            hant = [e for e in entries if e.source.lang != "zh-Hans"]
            # 简体组：次要→主（sort_order 降序，主卡在组尾）；繁体组：主→次要（sort_order 升序，主卡在组首）
            hans.sort(key=lambda e: (-e.source.sort_order, e.entry.word, e.entry.source_code, e.entry.id))
            hant.sort(key=lambda e: (e.source.sort_order, e.entry.word, e.entry.source_code, e.entry.id))
            ordered = hans + hant

            input_script = self._detect_script(seg["text"])
            if input_script == "zh-Hans" and hans:
                default_index = len(hans) - 1
            elif input_script == "zh-Hant" and hant:
                default_index = len(hans)
            elif hans:
                default_index = len(hans) - 1
            else:
                default_index = 0

            cards: list[dict[str, Any]] = []
            for info in ordered:
                entry = info.entry
                source = info.source
                pronunciations = senses_map.get(entry.id, [])
                first_pinyin = pronunciations[0]["pinyin"] if pronunciations else ""
                first_zhuyin = pronunciations[0]["zhuyin"] if pronunciations else ""
                # 教育部字典入库不带繁简字段、部分开源词条仅单侧有值：缺省按来源字体与 OpenCC 补齐展示口径
                is_hans = source.lang == "zh-Hans"
                traditional = entry.traditional
                if not traditional:
                    traditional = self._s2t.convert(entry.word) if is_hans else entry.word
                simplified = entry.simplified
                if not simplified:
                    simplified = entry.word if is_hans else self._t2s.convert(entry.word)
                cards.append(
                    {
                        "source": source.source_code,
                        "source_name": source.name,
                        "lang": source.lang,
                        "word": entry.word,
                        "word_type": entry.word_type,
                        "pinyin": first_pinyin,
                        "zhuyin": first_zhuyin,
                        "radical": entry.radical,
                        "strokes": entry.strokes,
                        "traditional": traditional,
                        "simplified": simplified,
                        "pronunciations": pronunciations,
                    }
                )
            segments.append(
                {
                    "text": seg["text"],
                    "match_key": seg["match_key"],
                    "type": seg["type"],
                    "type_name": self.TYPE_NAMES.get(seg["type"], "单字"),
                    "input_script": input_script,
                    "default_card_index": default_index,
                    "cards": cards,
                }
            )
        return {"segments": segments}

    async def get_glyph(self, db: AsyncSession, source_code: str, token: str) -> DictGlyph | None:
        """按来源与原文占位符取原版字形图（GIF/PNG/JPG 二进制）"""
        result = await db.execute(
            select(DictGlyph)
            .where(DictGlyph.source_code == source_code, DictGlyph.token == token)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def list_sources(self, db: AsyncSession) -> dict[str, Any]:
        """字典来源与授权信息（帮助卡片数据）"""
        sources = await self._load_sources(db)
        items = [
            {
                "source_code": s.source_code,
                "name": s.name,
                "lang": s.lang,
                "version": s.version,
                "license": s.license,
                "license_url": s.license_url,
                "attribution": s.attribution or "",
                "usage_notice": s.usage_notice or "",
                "source_url": s.source_url,
                "sort_order": s.sort_order,
                "imported_at": s.imported_at.strftime("%Y-%m-%d %H:%M:%S") if s.imported_at else None,
            }
            for s in sources
        ]
        return {"list": items}


dictionary_service = DictionaryService()
