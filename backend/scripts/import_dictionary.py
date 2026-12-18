"""
字典数据导入脚本（划词查询：教育部繁体字典 + mapull/chinese-xinhua 简体字典）
--------------------------------------------------------------------------
用法（在 backend 目录执行）：
    python scripts/import_dictionary.py --source-dir <数据目录>

数据目录需包含：
- 教育部官方下载 zip：dict_revised_*.zip、dict_concised_*.zip、dict_idioms_*.zip
- 教育部官方字图 zip：dict_revised_pic_*.zip、dict_concised_pic_*.zip、dict_idioms_pic_*.zip
- 简编本难字字形补充 zip：dict_concised_word_pic_*.zip（官方 2014 版难字字形包，补足
  &97d2._104_0.gif; 等未随当前图片包提供的字形）
- mapull/chinese-dictionary 解压目录（character/char_base.json、character/char_detail.json、
  idiom/idiom.json、word/word.json；char_base/char_detail 为逐行 JSON）
- chinese-xinhua 解压目录（data/word.json、data/ci.json、data/idiom.json、data/xiehouyu.json）

导入原则：
- 与业务同库 wuzuniao_bai；先清空 dict_* 六表后按源重建（幂等）
- 全量原样入库：包括字形占位词条（如 &8ff0._104_0.gif;）、释义中的占位符与官方字图包内的
  GIF/PNG/JPG 字形二进制，禁止以非文本/占位/体积为由跳过任何源词条或字形资源
- 教育部原文原样入库（仅规范换行，不改写释义、不转简体）
- 繁简别名仅用于查询匹配（OpenCC + mapull 单字繁简字段），不改变展示文本
- 同源同词多读音合并为一条 dict_entries + 多条 dict_pronunciations
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import re
import sys
import unicodedata
import zipfile
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Iterable

import ijson
from opencc import OpenCC
from openpyxl import load_workbook
from sqlalchemy import insert, text

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.db import database  # noqa: E402
from app.models.dictionary import (  # noqa: E402
    DictAlias,
    DictEntry,
    DictGlyph,
    DictPronunciation,
    DictSense,
    DictSource,
)

CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    r"\U00020000-\U000323af\U0002f800-\U0002fa1f]"
)
BRACE_RE = re.compile(r"\{\[([0-9a-fA-F]+)\]\}")
# 原文字形占位符（如 &91dd._104_0.gif; / &25cd1.jpg;）：原样入库，不得跳过
GLYPH_TOKEN_RE = re.compile(r"&[^;\s]+\.(?:gif|png|jpe?g);", re.IGNORECASE)
GLYPH_MIME_TYPES: dict[str, str] = {
    ".gif": "image/gif",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}

WORD_TYPE_CHAR = 0
WORD_TYPE_WORD = 1
WORD_TYPE_IDIOM = 2
WORD_TYPE_XIEHOUYU = 3
WORD_TYPE_PROVERB = 4
WORD_TYPE_HABITUAL = 5

# 显式 id 分段（避免逐条查询自增 id；所有派生 id 需小于 2^32，规避 Windows asyncmy OK 包解析限制）
# pron_id = entry_id*10+p、sense_id = pron_id*10+s、alias_id = entry_id*100+idx
SOURCE_BASE_IDS: dict[str, int] = {
    "moe_revised": 1_000_000,
    "moe_concised": 2_000_000,
    "moe_idioms": 3_000_000,
    "mapull": 4_000_000,
    "xinhua": 5_000_000,
}

# 读音/义项/别名全局顺序 id（跨来源唯一；总量 < 2^32，规避 Windows asyncmy OK 包解析限制）
_NEXT_IDS: dict[str, int] = {"pron": 0, "sense": 0, "alias": 0}


def _next_id(kind: str) -> int:
    _NEXT_IDS[kind] += 1
    return _NEXT_IDS[kind]

# 教育部字典官方使用说明（帮助卡片完整展示；文本取自官方 PDF）
MOE_REVISED_USAGE = """《重編國語辭典修訂本》公眾授權使用說明
一、授權方式及範圍
(一) 教育部《重編國語辭典修訂本》係受國際著作權公約與台湾著作權法保護之著作。
(二) 教育部《重編國語辭典修訂本》採用「創用CC-姓名標示-禁止改作 臺灣3.0版授權條款」釋出。此授權條款的內容詳見網址: http://creativecommons.org/licenses/by-nd/3.0/tw/legalcode
(三) 「姓名標示」部分請標示如下:
台湾教育部(Ministry of Education, R.O.C.)。《重編國語辭典修訂本》(版本編號: )網址:http://dict.revised.moe.edu.tw/
(四) 額外授權聲明:
依本著作權利人台湾教育部(Ministry of Education, R.O.C.)之聲明,任何使用者皆得依照「創用CC-姓名標示-禁止改作 臺灣3.0版授權條款」的規定,使用《重編國語辭典修訂本》之資料與素材。使用者對於《重編國語辭典修訂本》個別條目的詞目、部首、筆畫、字形、音讀及釋義等內容不得為任何修改,或轉為簡化字。惟依教育部所提供對照表內容作字碼改換,或不涉及更改《重編國語辭典修訂本》個別條目所有內容之調整行為,可不被認定構成上述禁止修改條款之拘束範圍。
二、使用者承諾事項
使用者利用教育部公眾授權之《重編國語辭典修訂本》資料與素材,無論再散布與否,都必須完整保留本使用說明,並確認資料版本訊息;如發現原始內容錯誤或遺漏,應同意無償提供完整資訊予教育部於研究及修訂之參考。
三、停止提供
其有下列情形之一者,教育部得隨時停止提供《重編國語辭典修訂本》資料與素材,民眾不得向教育部請求任何賠償或補償,教育部亦不負任何賠償或補償之責任:
(一) 因政策變更或其他正當事由,致教育部認為繼續提供資料供民眾使用,已不符合公共利益之要求。
(二) 教育部公開之資料與素材有侵害第三人智慧財產權、隱私權或其他權利之疑慮。"""

MOE_CONCISED_USAGE = """《國語辭典簡編本》公眾授權使用說明
一、授權方式及範圍
(一) 教育部《國語辭典簡編本》係受國際著作權公約與台湾著作權法保護之著作。
(二) 教育部《國語辭典簡編本》採用「創用 CC－姓名標示－禁止改作 臺灣 3.0 版授權條款」釋出。此授權條款的內容詳見網址：http://creativecommons.org/licenses/by-nd/3.0/tw/legalcode
(三) 「姓名標示」部分請標示如下：
台湾教育部（Ministry of Education, R.O.C.）。《國語辭典簡編本》（版本編號：）網址：http://dict.concised.moe.edu.tw/
(四) 額外授權聲明：
依本著作權利人台湾教育部（Ministry of Education, R.O.C.）之聲明，任何使用者皆得依照「創用 CC－姓名標示－禁止改作 臺灣 3.0 版授權條款」的規定，使用《國語辭典簡編本》之資料與素材。使用者對於《國語辭典簡編本》個別條目的詞目、部首、筆畫、字形、音讀及釋義等內容不得為任何修改，或轉為簡化字。惟依教育部所提供對照表內容作字碼改換，或不涉及更改《國語辭典簡編本》個別條目所有內容之調整行為，可不被認定構成上述禁止修改條款之拘束範圍。
二、使用者承諾事項
使用者利用教育部公眾授權之《國語辭典簡編本》資料與素材，無論再散布與否，都必須完整保留本使用說明，並確認資料版本訊息；如發現原始內容錯誤或遺漏，應同意無償提供完整資訊予教育部於研究及修訂之參考。
三、停止提供
其有下列情形之一者，教育部得隨時停止提供《國語辭典簡編本》資料與素材，民眾不得向教育部請求任何賠償或補償，教育部亦不負任何賠償或補償之責任：
(一) 因政策變更或其他正當事由，致教育部認為繼續提供資料供民眾使用，已不符合公共利益之要求。
(二) 教育部公開之資料與素材有侵害第三人智慧財產權、隱私權或其他權利之疑慮。"""

MOE_IDIOMS_USAGE = """《成語典》公眾授權使用說明
一、授權方式及範圍
(一) 教育部《成語典》係受國際著作權公約與台湾著作權法保護之著作。
(二) 教育部《成語典》採用「創用 CC－姓名標示－禁止改作 臺灣3.0版授權條款」釋出。此授權條款的內容詳見網址：http://creativecommons.org/licenses/by-nd/3.0/tw/legalcode
(三) 「姓名標示」部分請標示如下：
台湾教育部（Ministry of Education, R.O.C.）。《成語典》（版本編號：）網址：http://dict.idioms.moe.edu.tw/
(四) 額外授權聲明：
依本著作權利人台湾教育部（Ministry of Education, R.O.C.）之聲明，任何使用者皆得依照「創用 CC－姓名標示－禁止改作 臺灣3.0版授權條款」的規定，使用《成語典》之資料與素材。使用者對於《成語典》個別條目的詞目、音讀、釋義、典源、書證及用法說明等內容不得為任何修改，或轉為簡化字。惟依教育部所提供對照表內容作字碼改換，或不涉及更改《成語典》個別條目所有內容之調整行為，可不被認定構成上述禁止修改條款之拘束範圍。
二、使用者承諾事項
使用者利用教育部公眾授權之《成語典》資料與素材，無論再散布與否，都必須完整保留本使用說明，並確認資料版本訊息；如發現原始內容錯誤或遺漏，應同意無償提供完整資訊予教育部於研究及修訂之參考。
三、停止提供
其有下列情形之一者，教育部得隨時停止提供《成語典》資料與素材，民眾不得向教育部請求任何賠償或補償，教育部亦不負任何賠償或補償之責任：
(一) 因政策變更或其他正當事由，致教育部認為繼續提供資料供民眾使用，已不符合公共利益之要求。
(二) 教育部公開之資料與素材有侵害第三人智慧財產權、隱私權或其他權利之疑慮。"""

MAPULL_USAGE = """《汉语拼音辞典》（mapull/chinese-dictionary）
仓库地址：https://github.com/mapull/chinese-dictionary
许可：MIT License
说明：本项目字库参考资料包含 chinese-xinhua、CC-CEDICT、pinyin-data、funNLP、中国语言文字网等公开资源，以及汉典、字海、叶典网等商业/公开字典站点；作者说明校对过程中未对数据准确性做严格把控。本项目仅用于非商用学习场景，释义仅供参考。"""

XINHUA_USAGE = """《汉语字典》（chinese-xinhua）
仓库地址：https://github.com/pwxcoo/chinese-xinhua
许可：MIT License
说明：仓库 README 说明数据从网上收集整理，用于方便类似需求，无任何商业目的；如有侵权行为将及时删除。本项目仅将其作为简体歇后语/成语/词语补充来源，释义仅供参考。"""


def clean_text(value: Any) -> str:
    """单元格/文本清洗：None→空串、去 _x000D_、规范换行、去首尾空白（不改写正文）"""
    if value is None:
        return ""
    s = str(value)
    s = s.replace("_x000D_", "")
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    return s.strip()


def cjk_only(value: str) -> str:
    """仅保留 CJK 汉字（匹配键归一化；含扩展区/兼容表意文字）"""
    return "".join(ch for ch in value if CJK_RE.match(ch))


def value_text(value: Any) -> str:
    """源字段可能是字符串或列表：统一转为可读文本"""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "、".join(clean_text(x) for x in value if clean_text(x))
    return clean_text(value)


def parse_braces(value: str) -> str:
    """moedict 数据中无法直接编码的字以 {[hex]} 表示，转为对应 Unicode 字符"""
    return BRACE_RE.sub(lambda m: chr(int(m.group(1), 16)), value)


def split_lines(value: str) -> list[str]:
    return [line.strip() for line in value.split("\n") if line.strip()]


def parse_int(value: Any) -> int | None:
    try:
        s = str(value).strip()
        return int(s) if s else None
    except Exception:
        return None


def truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit]


class SourceImporter:
    """单源导入器：累积批量行并分批插入（显式 id，避免逐条查询）"""

    # 单批行数保持较小：义项文本可能很长，避免单条多值 INSERT 超过 max_allowed_packet / asyncmy 解析限制
    ENTRY_BATCH = 1000
    CHILD_BATCH = 300

    def __init__(
        self,
        source_code: str,
        lang: str,
        char_trad_map: dict[str, list[str]] | None = None,
        simp_of_trad: dict[str, str] | None = None,
    ) -> None:
        self.source_code = source_code
        self.lang = lang
        self.base_id = SOURCE_BASE_IDS[source_code]
        self.entry_seq = 0
        self.entry_id_by_key: dict[tuple[str, int], int] = {}
        self.pron_key_to_id: dict[tuple[int, str, str], int] = {}
        self.pron_count_by_entry: dict[int, int] = {}
        self.sense_count_by_pron: dict[int, int] = {}
        self.seen_alias_keys: set[tuple[int, str, str]] = set()
        self.char_trad_map = char_trad_map or {}
        self.simp_of_trad = simp_of_trad or {}
        self.s2t = OpenCC("s2t")
        self.t2s = OpenCC("t2s")
        self.entry_rows: list[dict[str, Any]] = []
        self.pron_rows: list[dict[str, Any]] = []
        self.sense_rows: list[dict[str, Any]] = []
        self.alias_rows: list[dict[str, Any]] = []
        self.stats = {"entries": 0, "aliases": 0, "merged": 0}

    def _add_alias(
        self,
        entry_id: int,
        match_key: str,
        alias: str,
        alias_type: str,
    ) -> None:
        a = truncate(cjk_only(alias), 128)
        if not a or a == match_key:
            return
        # 词头/别名列采用 utf8mb4_bin，精确字符去重即可（兼容表意文字可与统一汉字并存）
        key = (entry_id, a, alias_type)
        if key in self.seen_alias_keys:
            return
        self.seen_alias_keys.add(key)
        self.alias_rows.append(
            {
                "id": _next_id("alias"),
                "entry_id": entry_id,
                "alias": a,
                "alias_type": alias_type,
            }
        )
        self.stats["aliases"] += 1

    def _append_pronunciations(self, entry_id: int, clean_prons: list[dict[str, Any]]) -> None:
        """为词条追加读音/义项（同读音合并义项；重复词条合并到同一张卡片）"""
        for pron in clean_prons:
            p_key = (entry_id, pron["pinyin"], pron["zhuyin"])
            pron_id = self.pron_key_to_id.get(p_key)
            if pron_id is None:
                pron_id = _next_id("pron")
                sort_order = self.pron_count_by_entry.get(entry_id, 0)
                self.pron_count_by_entry[entry_id] = sort_order + 1
                self.pron_key_to_id[p_key] = pron_id
                self.pron_rows.append(
                    {
                        "id": pron_id,
                        "entry_id": entry_id,
                        "pinyin": pron["pinyin"],
                        "zhuyin": pron["zhuyin"],
                        "sort_order": sort_order,
                    }
                )
            for sense in pron["senses"]:
                s_order = self.sense_count_by_pron.get(pron_id, 0)
                self.sense_count_by_pron[pron_id] = s_order + 1
                self.sense_rows.append(
                    {
                        "id": _next_id("sense"),
                        "pronunciation_id": pron_id,
                        "pos": sense["pos"],
                        "definition": sense["definition"],
                        "examples": sense["examples"] or None,
                        "quotes": sense["quotes"] or None,
                        "synonyms": sense["synonyms"],
                        "antonyms": sense["antonyms"],
                        "sort_order": s_order,
                    }
                )

    def _generate_aliases(
        self,
        entry_id: int,
        word: str,
        match_key: str,
        word_type: int,
        xiehouyu_riddle: str,
        extra_aliases: Iterable[tuple[str, str]],
    ) -> None:
        """繁简/歇后语谜面/来源别名（仅匹配用；不改变展示原文）"""
        if word_type == WORD_TYPE_WORD:
            return
        if len(match_key) == 1:
            if self.lang == "zh-Hans":
                for t in self.char_trad_map.get(match_key, []):
                    self._add_alias(entry_id, match_key, t, "s2t")
                conv = self.s2t.convert(match_key)
                self._add_alias(entry_id, match_key, conv, "s2t")
            else:
                conv = self.t2s.convert(match_key)
                self._add_alias(entry_id, match_key, conv, "t2s")
                simp = self.simp_of_trad.get(match_key, "")
                if simp:
                    self._add_alias(entry_id, match_key, simp, "t2s")
        else:
            if self.lang == "zh-Hans":
                self._add_alias(entry_id, match_key, self.s2t.convert(word), "s2t")
            else:
                self._add_alias(entry_id, match_key, self.t2s.convert(word), "t2s")
        if xiehouyu_riddle:
            riddle_key = cjk_only(xiehouyu_riddle)
            if riddle_key:
                self._add_alias(entry_id, match_key, riddle_key, "xiehouyu_riddle")
                if self.lang == "zh-Hans":
                    self._add_alias(entry_id, match_key, self.s2t.convert(riddle_key), "xiehouyu_riddle")
                else:
                    self._add_alias(entry_id, match_key, self.t2s.convert(riddle_key), "xiehouyu_riddle")
        for alias, alias_type in extra_aliases:
            self._add_alias(entry_id, match_key, alias, alias_type)
            if self.lang == "zh-Hans":
                self._add_alias(entry_id, match_key, self.s2t.convert(alias), alias_type)
            else:
                self._add_alias(entry_id, match_key, self.t2s.convert(alias), alias_type)

    def add_entry(
        self,
        word: str,
        word_type: int,
        pronunciations: list[dict[str, Any]],
        *,
        radical: str = "",
        strokes: int | None = None,
        traditional: str = "",
        simplified: str = "",
        extra_aliases: Iterable[tuple[str, str]] = (),
        xiehouyu_riddle: str = "",
    ) -> None:
        """添加一条词条（多读音/多义项；同源同词同类型重复时合并读音与义项）"""
        word = truncate(clean_text(word), 128)
        if not word:
            return
        match_key = truncate(cjk_only(word), 128)
        if not match_key:
            # 允许 mapull 拉丁词条（如 IDC、SOHO）与教育部字形占位词条（如 &8ff0._104_0.gif;）原样入库
            match_key = truncate(re.sub(r"\s+", " ", word).strip(), 128)
        if not match_key:
            return
        # 过滤空义项
        clean_prons: list[dict[str, Any]] = []
        for pron in pronunciations:
            pinyin = truncate(clean_text(pron.get("pinyin", "")), 255)
            zhuyin = truncate(clean_text(pron.get("zhuyin", "")), 255)
            senses: list[dict[str, Any]] = []
            for sense in pron.get("senses", []):
                definition = truncate(clean_text(sense.get("definition", "")), 60000)
                if not definition:
                    continue
                senses.append(
                    {
                        "pos": truncate(clean_text(sense.get("pos", "")), 32),
                        "definition": definition,
                        "examples": sense.get("examples") or [],
                        "quotes": sense.get("quotes") or [],
                        "synonyms": truncate(clean_text(sense.get("synonyms", "")), 255),
                        "antonyms": truncate(clean_text(sense.get("antonyms", "")), 255),
                    }
                )
            if senses:
                clean_prons.append({"pinyin": pinyin, "zhuyin": zhuyin, "senses": senses})
        if not clean_prons:
            return

        key = (word, word_type)
        existing_id = self.entry_id_by_key.get(key)
        if existing_id is not None:
            # 同源同词重复记录（如 xinhua 多音字/多义项分行）：合并到同一词条，不丢释义
            self._append_pronunciations(existing_id, clean_prons)
            self._generate_aliases(
                existing_id, word, match_key, word_type, xiehouyu_riddle, extra_aliases
            )
            self.stats["merged"] += 1
            return

        self.entry_seq += 1
        entry_id = self.base_id + self.entry_seq
        self.entry_id_by_key[key] = entry_id
        self.entry_rows.append(
            {
                "id": entry_id,
                "source_code": self.source_code,
                "word": word,
                "word_type": word_type,
                "match_key": match_key,
                "traditional": truncate(clean_text(traditional), 128),
                "simplified": truncate(clean_text(simplified), 128),
                "radical": truncate(clean_text(radical), 16),
                "strokes": strokes,
                "raw_json": None,
            }
        )
        self._append_pronunciations(entry_id, clean_prons)
        self._generate_aliases(entry_id, word, match_key, word_type, xiehouyu_riddle, extra_aliases)
        self.stats["entries"] += 1

    async def flush(self, force: bool = False) -> None:
        if (
            not force
            and len(self.entry_rows) < self.ENTRY_BATCH
            and len(self.pron_rows) < self.CHILD_BATCH
            and len(self.sense_rows) < self.CHILD_BATCH
            and len(self.alias_rows) < self.CHILD_BATCH
        ):
            return
        if self.entry_rows:
            async with database.engine.begin() as conn:
                await conn.execute(insert(DictEntry.__table__), self.entry_rows)
            self.entry_rows = []
        if self.pron_rows:
            async with database.engine.begin() as conn:
                await conn.execute(insert(DictPronunciation.__table__), self.pron_rows)
            self.pron_rows = []
        if self.sense_rows:
            async with database.engine.begin() as conn:
                await conn.execute(insert(DictSense.__table__), self.sense_rows)
            self.sense_rows = []
        if self.alias_rows:
            async with database.engine.begin() as conn:
                await conn.execute(insert(DictAlias.__table__), self.alias_rows)
            self.alias_rows = []


def find_file(source_dir: Path, patterns: list[str]) -> Path:
    """按优先级在数据目录递归查找文件（排除 .part）"""
    for pattern in patterns:
        direct = source_dir / pattern
        if direct.is_file():
            return direct
        matches = sorted(
            p
            for p in source_dir.rglob(pattern)
            if p.is_file() and not p.name.endswith(".part")
        )
        if matches:
            # 优先官方文件名/较新版本（路径排序取最后一个）
            return matches[-1]
    raise FileNotFoundError(f"未找到字典数据文件：{patterns}（source_dir={source_dir}）")


def find_optional_file(source_dir: Path, patterns: list[str]) -> Path | None:
    """查找可选数据文件（不存在时返回 None）"""
    try:
        return find_file(source_dir, patterns)
    except FileNotFoundError:
        return None


def iter_ndjson(path: Path) -> Iterable[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            s = line.strip().rstrip(",")
            if not s:
                continue
            yield json.loads(s)


def iter_json_array(path: Path) -> Iterable[dict[str, Any]]:
    with path.open("rb") as f:
        for item in ijson.items(f, "item"):
            yield item


def extract_xlsx_from_zip(zip_path: Path, work_dir: Path) -> Path:
    """从官方 zip 取出主数据 xlsx（跳过字段说明等辅助表）"""
    work_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as z:
        candidates = [
            info
            for info in z.infolist()
            if info.filename.lower().endswith(".xlsx")
            and "欄位說明" not in info.filename
            and "字段说明" not in info.filename
        ]
        if not candidates:
            raise FileNotFoundError(f"zip 中未找到 xlsx：{zip_path}")
        info = max(candidates, key=lambda i: i.file_size)
        out = work_dir / Path(info.filename).name
        if not out.exists():
            out.write_bytes(z.read(info.filename))
        return out


async def parse_moe_idioms(zip_path: Path, work_dir: Path) -> tuple[SourceImporter, set[str]]:
    """解析教育部《成語典》（主條成語 + 參考詞語别名）"""
    xlsx = extract_xlsx_from_zip(zip_path, work_dir)
    wb = load_workbook(xlsx, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    rows = ws.iter_rows(values_only=True)
    header = [clean_text(c) for c in next(rows)]
    idx = {name: i for i, name in enumerate(header)}

    def cell(row: tuple[Any, ...], name: str) -> str:
        i = idx.get(name)
        return clean_text(row[i]) if i is not None and i < len(row) else ""

    imp = SourceImporter("moe_idioms", "zh-Hant")
    items: list[dict[str, Any]] = []
    all_words: set[str] = set()
    all_refs: set[str] = set()
    for row in rows:
        word = cell(row, "成語")
        if not word:
            continue
        refs = [x.strip() for x in re.split(r"[、,，;；\s]+", cell(row, "參考詞語")) if x.strip()]
        items.append(
            {
                "word": word,
                "refs": refs,
                "pinyin": cell(row, "漢語拼音"),
                "zhuyin": cell(row, "注音"),
                "definition": cell(row, "釋義"),
                "examples": split_lines(cell(row, "用法說明-例句")),
                "quotes": split_lines(cell(row, "書證")),
                "synonyms": cell(row, "近義成語"),
                "antonyms": cell(row, "反義成語"),
            }
        )
        all_words.add(word)
        all_refs.update(refs)

    # 主條與非主條成語均入库（非主條多為異形/通用成語，本身有釋義與書證）；
    # 參考詞語已是獨立詞條時不再加别名，避免同源同一詞查詢出兩張卡
    for item in items:
        extra_aliases = [(r, "variant") for r in item["refs"] if r not in all_words]
        imp.add_entry(
            item["word"],
            WORD_TYPE_IDIOM,
            [
                {
                    "pinyin": item["pinyin"],
                    "zhuyin": item["zhuyin"],
                    "senses": [
                        {
                            "definition": item["definition"],
                            "examples": item["examples"],
                            "quotes": item["quotes"],
                            "synonyms": item["synonyms"],
                            "antonyms": item["antonyms"],
                        }
                    ],
                }
            ],
            extra_aliases=extra_aliases,
        )
        if imp.entry_seq % 200 == 0:
            await imp.flush()
    wb.close()
    idiom_words = set(all_words)
    idiom_words.update(all_refs)
    return imp, idiom_words


async def parse_moe_dictionary(
    zip_path: Path,
    work_dir: Path,
    source_code: str,
    idiom_words: set[str],
    char_trad_map: dict[str, list[str]] | None = None,
    simp_of_trad: dict[str, str] | None = None,
) -> SourceImporter:
    """解析教育部《重編國語辭典修訂本》/《國語辭典簡編本》xlsx"""
    xlsx = extract_xlsx_from_zip(zip_path, work_dir)
    wb = load_workbook(xlsx, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    rows = ws.iter_rows(values_only=True)
    header = [clean_text(c) for c in next(rows)]
    idx = {name: i for i, name in enumerate(header)}

    def cell(row: tuple[Any, ...], name: str) -> str:
        i = idx.get(name)
        return clean_text(row[i]) if i is not None and i < len(row) else ""

    # 按词条分组：同词多音行合并为一条 entry 的多条 pronunciation
    grouped: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for row in rows:
        word = cell(row, "字詞名")
        if not word:
            continue
        definition = cell(row, "釋義")
        if not definition:
            continue
        item = grouped.get(word)
        if item is None:
            item = {
                "radical": cell(row, "部首字").strip(),
                "strokes": parse_int(cell(row, "總筆畫數")),
                "aliases": [],
                "prons": [],
            }
            grouped[word] = item
        alias_text = cell(row, "辭條別名")
        if alias_text:
            item["aliases"].extend(x.strip() for x in re.split(r"[、,，;；\s]+", alias_text) if x.strip())
        # 「異體字」列仅为标记值（恒为字面量「異體字」），不是异体字列表，不作为别名导入
        item["prons"].append(
            {
                "pinyin": cell(row, "漢語拼音"),
                "zhuyin": cell(row, "注音一式"),
                "senses": [
                    {
                        "definition": definition,
                        "synonyms": cell(row, "相似詞"),
                        "antonyms": cell(row, "相反詞"),
                    }
                ],
            }
        )

    imp = SourceImporter(source_code, "zh-Hant", char_trad_map, simp_of_trad)
    for word, item in grouped.items():
        # 字形占位符视为一个字符（如 &8ff0._104_0.gif; 为单字、&8ff0._104_0.gif;族 为复词）
        word_len = len(GLYPH_TOKEN_RE.sub("x", word))
        if word_len == 1:
            wtype = WORD_TYPE_CHAR
        elif word in idiom_words:
            wtype = WORD_TYPE_IDIOM
        elif any(sep in word for sep in ("──", "——", "—", "－")):
            wtype = WORD_TYPE_XIEHOUYU
        else:
            wtype = WORD_TYPE_WORD
        riddle = ""
        if wtype == WORD_TYPE_XIEHOUYU:
            riddle = re.split(r"──|——|—|－", word, maxsplit=1)[0]
        imp.add_entry(
            word,
            wtype,
            item["prons"],
            radical=item["radical"],
            strokes=item["strokes"],
            extra_aliases=[(a, "variant") for a in item["aliases"]],
            xiehouyu_riddle=riddle,
        )
        if imp.entry_seq % 200 == 0:
            await imp.flush()
    wb.close()
    return imp


def pinyin_key(value: Any) -> str:
    """拼音比较键：去声调、统一 g/ü、小写（mapull 拼音含 ɡ/声调符号）"""
    s = unicodedata.normalize("NFD", str(value or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return s.replace("ɡ", "g").replace("ü", "v").lower().strip()


def load_mapull_char_maps(char_base_path: Path) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]], dict[str, str]]:
    """读取 mapull char_base：字→基础信息、简→繁别名、繁→简映射

    mapull 的 traditional 字段含少量错配（如 春→萵、眠→瞑），别名仅保留 OpenCC 可确认
    或目标字读音一致的映射，避免错误跨字体命中。
    """
    base_map: dict[str, dict[str, Any]] = {}
    for item in iter_ndjson(char_base_path):
        ch = clean_text(item.get("char", ""))
        if ch:
            base_map[ch] = item

    s2t = OpenCC("s2t")
    t2s = OpenCC("t2s")
    char_trad_map: dict[str, list[str]] = {}
    simp_of_trad: dict[str, str] = {}
    for ch, item in base_map.items():
        trad_chars = [c for c in cjk_only(clean_text(item.get("traditional", "")))]
        if not trad_chars:
            continue
        src_pys = {pinyin_key(p) for p in (item.get("pinyin") or []) if pinyin_key(p)}
        kept: list[str] = []
        for tc in trad_chars:
            if tc == ch or tc in kept:
                continue
            confirmed = s2t.convert(ch) == tc or t2s.convert(tc) == ch
            if not confirmed:
                target = base_map.get(tc)
                if target is None:
                    continue
                target_pys = {pinyin_key(p) for p in (target.get("pinyin") or []) if pinyin_key(p)}
                confirmed = bool(src_pys & target_pys)
            if confirmed:
                kept.append(tc)
        if kept:
            char_trad_map[ch] = kept
            for tc in kept:
                simp_of_trad.setdefault(tc, ch)
    return base_map, char_trad_map, simp_of_trad


async def parse_mapull(
    source_dir: Path,
    char_base_path: Path,
    char_detail_path: Path,
    idiom_path: Path,
    word_path: Path,
) -> SourceImporter:
    base_map, char_trad_map, simp_of_trad = load_mapull_char_maps(char_base_path)
    imp = SourceImporter("mapull", "zh-Hans", char_trad_map, simp_of_trad)

    # 1. 单字：char_detail + char_base
    for item in iter_ndjson(char_detail_path):
        ch = clean_text(item.get("char", ""))
        if not ch:
            continue
        base = base_map.get(ch, {})
        radical = clean_text(base.get("radicals", ""))
        strokes = parse_int(base.get("strokes"))
        traditional = clean_text(base.get("traditional", ""))
        simplified = ch
        prons: list[dict[str, Any]] = []
        for pron in item.get("pronunciations", []) or []:
            pinyin = clean_text(pron.get("pinyin", ""))
            senses: list[dict[str, Any]] = []
            for ex in pron.get("explanations", []) or []:
                content = clean_text(ex.get("content", ""))
                simp = value_text(ex.get("simplified"))
                if simp:
                    simplified = simp
                words_used = False
                if not content:
                    same = value_text(ex.get("same"))
                    refer = value_text(ex.get("refer"))
                    modern = value_text(ex.get("modern"))
                    variant = value_text(ex.get("variant"))
                    typo = value_text(ex.get("typo"))
                    if same:
                        content = f"同「{same}」"
                    elif refer:
                        content = f"见「{refer}」"
                    elif modern:
                        content = f"同「{modern}」"
                    elif variant:
                        content = f"同「{variant}」"
                    elif simp:
                        content = f"简化字作「{simp}」"
                    elif typo:
                        content = f"误作「{typo}」"
                    elif ex.get("words"):
                        word_parts: list[str] = []
                        for w in ex.get("words") or []:
                            if isinstance(w, dict):
                                ww = clean_text(w.get("word", ""))
                                wt = clean_text(w.get("text", ""))
                                if ww and wt:
                                    word_parts.append(f"{ww}：{wt}")
                                elif ww or wt:
                                    word_parts.append(ww or wt)
                        if word_parts:
                            content = "；".join(word_parts)
                            words_used = True
                    if not content:
                        if ex.get("unknown"):
                            content = "义未详。"
                        else:
                            continue
                examples: list[str] = []
                if ex.get("example"):
                    examples.append(clean_text(ex.get("example")))
                if not words_used:
                    for w in ex.get("words", []) or []:
                        if isinstance(w, dict) and w.get("word"):
                            text_w = clean_text(w.get("text", ""))
                            examples.append(f"{clean_text(w.get('word'))}：{text_w}" if text_w else clean_text(w.get("word")))
                quotes: list[str] = []
                for d in ex.get("detail", []) or []:
                    if isinstance(d, dict) and d.get("text"):
                        book = clean_text(d.get("book", ""))
                        quotes.append(f"{clean_text(d.get('text'))}（{book}）" if book else clean_text(d.get("text")))
                senses.append(
                    {
                        "pos": clean_text(ex.get("speech", "")),
                        "definition": content,
                        "examples": examples,
                        "quotes": quotes,
                    }
                )
            if not senses:
                # 源字典仅有读音、无释义对象：保留词条并明确标注来源缺失
                senses.append({"pos": "", "definition": "（源字典未提供释义）", "examples": [], "quotes": []})
            prons.append({"pinyin": pinyin, "zhuyin": "", "senses": senses})
        if not prons:
            continue
        imp.add_entry(
            ch,
            WORD_TYPE_CHAR,
            prons,
            radical=radical,
            strokes=strokes,
            traditional=traditional,
            simplified=simplified,
        )
        if imp.entry_seq % 200 == 0:
            await imp.flush()
            if imp.entry_seq % 2000 == 0:
                print(f"[mapull] char entries={imp.entry_seq}", flush=True)

    # 2. 成语
    for item in iter_json_array(idiom_path):
        word = clean_text(item.get("word", ""))
        if not word:
            continue
        pinyin = clean_text(item.get("pinyin", ""))
        definition = clean_text(item.get("explanation", ""))
        if not definition:
            usage = clean_text(item.get("usage", ""))
            definition = f"用法：{usage}" if usage else "（源字典未提供释义）"
        examples: list[str] = []
        ex = item.get("example")
        if isinstance(ex, dict) and ex.get("text"):
            examples.append(clean_text(ex.get("text")))
        elif isinstance(ex, str) and ex:
            examples.append(clean_text(ex))
        quotes: list[str] = []
        for key in ("source", "quote"):
            q = item.get(key)
            if isinstance(q, dict) and q.get("text"):
                book = clean_text(q.get("book", ""))
                quotes.append(f"{clean_text(q.get('text'))}（{book}）" if book else clean_text(q.get("text")))
        synonyms = "、".join(clean_text(x) for x in (item.get("similar") or []) if clean_text(x))
        antonyms = "、".join(clean_text(x) for x in (item.get("opposite") or []) if clean_text(x))
        imp.add_entry(
            word,
            WORD_TYPE_IDIOM,
            [
                {
                    "pinyin": pinyin,
                    "zhuyin": "",
                    "senses": [
                        {
                            "definition": definition,
                            "examples": examples,
                            "quotes": quotes,
                            "synonyms": synonyms,
                            "antonyms": antonyms,
                        }
                    ],
                }
            ],
        )
        if imp.entry_seq % 200 == 0:
            await imp.flush()

    # 3. 普通词语（不参与多字提取；全量保留 word.json 非空词条，含与 idiom.json 重叠的成语）
    for item in iter_json_array(word_path):
        word = clean_text(item.get("word", ""))
        if not word:
            continue
        definition = clean_text(item.get("explanation", ""))
        similar = [clean_text(x) for x in (item.get("similar") or []) if clean_text(x)]
        if not definition:
            definition = ("近义：" + "、".join(similar)) if similar else "（源字典未提供释义）"
        imp.add_entry(
            word,
            WORD_TYPE_WORD,
            [
                {
                    "pinyin": clean_text(item.get("pinyin", "")),
                    "zhuyin": "",
                    "senses": [{"definition": definition, "synonyms": "、".join(similar)}],
                }
            ],
        )
        if imp.entry_seq % 200 == 0:
            await imp.flush()
            if imp.entry_seq % 50000 == 0:
                print(f"[mapull] total entries={imp.entry_seq}", flush=True)
    return imp


async def parse_xinhua(
    source_dir: Path,
    char_trad_map: dict[str, list[str]] | None = None,
    simp_of_trad: dict[str, str] | None = None,
) -> SourceImporter:
    word_path = find_file(source_dir, ["**/chinese-xinhua*/data/word.json", "**/data/word.json"])
    ci_path = find_file(source_dir, ["**/chinese-xinhua*/data/ci.json", "**/data/ci.json"])
    idiom_path = find_file(source_dir, ["**/chinese-xinhua*/data/idiom.json", "**/data/idiom.json"])
    xie_path = find_file(source_dir, ["**/chinese-xinhua*/data/xiehouyu.json", "**/data/xiehouyu.json"])
    imp = SourceImporter("xinhua", "zh-Hans", char_trad_map, simp_of_trad)

    # 1. 单字
    for item in iter_json_array(word_path):
        word = clean_text(item.get("word", ""))
        if not word:
            continue
        definition = clean_text(item.get("explanation", "")) or clean_text(item.get("more", ""))
        if not definition:
            continue
        pinyin = clean_text(item.get("pinyin", ""))
        radical = clean_text(item.get("radicals", ""))
        strokes = parse_int(item.get("strokes"))
        imp.add_entry(
            word,
            WORD_TYPE_CHAR,
            [
                {
                    "pinyin": pinyin,
                    "zhuyin": "",
                    "senses": [{"definition": definition}],
                }
            ],
            radical=radical,
            strokes=strokes,
        )
        if imp.entry_seq % 200 == 0:
            await imp.flush()

    # 2. 成语
    for item in iter_json_array(idiom_path):
        word = clean_text(item.get("word", ""))
        if not word:
            continue
        definition = clean_text(item.get("explanation", ""))
        if not definition:
            continue
        examples = [clean_text(item.get("example"))] if clean_text(item.get("example")) else []
        quotes = [clean_text(item.get("derivation"))] if clean_text(item.get("derivation")) else []
        imp.add_entry(
            word,
            WORD_TYPE_IDIOM,
            [
                {
                    "pinyin": clean_text(item.get("pinyin", "")),
                    "zhuyin": "",
                    "senses": [
                        {
                            "definition": definition,
                            "examples": examples,
                            "quotes": quotes,
                        }
                    ],
                }
            ],
        )
        if imp.entry_seq % 200 == 0:
            await imp.flush()

    # 3. 歇后语（全句词条 + 谜面别名）
    for item in iter_json_array(xie_path):
        riddle = clean_text(item.get("riddle", ""))
        answer = clean_text(item.get("answer", ""))
        if not riddle or not answer:
            continue
        word = f"{riddle}——{answer}"
        imp.add_entry(
            word,
            WORD_TYPE_XIEHOUYU,
            [
                {
                    "pinyin": "",
                    "zhuyin": "",
                    "senses": [{"definition": f"谜底：{answer}"}],
                }
            ],
            xiehouyu_riddle=riddle,
        )
        if imp.entry_seq % 200 == 0:
            await imp.flush()

    # 4. 普通词语（全量保留 ci.json 词条，含与 idiom.json 重叠的成语；空释义保留并标注）
    for item in iter_json_array(ci_path):
        word = clean_text(item.get("ci", ""))
        if not word:
            continue
        definition = clean_text(item.get("explanation", ""))
        if not definition:
            definition = "（源字典未提供释义）"
        imp.add_entry(
            word,
            WORD_TYPE_WORD,
            [
                {
                    "pinyin": "",
                    "zhuyin": "",
                    "senses": [{"definition": definition}],
                }
            ],
        )
        if imp.entry_seq % 200 == 0:
            await imp.flush()
            if imp.entry_seq % 50000 == 0:
                print(f"[xinhua] total entries={imp.entry_seq}", flush=True)
    return imp


def build_source_rows() -> list[dict[str, Any]]:
    """字典来源元数据（帮助卡片与横向排序真源）"""
    return [
        {
            "id": 1,
            "source_code": "moe_revised",
            "name": "《重編國語辭典修訂本》",
            "lang": "zh-Hant",
            "version": "dict_revised_2015_20260929",
            "license": "CC BY-ND 3.0 臺灣",
            "license_url": "https://creativecommons.org/licenses/by-nd/3.0/tw/legalcode",
            "attribution": "台湾教育部(Ministry of Education, R.O.C.)。《重編國語辭典修訂本》(版本編號: dict_revised_2015_20260929) 網址:http://dict.revised.moe.edu.tw/",
            "usage_notice": MOE_REVISED_USAGE,
            "source_url": "https://language.moe.gov.tw/001/Upload/Files/site_content/M0001/respub/dict_reviseddict_download.html",
            "sort_order": 10,
            "enabled": 1,
        },
        {
            "id": 2,
            "source_code": "moe_concised",
            "name": "《國語辭典簡編本》",
            "lang": "zh-Hant",
            "version": "dict_concised_2014_20260929",
            "license": "CC BY-ND 3.0 臺灣",
            "license_url": "https://creativecommons.org/licenses/by-nd/3.0/tw/legalcode",
            "attribution": "台湾教育部(Ministry of Education, R.O.C.)。《國語辭典簡編本》(版本編號: dict_concised_2014_20260929) 網址:http://dict.concised.moe.edu.tw/",
            "usage_notice": MOE_CONCISED_USAGE,
            "source_url": "https://language.moe.gov.tw/001/Upload/Files/site_content/M0001/respub/dict_concised_download.html",
            "sort_order": 20,
            "enabled": 1,
        },
        {
            "id": 3,
            "source_code": "moe_idioms",
            "name": "《成語典》",
            "lang": "zh-Hant",
            "version": "dict_idioms_2020_20260929",
            "license": "CC BY-ND 3.0 臺灣",
            "license_url": "https://creativecommons.org/licenses/by-nd/3.0/tw/legalcode",
            "attribution": "台湾教育部(Ministry of Education, R.O.C.)。《成語典》(版本編號: dict_idioms_2020_20260929) 網址:http://dict.idioms.moe.edu.tw/",
            "usage_notice": MOE_IDIOMS_USAGE,
            "source_url": "https://language.moe.gov.tw/001/Upload/Files/site_content/M0001/respub/dict_idiomsdict_download.html",
            "sort_order": 30,
            "enabled": 1,
        },
        {
            "id": 4,
            "source_code": "mapull",
            "name": "《汉语拼音辞典》",
            "lang": "zh-Hans",
            "version": "mapull/chinese-dictionary@main (2025-02-04)",
            "license": "MIT",
            "license_url": "https://github.com/mapull/chinese-dictionary/blob/main/LICENSE",
            "attribution": "mapull/chinese-dictionary（汉语拼音辞典）",
            "usage_notice": MAPULL_USAGE,
            "source_url": "https://github.com/mapull/chinese-dictionary",
            "sort_order": 10,
            "enabled": 1,
        },
        {
            "id": 5,
            "source_code": "xinhua",
            "name": "《汉语字典》",
            "lang": "zh-Hans",
            "version": "pwxcoo/chinese-xinhua@master (2023-12-26)",
            "license": "MIT",
            "license_url": "https://github.com/pwxcoo/chinese-xinhua/blob/master/LICENSE",
            "attribution": "pwxcoo/chinese-xinhua（汉语字典）",
            "usage_notice": XINHUA_USAGE,
            "source_url": "https://github.com/pwxcoo/chinese-xinhua",
            "sort_order": 20,
            "enabled": 1,
        },
    ]


def _glyph_name_key(value: str) -> str:
    """字图文件名归一化比较键（忽略扩展名前的尾随下划线与大小写）"""
    stem, dot, ext = value.rpartition(".")
    if not dot:
        return value.lower()
    return f"{stem.rstrip('_').lower()}.{ext.lower()}"


def collect_glyph_mapping_tokens(zf: zipfile.ZipFile) -> list[str]:
    """从官方字图包内的对照表 xlsx 收集字形占位符（如 &91dd._104_0.gif;）"""
    tokens: list[str] = []
    seen: set[str] = set()
    for info in zf.infolist():
        if not info.filename.lower().endswith((".xlsx", ".xlsm")):
            continue
        try:
            wb = load_workbook(io.BytesIO(zf.read(info.filename)), read_only=True, data_only=True)
        except Exception:
            continue
        try:
            for ws in wb.worksheets:
                for row in ws.iter_rows(values_only=True):
                    for value in row:
                        if not isinstance(value, str):
                            continue
                        token = value.strip()
                        if (
                            len(token) > 2
                            and token.startswith("&")
                            and token.endswith(";")
                            and token not in seen
                            and re.search(r"\.(?:gif|png|jpe?g)$", token[1:-1], re.IGNORECASE)
                        ):
                            seen.add(token)
                            tokens.append(token)
        finally:
            wb.close()
    return tokens


def collect_xlsx_glyph_tokens(xlsx_path: Path) -> set[str]:
    """收集文本 xlsx 中出现的字形占位符（用于校验字形覆盖与匹配原始大小写）"""
    tokens: set[str] = set()
    wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        ws = wb[wb.sheetnames[0]]
        for row in ws.iter_rows(values_only=True):
            for value in row:
                if isinstance(value, str) and "&" in value:
                    tokens.update(GLYPH_TOKEN_RE.findall(value))
    finally:
        wb.close()
    return tokens


def resolve_glyph_token(
    file_name: str, mapping_tokens: list[str], text_tokens: set[str] | None = None
) -> str:
    """按文件名匹配对照表/文本占位符；无匹配时按 &文件名; 生成（保留原文件名）"""
    default = f"{file_name};" if file_name.startswith("&") else f"&{file_name};"
    candidates = mapping_tokens or sorted(text_tokens or ())
    if not candidates:
        return default
    if default in candidates:
        return default
    target = _glyph_name_key(file_name)
    for token in candidates:
        if _glyph_name_key(token[1:-1]) == target:
            return token
    return default


def detect_image_mime(data: bytes) -> str:
    """按文件头识别图片类型（源数据存在扩展名 .jpg 实为 PNG/GIF 的文件）"""
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    return ""


def build_glyph_rows(
    zip_path: Path, source_code: str, text_tokens: set[str] | None = None
) -> list[dict[str, Any]]:
    """读取官方字图包内全部 GIF/PNG/JPG 文件（二进制原样）"""
    rows: list[dict[str, Any]] = []
    with zipfile.ZipFile(zip_path) as zf:
        mapping_tokens = collect_glyph_mapping_tokens(zf)
        for info in zf.infolist():
            if info.is_dir():
                continue
            file_name = Path(info.filename).name
            fallback_mime = GLYPH_MIME_TYPES.get(Path(file_name).suffix.lower())
            if not fallback_mime:
                continue
            data = zf.read(info.filename)
            rows.append(
                {
                    "source_code": source_code,
                    "file_name": file_name,
                    "token": resolve_glyph_token(file_name, mapping_tokens, text_tokens),
                    "mime_type": detect_image_mime(data) or fallback_mime,
                    "data": data,
                }
            )
    return rows


async def import_glyphs(
    source_code: str,
    zip_path: Path,
    text_tokens: set[str] | None = None,
    batch_size: int = 50,
) -> int:
    """批量导入原版字形图（小批量避免单条多值 INSERT 超过 max_allowed_packet）"""
    rows = build_glyph_rows(zip_path, source_code, text_tokens)
    for i in range(0, len(rows), batch_size):
        async with database.engine.begin() as conn:
            await conn.execute(insert(DictGlyph.__table__), rows[i : i + batch_size])
    return len(rows)


async def verify_glyph_tokens(source_code: str, text_tokens: set[str]) -> None:
    """校验文本中引用的全部字形占位符均已入库（缺一即失败，保证与原版完全匹配）"""
    if not text_tokens:
        return
    async with database.engine.connect() as conn:
        result = await conn.execute(
            text("SELECT token FROM dict_glyphs WHERE source_code = :source_code"),
            {"source_code": source_code},
        )
        stored = {row[0] for row in result}
    missing = sorted(text_tokens - stored)
    if missing:
        raise RuntimeError(f"{source_code} 字形占位符缺少对应字形图：{missing}")


async def reset_tables() -> None:
    async with database.engine.begin() as conn:
        for table in (
            "dict_glyphs",
            "dict_aliases",
            "dict_senses",
            "dict_pronunciations",
            "dict_entries",
            "dict_sources",
        ):
            await conn.execute(text(f"DELETE FROM {table}"))


async def main() -> None:
    parser = argparse.ArgumentParser(description="导入字典数据到 wuzuniao_bai")
    parser.add_argument("--source-dir", required=True, help="字典数据目录")
    args = parser.parse_args()
    source_dir = Path(args.source_dir).resolve()
    work_dir = source_dir / "_extracted_xlsx"

    revised_zip = find_file(source_dir, ["dict_revised_[0-9]*.zip", "**/dict_revised_[0-9]*.zip"])
    concised_zip = find_file(source_dir, ["dict_concised_[0-9]*.zip", "**/dict_concised_[0-9]*.zip"])
    idioms_zip = find_file(source_dir, ["dict_idioms_[0-9]*.zip", "**/dict_idioms_[0-9]*.zip"])
    revised_pic_zip = find_file(
        source_dir, ["dict_revised_pic_*.zip", "**/dict_revised_pic_*.zip"]
    )
    concised_pic_zip = find_file(
        source_dir, ["dict_concised_pic_*.zip", "**/dict_concised_pic_*.zip"]
    )
    idioms_pic_zip = find_file(source_dir, ["dict_idioms_pic_*.zip", "**/dict_idioms_pic_*.zip"])
    concised_word_pic_zip = find_optional_file(
        source_dir, ["dict_concised_word_pic_*.zip", "**/dict_concised_word_pic_*.zip"]
    )
    print(f"MOE revised zip: {revised_zip.name}", flush=True)
    print(f"MOE concised zip: {concised_zip.name}", flush=True)
    print(f"MOE idioms zip: {idioms_zip.name}", flush=True)
    print(f"MOE revised pic zip: {revised_pic_zip.name}", flush=True)
    print(f"MOE concised pic zip: {concised_pic_zip.name}", flush=True)
    print(f"MOE idioms pic zip: {idioms_pic_zip.name}", flush=True)
    if concised_word_pic_zip is not None:
        print(f"MOE concised word pic zip: {concised_word_pic_zip.name}", flush=True)

    await reset_tables()
    async with database.engine.begin() as conn:
        await conn.execute(insert(DictSource.__table__), build_source_rows())

    # 原版字形图：官方字图包内全部 GIF/PNG/JPG 原样入库
    revised_tokens = collect_xlsx_glyph_tokens(
        extract_xlsx_from_zip(revised_zip, work_dir)
    )
    concised_tokens = collect_xlsx_glyph_tokens(
        extract_xlsx_from_zip(concised_zip, work_dir)
    )
    idioms_tokens = collect_xlsx_glyph_tokens(
        extract_xlsx_from_zip(idioms_zip, work_dir)
    )
    glyph_counts = {
        "moe_revised": await import_glyphs("moe_revised", revised_pic_zip, revised_tokens),
        "moe_concised": await import_glyphs("moe_concised", concised_pic_zip, concised_tokens),
        "moe_idioms": await import_glyphs("moe_idioms", idioms_pic_zip, idioms_tokens),
    }
    if concised_word_pic_zip is not None:
        glyph_counts["moe_concised"] += await import_glyphs(
            "moe_concised", concised_word_pic_zip, concised_tokens
        )
    for code, tokens in (
        ("moe_revised", revised_tokens),
        ("moe_concised", concised_tokens),
        ("moe_idioms", idioms_tokens),
    ):
        await verify_glyph_tokens(code, tokens)
    print(f"[glyphs] {glyph_counts}", flush=True)

    # mapull 单字繁简映射（已过滤错配）：供教育部/汉语字典补充别名，覆盖 OpenCC 未收录的异体字
    char_base = find_file(source_dir, ["**/character/char_base.json"])
    _, char_trad_map, simp_of_trad = load_mapull_char_maps(char_base)

    # 1. 成語典（先导入以建立成语集合，供重编本/简编本分类）
    idioms_imp, idiom_words = await parse_moe_idioms(idioms_zip, work_dir)
    await idioms_imp.flush(force=True)
    print(f"[moe_idioms] entries={idioms_imp.stats['entries']} merged={idioms_imp.stats['merged']} aliases={idioms_imp.stats['aliases']}", flush=True)

    # 2. 重編國語辭典修訂本
    revised_imp = await parse_moe_dictionary(
        revised_zip, work_dir, "moe_revised", idiom_words, char_trad_map, simp_of_trad
    )
    await revised_imp.flush(force=True)
    print(f"[moe_revised] entries={revised_imp.stats['entries']} merged={revised_imp.stats['merged']} aliases={revised_imp.stats['aliases']}", flush=True)

    # 3. 國語辭典簡編本
    concised_imp = await parse_moe_dictionary(
        concised_zip, work_dir, "moe_concised", idiom_words, char_trad_map, simp_of_trad
    )
    await concised_imp.flush(force=True)
    print(f"[moe_concised] entries={concised_imp.stats['entries']} merged={concised_imp.stats['merged']} aliases={concised_imp.stats['aliases']}", flush=True)

    # 4. mapull（简体主字典）
    char_detail = find_file(source_dir, ["**/character/char_detail.json"])
    mapull_idiom = find_file(source_dir, ["**/idiom/idiom.json"])
    mapull_word = find_file(source_dir, ["**/word/word.json"])
    mapull_imp = await parse_mapull(source_dir, char_base, char_detail, mapull_idiom, mapull_word)
    await mapull_imp.flush(force=True)
    print(f"[mapull] entries={mapull_imp.stats['entries']} merged={mapull_imp.stats['merged']} aliases={mapull_imp.stats['aliases']}", flush=True)

    # 5. chinese-xinhua（简体补充：歇后语/成语/词语）
    xinhua_imp = await parse_xinhua(source_dir, char_trad_map, simp_of_trad)
    await xinhua_imp.flush(force=True)
    print(f"[xinhua] entries={xinhua_imp.stats['entries']} merged={xinhua_imp.stats['merged']} aliases={xinhua_imp.stats['aliases']}", flush=True)

    await database.engine.dispose()
    print("字典导入完成", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
