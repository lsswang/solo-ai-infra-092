"""路线 B：精简保存各胶片最新判读码，改判落到某院区时对该院区局部重扫。

存储按院区索引 ``campus -> {film_id: 最新判读码}``，因此单次改判刷新只重扫
该院区在档胶片（而非全量）。逻辑直白、无跨版本差量累加器维护负担；代价是
每次改判都要付出一次院区局部重扫的 CPU 时间。对外视图语义与
``ConsistencyEngine``（路线 A）完全一致，可交叉验证。
"""
from __future__ import annotations

from typing import Iterable, NamedTuple

from .metrics import CrossCounts, build_campus_view
from .model import (
    DEFAULT_REQUIRED_STRATA,
    REASON_APPLIED,
    REASON_DUP,
    REASON_STALE,
    BatchStats,
    CampusView,
    LabelCodec,
    ReadingRecord,
)


class LatestCode(NamedTuple):
    version: int
    campus: str
    stratum: str
    code_a: int
    code_b: int


class RescanConsistencyService:
    """路线 B 局部重扫服务，对外视图语义与 ``ConsistencyEngine`` 完全一致。"""

    def __init__(
        self,
        required_strata: tuple[str, ...] = DEFAULT_REQUIRED_STRATA,
        weights: dict[str, int] | None = None,
        codec: LabelCodec | None = None,
    ):
        self.required = tuple(required_strata)
        self.weights = dict(weights or {s: 1 for s in self.required})
        self.codec = codec or LabelCodec()
        #: campus -> {film_id -> 每片最新判读状态}（院区局部重扫索引）
        self.campus_films: dict[str, dict[int, LatestCode]] = {}

    def ingest(self, rec: ReadingRecord) -> str:
        bucket = self.campus_films.get(rec.campus)
        old = bucket.get(rec.film_id) if bucket is not None else None
        if old is not None:
            if rec.version < old.version:
                return REASON_STALE
            if rec.version == old.version:
                return REASON_DUP
        state = LatestCode(
            rec.version, rec.campus, rec.stratum,
            self.codec.encode(rec.label_a), self.codec.encode(rec.label_b),
        )
        if bucket is None:
            bucket = {}
            self.campus_films[rec.campus] = bucket
        bucket[rec.film_id] = state
        return REASON_APPLIED

    def ingest_many(self, records: Iterable[ReadingRecord]) -> BatchStats:
        applied = duplicate = stale = total = 0
        for rec in records:
            total += 1
            reason = self.ingest(rec)
            if reason == REASON_APPLIED:
                applied += 1
            elif reason == REASON_DUP:
                duplicate += 1
            else:
                stale += 1
        return BatchStats(total, applied, duplicate, stale)

    def campus_view(self, campus: str) -> CampusView:
        """只重扫该院区在档胶片（路线 B 的改判刷新路径）。"""
        layer_cells: dict[str, CrossCounts] = {}
        for state in self.campus_films.get(campus, {}).values():
            cells = layer_cells.get(state.stratum)
            if cells is None:
                cells = CrossCounts()
                layer_cells[state.stratum] = cells
            cells.apply(state.code_a, state.code_b, 1)
        return build_campus_view(campus, layer_cells, self.required, self.weights)

    def all_campuses(self) -> list[str]:
        return sorted(self.campus_films)

    def all_campus_views(self) -> dict[str, CampusView]:
        return {campus: self.campus_view(campus) for campus in self.all_campuses()}

    def rescan_campus(self, campus: str) -> CampusView:
        """显式触发一次该院区局部重扫（改判刷新路径）。"""
        return self.campus_view(campus)
