"""Run one feature check, the offline suite, or the opt-in live smoke tests."""

import argparse
import os
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="按 ACCEPTANCE.md 的 01 到 22 逐项验收，默认全部离线")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("feature", nargs="?", type=int, choices=range(1, 23), help="功能编号")
    group.add_argument("--live", action="store_true", help="使用真实千问，会消耗 API 额度")
    args = parser.parse_args()
    cmd = [sys.executable, "-m", "pytest", "-v", "--tb=short"]
    env = {**os.environ, "CHERISH_LIVE": "1" if args.live else "0"}
    if args.live:
        print("真实千问联调 · 临时工作区 · 会产生 API 用量", flush=True)
        cmd.extend(["tests/test_live.py", "-s"])
    elif args.feature:
        cmd.extend(["tests/test_features.py", "-k", f"test_{args.feature:02d}_"])
    else:
        cmd.extend(["tests/test_features.py", "tests/test_terminal.py"])
    return subprocess.run(cmd, cwd=Path(__file__).resolve().parent, env=env, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
