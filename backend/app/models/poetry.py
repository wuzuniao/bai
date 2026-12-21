"""古诗词数据表 ORM 模型（纯数据表，不承载随机/展示等业务字段）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BIGINT, JSON, VARCHAR, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from ..core.db import Base


class PoemColumnsMixin:
    """13 张正文表共用的数据字段。"""

    id: Mapped[int] = mapped_column(BIGINT, primary_key=True, autoincrement=True)
    poem_key: Mapped[str] = mapped_column(VARCHAR(512), nullable=False)
    source_uid: Mapped[str] = mapped_column(VARCHAR(128), nullable=False, default="")
    title: Mapped[str] = mapped_column(VARCHAR(255), nullable=False, default="")
    author_id: Mapped[int | None] = mapped_column(BIGINT, nullable=True)
    author_name: Mapped[str] = mapped_column(VARCHAR(128), nullable=False, default="")
    dynasty: Mapped[str] = mapped_column(VARCHAR(32), nullable=False, default="")
    collection: Mapped[str] = mapped_column(VARCHAR(64), nullable=False, default="")
    volume: Mapped[str] = mapped_column(VARCHAR(64), nullable=False, default="")
    section: Mapped[str] = mapped_column(VARCHAR(255), nullable=False, default="")
    chapter: Mapped[str] = mapped_column(VARCHAR(255), nullable=False, default="")
    rhythmic: Mapped[str] = mapped_column(VARCHAR(128), nullable=False, default="")
    raw_content: Mapped[str] = mapped_column(Text, nullable=False)
    lines_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    pinyin_source: Mapped[str] = mapped_column(VARCHAR(32), nullable=False, default="")
    pinyin_version: Mapped[str] = mapped_column(VARCHAR(64), nullable=False, default="")
    raw_json: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(JSON, nullable=True)
    content_hash: Mapped[str] = mapped_column(VARCHAR(64), nullable=False, default="")
    interchange_group: Mapped[str] = mapped_column(VARCHAR(64), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


class PoemTangshi(PoemColumnsMixin, Base):
    __tablename__ = "poem_tangshi"


class PoemSongshi(PoemColumnsMixin, Base):
    __tablename__ = "poem_songshi"


class PoemSongci(PoemColumnsMixin, Base):
    __tablename__ = "poem_songci"


class PoemWudaici(PoemColumnsMixin, Base):
    __tablename__ = "poem_wudaici"


class PoemYuanqu(PoemColumnsMixin, Base):
    __tablename__ = "poem_yuanqu"


class PoemShijing(PoemColumnsMixin, Base):
    __tablename__ = "poem_shijing"


class PoemChuci(PoemColumnsMixin, Base):
    __tablename__ = "poem_chuci"


class PoemAnthology(PoemColumnsMixin, Base):
    __tablename__ = "poem_anthology"


class PoemGuwen(PoemColumnsMixin, Base):
    __tablename__ = "poem_guwen"


class PoemClassics(PoemColumnsMixin, Base):
    __tablename__ = "poem_classics"


class PoemMengxue(PoemColumnsMixin, Base):
    __tablename__ = "poem_mengxue"


class PoemFu(PoemColumnsMixin, Base):
    __tablename__ = "poem_fu"


class PoemYuefu(PoemColumnsMixin, Base):
    __tablename__ = "poem_yuefu"


class PoemAuthor(Base):
    __tablename__ = "poem_authors"

    id: Mapped[int] = mapped_column(BIGINT, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(VARCHAR(128), nullable=False)
    dynasty: Mapped[str] = mapped_column(VARCHAR(32), nullable=False, default="")
    aliases: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    courtesy_name: Mapped[str] = mapped_column(VARCHAR(128), nullable=False, default="")
    art_name: Mapped[str] = mapped_column(VARCHAR(128), nullable=False, default="")
    birth_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    death_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    birth_place: Mapped[str] = mapped_column(VARCHAR(128), nullable=False, default="")
    death_place: Mapped[str] = mapped_column(VARCHAR(128), nullable=False, default="")
    biography: Mapped[str | None] = mapped_column(Text, nullable=True)
    occupations: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    period: Mapped[str] = mapped_column(VARCHAR(64), nullable=False, default="")
    gender: Mapped[str] = mapped_column(VARCHAR(16), nullable=False, default="")
    wikidata_id: Mapped[str] = mapped_column(VARCHAR(32), nullable=False, default="")
    cbdb_id: Mapped[str] = mapped_column(VARCHAR(32), nullable=False, default="")
    viaf_id: Mapped[str] = mapped_column(VARCHAR(32), nullable=False, default="")
    loc_id: Mapped[str] = mapped_column(VARCHAR(64), nullable=False, default="")
    wikipedia_url: Mapped[str] = mapped_column(VARCHAR(255), nullable=False, default="")
    wikisource_url: Mapped[str] = mapped_column(VARCHAR(255), nullable=False, default="")
    image_url: Mapped[str] = mapped_column(VARCHAR(255), nullable=False, default="")
    source_uid: Mapped[str] = mapped_column(VARCHAR(128), nullable=False, default="")
    source_type: Mapped[str] = mapped_column(VARCHAR(32), nullable=False, default="")
    raw_json: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )


# 表编号固定只增不改：用于虚拟书 id 与随机池分层标识
POEM_TABLE_CODES: dict[str, int] = {
    "poem_tangshi": 1,
    "poem_songshi": 2,
    "poem_songci": 3,
    "poem_wudaici": 4,
    "poem_yuanqu": 5,
    "poem_shijing": 6,
    "poem_chuci": 7,
    "poem_anthology": 8,
    "poem_guwen": 9,
    "poem_classics": 10,
    "poem_mengxue": 11,
    "poem_fu": 12,
    "poem_yuefu": 13,
}

POEM_TABLE_MODELS: dict[str, type[PoemColumnsMixin]] = {
    "poem_tangshi": PoemTangshi,
    "poem_songshi": PoemSongshi,
    "poem_songci": PoemSongci,
    "poem_wudaici": PoemWudaici,
    "poem_yuanqu": PoemYuanqu,
    "poem_shijing": PoemShijing,
    "poem_chuci": PoemChuci,
    "poem_anthology": PoemAnthology,
    "poem_guwen": PoemGuwen,
    "poem_classics": PoemClassics,
    "poem_mengxue": PoemMengxue,
    "poem_fu": PoemFu,
    "poem_yuefu": PoemYuefu,
}
