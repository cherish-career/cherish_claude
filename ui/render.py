"""
共享的终端渲染原语，供主循环、commands、permissions 和 hooks 复用。
抽到这里是为了打破 commands 与 permissions/hooks 的循环依赖，调用方就能在文件顶部直接 import。
"""

import re
from collections.abc import AsyncIterable, Callable

from rich.console import Console
from rich.padding import Padding
from rich.panel import Panel
from rich.text import Text

# 共享的 Console 实例，跨平台自动处理 ANSI 颜色（Windows 老终端也能正常显示）。
# highlight=False 关闭 Rich 自带的数字/字符串自动高亮，只让我们手动加的 markup 生效。
console = Console(highlight=False)


async def print_text_stream(
    chunks: AsyncIterable[str],
    preview_line: Callable[[str], None] | None = None,
) -> bool:
    """正文首次到达时显示标题。常驻输入框会重绘当前行，只有完整行才写入滚动区。"""
    printed = False
    pending = ""
    try:
        async for chunk in chunks:
            # StdoutProxy(raw=True) 会透传终端控制符。正文只保留换行和制表符。
            chunk = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", chunk)
            if not chunk:
                continue
            if not printed:
                console.print("[green]● assistant[/]")
                printed = True
            if preview_line is None:
                print(chunk, end="", flush=True)
                continue

            pending += chunk
            if "\n" in chunk:
                lines, pending = pending.rsplit("\n", 1)
                print(lines, flush=True)
            preview_line(pending)
    finally:
        if printed:
            if preview_line is not None:
                preview_line("")
            # 正常结束和中途打断都保留最后一行，后续提示另起一行。
            print(pending, flush=True)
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


def print_system_text(text: str) -> None:
    """
    以统一的 dim 样式回显一段系统注入的文本（reminder / job 通知）。
    """
    console.print("[dim]◇ system[/]")
    # 系统通知按纯文本渲染
    console.print(Padding(Text(text[:200], style="dim"), (0, 0, 0, 2)))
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
    )
    console.print(Panel(body, border_style="bright_blue", padding=(0, 1), width=48))
    console.print()
