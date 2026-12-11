#!/usr/bin/env python3
"""规模基准入口：python3 bench_scale.py [change_count]"""
import sys

from medqc.bench import main

if __name__ == "__main__":
    if len(sys.argv) > 1:
        # 允许自定义改判采样次数（仅影响采样量，闸门不变）
        from medqc.bench import run_bench
        import json
        result = run_bench(change_count=int(sys.argv[1]))
        from medqc.bench import MARKER
        print(MARKER + json.dumps(result, ensure_ascii=False, sort_keys=True))
        raise SystemExit(0 if result["pass"] else 1)
    raise SystemExit(main())
