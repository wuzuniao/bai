"""首页诗词虚拟书标识：把 poem_key 映射到保留的 BIGINT 虚拟书区间。"""

from __future__ import annotations

import hashlib

# 保留区间起点与范围：前端 JS 安全整数上限 9_007_199_254_740_991，留足余量
HOME_POEM_BOOK_BASE = 1_000_000_000
HOME_POEM_BOOK_RANGE = 8_000_000_000_000_000
HOME_POEM_BOOK_END = HOME_POEM_BOOK_BASE + HOME_POEM_BOOK_RANGE

# 默认《无题》继续使用虚拟书 0
DEFAULT_HOME_POEM_BOOK_ID = 0


def poem_book_id_for(table_code: int, poem_key: str) -> int:
    """由表编号与 poem_key 生成稳定虚拟书 id（53 位安全整数区间内）。"""
    digest = hashlib.sha256(f"{table_code}:{poem_key}".encode("utf-8")).digest()
    offset = int.from_bytes(digest[:8], "big") % HOME_POEM_BOOK_RANGE
    return HOME_POEM_BOOK_BASE + offset


def is_home_poem_book_id(book_id: int) -> bool:
    """是否为首页诗词虚拟书 id（默认《无题》0 或随机诗保留区间）。"""
    if book_id == DEFAULT_HOME_POEM_BOOK_ID:
        return True
    return HOME_POEM_BOOK_BASE <= book_id < HOME_POEM_BOOK_END
