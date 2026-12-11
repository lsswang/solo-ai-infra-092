"""路线 A：按院区×病种常驻维护定标整数交叉频数累加器。

单条改判的处理是 O(1) 差量：先把该胶片旧版本的交叉格贡献 -1 回滚，
再把新版本 +1 计入；分数只在查询时由整数累加器按需化简为既约 Fraction。

版本纪律：
- 同一 film_id 只保留版本序号最大的一版有效结论；
- ``version < 当前`` 判定为过时老版本，丢弃；
- ``version == 当前`` 视为终端重复上报，幂等滤除（同版本载荷差异也不采纳，
  复核改判必须携带更高版本序号）；
- 乱序到达（新先旧后、分批乱序）最终状态与顺序无关。
"""
from __future__ import annotations

from collections import Counter
from typing import Callable, Iterable, NamedTuple

from .metrics import CrossCounts, build_campus_view
from .model import (
    DEFAULT_REQUIRED_STRATA,
    REASON_APPLIED,
    REASON_DUP,
    REASON_STALE,
    BatchStats,
    CampusView,
    IngestOutcome,
    LabelCodec,
    ReadingRecord,
    Snapshot,
)


class FilmState(NamedTuple):
    """每片最新一版的精简定标状态。"""

    version: int
    campus: str
    stratum: str
    code_a: int
    code_b: int


class ConsistencyEngine:
    """流式分层稳健一致性校验引擎（路线 A）。"""

    def __init__(
        self,
        required_strata: tuple[str, ...] = DEFAULT_REQUIRED_STRATA,
        weights: dict[str, int] | None = None,
        codec: LabelCodec | None = None,
        clock: Callable[[], str] | None = None,
    ):
        self.required: tuple[str, ...] = tuple(required_strata)
        self.weights: dict[str, int] = dict(weights or {s: 1 for s in self.required})
        self.codec = codec or LabelCodec()
        self.clock = clock
        #: film_id -> 最新采信状态
        self.films: dict[int, FilmState] = {}
        #: (campus, stratum) -> 常驻整数交叉频数累加器
        self.acc: dict[tuple[str, str], CrossCounts] = {}
        #: 院区 -> 已采纳修订次数（单调）
        self.revision: dict[str, int] = {}
        #: 院区 -> 已采信记录中的最大胶片版本序号
        self.watermark: dict[str, int] = {}
        #: 采纳原因计数
        self.counters: Counter[str] = Counter()
        #: 院区 -> 不可变版本快照列表
        self.snapshots: dict[str, list[Snapshot]] = {}
        #: (campus, version_seq) -> 最近一次该版本快照（滞后对照用）
        self._snapshot_index: dict[tuple[str, int], Snapshot] = {}

    # ---- 内部工具 ----
    def _cells(self, campus: str, stratum: str) -> CrossCounts:
        key = (campus, stratum)
        cells = self.acc.get(key)
        if cells is None:
            cells = CrossCounts()
            self.acc[key] = cells
        return cells

    def _bump_revision(self, campus: str) -> int:
        rev = self.revision.get(campus, 0) + 1
        self.revision[campus] = rev
        return rev

    # ---- 单条摄入 ----
    def ingest(self, rec: ReadingRecord) -> IngestOutcome:
        ca = self.codec.encode(rec.label_a)
        cb = self.codec.encode(rec.label_b)
        old = self.films.get(rec.film_id)

        if old is not None:
            if rec.version < old.version:
                self.counters[REASON_STALE] += 1
                return IngestOutcome(False, REASON_STALE, rec.film_id,
                                     rec.campus, self.revision.get(rec.campus, 0))
            if rec.version == old.version:
                # 同版本重传：载荷完全一致是重复上报；即便载荷不同也不覆盖，
                # 改判必须以更高版本到达，保证“最新一版”语义严格。
                self.counters[REASON_DUP] += 1
                return IngestOutcome(False, REASON_DUP, rec.film_id,
                                     rec.campus, self.revision.get(rec.campus, 0))
            # 更高版本：先把旧版贡献从旧位置累加器差量回滚
            self._cells(old.campus, old.stratum).apply(old.code_a, old.code_b, -1)
            if (old.campus, old.stratum) != (rec.campus, rec.stratum):
                # 元数据迁移：旧院区聚合也发生了变化
                self._bump_revision(old.campus)

        # 计入新版贡献
        self._cells(rec.campus, rec.stratum).apply(ca, cb, +1)
        self.films[rec.film_id] = FilmState(rec.version, rec.campus, rec.stratum, ca, cb)
        rev = self._bump_revision(rec.campus)
        if rec.version > self.watermark.get(rec.campus, 0):
            self.watermark[rec.campus] = rec.version
        self.counters[REASON_APPLIED] += 1
        return IngestOutcome(True, REASON_APPLIED, rec.film_id, rec.campus, rev)

    # ---- 批量摄入（流式分批/乱序分批通用） ----
    def ingest_many(self, records: Iterable[ReadingRecord]) -> BatchStats:
        applied = duplicate = stale = total = 0
        for rec in records:
            total += 1
            outcome = self.ingest(rec)
            if outcome.reason == REASON_APPLIED:
                applied += 1
            elif outcome.reason == REASON_DUP:
                duplicate += 1
            else:
                stale += 1
        return BatchStats(total, applied, duplicate, stale)

    # ---- 精确视图 ----
    def campus_view(self, campus: str) -> CampusView:
        layer_cells: dict[str, CrossCounts] = {}
        for (camp, stratum), cells in self.acc.items():
            if camp == campus:
                layer_cells[stratum] = cells
        return build_campus_view(
            campus, layer_cells, self.required, self.weights,
            revision=self.revision.get(campus, 0),
            watermark_version=self.watermark.get(campus, 0),
        )

    def all_campuses(self) -> list[str]:
        camps = set(self.revision) | {camp for camp, _ in self.acc}
        return sorted(camps)

    def all_campus_views(self) -> dict[str, CampusView]:
        return {camp: self.campus_view(camp) for camp in self.all_campuses()}

    # ---- 版本快照 / 滞后老版本对照 ----
    def record_snapshot(
        self,
        campus: str,
        version_seq: int | None = None,
        note: str = "",
        created_at: str | None = None,
    ) -> Snapshot:
        view = self.campus_view(campus)
        vs = view.watermark_version if version_seq is None else version_seq
        snap = Snapshot(
            campus=campus,
            version_seq=vs,
            revision=view.revision,
            comparable=view.comparable,
            num=view.score_num,
            den=view.score_den,
            note=note,
            created_at=created_at if created_at is not None else (self.clock() if self.clock else None),
        )
        self.snapshots.setdefault(campus, []).append(snap)
        self._snapshot_index[(campus, vs)] = snap
        return snap

    def get_snapshot(self, campus: str, version_seq: int) -> Snapshot:
        try:
            return self._snapshot_index[(campus, version_seq)]
        except KeyError:
            raise KeyError(f"院区 {campus} 不存在版本序号 {version_seq} 的快照") from None

    def list_snapshots(self, campus: str) -> tuple[Snapshot, ...]:
        return tuple(self.snapshots.get(campus, ()))
