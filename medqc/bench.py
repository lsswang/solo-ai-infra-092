"""18 万条混带流水规模基准：全量耗时、单条改判刷新时延、进程峰值内存。

内存测量同时给出两个口径：
- ``sampled_peak_rss_mb``：运行期间后台采样 /proc/self/status 的 VmRSS 最大值，
  反映本基准进程自身真实驻留峰值（不受父进程 fork 继承的 hiwater 影响），
  128MB 硬闸门以此为准；
- ``kernel_ru_maxrss_mb``：getrusage(RUSAGE_SELF) 内核高水位，独立直接运行时
  与采样值一致；若本进程是从一个重型父进程 subprocess 拉起，该值可能含
  fork 时刻继承的父进程高水位，仅作参考。

另对路线 B（按院区局部重扫）做同等单改判刷新计时，量化两条路线的取舍。
输出一行 ``@@MEDQC_BENCH@@ {json}`` 供验收编排器解析。
"""
from __future__ import annotations

import gc
import json
import resource
import sys
import threading
import time
from statistics import median

from .engine import ConsistencyEngine
from .model import ReadingRecord
from .route_b import RescanConsistencyService
from .scenarios import SCALE_SEED, UNIQUE_FILMS, build_scale_records

MARKER = "@@MEDQC_BENCH@@"

# 硬指标闸门
GATE_FULL_MS = 2500.0
GATE_CHANGE_MS = 2.0
GATE_RSS_MB = 128.0


class RssSampler:
    """后台线程每 interval 秒采样一次当前 VmRSS（kB），取峰值。"""

    def __init__(self, interval_s: float = 0.001):
        self.interval_s = interval_s
        self.peak_kb = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def read_rss_kb() -> int:
        try:
            with open("/proc/self/status", "r", encoding="ascii") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1])
        except OSError:
            return 0
        return 0

    def _loop(self) -> None:
        while not self._stop.is_set():
            kb = self.read_rss_kb()
            if kb > self.peak_kb:
                self.peak_kb = kb
            self._stop.wait(self.interval_s)

    def start(self) -> "RssSampler":
        self.peak_kb = self.read_rss_kb()
        self._thread = threading.Thread(target=self._loop, name="rss-sampler", daemon=True)
        self._thread.start()
        return self

    def stop_mb(self) -> float:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self.peak_kb = max(self.peak_kb, self.read_rss_kb())
        return self.peak_kb / 1024.0


def _percentile_ns(sorted_values: list[int], p: float) -> int:
    if not sorted_values:
        return 0
    idx = min(len(sorted_values) - 1,
              int(round(p / 100.0 * (len(sorted_values) - 1))))
    return sorted_values[idx]


def _latency_stats(latencies_ns: list[int]) -> dict[str, float]:
    ordered = sorted(latencies_ns)
    return {
        "samples": len(latencies_ns),
        "min_ms": round(ordered[0] / 1e6, 4),
        "median_ms": round(median(latencies_ns) / 1e6, 4),
        "p95_ms": round(_percentile_ns(ordered, 95) / 1e6, 4),
        "p99_ms": round(_percentile_ns(ordered, 99) / 1e6, 4),
        "max_ms": round(ordered[-1] / 1e6, 4),
    }


def run_bench(change_count: int = 2000, seed: int = SCALE_SEED) -> dict:
    sampler = RssSampler().start()

    # 1) 构造 18 万条混带流水（含重传/改判/老版本），路线 A 全量算完
    t0 = time.perf_counter_ns()
    records = build_scale_records(seed)
    t_built = time.perf_counter_ns()

    engine = ConsistencyEngine()
    stats = engine.ingest_many(records)
    views = engine.all_campus_views()  # 按需化简全部院区精确分数
    t_done = time.perf_counter_ns()

    build_ms = (t_built - t0) / 1e6
    ingest_ms = (t_done - t_built) / 1e6
    full_ms = (t_done - t0) / 1e6

    # 2) 路线 A 单条改判刷新：O(1) 差量摄入 + 院区视图精确化简
    gc.disable()
    for i in range(200):  # 预热
        fid = 1 + (i % UNIQUE_FILMS)
        st = engine.films[fid]
        rec = ReadingRecord(fid, st.version + 1, st.campus, st.stratum,
                            1 - st.code_a, st.code_b)
        engine.ingest(rec)
        engine.campus_view(st.campus)

    lat_a: list[int] = []
    for i in range(change_count):
        fid = 1 + (i % UNIQUE_FILMS)
        st = engine.films[fid]
        rec = ReadingRecord(fid, st.version + 1, st.campus, st.stratum,
                            1 - st.code_a, st.code_b)
        t_start = time.perf_counter_ns()
        engine.ingest(rec)
        engine.campus_view(st.campus)
        lat_a.append(time.perf_counter_ns() - t_start)
    gc.enable()
    change_a = _latency_stats(lat_a)

    # 3) 路线 B 对照：同样 18 万条载入（只存最新码），单条改判后该院区局部重扫
    route_b = RescanConsistencyService()
    rb_stats = route_b.ingest_many(records)

    gc.disable()
    rb_change_n = min(300, change_count)
    for i in range(50):  # 预热
        fid = 1 + (i % UNIQUE_FILMS)
        # 找该 fid 在路线 B 中的状态
        st = None
        for bucket in route_b.campus_films.values():
            if fid in bucket:
                st = bucket[fid]
                break
        assert st is not None
        rec = ReadingRecord(fid, st.version + 1, st.campus, st.stratum,
                           1 - st.code_a, st.code_b)
        route_b.ingest(rec)
        route_b.campus_view(st.campus)

    lat_b: list[int] = []
    for i in range(rb_change_n):
        fid = 1 + (i % UNIQUE_FILMS)
        st = None
        for bucket in route_b.campus_films.values():
            if fid in bucket:
                st = bucket[fid]
                break
        assert st is not None
        rec = ReadingRecord(fid, st.version + 1, st.campus, st.stratum,
                           1 - st.code_a, st.code_b)
        t_start = time.perf_counter_ns()
        route_b.ingest(rec)
        route_b.campus_view(st.campus)  # 该院区 ~1.6 万片局部重扫
        lat_b.append(time.perf_counter_ns() - t_start)
    gc.enable()
    change_b = _latency_stats(lat_b)

    sampled_rss_mb = sampler.stop_mb()
    kernel_rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0

    campus_scores = {
        camp: (None if v.score is None else f"{v.score.numerator}/{v.score.denominator}")
        for camp, v in sorted(views.items())
    }

    result = {
        "seed": seed,
        "records_total": len(records),
        "ingest_stats": stats.as_dict(),
        "route_b_stats": rb_stats.as_dict(),
        "campus_count": len(views),
        "campus_scores": campus_scores,
        "timing_ms": {
            "build_records": round(build_ms, 3),
            "ingest_and_finalize": round(ingest_ms, 3),
            "full_pipeline": round(full_ms, 3),
        },
        "single_change_route_a_incremental": change_a,
        "single_change_route_b_rescan": change_b,
        "peak_rss_mb": round(sampled_rss_mb, 2),
        "kernel_ru_maxrss_mb": round(kernel_rss_mb, 2),
        "rss_measurement": "VmRSS sampled peak (/proc/self/status)",
        "gates": {
            "full_within_2500ms": full_ms <= GATE_FULL_MS,
            "change_p99_within_2ms": change_a["p99_ms"] <= GATE_CHANGE_MS,
            "change_max_within_2ms": change_a["max_ms"] <= GATE_CHANGE_MS,
            "rss_within_128mb": sampled_rss_mb <= GATE_RSS_MB,
        },
    }
    result["pass"] = all(result["gates"].values())
    return result


def main() -> int:
    result = run_bench()
    ga = result["single_change_route_a_incremental"]
    gb = result["single_change_route_b_rescan"]
    print("=" * 78)
    print("十八万条混带阅片流规模基准（路线 A：整数交叉累加器 / 路线 B：院区局部重扫）")
    print("=" * 78)
    print(f"流水总量            : {result['records_total']} 条")
    print(f"路线A 采纳/重传/老版本: {result['ingest_stats']}")
    print(f"路线B 采纳/重传/老版本: {result['route_b_stats']}")
    print(f"全量构建+算完耗时   : {result['timing_ms']['full_pipeline']} ms "
          f"(生成 {result['timing_ms']['build_records']} + "
          f"摄入化简 {result['timing_ms']['ingest_and_finalize']})  "
          f"闸门 ≤ {GATE_FULL_MS}ms -> "
          f"{'PASS' if result['gates']['full_within_2500ms'] else 'FAIL'}")
    print(f"路线A 单改判刷新    : min {ga['min_ms']:.4f} / 中位 {ga['median_ms']:.4f} / "
          f"p99 {ga['p99_ms']:.4f} / max {ga['max_ms']:.4f} ms  "
          f"闸门 ≤ {GATE_CHANGE_MS}ms -> "
          f"{'PASS' if result['gates']['change_max_within_2ms'] else 'FAIL'}")
    print(f"路线B 单改判+院区重扫: 中位 {gb['median_ms']:.4f} / p99 {gb['p99_ms']:.4f} / "
          f"max {gb['max_ms']:.4f} ms（对照路线 A 的差量 O(1)）")
    print(f"进程峰值 RSS(采样)  : {result['peak_rss_mb']:.2f} MB  "
          f"闸门 < {GATE_RSS_MB}MB -> "
          f"{'PASS' if result['gates']['rss_within_128mb'] else 'FAIL'}"
          f"；内核 ru_maxrss 参考 {result['kernel_ru_maxrss_mb']:.2f} MB")
    print("院区精确综合分      :")
    for camp, score in result["campus_scores"].items():
        print(f"  {camp}: {score}")
    print(MARKER + json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
