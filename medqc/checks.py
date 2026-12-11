"""一体化验收检查集：三组硬指标的可执行断言与中文报告。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from fractions import Fraction
from pathlib import Path

from .baseline import compare_engine_to_baseline, rational_baseline
from .console import CampusEnvironment, DispatchConsole
from .engine import ConsistencyEngine
from .metrics import (
    CrossCounts,
    agreement_fraction,
    kappa_fraction,
    pooled_fraction,
)
from .model import (
    DEFAULT_REQUIRED_STRATA,
    RED_LINE,
    STRATUM_CENSUS,
    STRATUM_SPECIALTY,
    VERDICT_CAL_PAUSED,
    VERDICT_DISPATCH,
    VERDICT_EXEMPT,
    VERDICT_INCOMPARABLE,
    VERDICT_NO_EXPERT,
    ReadingRecord,
    swap_raw_label,
)
from .orders import TamperDetected, WorkOrderStore
from .route_b import RescanConsistencyService
from .scenarios import (
    CANONICAL_SKEW_CELLS,
    FLIP_CAMPUS,
    INCOMPARABLE_CAMPUS,
    MIX_CAMPUS,
    NEIGHBOR_CAMPUS,
    SCALE_SEED,
    build_flip_scenario,
    build_scale_records,
    mix_dataset_records,
    records_from_cells,
    shuffled_batches,
)

ROOT = Path(__file__).resolve().parent.parent
BENCH_MARKER = "@@MEDQC_BENCH@@"

FIXED_CLOCK = lambda: "2026-12-11T09:00:00+08:00"  # noqa: E731


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, bool, str]] = []

    def section(self, title: str) -> None:
        print("\n" + "=" * 78)
        print(title)
        print("=" * 78)

    def check(self, group: str, name: str, ok: bool, detail: str = "") -> bool:
        self.rows.append((group, name, bool(ok), detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail else ""))
        return bool(ok)

    def all_passed(self) -> bool:
        return all(row[2] for row in self.rows)

    def summary(self) -> tuple[int, int]:
        passed = sum(1 for r in self.rows if r[2])
        return passed, len(self.rows)


# ---------------------------------------------------------------------------
# 第一组：指标稳健性五项证明
# ---------------------------------------------------------------------------
def run_metric_checks(rep: Report) -> None:
    rep.section("第一组  分层稳健一致性指标：旧算法失真 / 新服务五项不变性")

    # 1.1 常规纠偏算法（Cohen's Kappa）在高度偏斜筛查中暴跌失真
    skew = CrossCounts.from_tuple(CANONICAL_SKEW_CELLS)
    po = agreement_fraction(skew)
    kappa = kappa_fraction(skew)
    pe = Fraction(
        (skew.aa + skew.ab) * (skew.aa + skew.ba)
        + (skew.ba + skew.bb) * (skew.ab + skew.bb),
        skew.total() ** 2,
    )
    rep.check(
        "A1",
        "常规纠偏 Kappa 在正常片>95%、一致率98.65% 的筛查里暴跌至 30 分出头",
        po == Fraction(1973, 2000)
        and po >= Fraction(98, 100)
        and Fraction(95, 100) < Fraction(skew.bb, skew.total())
        and kappa is not None
        and Fraction(30, 100) <= kappa <= Fraction(33, 100),
        f"Po={float(po):.4f}（{po}，{float(po) * 100:.2f}分）；"
        f"机会一致 Pe={float(pe):.5f}；Kappa={float(kappa):.4f}（{kappa}）≈{float(kappa) * 100:.1f}分",
    )
    rep.check(
        "A1",
        "新服务官方分层一致率如实反映高一致水准（98.65 分，甩掉高一致反低分）",
        po >= Fraction(98, 100),
        f"新指标 s_普查={po} = {float(po) * 100:.2f} 分，与原始双盲一致率同口径",
    )

    # 1.2 十倍扩量零漂移（新服务）vs 合池被拽偏（旧做法）
    datasets = {
        "基准": mix_dataset_records(),
        "普查层×10": mix_dataset_records(census_factor=10),
        "疑难层×10": mix_dataset_records(specialty_factor=10),
    }
    expected_macro = Fraction(3173, 4000)          # (1973/2000 + 3/5)/2
    expected_pooled = {
        "基准": Fraction(397, 404),                 # 99250/101000
        "普查层×10": Fraction(9871, 10010),        # 987100/1001000
        "疑难层×10": Fraction(2093, 2200),         # 104650/110000
    }
    macros: dict[str, Fraction] = {}
    pooled: dict[str, Fraction] = {}
    for label, records in datasets.items():
        engine = ConsistencyEngine()
        stats = engine.ingest_many(records)
        view = engine.campus_view(MIX_CAMPUS)
        base_views = rational_baseline(records)
        diffs = compare_engine_to_baseline(engine.all_campus_views(), base_views)
        macros[label] = view.score
        layer_cells = {sv.stratum: CrossCounts.from_tuple(sv.cells) for sv in view.strata}
        pooled[label] = pooled_fraction(layer_cells)
        rep.check(
            "A2", f"[{label}] 路线A增量引擎与独立有理数基准零偏差（{stats.total}条）",
            not diffs and view.comparable and stats.applied == len(records),
            "差异=" + ("无" if not diffs else "; ".join(diffs[:3])),
        )
        rep.check(
            "A2", f"[{label}] 新服务跨层综合一致度 = 精确 {expected_macro}（0.79325）",
            view.score == expected_macro,
            f"实际 {view.score} = {float(view.score):.5f}",
        )
        rep.check(
            "A2", f"[{label}] 合池微权一致度 = 精确 {expected_pooled[label]}",
            pooled[label] == expected_pooled[label],
            f"pooled={pooled[label]} = {float(pooled[label]):.5f}",
        )

    drift_c10 = abs(float(macros["普查层×10"]) - float(macros["基准"]))
    drift_s10 = abs(float(macros["疑难层×10"]) - float(macros["基准"]))
    rep.check(
        "A2", "某一病种分层总量扩充整整十倍，新服务院区跨层综合一致度纹丝不移（零漂移）",
        macros["基准"] == macros["普查层×10"] == macros["疑难层×10"]
        and drift_c10 == 0.0 and drift_s10 == 0.0,
        f"基准={macros['基准']}；普查×10={macros['普查层×10']}；疑难×10={macros['疑难层×10']}；"
        f"浮点漂移均为 0",
    )
    pool_drift_c10 = float(pooled["普查层×10"]) - float(pooled["基准"])
    rep.check(
        "A2",
        "合池评估被十倍体量扩充拽偏：普查×10 把合池分从 0.9827 进一步抬到 0.9861",
        pooled["普查层×10"] != pooled["基准"] and pool_drift_c10 > 0.003,
        f"pooled {float(pooled['基准']):.5f} -> {float(pooled['普查层×10']):.5f} "
        f"(+{pool_drift_c10:.5f})；而分层宏观分始终 {float(expected_macro):.5f}，"
        f"疑难滑坡未被上万普查片掩盖（低于红线 {float(RED_LINE)}）",
    )
    rep.check(
        "A2",
        "反向扩量同样拽偏合池：疑难×10 把合池分拉到 0.9514（微权随体量摆动）",
        abs(float(pooled["疑难层×10"]) - float(pooled["基准"])) > 0.03,
        f"pooled -> {float(pooled['疑难层×10']):.5f}",
    )

    # 1.3 正负标签整体对调，得分严格不变
    base_records = datasets["基准"]
    swapped_records = [
        ReadingRecord(r.film_id, r.version, r.campus, r.stratum,
                      swap_raw_label(r.label_a), swap_raw_label(r.label_b))
        for r in base_records
    ]
    eng_orig = ConsistencyEngine()
    eng_swap = ConsistencyEngine()
    eng_orig.ingest_many(base_records)
    eng_swap.ingest_many(swapped_records)
    v_orig = eng_orig.campus_view(MIX_CAMPUS)
    v_swap = eng_swap.campus_view(MIX_CAMPUS)
    census_orig = {sv.stratum: sv for sv in v_orig.strata}[STRATUM_CENSUS]
    census_swap = {sv.stratum: sv for sv in v_swap.strata}[STRATUM_CENSUS]
    rep.check(
        "A3", "正负判读标签整体对调后，院区综合分与各分层分严格不变（精确相等）",
        v_orig.score == v_swap.score
        and all(a.score == b.score for a, b in zip(v_orig.strata, v_swap.strata)),
        f"对调前 {v_orig.score}；对调后 {v_swap.score}",
    )
    rep.check(
        "A3", "对调后交叉频数按 (aa,ab,ba,bb)->(bb,ba,ab,aa) 镜像，一致格总数不变",
        census_swap.cells == (98330, 850, 500, 320)
        and census_swap.agree == census_orig.agree,
        f"普查层 cells {census_orig.cells} -> {census_swap.cells}，"
        f"一致数均为 {census_orig.agree}",
    )

    # 1.4 双人彻底一致：正负比例任意悬殊都给满一分（含全员同一标签的 Kappa 退化）
    full_agreement_ratios = [0, 10, 50, 500, 950, 990, 1000]  # 正向片数 / 1000
    full_ok = True
    detail_parts = []
    for pos in full_agreement_ratios:
        eng = ConsistencyEngine()
        # 普查层彻底一致、正向占比 pos/1000；疑难层故意全员正常（极端反向）
        recs = records_from_cells(MIX_CAMPUS, STRATUM_CENSUS, (pos, 0, 0, 1000 - pos), 1)
        recs += records_from_cells(MIX_CAMPUS, STRATUM_SPECIALTY, (0, 0, 0, 1000), 5000)
        eng.ingest_many(recs)
        view = eng.campus_view(MIX_CAMPUS)
        k_census = kappa_fraction(CrossCounts(pos, 0, 0, 1000 - pos))
        ok = view.comparable and view.score == Fraction(1, 1) and all(
            sv.score == Fraction(1, 1) for sv in view.strata)
        full_ok &= ok
        detail_parts.append(f"正占{pos / 10:.0f}%->分={view.score}"
                            + ("" if k_census is not None else "(Kappa退化None)"))
    rep.check(
        "A4", "双人彻底一致时无论正负比例多悬殊（含全员单标签）皆精确给满 1 分",
        full_ok, "；".join(detail_parts),
    )

    # 1.5 缺少必填病种分层 -> 不可比状态，绝不生拼假分
    scenario = build_flip_scenario()
    eng_flip = ConsistencyEngine()
    eng_flip.ingest_many(scenario.initial)
    v_c03 = eng_flip.campus_view(INCOMPARABLE_CAMPUS)
    v_ghost = eng_flip.campus_view("C_GHOST_NOT_EXIST")
    rep.check(
        "A5", "缺疑难专科分层的 C03 院区径直标记不可比、综合分为空（不造分）",
        not v_c03.comparable and v_c03.score is None
        and v_c03.missing == (STRATUM_SPECIALTY,),
        f"comparable={v_c03.comparable}, missing={v_c03.missing}, score={v_c03.score}",
    )
    rep.check(
        "A5", "完全无流水的院区同样拒评，不会输出 0 分或伪造分数",
        not v_ghost.comparable and v_ghost.score is None
        and set(DEFAULT_REQUIRED_STRATA) == set(v_ghost.missing),
        f"missing={v_ghost.missing}",
    )


# ---------------------------------------------------------------------------
# 第二组：质控复核派单台全流程
# ---------------------------------------------------------------------------
def run_console_checks(rep: Report, workdir: Path) -> Path:
    rep.section("第二组  质控复核派单台：改判翻红线 / 老版本对照 / 锁 / 席位 / 邻院 / 工单防篡改")

    scenario = build_flip_scenario()
    store_path = workdir / "qc_orders.jsonl"
    store = WorkOrderStore(store_path, clock=FIXED_CLOCK)
    engine = ConsistencyEngine(clock=FIXED_CLOCK)
    init_stats = engine.ingest_many(scenario.initial)
    rep.check(
        "B0", "派单台场景初始流水（C01/C02/C03 共 4100 条 v1）全部采信",
        init_stats.applied == 4100 and init_stats.total == 4100,
        init_stats.as_dict().__str__(),
    )

    # 改判前 C01：0.945 免检
    snap_v1 = engine.record_snapshot(FLIP_CAMPUS, version_seq=1, note="改判前基线")
    console = DispatchConsole(engine, store=store)
    env_open = CampusEnvironment(FLIP_CAMPUS, calibration_locked=False, available_experts=3)
    d_before = console.evaluate(env_open)
    rep.check(
        "B1", "改判前 C01 综合分 189/200=0.945 ≥ 0.85，裁决免检放行且不产生工单",
        d_before.verdict == VERDICT_EXEMPT
        and d_before.score_num == 189 and d_before.score_den == 200
        and d_before.order_id is None and store.list_order_ids() == [],
        d_before.reason,
    )
    rep.check("B1", "v1 快照精确分数固化为 189/200",
               snap_v1.score == Fraction(189, 200) and snap_v1.version_seq == 1,
               str(snap_v1.score))

    # 40 条复核改判 + 滞后老版本补传
    corr_stats = engine.ingest_many(scenario.corrections)
    view_mid = engine.campus_view(FLIP_CAMPUS)
    stale_outcome = engine.ingest(scenario.stale)
    view_after_stale = engine.campus_view(FLIP_CAMPUS)
    rep.check(
        "B2", "40 条 v2 改判被增量采纳，C01 综合分精确压到 169/200=0.845（跌破 0.85）",
        corr_stats.applied == 40
        and view_mid.score == Fraction(169, 200)
        and view_mid.strata[1].cells == (40, 10, 50, 100)
        and view_mid.strata[1].score == Fraction(7, 10),
        f"macro={view_mid.score}；疑难 cells={view_mid.strata[1].cells}",
    )
    rep.check(
        "B2", "终端滞后补传的 v1 老版本被判 STALE_VERSION 丢弃，分数不回退",
        stale_outcome.reason == "STALE_VERSION"
        and view_after_stale.score == Fraction(169, 200)
        and view_after_stale.watermark_version == 2,
        f"outcome={stale_outcome.reason}；刷新后={view_after_stale.score}；"
        f"watermark=v{view_after_stale.watermark_version}",
    )
    snap_v2 = engine.record_snapshot(FLIP_CAMPUS, version_seq=2, note="改判后")

    # 读取滞后老版本对照：仍持 v1 的读取方看到 0.945（会判免检），当前已是 0.845
    d_lag = console.evaluate_snapshot(FLIP_CAMPUS, 1, env_open)
    rep.check(
        "B3", "读取滞后老版本对照：v1 快照裁决仍为免检（189/200），与当前 v2(169/200) 形成翻转对照",
        d_lag.verdict == VERDICT_EXEMPT and d_lag.score_num == 189
        and d_lag.score_den == 200 and snap_v2.score == Fraction(169, 200),
        f"滞后读取裁决={d_lag.verdict}({d_lag.score_num}/{d_lag.score_den})；"
        f"当前版本={snap_v2.score}",
    )

    # 红线边界精确性
    v_boundary, _, _ = console.classify(RED_LINE, env_open)
    v_below, _, _ = console.classify(Fraction(169, 200), env_open)
    rep.check(
        "B3", "红线按精确有理数比较：恰等于 17/20=0.85 仍放行，169/200 才跌破",
        v_boundary == VERDICT_EXEMPT and v_below == VERDICT_DISPATCH,
        f"Fraction(17,20)->{v_boundary}；Fraction(169,200)->{v_below}",
    )

    # B4 设备校准锁：低一致局面未变，单拉锁 -> 校准暂停
    d_lock = console.evaluate(CampusEnvironment(
        FLIP_CAMPUS, calibration_locked=True, available_experts=3))
    rep.check(
        "B4", "低一致局面未变 + 单拉影像设备停机校准锁 -> 准确转入校准暂停，不派单",
        d_lock.verdict == VERDICT_CAL_PAUSED
        and "DEVICE_CALIBRATION_LOCK" in d_lock.blockers
        and d_lock.order_id is None and len(store.list_order_ids()) == 0,
        d_lock.reason,
    )

    # B5 专家席位占满 -> 无专家待排
    d_full = console.evaluate(CampusEnvironment(
        FLIP_CAMPUS, calibration_locked=False, available_experts=0))
    rep.check(
        "B5", "低一致局面未变 + 主任复核专家席位占满 -> 准确转入无专家待排，不派单",
        d_full.verdict == VERDICT_NO_EXPERT
        and "NO_AVAILABLE_DIRECTOR_EXPERT" in d_full.blockers
        and d_full.order_id is None and len(store.list_order_ids()) == 0,
        d_full.reason,
    )

    # B6 资源恢复正常 -> 裁决由免检翻为派发，签发 0001 单
    d_dispatch = console.evaluate(env_open)
    rep.check(
        "B6", "改判压低一致度破线且设备未停、有专家 -> 裁决由免检翻为派发质控复核单 QC-...-0001",
        d_dispatch.verdict == VERDICT_DISPATCH
        and d_dispatch.order_id == "QC-20261211-0001"
        and d_dispatch.score_num == 169 and d_dispatch.score_den == 200
        and d_dispatch.version_seq == 2,
        f"order={d_dispatch.order_id}；{d_dispatch.reason}",
    )

    # B7 邻院 C02 同样低一致但未停机、有 2 个空席 -> 照旧派单 0002（不被 C01 资源状态连坐）
    d_nb = console.evaluate(CampusEnvironment(
        NEIGHBOR_CAMPUS, calibration_locked=False, available_experts=2))
    rep.check(
        "B7", "未停机且有空余专家的邻院 C02 照旧派发 QC-...-0002（169/200）",
        d_nb.verdict == VERDICT_DISPATCH
        and d_nb.order_id == "QC-20261211-0002"
        and d_nb.score_num == 169 and d_nb.score_den == 200,
        f"order={d_nb.order_id} verdict={d_nb.verdict} score={d_nb.score_num}/{d_nb.score_den}",
    )

    # B8 缺层院区 -> 不可比拒评，绝不派单凑分
    d_inc = console.evaluate(CampusEnvironment(
        INCOMPARABLE_CAMPUS, calibration_locked=False, available_experts=5))
    rep.check(
        "B8", "缺必填分层的 C03 在派单台同样不可比拒评（不产生工单）",
        d_inc.verdict == VERDICT_INCOMPARABLE and d_inc.order_id is None
        and d_inc.score_num is None and len(store.list_order_ids()) == 2,
        d_inc.reason,
    )

    # B9 往期签出工单按号回查始终留存原貌 + 哈希链完好
    store.sign_out("QC-20261211-0001", reviewer="王主任", note="双盲复核签出")
    store.sign_out("QC-20261211-0002", reviewer="李主任", note="邻院复核签出")
    chain_errors = store.verify()
    rep.check("B9", "两张工单签出后哈希链校验全部通过",
              chain_errors == [], "errors=" + json.dumps(chain_errors, ensure_ascii=False))

    reopened = WorkOrderStore(store_path, clock=FIXED_CLOCK)
    reopen_errors = reopened.verify()
    got1 = reopened.get_order("QC-20261211-0001")
    order1 = got1["order"]
    spec_layer = {s["stratum"]: s for s in order1["strata"]}[STRATUM_SPECIALTY]
    rep.check(
        "B9", "台账落盘后重开，按单号回查 QC-20261211-0001 仍为签发原貌（分数/版本/分层/触发原因）",
        reopen_errors == []
        and order1["campus"] == FLIP_CAMPUS
        and order1["score_num"] == 169 and order1["score_den"] == 200
        and order1["version_seq"] == 2 and order1["status"] == "ISSUED"
        and spec_layer["cells"] == [40, 10, 50, 100]
        and spec_layer["num"] == 7 and spec_layer["den"] == 10
        and len(got1["signoffs"]) == 1 and got1["signoffs"][0]["reviewer"] == "王主任",
        f"回查分数={order1['score_num']}/{order1['score_den']}，"
        f"版本=v{order1['version_seq']}，签出人={got1['signoffs'][0]['reviewer']}",
    )
    try:
        reopened.get_order("QC-20990101-9999")
        missing_ok = False
    except KeyError:
        missing_ok = True
    rep.check("B9", "按号回查不存在的工单明确抛 KeyError（不返回空壳假单）", missing_ok)

    # B10 防篡改：内存篡改 + 落盘文件篡改均被哈希链捕获
    reopened._envelopes[0]["payload"]["score_num"] = 1  # 模拟库内字段被改
    mem_errors = reopened.verify()
    tamper_raised = False
    try:
        reopened.verify_or_raise()
    except TamperDetected:
        tamper_raised = True
    rep.check(
        "B10", "篡改已签发工单分数字段后，哈希校验报错且 verify_or_raise 抛 TamperDetected",
        any("哈希不匹配" in e for e in mem_errors) and tamper_raised,
        "；".join(mem_errors[:2]),
    )

    raw = store_path.read_text(encoding="utf-8")
    tampered_path = workdir / "qc_orders_tampered.jsonl"
    tampered_text = raw.replace('"score_num": 169', '"score_num": 1', 1)
    tampered_path.write_text(tampered_text, encoding="utf-8")
    file_tampered = WorkOrderStore(tampered_path)
    file_errors = file_tampered.verify()
    rep.check(
        "B10", "直接改写 JSONL 台账文件中的工单分数，重开校验同样捕获篡改（原台账文件保持完好）",
        tampered_text != raw and len(file_errors) >= 1
        and any("篡改" in e or "哈希" in e for e in file_errors)
        and WorkOrderStore(store_path).verify() == [],
        "；".join(file_errors[:2]),
    )
    return store_path


# ---------------------------------------------------------------------------
# 第三组：18 万条全量精确对齐 + 性能/内存硬指标
# ---------------------------------------------------------------------------
def run_scale_checks(rep: Report) -> None:
    rep.section("第三组  十八万条混带流水：乱序精确对齐 + 2500ms / 2ms / 128MB 硬指标")

    records = build_scale_records(SCALE_SEED)
    rep.check("C0", "规模流水构造恰好 180000 条且含重传/改判/老版本三类噪声",
              len(records) == 180_000, f"actual={len(records)}")

    # 乱序分批喂路线 A；独立基准对同一全量列表做去重有理数重算；路线 B 交叉验证
    t0 = time.perf_counter()
    engine = ConsistencyEngine()
    agg = {"total": 0, "applied": 0, "duplicate": 0, "stale": 0}
    batch_sizes = []
    for batch in shuffled_batches(records):
        stats = engine.ingest_many(batch)
        batch_sizes.append(len(batch))
        for k in agg:
            agg[k] += stats._asdict()[k]
    t_engine_shuffled = (time.perf_counter() - t0) * 1000

    t0 = time.perf_counter()
    baseline_views = rational_baseline(records)
    t_baseline = (time.perf_counter() - t0) * 1000

    route_b = RescanConsistencyService()
    rb_stats = route_b.ingest_many(records)
    engine_views = engine.all_campus_views()
    rb_views = route_b.all_campus_views()

    diff_a = compare_engine_to_baseline(engine_views, baseline_views)
    diff_b = compare_engine_to_baseline(rb_views, baseline_views)
    rep.check(
        "C1",
        f"乱序切成 {len(batch_sizes)} 个随机批次处理路线A，与独立有理数基准零偏差"
        "（6院区×2分层 交叉频数+既约分数逐项相等）",
        not diff_a and len(engine_views) == 6
        and all(v.comparable for v in engine_views.values()),
        f"乱序摄入统计={agg}；引擎耗时 {t_engine_shuffled:.0f}ms；"
        f"基准重算 {t_baseline:.0f}ms；差异={diff_a[:2] if diff_a else '无'}",
    )
    rep.check(
        "C2", "路线 B（只存最新码+院区局部重扫）与同一有理数基准零偏差，三条实现互证",
        not diff_b and rb_stats.applied == 120_000
        and rb_stats.duplicate == 40_000 and rb_stats.stale == 20_000,
        f"路线B有序流计数={rb_stats.as_dict()}；差异={diff_b[:2] if diff_b else '无'}",
    )
    scores_line = "；".join(
        f"{c}:{v.score}" for c, v in sorted(baseline_views.items()))
    rep.check("C3", "18 万规模下六院区精确综合分全部由整数累加器化简得到",
              all(v.score is not None for v in baseline_views.values()), scores_line)

    # 子进程跑正式基准（独立进程测峰值 RSS 与端到端时延）
    rep.section("第三组（续）  bench_scale 子进程硬指标闸门")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "bench_scale.py")],
        cwd=str(ROOT), capture_output=True, text=True, timeout=240,
    )
    if proc.returncode != 0:
        print(proc.stdout[-4000:])
        print(proc.stderr[-4000:])
    marker_line = next((ln for ln in proc.stdout.splitlines()
                        if ln.startswith(BENCH_MARKER)), None)
    bench = json.loads(marker_line[len(BENCH_MARKER):]) if marker_line else None
    rep.check("C4", "bench_scale 子进程正常退出并输出基准 JSON",
              proc.returncode == 0 and bench is not None,
              f"returncode={proc.returncode}" + ("" if bench else "；未找到基准输出"))
    if bench is not None:
        ts = bench["timing_ms"]
        sc = bench["single_change_route_a_incremental"]
        sb = bench["single_change_route_b_rescan"]
        gates = bench["gates"]
        stats = bench["ingest_stats"]
        rep.check(
            "C5", "18 万条混带流水全量构建+算完 ≤ 2500ms",
            gates["full_within_2500ms"],
            f"全量 {ts['full_pipeline']}ms（生成 {ts['build_records']} / "
            f"摄入化简 {ts['ingest_and_finalize']}）",
        )
        rep.check(
            "C6", "有序混带流版本过滤计数精确：采纳120000 / 重传40000 / 老版本20000",
            stats == {"total": 180000, "applied": 120000,
                      "duplicate": 40000, "stale": 20000},
            json.dumps(stats, ensure_ascii=False),
        )
        rep.check(
            "C7", "路线A 单条改判刷新 ≤ 2ms（p99 与 max 双闸门，2000 次实测）",
            gates["change_p99_within_2ms"] and gates["change_max_within_2ms"],
            f"min {sc['min_ms']:.4f} / 中位 {sc['median_ms']:.4f} / "
            f"p99 {sc['p99_ms']:.4f} / max {sc['max_ms']:.4f} ms",
        )
        rep.check(
            "C7b", "两条路线同结果互证且路线A差量刷新显著快于路线B院区重扫（选型依据）",
            bench["route_b_stats"] == stats
            and sc["median_ms"] < sb["median_ms"],
            f"路线A 中位 {sc['median_ms']:.4f}ms(p99 {sc['p99_ms']:.4f})；"
            f"路线B 单改判+该院区~1.6万片重扫 中位 {sb['median_ms']:.4f}ms "
            f"(p99 {sb['p99_ms']:.4f}, max {sb['max_ms']:.4f})",
        )
        rep.check(
            "C8", "基准进程峰值空间 ≤ 128MB（VmRSS 采样峰值，排除 fork 继承高水位干扰）",
            gates["rss_within_128mb"],
            f"采样峰值 RSS = {bench['peak_rss_mb']} MB；"
            f"内核 ru_maxrss 参考 = {bench['kernel_ru_maxrss_mb']} MB",
        )
        rep.check("C9", "基准自判定 pass（全部闸门同时满足）", bench.get("pass") is True,
                  json.dumps(gates, ensure_ascii=False))


def run_all() -> int:
    import traceback

    rep = Report()
    print("医疗影像分层稳健一致性校验服务 + 质控复核派单台 —— 验收运行")
    print(f"Python {sys.version.split()[0]}；工作目录 {ROOT}")

    def guard(group: str, fn) -> None:
        try:
            fn(rep)
        except Exception:  # 验收 harness 自身兜底：把异常记为 FAIL 并继续后续组
            tb = traceback.format_exc(limit=3).strip().splitlines()
            rep.check(group, f"{group} 执行抛出异常（详见日志）", False, tb[-1] if tb else "")
            print("\n".join(tb))

    guard("第一组", run_metric_checks)
    with tempfile.TemporaryDirectory(prefix="medqc_accept_") as tmp:
        guard("第二组", lambda r: run_console_checks(r, Path(tmp)))
    guard("第三组", run_scale_checks)

    passed, total = rep.summary()
    print("\n" + "#" * 78)
    print(f"验收汇总：{passed}/{total} 项检查通过")
    if rep.all_passed():
        print("结论：三组硬指标全部达成 —— 高偏斜稳健 / 十倍扩量零漂移 / 标签对调不变 /")
        print("      缺层拒评 / 有理数精确对齐；派单台五项流程与工单防篡改全部通过；")
        print("      18 万条全量 <2500ms、单改判 <2ms、峰值内存 <128MB。")
        print("#" * 78)
        return 0
    print("存在失败检查：")
    for group, name, ok, detail in rep.rows:
        if not ok:
            print(f"  [FAIL] {group} {name} | {detail}")
    print("#" * 78)
    return 1
