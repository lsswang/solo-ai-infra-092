#!/usr/bin/env python3
"""一体化验收入口：python3 run_acceptance.py

依次跑通：
  第一组 指标稳健性证明（Kappa 失真 / 十倍扩量 / 标签对调 / 全一致满分 / 缺层拒评 / 精确对齐）
  第二组 派单台全流程（翻红线 / 老版本对照 / 校准锁 / 席位满 / 邻院派单 / 工单防篡改）
  第三组 18 万条规模与性能内存硬指标（含 bench_scale 子进程闸门）
全部通过退出码 0，否则 1。
"""
from medqc.checks import run_all

if __name__ == "__main__":
    raise SystemExit(run_all())
