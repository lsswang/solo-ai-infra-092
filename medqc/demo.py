"""命令行演示：用最小场景讲清“高一致反低分”与分层纠偏的对照。"""
from __future__ import annotations

from fractions import Fraction

from .engine import ConsistencyEngine
from .metrics import CrossCounts, agreement_fraction, kappa_fraction, pooled_fraction
from .model import STRATUM_CENSUS, STRATUM_SPECIALTY
from .scenarios import (
    CANONICAL_SKEW_CELLS,
    MIX_CAMPUS,
    SPECIALTY_COLLAPSE_CELLS,
    mix_dataset_records,
)


def main() -> int:
    skew = CrossCounts.from_tuple(CANONICAL_SKEW_CELLS)
    po = agreement_fraction(skew)
    k = kappa_fraction(skew)
    print("【高度偏斜常规筛查】N=100000，正常片 98.33%，双盲一致率 98.65%")
    print(f"  原始一致率（新服务分层指标）= {po} = {float(po) * 100:.2f} 分")
    print(f"  旧常规纠偏 Kappa           = {k} = {float(k) * 100:.2f} 分  <- 三十分出头的怪象")

    records = mix_dataset_records()
    engine = ConsistencyEngine()
    stats = engine.ingest_many(records)
    view = engine.campus_view(MIX_CAMPUS)
    pooled = pooled_fraction({
        STRATUM_CENSUS: CrossCounts.from_tuple(CANONICAL_SKEW_CELLS),
        STRATUM_SPECIALTY: CrossCounts.from_tuple(SPECIALTY_COLLAPSE_CELLS),
    })
    print("\n【双层院区：普查大科室 10 万 + 疑难专科 1000】")
    print(f"  合池微权一致度（旧整表评估）= {pooled} = {float(pooled) * 100:.2f} 分"
          f"  <- 疑难滑坡被掩盖")
    for sv in view.strata:
        print(f"  分层 {sv.stratum}: {sv.agree}/{sv.total} = {sv.score}"
              f" = {float(sv.score) * 100:.2f} 分")
    print(f"  新服务分层等权综合一致度     = {view.score} = {float(view.score) * 100:.2f} 分"
          f"  <- 准确暴露疑难层，跌破 85 红线")
    print(f"  摄入计数: {stats.as_dict()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
