"""medqc 包的 pytest 测试：核心不变量、版本纪律、派单台策略与工单防篡改。

完整 18 万规模/性能/内存闸门见 ``python3 run_acceptance.py``。
"""
from __future__ import annotations

import random
from fractions import Fraction

import pytest

from medqc.baseline import compare_engine_to_baseline, rational_baseline
from medqc.console import CampusEnvironment, DispatchConsole
from medqc.engine import ConsistencyEngine
from medqc.metrics import CrossCounts, agreement_fraction, kappa_fraction
from medqc.model import (
    STRATUM_CENSUS,
    STRATUM_SPECIALTY,
    ReadingRecord,
    swap_raw_label,
)
from medqc.orders import TamperDetected, WorkOrderStore
from medqc.route_b import RescanConsistencyService
from medqc.scenarios import (
    CANONICAL_SKEW_CELLS,
    FLIP_CAMPUS,
    INCOMPARABLE_CAMPUS,
    MIX_CAMPUS,
    NEIGHBOR_CAMPUS,
    build_flip_scenario,
    mix_dataset_records,
    records_from_cells,
)


# ---------------------------------------------------------------------------
# 指标层
# ---------------------------------------------------------------------------
def test_kappa_collapses_in_extreme_skew_while_agreement_is_high():
    cells = CrossCounts.from_tuple(CANONICAL_SKEW_CELLS)
    po = agreement_fraction(cells)
    kappa = kappa_fraction(cells)
    assert po == Fraction(1973, 2000)
    assert float(po) >= 0.98
    assert kappa is not None
    assert 0.30 <= float(kappa) <= 0.33  # 旧纠偏算法三十分出头


def test_tenfold_expansion_leaves_macro_score_unchanged():
    base = mix_dataset_records()
    c10 = mix_dataset_records(census_factor=10)
    s10 = mix_dataset_records(specialty_factor=10)
    scores = []
    for records in (base, c10, s10):
        eng = ConsistencyEngine()
        eng.ingest_many(records)
        scores.append(eng.campus_view(MIX_CAMPUS).score)
    assert scores == [Fraction(3173, 4000)] * 3


def test_label_swap_is_score_invariant():
    records = mix_dataset_records()
    swapped = [
        ReadingRecord(r.film_id, r.version, r.campus, r.stratum,
                      swap_raw_label(r.label_a), swap_raw_label(r.label_b))
        for r in records
    ]
    e1, e2 = ConsistencyEngine(), ConsistencyEngine()
    e1.ingest_many(records)
    e2.ingest_many(swapped)
    v1, v2 = e1.campus_view(MIX_CAMPUS), e2.campus_view(MIX_CAMPUS)
    assert v1.score == v2.score == Fraction(3173, 4000)
    c1 = {s.stratum: s for s in v1.strata}[STRATUM_CENSUS]
    c2 = {s.stratum: s for s in v2.strata}[STRATUM_CENSUS]
    assert c2.cells == (98330, 850, 500, 320)  # 标准四格整体镜像


@pytest.mark.parametrize("pos", [0, 1, 50, 500, 950, 999, 1000])
def test_perfect_agreement_always_scores_one_any_skew(pos):
    eng = ConsistencyEngine()
    recs = records_from_cells(MIX_CAMPUS, STRATUM_CENSUS, (pos, 0, 0, 1000 - pos), 1)
    recs += records_from_cells(MIX_CAMPUS, STRATUM_SPECIALTY, (0, 0, 0, 1000), 9000)
    eng.ingest_many(recs)
    view = eng.campus_view(MIX_CAMPUS)
    assert view.comparable
    assert view.score == Fraction(1, 1)
    assert all(s.score == Fraction(1, 1) for s in view.strata)


def test_degenerate_kappa_is_undefined_but_new_metric_still_full():
    # 全员同一标签且双人完全一致：Kappa 分母为 0（旧算法无法出分）
    assert kappa_fraction(CrossCounts(0, 0, 0, 500)) is None
    assert kappa_fraction(CrossCounts(500, 0, 0, 0)) is None
    assert agreement_fraction(CrossCounts(0, 0, 0, 500)) == Fraction(1, 1)


def test_missing_required_stratum_is_incomparable():
    scenario = build_flip_scenario()
    eng = ConsistencyEngine()
    eng.ingest_many(scenario.initial)
    v = eng.campus_view(INCOMPARABLE_CAMPUS)
    assert not v.comparable and v.score is None
    assert v.missing == (STRATUM_SPECIALTY,)
    assert eng.campus_view("NO_SUCH_CAMPUS").comparable is False


# ---------------------------------------------------------------------------
# 版本纪律与三实现精确对齐
# ---------------------------------------------------------------------------
def _mixed_stream(seed: int = 42, films: int = 1200) -> list[ReadingRecord]:
    rng = random.Random(seed)
    campuses = ("CA", "CB")
    strata = (STRATUM_CENSUS, STRATUM_SPECIALTY)
    records: list[ReadingRecord] = []
    for fid in range(1, films + 1):
        camp = campuses[fid % 2]
        stratum = strata[fid % 2]
        la = rng.choice(["正常", "异常"])
        lb = la if rng.random() < 0.9 else rng.choice(["正常", "异常"])
        records.append(ReadingRecord(fid, 1, camp, stratum, la, lb))
        if rng.random() < 0.3:  # 复核改判 v2
            records.append(ReadingRecord(
                fid, 2, camp, stratum, swap_raw_label(la), lb))
        if rng.random() < 0.2:  # 同版本重传
            records.append(ReadingRecord(fid, 1, camp, stratum, la, lb))
        if rng.random() < 0.15:  # 老版本补传（在 v2 之后也无所谓，洗牌会乱序）
            records.append(ReadingRecord(fid, 1, camp, stratum, la, lb))
    return records


def test_out_of_order_batches_match_rational_baseline_exactly():
    records = _mixed_stream()
    shuffled = records[:]
    random.Random(7).shuffle(shuffled)

    engine = ConsistencyEngine()
    for i in range(0, len(shuffled), 37):  # 不规则分批
        engine.ingest_many(shuffled[i:i + 37])

    baseline = rational_baseline(records)
    diffs = compare_engine_to_baseline(engine.all_campus_views(), baseline)
    assert diffs == []

    route_b = RescanConsistencyService()
    route_b.ingest_many(shuffled)  # 路线 B 直接吃乱序
    assert compare_engine_to_baseline(route_b.all_campus_views(), baseline) == []


def test_newer_version_arriving_first_then_old_is_discarded():
    eng = ConsistencyEngine()
    newer = ReadingRecord(1, 2, "CA", STRATUM_CENSUS, "异常", "异常")
    older = ReadingRecord(1, 1, "CA", STRATUM_CENSUS, "正常", "正常")
    specialty_ok = ReadingRecord(2, 1, "CA", STRATUM_SPECIALTY, "正常", "正常")
    assert eng.ingest(newer).reason == "APPLIED"
    assert eng.ingest(specialty_ok).reason == "APPLIED"
    outcome = eng.ingest(older)
    assert outcome.reason == "STALE_VERSION"
    view = eng.campus_view("CA")
    census = {s.stratum: s for s in view.strata}[STRATUM_CENSUS]
    assert census.cells == (1, 0, 0, 0)  # 新版双正仍在
    assert census.score == Fraction(1, 1)
    assert view.comparable and view.score == Fraction(1, 1)


def test_same_version_retransmit_is_idempotent():
    eng = ConsistencyEngine()
    rec = ReadingRecord(1, 1, "CA", STRATUM_CENSUS, "正常", "正常")
    assert eng.ingest(rec).reason == "APPLIED"
    assert eng.ingest(rec).reason == "DUPLICATE_RETRANSMIT"
    view = eng.campus_view("CA")
    assert view.strata[0].total == 1  # 没有重复计数


# ---------------------------------------------------------------------------
# 派单台
# ---------------------------------------------------------------------------
@pytest.fixture()
def console_world(tmp_path):
    scenario = build_flip_scenario()
    store = WorkOrderStore(tmp_path / "orders.jsonl",
                            clock=lambda: "2026-12-11T09:00:00+08:00")
    engine = ConsistencyEngine()
    engine.ingest_many(scenario.initial)
    engine.record_snapshot(FLIP_CAMPUS, version_seq=1)
    engine.ingest_many(scenario.corrections)
    engine.ingest(scenario.stale)
    engine.record_snapshot(FLIP_CAMPUS, version_seq=2)
    console = DispatchConsole(engine, store=store)
    return scenario, console, store, engine


def test_console_flip_lock_seats_neighbor_and_incomparable(console_world):
    _, console, store, _ = console_world
    open_env = CampusEnvironment(FLIP_CAMPUS, False, 3)

    # 当前已破线且资源正常 -> 派单 0001
    d = console.evaluate(open_env)
    assert d.verdict == "DISPATCH_QC"
    assert d.order_id == "QC-20261211-0001"
    assert (d.score_num, d.score_den) == (169, 200)
    assert d.version_seq == 2

    # 校准锁 -> 暂停
    d_lock = console.evaluate(CampusEnvironment(FLIP_CAMPUS, True, 3))
    assert d_lock.verdict == "CALIBRATION_PAUSED"
    assert d_lock.order_id is None

    # 席位满 -> 待排
    d_full = console.evaluate(CampusEnvironment(FLIP_CAMPUS, False, 0))
    assert d_full.verdict == "NO_EXPERT_QUEUED"
    assert d_full.order_id is None

    # 邻院正常 -> 照旧派单 0002
    d_nb = console.evaluate(CampusEnvironment(NEIGHBOR_CAMPUS, False, 2))
    assert d_nb.verdict == "DISPATCH_QC"
    assert d_nb.order_id == "QC-20261211-0002"

    # 缺层院区 -> 拒评
    d_inc = console.evaluate(CampusEnvironment(INCOMPARABLE_CAMPUS, False, 5))
    assert d_inc.verdict == "INCOMPARABLE_HOLD"
    assert d_inc.order_id is None
    assert store.list_order_ids() == ["QC-20261211-0001", "QC-20261211-0002"]


def test_lagging_snapshot_shows_old_exemption(console_world):
    _, console, _, _ = console_world
    old = console.evaluate_snapshot(FLIP_CAMPUS, 1, CampusEnvironment(FLIP_CAMPUS))
    assert old.verdict == "EXEMPT_PASS"
    assert (old.score_num, old.score_den) == (189, 200)


def test_work_order_signoff_persistence_and_tamper(tmp_path):
    path = tmp_path / "qc.jsonl"
    store = WorkOrderStore(path, clock=lambda: "2026-12-11T09:00:00+08:00")
    oid = store.issue_order({
        "campus": "C01", "version_seq": 2,
        "score_num": 169, "score_den": 200, "status": "ISSUED",
    })
    store.sign_out(oid, reviewer="王主任")
    assert store.verify() == []

    reopened = WorkOrderStore(path)
    assert reopened.verify() == []
    got = reopened.get_order(oid)
    assert got["order"]["score_num"] == 169
    assert got["signoffs"][0]["reviewer"] == "王主任"

    # 篡改内存载荷
    reopened._envelopes[0]["payload"]["score_num"] = 1
    with pytest.raises(TamperDetected):
        reopened.verify_or_raise()

    # 篡改落盘文件
    raw = path.read_text(encoding="utf-8")
    bad = tmp_path / "bad.jsonl"
    bad.write_text(raw.replace('"score_num": 169', '"score_num": 999', 1), encoding="utf-8")
    assert WorkOrderStore(bad).verify()
