"""独立有理数精确基准（oracle）。

用最直白的函数式实现：先按 film_id 保留版本序号最大的一版，再分组重建
2x2 交叉频数，最后逐分层 Fraction 求一致率并等权宏观聚合。它不共享
路线 A 的增量差量逻辑，用于“乱序分批后零偏差吻合”的独立对照。
"""
from __future__ import annotations

from typing import Iterable

from .metrics import CrossCounts, build_campus_view
from .model import (
    DEFAULT_REQUIRED_STRATA,
    CampusView,
    LabelCodec,
    ReadingRecord,
)


def dedupe_latest(records: Iterable[ReadingRecord]) -> dict[int, ReadingRecord]:
    """每张胶片只留版本序号最大的一版；同版本先到者保留（重传幂等）。"""
    latest: dict[int, ReadingRecord] = {}
    for rec in records:
        cur = latest.get(rec.film_id)
        if cur is None or rec.version > cur.version:
            latest[rec.film_id] = rec
    return latest


def views_from_latest(
    latest: dict[int, ReadingRecord],
    required_strata: tuple[str, ...] = DEFAULT_REQUIRED_STRATA,
    weights: dict[str, int] | None = None,
    codec: LabelCodec | None = None,
) -> dict[str, CampusView]:
    codec = codec or LabelCodec()
    cells: dict[tuple[str, str], CrossCounts] = {}
    campuses: set[str] = set()
    for rec in latest.values():
        campuses.add(rec.campus)
        key = (rec.campus, rec.stratum)
        layer = cells.get(key)
        if layer is None:
            layer = CrossCounts()
            cells[key] = layer
        layer.apply(codec.encode(rec.label_a), codec.encode(rec.label_b), 1)

    views: dict[str, CampusView] = {}
    for campus in sorted(campuses):
        layer_cells = {
            stratum: cells[(campus, stratum)]
            for stratum in required_strata
            if (campus, stratum) in cells
        }
        views[campus] = build_campus_view(
            campus, layer_cells, required_strata, weights
        )
    return views


def rational_baseline(
    records: Iterable[ReadingRecord],
    required_strata: tuple[str, ...] = DEFAULT_REQUIRED_STRATA,
    weights: dict[str, int] | None = None,
    codec: LabelCodec | None = None,
) -> dict[str, CampusView]:
    """全量流水 -> 独立精确院区视图基准。"""
    return views_from_latest(
        dedupe_latest(records), required_strata, weights, codec
    )


def diff_views(actual: CampusView, expected: CampusView) -> list[str]:
    """返回两个视图的全部差异（空列表即零偏差）。"""
    errors: list[str] = []
    if actual.comparable != expected.comparable:
        errors.append(
            f"可比状态不一致: engine={actual.comparable} baseline={expected.comparable}"
        )
    if actual.missing != expected.missing:
        errors.append(f"缺失分层不一致: {actual.missing} vs {expected.missing}")
    if actual.score != expected.score:
        errors.append(
            f"综合精确分不一致: engine={actual.score} baseline={expected.score}"
        )
    a_layers = {sv.stratum: sv for sv in actual.strata}
    b_layers = {sv.stratum: sv for sv in expected.strata}
    for stratum in sorted(set(a_layers) | set(b_layers)):
        a = a_layers.get(stratum)
        b = b_layers.get(stratum)
        if a is None or b is None:
            errors.append(f"分层 {stratum} 缺失不一致")
            continue
        if a.cells != b.cells:
            errors.append(f"分层 {stratum} 交叉频数不一致: {a.cells} vs {b.cells}")
        if a.score != b.score:
            errors.append(f"分层 {stratum} 精确分不一致: {a.score} vs {b.score}")
    return errors


def compare_engine_to_baseline(
    engine_views: dict[str, CampusView],
    baseline_views: dict[str, CampusView],
) -> list[str]:
    """逐院区逐分层比对路线 A 引擎与独立基准，返回差异清单。"""
    diffs: list[str] = []
    for campus in sorted(set(engine_views) | set(baseline_views)):
        actual = engine_views.get(campus)
        expected = baseline_views.get(campus)
        if actual is None:
            diffs.append(f"{campus}: 引擎缺少该院区")
            continue
        if expected is None:
            diffs.append(f"{campus}: 基准缺少该院区")
            continue
        for msg in diff_views(actual, expected):
            diffs.append(f"{campus}: {msg}")
    return diffs
