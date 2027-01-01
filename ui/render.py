"""
共享终端输出。模型正文按增量即时写出，工具步骤和提示交给 Rich 排版。
这里不导入 agent 或 commands，避免与 hooks 和命令模块循环依赖。
"""
from collections.abc import AsyncIterable, Callable

from rich.console import Console
from rich.padding import Padding
from rich.panel import Panel
from rich.text import Text


# 共享的 Console 实例，跨平台自动处理 ANSI 颜色（Windows 老终端也能正常显示）。
# highlight=False 关闭 Rich 自带的数字/字符串自动高亮，只让我们手动加的 markup 生效。
console = Console(highlight=False)


async def print_text_stream(
    chunks: AsyncIterable[str], show_partial: Callable[[str], None] | None = None
) -> bool:
    """逐段展示。有常驻输入框时，未换行的文字暂时显示在输入框上方。"""
    printed = False
    pending = ""
    try:
        async for chunk in chunks:
            if not chunk:
                continue
            if not printed:
                console.print("[green]● assistant[/]")
                printed = True
            if show_partial is None:
                print(chunk, end="", flush=True)
                continue
            # patch_stdout 只写完整行，否则界面重绘会覆盖未换行的文字。
            complete, newline, pending = (pending + chunk).rpartition("\n")
            if newline:
                print(complete, flush=True)
            show_partial(pending)
    finally:
        if show_partial is not None:
            show_partial("")
            if pending:
                print(pending, flush=True)
        elif printed:
            print()
    return printed


def print_step(label: str, content: str = "") -> None:
    """
    打印一个中间过程 block：标签独占一行，内容用 Padding 左缩进 2 格
    （这样自动折行的续行也能保持缩进），末尾留一个空行。
    """
    console.print(label)
    if content:
        console.print(Padding(content, (0, 0, 0, 2)))
    console.print()


def print_welcome_banner(title: str) -> None:
    """
    打印启动欢迎横幅：标题装在带色彩的 rich.Panel 里，附 /help 提示。
    """
    body = Text.assemble(
        ("✻ ", "bright_magenta"),
        (f"欢迎使用 {title}\n\n", "bold"),
        ("  /help ", "cyan"),
        ("查看可用命令", "dim"),
        ("    /resume ", "cyan"),
        ("恢复历史会话\n", "dim"),
        ("  @ ", "cyan"),
        ("引用文件，↑↓ 选择，回车补全", "dim"),
    )
    console.print(Panel(body, border_style="bright_blue", padding=(0, 1), width=48))
    console.print()
