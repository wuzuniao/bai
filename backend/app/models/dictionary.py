"""
字典查询 ORM 模型（表结构真源见 backend/sql/add_dictionary_tables.sql）
--------------------------------------------------------------------------
- 与业务同库 wuzuniao_bai；数据只读，由 backend/scripts/import_dictionary.py 批量导入
- 教育部字典原文按源原样存储（不转简体/不改写）；繁简别名仅用于查询匹配
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BIGINT, TEXT, VARCHAR, DateTime, Index, UniqueConstraint
from sqlalchemy.dialects.mysql import JSON, LONGBLOB, MEDIUMTEXT, TINYINT
from sqlalchemy.orm import Mapped, mapped_column

from ..core.db import Base
from ..utils.timezone import TimezoneUtil


class DictSource(Base):
    """字典来源与授权/版本信息（同时控制横向卡片顺序与帮助卡片内容）"""

    __tablename__ = "dict_sources"
    __table_args__ = (UniqueConstraint("source_code", name="uk_dict_sources_code"),)

    id: Mapped[int] = mapped_column(BIGINT, primary_key=True, autoincrement=True)
    source_code: Mapped[str] = mapped_column(VARCHAR(32), nullable=False)
    name: Mapped[str] = mapped_column(VARCHAR(100), nullable=False)
    lang: Mapped[str] = mapped_column(VARCHAR(16), nullable=False, default="zh-Hant", server_default="zh-Hant")
    version: Mapped[str] = mapped_column(VARCHAR(64), nullable=False, default="", server_default="")
    license: Mapped[str] = mapped_column(VARCHAR(100), nullable=False, default="", server_default="")
    license_url: Mapped[str] = mapped_column(VARCHAR(255), nullable=False, default="", server_default="")
    attribution: Mapped[str | None] = mapped_column(TEXT, nullable=True)
    usage_notice: Mapped[str | None] = mapped_column(MEDIUMTEXT, nullable=True)
    source_url: Mapped[str] = mapped_column(VARCHAR(255), nullable=False, default="", server_default="")
    sort_order: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    enabled: Mapped[bool] = mapped_column(TINYINT(1), nullable=False, default=True, server_default="1")
    imported_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default="CURRENT_TIMESTAMP", onupdate=TimezoneUtil.now
    )


class DictEntry(Base):
    """字典词条（同源同词合并多读音；跨源/跨字体各自成卡片）"""

    __tablename__ = "dict_entries"
    __table_args__ = (
        UniqueConstraint("source_code", "word", "word_type", name="uk_dict_entry_source_word"),
        Index("idx_dict_entry_match", "match_key"),
        Index("idx_dict_entry_word", "word"),
    )

    id: Mapped[int] = mapped_column(BIGINT, primary_key=True, autoincrement=True)
    source_code: Mapped[str] = mapped_column(VARCHAR(32), nullable=False)
    word: Mapped[str] = mapped_column(VARCHAR(128), nullable=False)
    word_type: Mapped[int] = mapped_column(TINYINT, nullable=False, default=0, server_default="0")
    match_key: Mapped[str] = mapped_column(VARCHAR(128), nullable=False, default="", server_default="")
    traditional: Mapped[str] = mapped_column(VARCHAR(128), nullable=False, default="", server_default="")
    simplified: Mapped[str] = mapped_column(VARCHAR(128), nullable=False, default="", server_default="")
    radical: Mapped[str] = mapped_column(VARCHAR(16), nullable=False, default="", server_default="")
    strokes: Mapped[int | None] = mapped_column(nullable=True)
    raw_json: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default="CURRENT_TIMESTAMP", onupdate=TimezoneUtil.now
    )


class DictPronunciation(Base):
    """词条读音（多音字/异读按读音分组）"""

    __tablename__ = "dict_pronunciations"
    __table_args__ = (Index("idx_dict_pron_entry", "entry_id", "sort_order"),)

    id: Mapped[int] = mapped_column(BIGINT, primary_key=True, autoincrement=True)
    entry_id: Mapped[int] = mapped_column(BIGINT, nullable=False)
    pinyin: Mapped[str] = mapped_column(VARCHAR(255), nullable=False, default="", server_default="")
    zhuyin: Mapped[str] = mapped_column(VARCHAR(255), nullable=False, default="", server_default="")
    sort_order: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default="CURRENT_TIMESTAMP", onupdate=TimezoneUtil.now
    )


class DictSense(Base):
    """词条义项（按读音分组）"""

    __tablename__ = "dict_senses"
    __table_args__ = (Index("idx_dict_sense_pron", "pronunciation_id", "sort_order"),)

    id: Mapped[int] = mapped_column(BIGINT, primary_key=True, autoincrement=True)
    pronunciation_id: Mapped[int] = mapped_column(BIGINT, nullable=False)
    pos: Mapped[str] = mapped_column(VARCHAR(32), nullable=False, default="", server_default="")
    definition: Mapped[str] = mapped_column(TEXT, nullable=False)
    examples: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    quotes: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    synonyms: Mapped[str] = mapped_column(VARCHAR(255), nullable=False, default="", server_default="")
    antonyms: Mapped[str] = mapped_column(VARCHAR(255), nullable=False, default="", server_default="")
    sort_order: Mapped[int] = mapped_column(nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default="CURRENT_TIMESTAMP", onupdate=TimezoneUtil.now
    )


class DictAlias(Base):
    """词条查询别名（繁简别名、歇后语谜面别名等；仅用于匹配，不改变展示原文）"""

    __tablename__ = "dict_aliases"
    __table_args__ = (
        UniqueConstraint("entry_id", "alias", "alias_type", name="uk_dict_alias_entry"),
        Index("idx_dict_alias_alias", "alias"),
    )

    id: Mapped[int] = mapped_column(BIGINT, primary_key=True, autoincrement=True)
    entry_id: Mapped[int] = mapped_column(BIGINT, nullable=False)
    alias: Mapped[str] = mapped_column(VARCHAR(128), nullable=False)
    alias_type: Mapped[str] = mapped_column(VARCHAR(16), nullable=False, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default="CURRENT_TIMESTAMP", onupdate=TimezoneUtil.now
    )


class DictGlyph(Base):
    """字典原版字形图（官方字图包内的 GIF/PNG/JPG 二进制原样存储）"""

    __tablename__ = "dict_glyphs"
    __table_args__ = (
        UniqueConstraint("source_code", "file_name", name="uk_dict_glyph_source_file"),
        Index("idx_dict_glyph_token", "source_code", "token"),
    )

    id: Mapped[int] = mapped_column(BIGINT, primary_key=True, autoincrement=True)
    source_code: Mapped[str] = mapped_column(VARCHAR(32), nullable=False)
    file_name: Mapped[str] = mapped_column(VARCHAR(128), nullable=False)
    token: Mapped[str] = mapped_column(VARCHAR(128), nullable=False, default="", server_default="")
    mime_type: Mapped[str] = mapped_column(VARCHAR(32), nullable=False, default="", server_default="")
    data: Mapped[bytes] = mapped_column(LONGBLOB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default="CURRENT_TIMESTAMP", onupdate=TimezoneUtil.now
    )
