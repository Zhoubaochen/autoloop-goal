"""知识检索：本地索引 + 外部源联邦直查 + 融合编排。

对外接口：
    Retriever(home, fixtures="").search(q, limit, pid, since) -> {route, hits, timings}
"""
from .base import Hit, KnowledgeSource, rrf_fuse
from .index import LocalIndex, build
from .retrieve import Retriever, route
from .sources import ExcelSource, GiteeSource, MockWikiSource

__all__ = [
    "Hit", "KnowledgeSource", "rrf_fuse", "LocalIndex", "build",
    "Retriever", "route", "ExcelSource", "GiteeSource", "MockWikiSource",
]
