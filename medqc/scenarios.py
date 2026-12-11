"""确定性验收场景与大规模混带流水生成器。

所有数据均由固定种子/整数交叉格构造，保证验收可重复、分数可手工精确核对。
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Iterator

from .model import (
    NEG_LABEL,
    POS_LABEL,
    STRATUM_CENSUS,
    STRATUM_SPECIALTY,
    ReadingRecord,
    swap_raw_label,
)

# 高度偏斜筛查的经典 2x2 表（N=100000）：
#   aa=320（双正） ab=500（A正B负） ba=850（A负B正） bb=98330（双负）
# 原始一致率 Po=98650/100000=1973/2000=0.9865（>98%），正常片占 98.33%（>95%）；
# 而 Cohen's Kappa ≈ 0.315 —— 旧“纠偏算法”恰打出三十分出头。
CANONICAL_SKEW_CELLS: tuple[int, int, int, int] = (320, 500, 850, 98330)

# 疑难专科小组滑坡表（N=1000）：一致仅 600 -> 3/5=0.60
SPECIALTY_COLLAPSE_CELLS: tuple[int, int, int, int] = (120, 200, 200, 480)

MIX_CAMPUS = "C_MIX"
FLIP_CAMPUS = "C01"
NEIGHBOR_CAMPUS = "C02"
INCOMPARABLE_CAMPUS = "C03"

# 18 万流水规模参数
SCALE_SEED = 20261211
SCALE_CAMPUSES: tuple[str, ...] = tuple(f"C{i:02d}" for i in range(1, 7))
CENSUS_PER_CAMPUS = 14_000      # 6*14000 = 84000 张普查片
SPECIALTY_PER_CAMPUS = 2_000    # 6*2000 = 12000 张疑难片
UNIQUE_FILMS = CENSUS_PER_CAMPUS * 6 + SPECIALTY_PER_CAMPUS * 6  # 96000
CORRECTION_COUNT = 24_000       # 复核改判（更高版本）
DUPLICATE_COUNT = 40_000       # 同版本重复上报
STALE_COUNT = 20_000           # 过时老版本补传
SCALE_TOTAL = (
    CENSUS_PER_CAMPUS * 6 + SPECIALTY_PER_CAMPUS * 6
    + CORRECTION_COUNT + DUPLICATE_COUNT + STALE_COUNT
)  # 180000

# 单元格索引 -> 两位医生原始结论，顺序与 (aa,ab,ba,bb) 一致
_CELL_LABELS: tuple[tuple[str, str], ...] = (
    (POS_LABEL, POS_LABEL),  # aa 双异常
    (POS_LABEL, NEG_LABEL),  # ab A异常 B正常
    (NEG_LABEL, POS_LABEL),  # ba A正常 B异常
    (NEG_LABEL, NEG_LABEL),  # bb 双正常
)

# 普查层：高度负偏斜、高一致（权重即上面经典表的频率）
CENSUS_WEIGHTS: tuple[float, float, float, float] = (0.0032, 0.0050, 0.0085, 0.9833)

# 六个院区疑难层的分歧 profiles（aa,ab,ba,bb 权重），一致率分别约
# 0.60 / 0.72 / 0.80 / 0.88 / 0.55 / 0.93
SPECIALTY_WEIGHTS: dict[str, tuple[float, float, float, float]] = {
    "C01": (0.10, 0.200, 0.200, 0.50),
    "C02": (0.08, 0.140, 0.140, 0.64),
    "C03": (0.10, 0.100, 0.100, 0.70),
    "C04": (0.05, 0.060, 0.060, 0.83),
    "C05": (0.12, 0.225, 0.225, 0.43),
    "C06": (0.06, 0.035, 0.035, 0.87),
}


def records_from_cells(
    campus: str,
    stratum: str,
    cells: tuple[int, int, int, int],
    fid_start: int,
    version: int = 1,
) -> list[ReadingRecord]:
    """把整数交叉格展开为逐条流水（胶片 ID 从 fid_start+1 起顺序分配）。"""
    records: list[ReadingRecord] = []
    fid = fid_start
    for cell_index, count in enumerate(cells):
        label_a, label_b = _CELL_LABELS[cell_index]
        for _ in range(count):
            fid += 1
            records.append(ReadingRecord(fid, version, campus, stratum, label_a, label_b))
    return records


def mix_dataset_records(
    census_factor: int = 1,
    specialty_factor: int = 1,
    campus: str = MIX_CAMPUS,
    fid_start: int = 1,
) -> list[ReadingRecord]:
    """构造“普查大科室 + 疑难专科小组”双层院区流水。

    factor>1 表示把某层交叉格整体复制扩充（同分布十倍扩量），
    每张复制片分配新胶片 ID，因此是真实的十倍阅片总量而非重复上报。
    """
    census_cells = tuple(x * census_factor for x in CANONICAL_SKEW_CELLS)
    specialty_cells = tuple(x * specialty_factor for x in SPECIALTY_COLLAPSE_CELLS)
    records = records_from_cells(campus, STRATUM_CENSUS, census_cells, fid_start)
    next_fid = fid_start + sum(census_cells)
    records.extend(records_from_cells(
        campus, STRATUM_SPECIALTY, specialty_cells, next_fid))
    return records


@dataclass(frozen=True)
class FlipScenario:
    """改判跌破红线 + 滞后老版本对照 + 邻院 + 缺层院区 的完整派单台场景。"""

    initial: list[ReadingRecord]      # 全部 v1 初始流水（C01/C02/C03）
    corrections: list[ReadingRecord]  # C01 疑难层 40 条 v2 改判
    stale: ReadingRecord             # 某条已改判胶片的 v1 滞后补传
    c01_corrected_ids: tuple[int, ...]


def build_flip_scenario() -> FlipScenario:
    records: list[ReadingRecord] = []

    # ---- C01 普查大科室：2000 张，(300,10,10,1680)，一致 1980 -> 99/100 ----
    records.extend(records_from_cells(
        FLIP_CAMPUS, STRATUM_CENSUS, (300, 10, 10, 1680), 100_000))

    # ---- C01 疑难专科小组：200 张，显式布局，fid=200001..200200 ----
    spec_base = 200_000
    for i in range(40):  # 200001..200040 双异常 aa
        records.append(ReadingRecord(
            spec_base + 1 + i, 1, FLIP_CAMPUS, STRATUM_SPECIALTY, POS_LABEL, POS_LABEL))
    for i in range(10):  # 200041..200050 A异常/B正常 ab
        records.append(ReadingRecord(
            spec_base + 41 + i, 1, FLIP_CAMPUS, STRATUM_SPECIALTY, POS_LABEL, NEG_LABEL))
    for i in range(10):  # 200051..200060 A正常/B异常 ba
        records.append(ReadingRecord(
            spec_base + 51 + i, 1, FLIP_CAMPUS, STRATUM_SPECIALTY, NEG_LABEL, POS_LABEL))
    for i in range(140):  # 200061..200200 双正常 bb（初始一致）
        records.append(ReadingRecord(
            spec_base + 61 + i, 1, FLIP_CAMPUS, STRATUM_SPECIALTY, NEG_LABEL, NEG_LABEL))
    # 初始疑难一致 = aa40 + bb140 = 180/200 = 9/10
    # C01 v1 宏观 = (99/100 + 9/10)/2 = 189/200 = 0.945 ≥ 0.85 -> 免检

    # 40 条复核改判：把 200061..200100 这 40 张双正常片的医生 B 改为异常
    # （bb -> ba），疑难一致降为 40+100=140/200 = 7/10
    corrected_ids = tuple(spec_base + 61 + i for i in range(40))
    corrections = [
        ReadingRecord(fid, 2, FLIP_CAMPUS, STRATUM_SPECIALTY, NEG_LABEL, POS_LABEL)
        for fid in corrected_ids
    ]
    # 终端滞后补传其中一张的 v1 老结论（版本号 1 < 当前 2）
    stale = ReadingRecord(
        corrected_ids[0], 1, FLIP_CAMPUS, STRATUM_SPECIALTY, NEG_LABEL, NEG_LABEL)

    # ---- C02 邻院：普查 1000 张一致 990（99/100）；疑难 400 张一致 280（7/10）
    #      宏观同样 = 169/200 = 0.845 < 0.85（低一致局面，资源正常时照旧派单）
    records.extend(records_from_cells(
        NEIGHBOR_CAMPUS, STRATUM_CENSUS, (100, 5, 5, 890), 300_000))
    records.extend(records_from_cells(
        NEIGHBOR_CAMPUS, STRATUM_SPECIALTY, (60, 60, 60, 220), 400_000))

    # ---- C03 缺疑难专科分层：只有普查层 500 张 -> 必须不可比拒评 ----
    records.extend(records_from_cells(
        INCOMPARABLE_CAMPUS, STRATUM_CENSUS, (100, 0, 0, 400), 500_000))

    return FlipScenario(
        initial=records, corrections=corrections, stale=stale,
        c01_corrected_ids=corrected_ids,
    )


def build_scale_records(seed: int = SCALE_SEED) -> list[ReadingRecord]:
    """构造恰好 180000 条、混带重传与改判的确定性流水（分阶段、阶段内乱序）。

    阶段：96000 条 v1 初判（6 院区×2 层）→ 24000 条 v2 改判
    → 40000 条最新版重复上报 + 20000 条改判片 v1 老版本补传。
    顺序经过设计，使引擎采纳计数严格为 applied=120000 / duplicate=40000 /
    stale=20000；另提供整体洗牌用于乱序分批零偏差检验。
    """
    rng = random.Random(seed)
    base: list[ReadingRecord] = []
    corrections: list[ReadingRecord] = []
    corrected_fids: set[int] = set()
    fid = 0

    def gen_layer(campus: str, stratum: str, n: int,
                  weights: tuple[float, ...]) -> list[ReadingRecord]:
        nonlocal fid
        cell_indexes = rng.choices((0, 1, 2, 3), weights=weights, k=n)
        layer: list[ReadingRecord] = []
        for cell_index in cell_indexes:
            fid += 1
            label_a, label_b = _CELL_LABELS[cell_index]
            layer.append(ReadingRecord(fid, 1, campus, stratum, label_a, label_b))
        return layer

    for campus in SCALE_CAMPUSES:
        census_recs = gen_layer(
            campus, STRATUM_CENSUS, CENSUS_PER_CAMPUS, CENSUS_WEIGHTS)
        base.extend(census_recs)
        spec_recs = gen_layer(
            campus, STRATUM_SPECIALTY, SPECIALTY_PER_CAMPUS,
            SPECIALTY_WEIGHTS[campus])
        base.extend(spec_recs)

        # 每院区 3000 张普查 + 1000 张疑难被复核改判（翻转医生 A 结论）
        targets = rng.sample(census_recs, 3000) + rng.sample(spec_recs, 1000)
        for rec in targets:
            corrected_fids.add(rec.film_id)
            corrections.append(ReadingRecord(
                rec.film_id, 2, rec.campus, rec.stratum,
                swap_raw_label(rec.label_a), rec.label_b))

    assert fid == UNIQUE_FILMS, fid
    assert len(corrections) == CORRECTION_COUNT

    # 每个胶片的“当前最新版”代表池：24000 条 v2 + 72000 条未改判 v1 = 96000
    latest_pool = corrections + [r for r in base if r.film_id not in corrected_fids]
    assert len(latest_pool) == UNIQUE_FILMS

    corrected_base = [r for r in base if r.film_id in corrected_fids]
    duplicates = rng.choices(latest_pool, k=DUPLICATE_COUNT)       # 同版本重传
    stale_replays = rng.choices(corrected_base, k=STALE_COUNT)     # v1 老版本

    phase1 = base[:]
    phase2 = corrections[:]
    phase3 = list(duplicates) + list(stale_replays)
    rng.shuffle(phase1)
    rng.shuffle(phase2)
    rng.shuffle(phase3)
    records = phase1 + phase2 + phase3
    assert len(records) == SCALE_TOTAL == 180_000
    return records


def shuffled_batches(
    records: list[ReadingRecord],
    seed: int = 99173,
    min_batch: int = 256,
    max_batch: int = 4096,
) -> Iterator[list[ReadingRecord]]:
    """把全量流水整体乱序后切成大小随机的分批（模拟乱序分批处理）。"""
    rng = random.Random(seed)
    shuffled = records[:]
    rng.shuffle(shuffled)
    i = 0
    while i < len(shuffled):
        size = rng.randint(min_batch, max_batch)
        yield shuffled[i:i + size]
        i += size
