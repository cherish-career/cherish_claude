"""Cherish Code 启动入口。"""

import argparse
import asyncio
import sys

from .config import MODEL_NAME, REVIEW_MODEL, ConfigurationError


def main() -> int:
    parser = argparse.ArgumentParser(prog="cherish", description="Cherish Code · 千问终端编程助手")
    parser.add_argument("--check", action="store_true", help="检查本地配置与依赖，不发送模型请求")
    args = parser.parse_args()
    try:
        from .main import main as run

        if args.check:
            print(f"Cherish Code · 已加载千问密钥 · 主模型 {MODEL_NAME} · 审查模型 {REVIEW_MODEL}")
            return 0
        asyncio.run(run())
    except ConfigurationError as error:
        print(f"Cherish Code · {error}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        pass
    return 0
