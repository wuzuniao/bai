"""
阅读业务服务层（书籍元数据 / 笔记 / 书签 / 时长 / 偏好，面向对象：ReadingService 类）
--------------------------------------------------------------------------
- 全部按 user_id 隔离查询；书籍不存在等资源缺失由调用方（路由层）判空转 404
- 业务规则错误抛 BusinessError（路由层统一转 400）
- 时间统一东八区（数据库会话已 SET time_zone='+08:00'，此处写入 naive 东八区值）
"""

from __future__ import annotations

import time
from datetime import date, datetime
from datetime import time as dtime
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.auth_client import auth_client
from ..core.exceptions import BusinessError
from ..core.poetry_identity import (
    HOME_POEM_BOOK_BASE,
    HOME_POEM_BOOK_END,
    is_home_poem_book_id,
)
from ..models import (
    ReadingBookmark,
    ReadingDailyStat,
    ReadingNote,
    ReadingSession,
    UserBook,
    UserPreference,
)
from ..schemas.reading import (
    BookCardStyleBatch,
    BookCreate,
    BookmarksReplace,
    BookOrderBatch,
    BookProgressUpdate,
    PrefsPut,
    SessionsReport,
    ThoughtCreate,
    UnderlineUpsert,
)
from ..utils.logger import logger
from ..utils.timezone import TimezoneUtil
from .poetry_service import poetry_service


class ReadingService:
    """阅读业务服务（书籍 / 划线想法 / 书签 / 时长 / 偏好 / 统计报告）"""

    # 笔记类型编码（reading_notes.note_type；书籍删除时应用层级联清理，外键不设物理约束）
    NOTE_TYPE_UNDERLINE = 0
    NOTE_TYPE_THOUGHT = 1

    # 首页诗词《无题》虚拟书 id：内容全局固定，无 user_books 行（不进书架、无进度），
    # 划线/想法以 book_id=0 落 reading_notes，按 user_id 天然隔离；坐标约定 cid=0 唯一章、
    # origin=诗行序号（0-15）、字符区间含行尾标点（每行 7 字 + 标点共 8 位）
    VIRTUAL_BOOK_ID = 0

    # 每日阅读分钟数物理上限（24h）：聚合真源按日封顶，超出部分截断（防统计注水）
    DAILY_MINUTES_CAP = 1440

    # 时长上报节奏校验容差：受理增量 ≤ 距上次上报间隔（分钟）× 系数 + 基础容差。
    # 系数 2 容纳双设备并发阅读；防批量伪造上报，防不了挂机（离线优先的固有边界）
    REPORT_TOLERANCE_FACTOR = 2
    REPORT_BASE_TOLERANCE = 5

    # 会话流水最早日期窗口（天）：起算日早于今日-该天数的条目视为无效跳过
    SESSION_MAX_AGE_DAYS = 366

    # 排行榜用户名缓存有效期（秒）：auth 用户名改动低频，有效期内重复出现不重查
    USERNAME_TTL_SECONDS = 3600.0

    def __init__(self) -> None:
        # 排行榜用户名缓存：user_id -> (username, monotonic 缓存时刻)；进程内存态，重启即失效
        self._username_cache: dict[int, tuple[str, float]] = {}

    @staticmethod
    def fmt_dt(dt: datetime | None) -> str | None:
        """DATETIME → 接口时间格式（YYYY-MM-DD HH:mm:ss）"""
        return None if dt is None else dt.strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def book_to_dict(book: UserBook) -> dict[str, Any]:
        """书籍 ORM → 接口字典（时间格式化，DECIMAL 转 float）"""
        return {
            "id": book.id,
            "title": book.title,
            "author": book.author,
            "format": book.format,
            "size": book.size,
            "chapter_count": book.chapter_count,
            "has_preface": bool(book.has_preface),
            "sort_order": book.sort_order,
            "card_style": book.card_style,
            "last_read_at": ReadingService.fmt_dt(book.last_read_at),
            "last_chapter": book.last_chapter,
            "last_page_index": book.last_page_index,
            "last_scroll_top": book.last_scroll_top,
            "last_percent": book.last_percent,
            "pdf_ratio": float(book.pdf_ratio),
            "created_at": ReadingService.fmt_dt(book.created_at),
            "updated_at": ReadingService.fmt_dt(book.updated_at),
        }

    async def get_book(self, db: AsyncSession, user_id: int, book_id: int) -> UserBook | None:
        """按 id 取当前用户的书籍（不存在/非本人返回 None）"""
        result = await db.execute(
            select(UserBook).where(UserBook.id == book_id, UserBook.user_id == user_id)
        )
        return result.scalar_one_or_none()

    async def list_books(self, db: AsyncSession, user_id: int) -> list[UserBook]:
        """书架列表（按手动排序序返回，本地缓存顺序即该顺序）"""
        result = await db.execute(
            select(UserBook)
            .where(UserBook.user_id == user_id)
            .order_by(UserBook.sort_order.asc(), UserBook.id.asc())
        )
        return list(result.scalars().all())

    async def register_book(
        self, db: AsyncSession, user_id: int, data: BookCreate
    ) -> tuple[UserBook, bool]:
        """
        导入登记：同用户「书名 + 格式」复用已有行（跨设备关联），否则新建
        （同名不同格式视为不同书籍：正文与进度各自独立）
        :return: (书籍, 是否新建)
        """
        result = await db.execute(
            select(UserBook).where(
                UserBook.user_id == user_id,
                UserBook.title == data.title,
                UserBook.format == data.format,
            )
        )
        book = result.scalar_one_or_none()
        if book is not None:
            # 端能力差异：微信端无法解析页数、加密 PDF 未解锁时页数为 0。
            # 0 值不覆盖已有非 0 记录（避免微信端导入同名书把安卓端已写入的页数/大小清零）
            if data.size > 0 or book.size == 0:
                book.size = data.size
            if data.chapter_count > 0 or book.chapter_count == 0:
                book.chapter_count = data.chapter_count
            book.has_preface = data.has_preface
            await db.commit()
            return book, False
        # 新增书置顶到书架最前（当前最小序 -1）：最后添加的显示在第一行第一个
        min_order = await db.execute(
            select(func.min(UserBook.sort_order)).where(UserBook.user_id == user_id)
        )
        book = UserBook(
            user_id=user_id,
            title=data.title,
            author=data.author,
            format=data.format,
            size=data.size,
            chapter_count=data.chapter_count,
            has_preface=data.has_preface,
            sort_order=(min_order.scalar_one() or 0) - 1,
        )
        db.add(book)
        try:
            await db.commit()
            return book, True
        except IntegrityError:
            # 并发导入同书同格式的兜底：回滚后按已存在行处理
            await db.rollback()
            result = await db.execute(
                select(UserBook).where(
                    UserBook.user_id == user_id,
                    UserBook.title == data.title,
                    UserBook.format == data.format,
                )
            )
            book = result.scalar_one()
            book.size = data.size
            book.chapter_count = data.chapter_count
            book.has_preface = data.has_preface
            await db.commit()
            return book, False

    async def update_book(
        self, db: AsyncSession, user_id: int, book_id: int, data: BookProgressUpdate
    ) -> UserBook | None:
        """
        阅读进度回写：任一进度字段出现即视作一次阅读（刷新 last_read_at）
        书籍不存在返回 None（路由层转 404）
        """
        book = await self.get_book(db, user_id, book_id)
        if book is None:
            return None
        touched = False
        if data.last_chapter is not None:
            book.last_chapter = data.last_chapter
            touched = True
        if data.last_page_index is not None:
            book.last_page_index = data.last_page_index
            touched = True
        if data.last_scroll_top is not None:
            book.last_scroll_top = data.last_scroll_top
            touched = True
        if data.last_percent is not None:
            book.last_percent = data.last_percent
            touched = True
        if data.pdf_ratio is not None:
            book.pdf_ratio = data.pdf_ratio
            touched = True
        if touched:
            book.last_read_at = TimezoneUtil.now()
            await db.commit()
        return book

    async def update_order(self, db: AsyncSession, user_id: int, data: BookOrderBatch) -> int:
        """批量更新书架手动排序（不存在的 id 跳过），返回实际更新行数"""
        order_map = {item.id: item.sort_order for item in data.items}
        result = await db.execute(
            select(UserBook).where(UserBook.user_id == user_id, UserBook.id.in_(order_map.keys()))
        )
        updated = 0
        for book in result.scalars().all():
            book.sort_order = order_map[book.id]
            updated += 1
        if updated > 0:
            await db.commit()
        return updated

    async def update_card_styles(
        self, db: AsyncSession, user_id: int, data: BookCardStyleBatch
    ) -> int:
        """批量更新书架卡片样式（不存在的 id 跳过），返回实际更新行数"""
        style_map = {item.id: item.card_style for item in data.items}
        result = await db.execute(
            select(UserBook).where(UserBook.user_id == user_id, UserBook.id.in_(style_map.keys()))
        )
        updated = 0
        for book in result.scalars().all():
            book.card_style = style_map[book.id]
            updated += 1
        if updated > 0:
            await db.commit()
        return updated

    async def delete_book(self, db: AsyncSession, user_id: int, book_id: int) -> bool:
        """
        删除书籍（笔记/书签应用层级联），书籍不存在返回 False
        会话流水（reading_sessions）不随删清理：阅读历史属用户而非书籍，
        保留孤儿 book_id（按书统计经 join books 过滤，时段分析不受影响）
        """
        book = await self.get_book(db, user_id, book_id)
        if book is None:
            return False
        await db.execute(
            delete(ReadingNote).where(
                ReadingNote.book_id == book_id, ReadingNote.user_id == user_id
            )
        )
        await db.execute(
            delete(ReadingBookmark).where(
                ReadingBookmark.book_id == book_id, ReadingBookmark.user_id == user_id
            )
        )
        await db.delete(book)
        await db.commit()
        return True

    # ==================== 划线与想法 ====================

    @staticmethod
    def _flatten_ranges(ranges: list[list[int]] | None) -> list[int]:
        """区间对列表 → 扁平数组（历史「按段」行的归一化展开用）"""
        flat: list[int] = []
        for pair in ranges or []:
            flat.extend(pair)
        return flat

    @staticmethod
    def underline_to_dict(note: ReadingNote) -> dict[str, Any]:
        """新格式划线（跨段单条端点）→ 传输字典"""
        return {
            "id": note.id,
            "from_cid": note.from_cid,
            "from_origin": note.from_origin,
            "from_start": note.from_start,
            "to_cid": note.to_cid,
            "to_origin": note.to_origin,
            "to_end": note.to_end,
        }

    @staticmethod
    def legacy_underline_rows(note: ReadingNote) -> list[ReadingNote]:
        """历史「按段一条 + ranges 多区间」划线行 → 逐区间拆成跨段单条新行（惰性迁移用）"""
        rows: list[ReadingNote] = []
        flat = ReadingService._flatten_ranges(note.ranges)
        for i in range(0, len(flat) - 1, 2):
            rows.append(
                ReadingNote(
                    user_id=note.user_id,
                    book_id=note.book_id,
                    note_type=ReadingService.NOTE_TYPE_UNDERLINE,
                    from_cid=note.cid,
                    from_origin=note.origin,
                    from_start=flat[i],
                    to_cid=note.cid,
                    to_origin=note.origin,
                    to_end=flat[i + 1],
                )
            )
        return rows

    @staticmethod
    def thought_to_dict(note: ReadingNote) -> dict[str, Any]:
        return {
            "id": note.id,
            "from_cid": note.from_cid,
            "from_origin": note.from_origin,
            "from_start": note.from_start,
            "to_cid": note.to_cid,
            "to_origin": note.to_origin,
            "to_end": note.to_end,
            "quote": note.quote or "",
            "content": note.content or "",
        }

    async def list_notes(
        self, db: AsyncSession, user_id: int, book_id: int
    ) -> dict[str, list[dict[str, Any]]] | None:
        """书籍的划线与想法列表（书籍不存在返回 None；虚拟书 0 为首页诗，直接放行）"""
        if not is_home_poem_book_id(book_id) and await self.get_book(db, user_id, book_id) is None:
            return None
        result = await db.execute(
            select(ReadingNote)
            .where(ReadingNote.user_id == user_id, ReadingNote.book_id == book_id)
            .order_by(ReadingNote.id.asc())
        )
        notes = list(result.scalars().all())
        underlines: list[dict[str, Any]] = []
        migrated = False
        for n in notes:
            if n.note_type != self.NOTE_TYPE_UNDERLINE:
                continue
            if not n.ranges:
                underlines.append(ReadingService.underline_to_dict(n))
                continue
            # 历史「按段一条 + ranges 多区间」行：一次性惰性迁移为跨段单条新行再返回
            # （不迁移会让新式删除按端点永远命中不到旧行，删掉的划线下次拉取又「复活」）
            for row in ReadingService.legacy_underline_rows(n):
                db.add(row)
                underlines.append(
                    {
                        "id": 0,
                        "from_cid": row.from_cid,
                        "from_origin": row.from_origin,
                        "from_start": row.from_start,
                        "to_cid": row.to_cid,
                        "to_origin": row.to_origin,
                        "to_end": row.to_end,
                    }
                )
            await db.delete(n)
            migrated = True
        # 想法「同一选区端点只保留最后一次写入」：历史重复行（改造前多次写入）读取时惰性清理，
        # 倒序（id 大者为最后一次）保留首见者、更早的重复行删除；正序返回维持原顺序
        thought_spans: set[tuple[int, int, int, int, int, int]] = set()
        thoughts: list[ReadingNote] = []
        for n in reversed(notes):
            if n.note_type != self.NOTE_TYPE_THOUGHT:
                continue
            span = (
                n.from_cid,
                n.from_origin,
                n.from_start,
                n.to_cid,
                n.to_origin,
                n.to_end,
            )
            if span in thought_spans:
                await db.delete(n)
                migrated = True
                continue
            thought_spans.add(span)
            thoughts.append(n)
        thoughts.reverse()
        if migrated:
            await db.commit()
        return {
            "underlines": underlines,
            "thoughts": [ReadingService.thought_to_dict(n) for n in thoughts],
        }

    async def notes_summary(self, db: AsyncSession, user_id: int) -> list[dict[str, Any]]:
        """按书籍汇总划线与想法条数（笔记子页列表用：单次分组查询，无 N+1）。

        覆盖归属当前用户 user_books 的书籍与首页诗词虚拟书（《无题》0 及随机诗保留区间）；
        虚拟书条目附带 virtual=True 及诗词展示信息（标题/作者/朝代），供笔记页卡片渲染。
        """
        owned = select(UserBook.id).where(UserBook.user_id == user_id)
        virtual_range = and_(
            ReadingNote.book_id >= HOME_POEM_BOOK_BASE,
            ReadingNote.book_id < HOME_POEM_BOOK_END,
        )
        result = await db.execute(
            select(ReadingNote.book_id, ReadingNote.note_type, func.count())
            .where(
                ReadingNote.user_id == user_id,
                or_(
                    ReadingNote.book_id.in_(owned),
                    ReadingNote.book_id == self.VIRTUAL_BOOK_ID,
                    virtual_range,
                ),
            )
            .group_by(ReadingNote.book_id, ReadingNote.note_type)
            .order_by(ReadingNote.book_id.asc())
        )
        summary: dict[int, dict[str, Any]] = {}
        for book_id, note_type, count in result.fetchall():
            item = summary.setdefault(
                int(book_id), {"book_id": int(book_id), "underlines": 0, "thoughts": 0}
            )
            if int(note_type) == self.NOTE_TYPE_THOUGHT:
                item["thoughts"] = int(count)
            else:
                item["underlines"] = int(count)
        virtual_ids = [
            int(bid)
            for bid in summary
            if int(bid) == self.VIRTUAL_BOOK_ID or is_home_poem_book_id(int(bid))
        ]
        if virtual_ids:
            briefs = await poetry_service.poem_briefs_by_book_ids(db, virtual_ids)
            for bid in virtual_ids:
                summary[bid]["virtual"] = True
                meta = briefs.get(bid)
                if meta is not None:
                    summary[bid].update(meta)
        return list(summary.values())

    async def upsert_underline(
        self, db: AsyncSession, user_id: int, book_id: int, data: UnderlineUpsert
    ) -> dict[str, Any] | None:
        """
        划线按「跨段选区端点」幂等切换（与想法同构，一条划线一条记录）：
        enabled=true 不存在则新增（已存在无操作），enabled=false 存在则删除。
        返回 {id, deleted}；书籍不存在返回 None（虚拟书 0 为首页诗，直接放行）
        """
        if not is_home_poem_book_id(book_id) and await self.get_book(db, user_id, book_id) is None:
            return None
        result = await db.execute(
            select(ReadingNote).where(
                ReadingNote.user_id == user_id,
                ReadingNote.book_id == book_id,
                ReadingNote.note_type == self.NOTE_TYPE_UNDERLINE,
                ReadingNote.from_cid == data.from_cid,
                ReadingNote.from_origin == data.from_origin,
                ReadingNote.from_start == data.from_start,
                ReadingNote.to_cid == data.to_cid,
                ReadingNote.to_origin == data.to_origin,
                ReadingNote.to_end == data.to_end,
            )
        )
        note = result.scalar_one_or_none()
        if not data.enabled:
            if note is not None:
                await db.delete(note)
                await db.commit()
            return {"id": note.id if note is not None else 0, "deleted": True}
        if note is not None:
            return {"id": note.id, "deleted": False}
        note = ReadingNote(
            user_id=user_id,
            book_id=book_id,
            note_type=self.NOTE_TYPE_UNDERLINE,
            from_cid=data.from_cid,
            from_origin=data.from_origin,
            from_start=data.from_start,
            to_cid=data.to_cid,
            to_origin=data.to_origin,
            to_end=data.to_end,
        )
        db.add(note)
        await db.commit()
        return {"id": note.id, "deleted": False}

    async def create_thought(
        self, db: AsyncSession, user_id: int, book_id: int, data: ThoughtCreate
    ) -> dict[str, Any] | None:
        """写入想法（含划线文本快照）：同一选区端点已有想法则原地更新为最后一次内容、
        更早的重复行一并删除（同一高亮区域只保留最后一条）；返回 {id}；
        书籍不存在返回 None（虚拟书 0 为首页诗，直接放行）"""
        if not is_home_poem_book_id(book_id) and await self.get_book(db, user_id, book_id) is None:
            return None
        result = await db.execute(
            select(ReadingNote)
            .where(
                ReadingNote.user_id == user_id,
                ReadingNote.book_id == book_id,
                ReadingNote.note_type == self.NOTE_TYPE_THOUGHT,
                ReadingNote.from_cid == data.from_cid,
                ReadingNote.from_origin == data.from_origin,
                ReadingNote.from_start == data.from_start,
                ReadingNote.to_cid == data.to_cid,
                ReadingNote.to_origin == data.to_origin,
                ReadingNote.to_end == data.to_end,
            )
            .order_by(ReadingNote.id.asc())
        )
        existing = list(result.scalars().all())
        if existing:
            note = existing[-1]
            note.quote = data.quote
            note.content = data.content
            # 改造前同一区域多次写入产生的重复行：只保留最后一条
            for old in existing[:-1]:
                await db.delete(old)
            await db.commit()
            return {"id": note.id}
        note = ReadingNote(
            user_id=user_id,
            book_id=book_id,
            note_type=self.NOTE_TYPE_THOUGHT,
            from_cid=data.from_cid,
            from_origin=data.from_origin,
            from_start=data.from_start,
            to_cid=data.to_cid,
            to_origin=data.to_origin,
            to_end=data.to_end,
            quote=data.quote,
            content=data.content,
        )
        db.add(note)
        await db.commit()
        return {"id": note.id}

    async def delete_thought(
        self,
        db: AsyncSession,
        user_id: int,
        book_id: int,
        from_cid: int,
        from_origin: int,
        from_start: int,
        to_cid: int,
        to_origin: int,
        to_end: int,
    ) -> dict[str, Any] | None:
        """删除想法（按跨段选区端点定位；同一区域只保留一条，命中的行全部删除）。
        返回 {deleted}；书籍不存在返回 None（虚拟书 0 为首页诗，直接放行）"""
        if not is_home_poem_book_id(book_id) and await self.get_book(db, user_id, book_id) is None:
            return None
        result = await db.execute(
            select(ReadingNote).where(
                ReadingNote.user_id == user_id,
                ReadingNote.book_id == book_id,
                ReadingNote.note_type == self.NOTE_TYPE_THOUGHT,
                ReadingNote.from_cid == from_cid,
                ReadingNote.from_origin == from_origin,
                ReadingNote.from_start == from_start,
                ReadingNote.to_cid == to_cid,
                ReadingNote.to_origin == to_origin,
                ReadingNote.to_end == to_end,
            )
        )
        rows = list(result.scalars().all())
        if not rows:
            return {"deleted": False}
        for row in rows:
            await db.delete(row)
        await db.commit()
        return {"deleted": True}

    # ==================== 书签 ====================

    async def list_bookmarks(
        self, db: AsyncSession, user_id: int, book_id: int
    ) -> list[dict[str, Any]] | None:
        """书签列表（书籍不存在返回 None）"""
        if await self.get_book(db, user_id, book_id) is None:
            return None
        result = await db.execute(
            select(ReadingBookmark)
            .where(ReadingBookmark.user_id == user_id, ReadingBookmark.book_id == book_id)
            .order_by(ReadingBookmark.chapter_id.asc(), ReadingBookmark.page_index.asc())
        )
        return [
            {"chapter_id": b.chapter_id, "page_index": b.page_index} for b in result.scalars().all()
        ]

    async def replace_bookmarks(
        self, db: AsyncSession, user_id: int, book_id: int, data: BookmarksReplace
    ) -> bool:
        """书签整表替换（前端本地列表即真源快照）；书籍不存在返回 False"""
        if await self.get_book(db, user_id, book_id) is None:
            return False
        await db.execute(
            delete(ReadingBookmark).where(
                ReadingBookmark.book_id == book_id, ReadingBookmark.user_id == user_id
            )
        )
        for item in data.items:
            db.add(
                ReadingBookmark(
                    user_id=user_id,
                    book_id=book_id,
                    chapter_id=item.chapter_id,
                    page_index=item.page_index,
                )
            )
        await db.commit()
        return True

    # ==================== 阅读时长 ====================

    async def _total_minutes(self, db: AsyncSession, user_id: int) -> int:
        """累计阅读分钟数（reading_daily_stats 全行求和；当日无行时 sum 天然容错）"""
        result = await db.execute(
            select(func.coalesce(func.sum(ReadingDailyStat.minutes), 0)).where(
                ReadingDailyStat.user_id == user_id
            )
        )
        return int(result.scalar_one() or 0)

    async def _stats_pair(self, db: AsyncSession, user_id: int) -> tuple[int, int]:
        """(今日分钟数, 总分钟数)；当日无记录时该行不存在，须用 scalar_one_or_none 容错"""
        today = TimezoneUtil.today()
        today_row = await db.execute(
            select(ReadingDailyStat.minutes).where(
                ReadingDailyStat.user_id == user_id, ReadingDailyStat.stat_date == today
            )
        )
        return int(today_row.scalar_one_or_none() or 0), await self._total_minutes(db, user_id)

    async def add_minutes(
        self, db: AsyncSession, user_id: int, minutes: int, started_at: datetime | None = None
    ) -> tuple[dict[str, int], dict[date, int]]:
        """
        单次阅读结算累加（跨零点会话以 0 点截断分日计入），
        返回 (今日与总分钟数, 历史日增量——供路由层回溯结算当日档位奖励)
        - 分日切分：起算时刻早于今日 0 点的部分计入起算日等历史日（各日之和恒等于整段
          分钟数），今日只累计 0 点后的部分——书架「今日已读」与档位奖励均以分日口径为准
        - 节奏校验：整段增量统一经 _pacing_accepted 约束（诚实上报的会话总长不超过距
          上次上报的间隔，历史段同样受锚点约束），超出截断记告警；锚点随每次上报刷新
          （含被截断的尝试），批量快速上报自限
        - 按日封顶：各日累计不超过 DAILY_MINUTES_CAP（24h 物理上限），超出截断
        """
        today = TimezoneUtil.today()
        now = TimezoneUtil.now()
        parts = {today: minutes}
        if started_at is not None and started_at.date() < today:
            parts = self._split_minutes_by_day(minutes, started_at, None, today)
        # 锚点按今日行现状只读计算（随后才加锁写入；期间被他次上报刷新仅致容差略宽，可接受）
        probe = (
            await db.execute(
                select(ReadingDailyStat).where(
                    ReadingDailyStat.user_id == user_id, ReadingDailyStat.stat_date == today
                )
            )
        ).scalar_one_or_none()
        anchor = await self._report_anchor(db, user_id, probe, today)
        total = sum(parts.values())
        accepted = self._pacing_accepted(total, anchor, now)
        if accepted < total:
            logger.warning(
                f"阅读时长上报触发节奏截断：user_id={user_id} "
                f"上报 {total} 分钟、受理 {accepted} 分钟"
            )
        # 受理额度今日优先分配（历史段为回溯补账，截断时让位；诚实上报不受影响）
        today_grant = min(parts.get(today, 0), accepted)
        left = accepted - today_grant
        grants: dict[date, int] = {}
        for day in sorted(d for d in parts if d != today):
            grant = min(parts[day], left)
            left -= grant
            if grant > 0:
                grants[day] = grant
        credited: dict[date, int] = {}
        # 升序加锁写入（今日行最后）——与 add_sessions 的加锁顺序一致，防两链路并发交叉死锁
        for day in sorted(grants):
            granted = await self._add_history_day_minutes(db, user_id, day, grants[day])
            if granted > 0:
                credited[day] = granted
        today_row = await self._get_or_create_today_stat(db, user_id, today)
        today_grant = max(min(today_grant, self.DAILY_MINUTES_CAP - today_row.minutes), 0)
        today_row.minutes += today_grant
        today_row.last_report_at = now
        await db.commit()
        # 当日分钟数直接取内存中的统计行（expire_on_commit=False，提交后属性仍有效），仅累计值需再查
        return {
            "today_minutes": today_row.minutes,
            "total_minutes": await self._total_minutes(db, user_id),
        }, credited

    @staticmethod
    def _split_minutes_by_day(
        minutes: int, started: datetime, ended: datetime | None, today: date
    ) -> dict[date, int]:
        """
        会话分钟数按自然日切分（0 点截断）：0 点前的部分按日 floor 计入各历史日，
        余数并入末段（与整段 floor 口径一致，各日之和恒等于整段分钟数）
        - ended 为 None（/minutes 上报未传结束时刻）按持续至今日处理；整段实际早于
          今日 0 点结束时，历史日切分量被 remaining 钳制，自然全部归属实际结束日
        - 末段日期超过今日（客户端时钟超前）并入今日，避免产生未来日统计行
        """
        parts: dict[date, int] = {}
        last_day = min(ended.date(), today) if ended is not None else today
        remaining = minutes
        day = started.date()
        seg_start = started
        while day < last_day and remaining > 0:
            boundary = datetime.combine(day + timedelta(days=1), dtime.min)
            seg = min(int((boundary - seg_start).total_seconds() // 60), remaining)
            if seg > 0:
                parts[day] = parts.get(day, 0) + seg
                remaining -= seg
            seg_start = boundary
            day += timedelta(days=1)
        if remaining > 0:
            parts[last_day] = parts.get(last_day, 0) + remaining
        return parts

    async def _add_history_day_minutes(
        self, db: AsyncSession, user_id: int, day: date, minutes: int
    ) -> int:
        """历史日统计行累加（仅按日封顶，不做节奏校验——整段增量已在 add_minutes 统一约束；
        离线补传链路的历史日与奖励无关），返回实际入账分钟数；行加锁防并发丢更新"""
        if minutes <= 0:
            return 0
        result = await db.execute(
            select(ReadingDailyStat)
            .where(ReadingDailyStat.user_id == user_id, ReadingDailyStat.stat_date == day)
            .with_for_update()
        )
        row = result.scalar_one_or_none()
        if row is None:
            row = ReadingDailyStat(user_id=user_id, stat_date=day, minutes=0)
            db.add(row)
        target = min(row.minutes + minutes, self.DAILY_MINUTES_CAP)
        granted = target - row.minutes
        row.minutes = target
        return granted

    async def _get_or_create_today_stat(
        self, db: AsyncSession, user_id: int, today: date
    ) -> ReadingDailyStat:
        """取当日统计行（FOR UPDATE 锁行防并发丢失更新；并发首建由唯一约束兜底重查）"""
        result = await db.execute(
            select(ReadingDailyStat)
            .where(ReadingDailyStat.user_id == user_id, ReadingDailyStat.stat_date == today)
            .with_for_update()
        )
        row = result.scalar_one_or_none()
        if row is not None:
            return row
        row = ReadingDailyStat(user_id=user_id, stat_date=today, minutes=0)
        db.add(row)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            result = await db.execute(
                select(ReadingDailyStat)
                .where(ReadingDailyStat.user_id == user_id, ReadingDailyStat.stat_date == today)
                .with_for_update()
            )
            row = result.scalar_one()
        return row

    async def _report_anchor(
        self, db: AsyncSession, user_id: int, row: ReadingDailyStat | None, today: date
    ) -> datetime | None:
        """节奏校验锚点：当日行最近上报时刻；无则回溯该用户历史最近一次（跨天/存量行场景）"""
        if row is not None and row.last_report_at is not None:
            return row.last_report_at
        result = await db.execute(
            select(func.max(ReadingDailyStat.last_report_at)).where(
                ReadingDailyStat.user_id == user_id, ReadingDailyStat.stat_date < today
            )
        )
        return result.scalar_one()

    def _pacing_accepted(self, minutes: int, anchor: datetime | None, now: datetime) -> int:
        """
        节奏校验：本次受理增量（防批量伪造上报；防不了挂机——离线优先的固有边界）
        无锚点（首次上报/新账户）不限节奏，仅受按日封顶约束
        """
        if anchor is None:
            return minutes
        elapsed_minutes = (now - anchor).total_seconds() / 60
        allowance = int(elapsed_minutes * self.REPORT_TOLERANCE_FACTOR) + self.REPORT_BASE_TOLERANCE
        return max(min(minutes, allowance), 0)

    async def get_stats(self, db: AsyncSession, user_id: int) -> dict[str, int]:
        """今日与累计阅读分钟数（书架统计卡/福利页用）"""
        today_total, total = await self._stats_pair(db, user_id)
        return {"today_minutes": today_total, "total_minutes": total}

    async def add_sessions(self, db: AsyncSession, user_id: int, data: SessionsReport) -> int:
        """
        批量写入阅读会话流水（按书/时段明细账，在线直传与离线补传共用）
        - 书籍不存在/非本人的条目跳过（离线期负数本地 id 未及迁移等场景），返回实际落库条数；
          起算日早于今日 SESSION_MAX_AGE_DAYS 天的条目视为无效跳过（防历史注水）
        - 先集合查询合法书籍 id+title 防 N+1；title 落库为书名快照，删书后按书统计仍能展示
        - aggregate_minutes=True 的条目（离线补传，未经过分钟上报链路）按起止时刻以 0 点
          截断分日聚合进 daily_stats（东八区，客户端本地时刻即东八区）；False 条目时长已由
          /reading/minutes 计入不重复聚合
        - 聚合按日封顶 DAILY_MINUTES_CAP；今日部分额外经节奏校验（档位奖励只看今日分钟数，
          防经补传通道绕过 /minutes 的节奏限制），历史日仅封顶不校节奏（与奖励无关）
        """
        today = TimezoneUtil.today()
        ids = {item.book_id for item in data.sessions}
        rows = await db.execute(
            select(UserBook.id, UserBook.title).where(
                UserBook.user_id == user_id, UserBook.id.in_(ids)
            )
        )
        title_map = {row.id: row.title for row in rows.fetchall()}
        accepted = 0
        day_minutes: dict[date, int] = {}
        for item in data.sessions:
            if item.book_id not in title_map:
                continue
            started = datetime.strptime(item.started_at, "%Y-%m-%d %H:%M:%S")
            if (today - started.date()).days > self.SESSION_MAX_AGE_DAYS:
                logger.warning(
                    f"会话流水超出最早日期窗口被跳过：user_id={user_id} "
                    f"book_id={item.book_id} started_at={item.started_at}"
                )
                continue
            ended = datetime.strptime(item.ended_at, "%Y-%m-%d %H:%M:%S")
            db.add(
                ReadingSession(
                    user_id=user_id,
                    book_id=item.book_id,
                    book_title=title_map[item.book_id],
                    source=item.source,
                    started_at=started,
                    ended_at=ended,
                    minutes=item.minutes,
                )
            )
            if item.aggregate_minutes:
                # 跨零点会话按 0 点截断分日聚合（与 /minutes 分日口径一致），余数并入末段
                for day, mins in self._split_minutes_by_day(
                    item.minutes, started, ended, today
                ).items():
                    day_minutes[day] = day_minutes.get(day, 0) + mins
            accepted += 1
        if accepted > 0:
            now = TimezoneUtil.now()
            # 逐日锁行取最新值再写（防与 /minutes 等链路并发丢更新）；按日期排序加锁，
            # 避免两批补传的日序不同交叉加锁互相等待
            for day, mins in sorted(day_minutes.items()):
                result = await db.execute(
                    select(ReadingDailyStat)
                    .where(ReadingDailyStat.user_id == user_id, ReadingDailyStat.stat_date == day)
                    .with_for_update()
                )
                row = result.scalar_one_or_none()
                current = row.minutes if row is not None else 0
                increment = mins
                if day == today:
                    anchor = await self._report_anchor(db, user_id, row, today)
                    increment = self._pacing_accepted(increment, anchor, now)
                    if increment < mins:
                        logger.warning(
                            f"离线补传今日聚合触发节奏截断：user_id={user_id} "
                            f"上报 {mins} 分钟、受理 {increment} 分钟"
                        )
                target = min(current + increment, self.DAILY_MINUTES_CAP)
                if target < current + increment:
                    logger.warning(
                        f"阅读时长按日封顶截断：user_id={user_id} day={day} "
                        f"{current + increment} → {target} 分钟"
                    )
                if row is None:
                    db.add(
                        ReadingDailyStat(
                            user_id=user_id,
                            stat_date=day,
                            minutes=target,
                            last_report_at=now if day == today else None,
                        )
                    )
                else:
                    row.minutes = target
                    if day == today:
                        row.last_report_at = now
            await db.commit()
        return accepted

    # ==================== 偏好 ====================

    async def get_prefs(self, db: AsyncSession, user_id: int) -> dict[str, Any] | None:
        """读取偏好配置（从未保存过返回 None，前端走本地默认）"""
        result = await db.execute(select(UserPreference).where(UserPreference.user_id == user_id))
        row = result.scalar_one_or_none()
        return None if row is None else dict(row.prefs)

    async def put_prefs(self, db: AsyncSession, user_id: int, data: PrefsPut) -> dict[str, Any]:
        """偏好整包写入（upsert），返回写入后的配置"""
        result = await db.execute(select(UserPreference).where(UserPreference.user_id == user_id))
        row = result.scalar_one_or_none()
        if row is None:
            row = UserPreference(user_id=user_id, prefs=data.prefs)
            db.add(row)
        else:
            row.prefs = data.prefs
        await db.commit()
        return dict(row.prefs)

    # ==================== 阅读报告（统计页） ====================

    REPORT_PERIODS = ("week", "month", "year")

    # 时段偏好分段（按会话流水 started_at 小时归属，分钟和最大者作为偏好标签；
    # 7 段细划分与前端本地兜底报表 stats.uvue buildLocalReport 双份同步维护）
    _HOUR_SEGMENTS: list[tuple[str, int, int]] = [
        ("凌晨", 0, 5),
        ("清晨", 6, 8),
        ("上午", 9, 11),
        ("中午", 12, 13),
        ("下午", 14, 17),
        ("傍晚", 18, 19),
        ("晚上", 20, 23),
    ]

    @staticmethod
    def _month_range(anchor: date) -> tuple[date, date]:
        """锚点所在自然月的 (月初, 月末)"""
        start = anchor.replace(day=1)
        ny = start.year + (1 if start.month == 12 else 0)
        nm = 1 if start.month == 12 else start.month + 1
        return start, date(ny, nm, 1) - timedelta(days=1)

    @staticmethod
    def _merge_minute_ranges(items: list[tuple[int, int, bool]]) -> list[dict[str, Any]]:
        """同日阅读区间合并（同来源且重叠/首尾相接并入一段），输出 0-24 小时分钟刻度
        [{start, end, listen}]；listen=true 表示该段来自听书时钟（统计页周粒度画更淡）。"""
        merged: list[list[Any]] = []
        for s, e, is_listen in sorted(items, key=lambda item: (item[2], item[0])):
            if merged and merged[-1][2] == is_listen and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e, is_listen])
        merged.sort(key=lambda m: (m[0], m[2]))
        return [{"start": s, "end": e, "listen": bool(is_listen)} for s, e, is_listen in merged]

    async def get_report(
        self, db: AsyncSession, user_id: int, period: str, anchor: date
    ) -> dict[str, Any]:
        """
        阅读统计报告（周期 = week 本周 / month 本月 / year 本年，anchor 为周期内锚点日期）
        - 趋势与时长来自 reading_daily_stats（聚合真源）；书籍榜与时段分布来自 reading_sessions
          明细账，按「日」等比校准到真源后聚合（两账可能漂移，详见下方书籍榜注释），保证与总时长互洽
        - week 粒度的 trend 点位附带 ranges（当日会话起止合并后的 0-24 小时分钟刻度，
          每段带 listen 标记区分普通阅读与听书时钟），供分布图绘制
        - 在读/完本为 user_books 累计状态（项目无按周期快照数据）；笔记数按 created_at 落区间统计
        """
        if period not in self.REPORT_PERIODS:
            raise BusinessError("无效的统计周期")
        today = TimezoneUtil.today()

        # 周期区间与趋势点位（date, 坐标轴标签, 完整标签）
        points: list[tuple[date, str, str]] = []
        if period == "week":
            # 周日起始（轴序 日一二三四五六）
            start = anchor - timedelta(days=(anchor.weekday() + 1) % 7)
            end = start + timedelta(days=6)
            for i in range(7):
                d = start + timedelta(days=i)
                points.append((d, "日一二三四五六"[i], f"{d.month}月{d.day}日"))
        elif period == "month":
            start, end = self._month_range(anchor)
            for i in range((end - start).days + 1):
                d = start + timedelta(days=i)
                points.append((d, str(d.day), f"{d.day}日"))
        elif period == "year":
            start = date(anchor.year, 1, 1)
            end = date(anchor.year, 12, 31)
            for m in range(1, 13):
                points.append((date(anchor.year, m, 1), f"{m}月", f"{m}月"))
        # 统计区间末裁剪到今天（未来日无数据，且避免日均被未到的天数稀释）；
        # 自然周期终点单独保留用于展示（周粒度选择器显示完整一周而非截至今天）
        natural_end = end
        end = min(end, today)
        day_start = datetime.combine(start, dtime.min)
        day_end = datetime.combine(end + timedelta(days=1), dtime.min)

        # 周粒度分布图：逐日阅读区间（会话起止折算为当日 0-24 小时分钟刻度；
        # 跨零点会话截到 24:00，次日部分不重复下发给当日行）
        day_ranges: dict[date, list[tuple[int, int, bool]]] = {}
        if period == "week":
            range_rows = await db.execute(
                select(ReadingSession.started_at, ReadingSession.ended_at, ReadingSession.source)
                .where(
                    ReadingSession.user_id == user_id,
                    ReadingSession.started_at >= day_start,
                    ReadingSession.started_at < day_end,
                )
                .order_by(ReadingSession.started_at)
            )
            for s_at, e_at, source in range_rows.fetchall():
                s_min = s_at.hour * 60 + s_at.minute
                e_min = 1440 if e_at.date() > s_at.date() else e_at.hour * 60 + e_at.minute
                day_ranges.setdefault(s_at.date(), []).append(
                    (s_min, max(e_min, s_min), source == "listen")
                )

        # 趋势：区间内每日分钟数按趋势点位聚合（week/month 逐日，year/total 按年）
        rows = await db.execute(
            select(ReadingDailyStat.stat_date, ReadingDailyStat.minutes).where(
                ReadingDailyStat.user_id == user_id,
                ReadingDailyStat.stat_date >= start,
                ReadingDailyStat.stat_date <= end,
            )
        )
        day_map = {r.stat_date: int(r.minutes) for r in rows.fetchall()}
        trend: list[dict[str, Any]] = []
        peak_minutes = 0
        peak_label = points[0][2] if points else ""
        for d, axis, full in points:
            if period in ("week", "month"):
                mins = day_map.get(d, 0)
            else:
                # 年粒度按自然月分桶（点位为各月 1 日）
                mins = sum(v for k, v in day_map.items() if k.year == d.year and k.month == d.month)
            item: dict[str, Any] = {"label": axis, "minutes": mins}
            if period == "week":
                item["ranges"] = self._merge_minute_ranges(day_ranges.get(d, []))
            trend.append(item)
            if mins > peak_minutes:
                peak_minutes = mins
                peak_label = full
        total_minutes = sum(day_map.values())
        active_days = sum(1 for v in day_map.values() if v > 0)

        notes_row = await db.execute(
            select(func.count())
            .select_from(ReadingNote)
            .where(
                ReadingNote.user_id == user_id,
                ReadingNote.created_at >= day_start,
                ReadingNote.created_at < day_end,
            )
        )

        # 书籍榜与时段分布：会话明细先按「日」校准再聚合。明细账（reading_sessions）与聚合真源
        # （reading_daily_stats）可能互相漂移（离线补传重复、分钟上报失败丢失、客户端时钟偏差
        # 产生真源外日期的流水），直接聚合会出现书籍时长超过周期总时长、四个周期 Tab 数字互斥。
        # 校准规则：每日明细分钟和按该日真源分钟等比缩放（f = 真源/明细），真源不覆盖的日期剔除，
        # 向下取整保证分布之和恒不超过周期总时长（book_title 快照支撑删书后展示）
        sess_where = (
            ReadingSession.user_id == user_id,
            ReadingSession.started_at >= day_start,
            ReadingSession.started_at < day_end,
        )
        # 会话明细一次取回「日 × 书 × 时」粒度聚合（原日/书/时三次分组查询合一），
        # Python 侧二次归并出三份分布；校准仍按「日×书」「日×时」粒度取整（与旧口径一致）
        detail_rows = await db.execute(
            select(
                func.date(ReadingSession.started_at),
                ReadingSession.book_title,
                func.hour(ReadingSession.started_at),
                func.sum(ReadingSession.minutes),
            )
            .where(*sess_where)
            .group_by(
                func.date(ReadingSession.started_at),
                ReadingSession.book_title,
                func.hour(ReadingSession.started_at),
            )
        )
        day_detail: dict[date, int] = {}
        day_book: dict[tuple[date, str], int] = {}
        day_hour: dict[tuple[date, int], int] = {}
        for d, title, hour, mins in detail_rows.fetchall():
            m = int(mins)
            day_detail[d] = day_detail.get(d, 0) + m
            day_book[(d, title)] = day_book.get((d, title), 0) + m
            day_hour[(d, int(hour))] = day_hour.get((d, int(hour)), 0) + m
        # 校准规则：每日明细分钟和按该日真源分钟等比缩放（f = 真源/明细），真源不覆盖的日期剔除，
        # 向下取整保证分布之和恒不超过周期总时长（book_title 快照支撑删书后展示）
        day_factors: dict[date, float] = {}
        for d, m in day_detail.items():
            day_factors[d] = day_map[d] / m if day_map.get(d, 0) > 0 and m > 0 else 0.0
        book_map: dict[str, int] = {}
        for (d, title), m in day_book.items():
            f = day_factors.get(d, 0.0)
            if f > 0:
                book_map[title] = book_map.get(title, 0) + int(m * f)
        books = [
            {"book_title": t, "total_minutes": m}
            for t, m in sorted(book_map.items(), key=lambda kv: kv[1], reverse=True)[:3]
        ]

        # 时段分布：0-23 点逐时聚合（同样经每日校准）+ 偏好分段标签
        hour_map: dict[int, int] = {}
        for (d, h), m in day_hour.items():
            f = day_factors.get(d, 0.0)
            if f > 0:
                hour_map[h] = hour_map.get(h, 0) + int(m * f)
        hours = [{"minutes": hour_map.get(h, 0)} for h in range(24)]
        peak_tag = ""
        best = 0
        for name, lo, hi in self._HOUR_SEGMENTS:
            s = sum(hour_map.get(h, 0) for h in range(lo, hi + 1))
            if s > best:
                best = s
                peak_tag = name

        return {
            "start_date": start.strftime("%Y-%m-%d"),
            "end_date": natural_end.strftime("%Y-%m-%d"),
            "total_minutes": total_minutes,
            "avg_minutes": total_minutes // max((end - start).days + 1, 1),
            "active_days": active_days,
            "notes_count": int(notes_row.scalar_one()),
            "trend": trend,
            "peak": {"label": peak_label, "minutes": peak_minutes},
            "books": books,
            "hours": hours,
            "peak_tag": peak_tag,
        }

    # ==================== 阅读时长排行（统计页） ====================

    async def get_ranking(
        self, db: AsyncSession, period: str, anchor: date, page: int, page_size: int
    ) -> dict[str, Any]:
        """
        阅读时长排行（全体用户，仅含有阅读记录者；按周期内总时长降序分页）
        - 数据取聚合真源 reading_daily_stats 按周期区间 group by user_id 求和
        - 用户名经 auth 服务解析（并发单查 + TTL 缓存）；已删号用户（auth 404）从排行剔除，
          auth 临时不可达时该用户保留、用户名空串由前端占位显示
        - 同分钟数按 user_id 升序稳定排序，保证翻页不串行；has_more 由多取一行探测
        """
        if period not in self.REPORT_PERIODS:
            raise BusinessError("无效的统计周期")
        if period == "week":
            # 周日起始，与统计页周粒度一致
            start = anchor - timedelta(days=(anchor.weekday() + 1) % 7)
            natural_end = start + timedelta(days=6)
        elif period == "month":
            start, natural_end = self._month_range(anchor)
        else:
            start = date(anchor.year, 1, 1)
            natural_end = date(anchor.year, 12, 31)
        end = min(natural_end, TimezoneUtil.today())

        agg = (
            select(
                ReadingDailyStat.user_id,
                func.sum(ReadingDailyStat.minutes).label("total_minutes"),
            )
            .where(ReadingDailyStat.stat_date >= start, ReadingDailyStat.stat_date <= end)
            .group_by(ReadingDailyStat.user_id)
            .having(func.sum(ReadingDailyStat.minutes) > 0)
            .subquery()
        )
        total_row = await db.execute(select(func.count()).select_from(agg))
        # 多取一行探测下一页（已被删号剔除的用户会让当页返回数变少，总数不能用于判尽）
        page_rows = await db.execute(
            select(agg.c.user_id, agg.c.total_minutes)
            .order_by(agg.c.total_minutes.desc(), agg.c.user_id.asc())
            .offset((page - 1) * page_size)
            .limit(page_size + 1)
        )
        pairs = [(int(r.user_id), int(r.total_minutes)) for r in page_rows.fetchall()]
        has_more = len(pairs) > page_size
        if has_more:
            pairs = pairs[:page_size]
        names, missing = await self._resolve_usernames([uid for uid, _ in pairs])
        return {
            "total": int(total_row.scalar_one()),
            "has_more": has_more,
            "list": [
                {"user_id": uid, "username": names.get(uid, ""), "total_minutes": mins}
                for uid, mins in pairs
                if uid not in missing
            ],
        }

    async def _resolve_usernames(self, user_ids: list[int]) -> tuple[dict[int, str], set[int]]:
        """
        批量解析用户名：一次调用 auth 批量接口（GET /internal/users?ids=），进程内
        TTL 缓存兜底重复出现（排行翻页增量查询）
        :return: (user_id → 用户名；auth 不可达等临时故障降级空串，由前端占位显示),
                 auth 确认不存在的 user_id 集合（已删号，排行剔除并负缓存）
        """
        now = time.monotonic()
        names: dict[int, str] = {}
        missing: set[int] = set()
        pending: list[int] = []
        for uid in user_ids:
            hit = self._username_cache.get(uid)
            if hit is None or now - hit[1] >= self.USERNAME_TTL_SECONDS:
                pending.append(uid)
            elif hit[0]:
                names[uid] = hit[0]
            else:
                missing.add(uid)
        if pending:
            try:
                fetched = await auth_client.get_usernames(pending)
            except Exception:
                # auth 不可达/尚未部署批量接口：保留全部待查用户（用户名空串前端占位），
                # 不缓存以便下次重试
                return names, missing
            for uid in pending:
                name = fetched.get(uid)
                if name is None:
                    # 响应缺席 = auth 确认不存在（已删号）：负缓存并从排行剔除
                    missing.add(uid)
                    self._username_cache[uid] = ("", now)
                else:
                    names[uid] = name
                    self._username_cache[uid] = (name, now)
        return names, missing


# 模块级单例
reading_service = ReadingService()
