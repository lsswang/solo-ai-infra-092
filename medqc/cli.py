"""命令行入口：python -m medqc {accept|bench|demo}"""
from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "accept"
    if cmd == "accept":
        from medqc.checks import run_all
        return run_all()
    if cmd == "bench":
        from medqc.bench import main as bench_main
        return bench_main()
    if cmd == "demo":
        from medqc.demo import main as demo_main
        return demo_main()
    print(f"未知子命令: {cmd}（可选 accept / bench / demo）", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
