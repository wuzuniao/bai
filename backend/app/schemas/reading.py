"""
阅读业务 Pydantic 校验模型（校验逻辑集中本层，路由不散写）
--------------------------------------------------------------------------
- 字段命名与接口 JSON 保持 snake_case（与 auth/项目既有接口风格一致）
- 必填项缺失/越界由 Pydantic 抛 422，业务规则错误由服务层抛 ValueError 转 400
- 全部入库文本字段经 SecuritySanitizer 清洗（控制/零宽字符剥离 + 长度收口），
  清洗器位于 core/sanitizer.py（接口输入安全唯一入口）
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from ..core.sanitizer import SecuritySanitizer


class BookFormats:
    """书籍格式与会话来源白名单（唯一真源；reading / cos schema 与 cos_service 共用）"""

    SUPPORTED: tuple[str, ...] = ("TXT", "PDF", "EPUB", "MD", "DOCX", "MOBI", "AZW3")
    SOURCES: tuple[str, ...] = ("txt", "pdf", "epub", "md", "docx", "mobi", "azw3", "listen")


class BookCardStyles:
    """书架卡片样式白名单（plain=纯白 / photo=深灰）"""

    PLAIN = "plain"
    PHOTO = "photo"
    STYLES: tuple[str, ...] = (PLAIN, PHOTO)


class BookCreate(BaseModel):
    """导入登记（POST /books；同用户「书名 + 格式」复用已有行，仅回填元数据）"""

    title: str = Field(min_length=1, max_length=200)
    author: str = Field(default="", max_length=100)
    format: str = Field(description="TXT / PDF / EPUB / MD / DOCX / MOBI / AZW3")
    size: int = Field(default=0, ge=0, le=2**31)
    chapter_count: int = Field(default=0, ge=0, le=100000)
    has_preface: bool = False

    @field_validator("format", mode="before")
    @classmethod
    def validate_format(cls, v: str) -> str:
        v = SecuritySanitizer.clean_text(v, max_length=10).upper()
        if v not in BookFormats.SUPPORTED:
            raise ValueError("format 仅支持 " + " / ".join(BookFormats.SUPPORTED))
        return v

    @field_validator("title", mode="before")
    @classmethod
    def validate_title(cls, v: str) -> str:
        v = SecuritySanitizer.clean_text(v, max_length=200)
        if not v:
            raise ValueError("书名不能为空")
        return v

    @field_validator("author", mode="before")
    @classmethod
    def validate_author(cls, v: str) -> str:
        return SecuritySanitizer.clean_text(v, max_length=100)


class BookProgressUpdate(BaseModel):
    """阅读进度回写（PUT /books/{id}；任一进度字段出现即视作一次阅读，刷新 last_read_at）"""

    last_chapter: int | None = Field(default=None, ge=-1, le=100000)
    last_page_index: int | None = Field(default=None, ge=0, le=1000000)
    last_scroll_top: int | None = Field(default=None, ge=0, le=10**9)
    last_percent: int | None = Field(default=None, ge=0, le=100)
    pdf_ratio: float | None = Field(default=None, ge=0, le=100)


class BookOrderItem(BaseModel):
    """书架手动排序单项"""

    id: int = Field(gt=0)
    sort_order: int = Field(ge=0, le=1000000)


class BookOrderBatch(BaseModel):
    """书架手动排序批量（拖拽落定一次提交全部受影响行）"""

    items: list[BookOrderItem] = Field(min_length=1, max_length=1000)


class BookCardStyleItem(BaseModel):
    """书架卡片样式单项"""

    id: int = Field(gt=0)
    card_style: str = Field(description="plain / photo")

    @field_validator("card_style", mode="before")
    @classmethod
    def validate_card_style(cls, v: str) -> str:
        v = SecuritySanitizer.clean_text(v, max_length=10).lower()
        if v not in BookCardStyles.STYLES:
            raise ValueError("card_style 仅支持 " + " / ".join(BookCardStyles.STYLES))
        return v


class BookCardStyleBatch(BaseModel):
    """书架卡片样式批量（编辑模式一次提交所选或全部书籍）"""

    items: list[BookCardStyleItem] = Field(min_length=1, max_length=1000)


class UnderlineUpsert(BaseModel):
    """划线按「跨段选区端点」幂等切换（与想法同构，一条划线一条记录）：
    enabled=true 不存在则新增（已存在无操作），enabled=false 存在则删除该行"""

    from_cid: int = Field(ge=0, le=100000)
    from_origin: int = Field(ge=0, le=1000000)
    from_start: int = Field(ge=0, le=10**7)
    to_cid: int = Field(ge=0, le=100000)
    to_origin: int = Field(ge=0, le=1000000)
    to_end: int = Field(ge=0, le=10**7)
    enabled: bool = True

    @model_validator(mode="after")
    def validate_order(self) -> "UnderlineUpsert":
        """起点须不晚于终点（章/段/字符字典序）"""
        if (self.from_cid, self.from_origin, self.from_start) > (
            self.to_cid,
            self.to_origin,
            self.to_end,
        ):
            raise ValueError("划线起点须不晚于终点")
        return self


class ThoughtCreate(BaseModel):
    """想法写入（跨章选区定位 + 划线文本快照 + 正文；文本经清洗器净化收口；
    同一选区端点只保留最后一次写入）"""

    from_cid: int = Field(ge=0, le=100000)
    from_origin: int = Field(ge=0, le=1000000)
    from_start: int = Field(ge=0, le=10**7)
    to_cid: int = Field(ge=0, le=100000)
    to_origin: int = Field(ge=0, le=1000000)
    to_end: int = Field(ge=0, le=10**7)
    quote: str = Field(default="", max_length=5000)
    content: str = Field(min_length=1, max_length=5000)

    @field_validator("quote", "content", mode="before")
    @classmethod
    def validate_text(cls, v: str) -> str:
        """控制/零宽字符剥离 + 超长截断（选区快照与正文多行保留）"""
        return SecuritySanitizer.clean_text(v, max_length=5000, multiline=True)


class BookmarkItem(BaseModel):
    """书签单项"""

    chapter_id: int = Field(ge=0, le=100000)
    page_index: int = Field(ge=0, le=1000000)


class BookmarksReplace(BaseModel):
    """书签整表替换（前端本地书签列表即真源快照，PUT 全量覆盖）"""

    items: list[BookmarkItem] = Field(max_length=1000)


class MinutesReport(BaseModel):
    """阅读时长上报（单次结算分钟数，服务端按东八区按日累加；跨零点会话以 0 点截断分日计入）"""

    minutes: int = Field(ge=1, le=1440)
    # 会话起算时刻（客户端本地时刻，格式 YYYY-MM-DD HH:mm:ss）：早于今日 0 点的部分
    # 由服务层切分计入起算日；缺省（旧客户端）整段计入今日
    started_at: str | None = Field(default=None, description="会话起算时刻 YYYY-MM-DD HH:mm:ss")


class SessionItem(BaseModel):
    """阅读会话流水单项（起止时刻为客户端本地时刻，格式 YYYY-MM-DD HH:mm:ss）"""

    book_id: int = Field(gt=0)
    source: str = Field(default="txt", max_length=10)
    started_at: str
    ended_at: str
    # 单条上限=单日物理上限（24h）：onHide 结算决定了真实单会话远小于一天（防流水注水）
    minutes: int = Field(ge=1, le=1440)
    # 离线补传条目为 True（未经过 /reading/minutes 上报链路，服务层按起止时刻以 0 点
    # 截断分日聚合进时长统计）；在线直传条目为 False（时长已由 /reading/minutes 计入，
    # 聚合会双计）
    aggregate_minutes: bool = False

    @field_validator("source", mode="before")
    @classmethod
    def validate_source(cls, v: str) -> str:
        v = SecuritySanitizer.clean_text(v, max_length=10).lower()
        if v not in BookFormats.SOURCES:
            raise ValueError("source 仅支持 " + " / ".join(BookFormats.SOURCES))
        return v

    @field_validator("started_at", "ended_at", mode="before")
    @classmethod
    def validate_datetime(cls, v: str) -> str:
        v = SecuritySanitizer.clean_text(v, max_length=32)
        try:
            datetime.strptime(v, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            raise ValueError("时间格式须为 YYYY-MM-DD HH:mm:ss")
        return v

    @model_validator(mode="after")
    def validate_order(self) -> "SessionItem":
        if datetime.strptime(self.ended_at, "%Y-%m-%d %H:%M:%S") < datetime.strptime(
            self.started_at, "%Y-%m-%d %H:%M:%S"
        ):
            raise ValueError("ended_at 不得早于 started_at")
        return self


class SessionsReport(BaseModel):
    """阅读会话流水批量上报（离线补传与在线直传共用；书籍无效的条目由服务层跳过）"""

    sessions: list[SessionItem] = Field(min_length=1, max_length=500)


class ReportQuery(BaseModel):
    """阅读报告查询参数（GET /reading/report，经 Depends() 收口为查询实体；裸 Query 参数不再透传）"""

    period: Literal["week", "month", "year"] = Field(
        default="month", description="统计周期 week/month/year"
    )
    anchor: date | None = Field(
        default=None, description="锚点日期 YYYY-MM-DD（周期内切换用，缺省为今天）"
    )


class RankingQuery(BaseModel):
    """阅读时长排行查询参数（GET /reading/ranking，分页约定见项目规范第 4 节）"""

    period: Literal["week", "month", "year"] = Field(
        default="week", description="统计周期 week/month/year"
    )
    anchor: date | None = Field(
        default=None, description="锚点日期 YYYY-MM-DD（周期内切换用，缺省为今天）"
    )
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=50)


class PrefsPut(BaseModel):
    """偏好配置整包写入（键值集由前端定义，后端不感知内部结构；值经 clean_dict 递归净化）"""

    prefs: dict[str, Any] = Field(max_length=100)

    @field_validator("prefs", mode="before")
    @classmethod
    def validate_prefs(cls, v: Any) -> Any:
        return SecuritySanitizer.clean_dict(v)
