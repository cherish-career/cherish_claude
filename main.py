import asyncio
from dataclasses import replace
from inspect import isawaitable

from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelRequest, PartDeltaEvent, PartStartEvent, TextPart, TextPartDelta, UserPromptPart
from pydantic_ai.usage import UsageLimits
from pydantic_graph import End

import compact
import images
import mcp_servers
import permissions
import session
import skills
import subagents
from agent import AgentDeps, MODEL_NAME, ReadFileState, agent, api_call_log
from agent.reminders import build_job_notifications
from memory import background, recall, store
from mentions import build_mention_messages, extract_at_mentions, image_spans
from ui.commands import (
    COMMANDS,
    SessionState,
    console,
    print_part,
    print_welcome_banner,
)
from ui.input_ui import Repl
from ui.render import print_text_stream


async def handle_command(user_input, state):
    """
    处理以 / 开头的命令。
    返回 'pass'：不是命令，主循环继续往下走交给 Agent；
    返回 'continue'：命令已处理，主循环跳到下一轮；
    返回 'break'：命令要求退出主循环。
    """
    if not user_input.startswith("/"):
        return "pass"
    parts = user_input[1:].split(maxsplit=1)
    cmd_name = parts[0] if parts else "help"
    command = COMMANDS.get(cmd_name)
    if command is None:
        console.print(f"未知命令：/{cmd_name}，输入 /help 查看可用命令\n", markup=False)
        return "continue"
    args = parts[1].strip() if len(parts) > 1 else ""
    previous_jobs = getattr(state, "job_registry", None)
    result = command.handler(state, args) if command.takes_args else command.handler(state)
    if isawaitable(result):  # /resume 等待用户选择，/compact 和 /dream 等待模型完成。
        result = await result
    if cmd_name in {"new", "resume"} and previous_jobs is not None and previous_jobs is not state.job_registry:
        await previous_jobs.drain()
    return "continue" if result else "break"


def apply_result(state, result, injected):
    """
    跑完一轮 Agent 后，把结果同步到 SessionState。
    """
    # SDK 会合并历史中相邻的请求（例如提问和提醒），不能按旧长度切 all_messages()。
    # @ 引用在启动 Agent 前就准备好了，需与 SDK 新增消息一起保存。项目指令下次重新生成。
    new_messages = [
        replace(msg, instructions=None) if isinstance(msg, ModelRequest) and msg.instructions else msg
        for msg in [*injected, *result.new_messages()]
    ]
    state.history.extend(new_messages)
    state.surfaced_memories.update(recall.surfaced_in(new_messages))
    usage = result.usage
    state.input_tokens += usage.input_tokens
    state.output_tokens += usage.output_tokens
    state.last_api_calls = list(api_call_log)

    try:
        session.append_messages(state.session_id, new_messages)
    except (OSError, ValueError) as exc:
        console.print(
            f"会话保存失败（{type(exc).__name__}），本轮对话仅保留在内存中。",
            style="bold yellow",
        )
    return new_messages


async def text_chunks(stream):
    """只消费事件。启用错误钩子后，框架预读的第一段也会出现在开始事件里。"""
    async for event in stream:
        if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
            yield event.part.content
        elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
            yield event.delta.content_delta


async def inject_at_mentions(user_input, state, attachments=(), checkpoint_timestamp=None):
    """临时组装图文提问和文本工具消息，等整轮成功再一起写入历史。"""
    paths = extract_at_mentions(user_input)
    if not paths and not attachments:
        return []
    skipped = []
    image_files = {}
    messages = []
    if paths:
        messages = await asyncio.to_thread(
            build_mention_messages, paths, state.read_file_state, skipped=skipped, image_files=image_files,
        )
    for path in skipped:
        reason = "图片格式" if images.is_image(path) else "UTF-8 编码"
        console.print(f"未引用 @{path}，请确认文件路径、读取权限和{reason}。", style="yellow", markup=False)
    if not messages and not image_files and not attachments:
        return []
    for path, image in image_files.items():
        console.print(f"  @{path} {images.describe(image)}", style="magenta dim", markup=False)
    for message in messages:
        for part in message.parts:
            print_part(part)

    pasted_indices = []
    content = images.build_user_content(
        user_input, attachments, image_spans=image_spans(user_input, image_files),
        pasted_indices=pasted_indices,
    )
    metadata = None
    if attachments and checkpoint_timestamp is not None:
        # 回退只需要找回粘贴的图。@ 图片由回填的路径重新读取，避免重复保存图片字节。
        metadata = {"checkpoint_timestamp": checkpoint_timestamp, "pasted_image_indices": pasted_indices}
    question = ModelRequest(parts=[UserPromptPart(content)], metadata=metadata)
    return [question, *messages]


async def _run_nodes(
    user_input, state, show_partial, *, is_system=False, system_jobs=(),
    attachments=(), checkpoint_timestamp=None,
):
    """逐个推进 Agent 节点，在模型请求期间显示文本增量。"""
    api_call_log.clear()
    if is_system:
        # 把自动通知标成系统资料，跳过 @ 解析、记忆召回和用户授权判定。
        injected = [ModelRequest(parts=[UserPromptPart(user_input)], metadata={"is_meta": True})]
    else:
        injected = await inject_at_mentions(user_input, state, attachments, checkpoint_timestamp)
    # 引用时提问已放在工具消息前，传 None 让框架从已有的工具结果继续，避免重复提问。
    prompt = None if injected else user_input

    # 先选出相关记忆，交给 before_model_request 钩子放到提问和 @ 引用之后。
    deps: AgentDeps = state.agent_deps()
    if not is_system:
        deps.pending_memories = await recall.inject_memories(user_input, state)
    deps.job_notifications = {update.id: update for update in system_jobs}
    async with agent.iter(
        prompt, message_history=state.history + injected, deps=deps,
        toolsets=mcp_servers.active_toolsets(),
        # 不设请求上限：不传的话，pydantic-ai 默认一轮对话最多只能发 50 次请求
        usage_limits=UsageLimits(request_limit=None),
    ) as run:
        # /btw 可读取主任务已经产生、尚未提交给 SessionState.history 的消息。
        state.live_run = run
        node = run.next_node

        while not isinstance(node, End):
            printed_text = False
            if Agent.is_model_request_node(node):
                async with node.stream(run.ctx) as stream:
                    printed_text = await print_text_stream(text_chunks(stream), show_partial)

            # 流结束后，框架会复用请求结果。这里推进到下一个节点。
            ran_tools = Agent.is_call_tools_node(node)
            node = await run.next(node)

            if Agent.is_call_tools_node(node):
                for part in node.model_response.parts:
                    if printed_text and part.part_kind == "text":
                        continue  # 这段文字已经显示过，仍要显示工具调用。
                    print_part(part)

            elif ran_tools and Agent.is_model_request_node(node):
                for part in node.request.parts:
                    if part.part_kind == "tool-return":
                        print_part(part)

    state.cache_safe_params = deps.cache_safe_params
    return run.result, injected, deps.job_notifications


async def run_agent_loop(
    user_input, state, show_partial=None, *, is_system=False, system_jobs=(), attachments=(),
):
    """注入引用和记忆之前记下边界。即使之后中断，也能撤销已经写入的文件。"""
    # 压缩会重建历史，必须先压缩再记录本轮检查点，当前问题留给主模型。
    await compact.auto_compact_if_needed(state)
    checkpoint_timestamp = None
    if not is_system:
        try:
            state.file_history.make_checkpoint(len(state.history), user_input)
            if attachments:
                checkpoint_timestamp = state.file_history.checkpoints[-1].timestamp
        except (OSError, ValueError):
            console.print("无法保存本轮检查点，本轮无法单独回退。", style="yellow")
    try:
        result, injected, notifications = await _run_nodes(
            user_input, state, show_partial, is_system=is_system, system_jobs=system_jobs,
            attachments=attachments, checkpoint_timestamp=checkpoint_timestamp,
        )
    except (Exception, asyncio.CancelledError):
        # 失败轮次不会写入历史。下次要返回文件正文，不能让模型参考一条不存在的消息。
        state.read_file_state = ReadFileState()
        raise
    finally:
        state.live_run = None
    new_messages = apply_result(state, result, injected)
    # 只有整轮成功、消息进入会话历史后才确认。异常或取消会让未确认的任务留待下轮。
    for update in notifications.values():
        update.confirm_notification()
    console.print()
    return new_messages


def submit_job_notifications(registry, repl):
    """空闲时把新完成的任务和监控快照一起排队。输入框拒绝提交时下次仍可尝试。"""
    updates = registry.pending_updates(idle=True)
    text = build_job_notifications(updates)
    if text and repl.submit_system(text, jobs=tuple(updates)):
        # 排队成功仍可能被 Esc 取消。禁止重复自动唤醒，但保留补发资格。
        for update in updates:
            update.mark_attempted()


async def watch_jobs(state, repl):
    """审批和完成通知共用空闲入口。一次只让一个回调接管终端。"""
    while True:
        await asyncio.sleep(0.5)
        if not repl.is_idle:
            continue
        request = subagents.pop_pending_approval()
        if request is None:
            submit_job_notifications(state.job_registry, repl)
        elif state.job_registry.get(request.job.id) is request.job:
            repl.submit_approval(request)
        else:
            request.future.cancel()


def _confirm_project_stdio(name: str, command: str) -> bool:
    """工具审批发生在调用时，项目提供的本地程序则会在启动时运行。"""
    console.print(f"项目 .mcp.json 请求启动 MCP 服务 {name}，程序为 {command!r}。", markup=False)
    try:
        answer = console.input("请先核对该文件中的参数和环境变量。允许本次启动？[y/N] ", markup=False)
    except (EOFError, KeyboardInterrupt):
        return False
    return answer.strip().lower() in ("y", "yes")


async def main():
    try:
        store.ensure_memory_dir()
    except OSError:
        console.print("记忆目录不可用，本次启动跳过后台记忆提炼。", style="yellow")
        memory_enabled = False
    else:
        memory_enabled = True
    state = SessionState(model_name=MODEL_NAME)
    print_welcome_banner("Coding Agent")
    try:
        custom = subagents.load_agent_types()
    except (RuntimeError, OSError) as exc:
        console.print(f"自定义子 Agent 配置有误，仅使用内置类型。{exc}", style="yellow", markup=False)
    else:
        if custom:
            console.print("已加载自定义子 Agent：" + "、".join(t.name for t in custom), markup=False)
    available_skills = await asyncio.to_thread(skills.discover_skills)
    if available_skills:
        names = "、".join(item.name for item in available_skills)
        console.print(f"发现 {len(available_skills)} 个 skill：{names}", style="dim", markup=False)
    repl = Repl(state)

    async def on_submit(user_input, attachments=()):
        """每次按回车时由常驻输入框调用。命令在本地处理，普通输入交给 Agent。"""
        action = await handle_command(user_input, state)
        if action == "break":
            repl.exit()
        if action != "pass":
            return

        await run_turn(user_input, attachments=attachments)

    async def on_system(text, *, jobs=()):
        await run_turn(text, is_system=True, system_jobs=jobs)

    async def run_turn(text, *, is_system=False, system_jobs=(), attachments=()):
        repl.start_working()
        try:
            new_messages = await run_agent_loop(
                text, state, repl.show_partial, is_system=is_system, system_jobs=system_jobs,
                attachments=attachments,
            )
            if memory_enabled and not is_system and permissions.state.mode != permissions.PLAN:
                background.schedule(state, new_messages)
        except ModelHTTPError as e:
            # 服务端响应正文可能带有敏感信息，只显示状态码。
            console.print(f"\n✗ 模型请求失败（HTTP {e.status_code}）\n", style="bold red")

    progress = console.status("正在连接 MCP 服务…")

    def confirm_stdio(name, command):
        # 暂停动画，把终端交给启动确认提示。
        progress.stop()
        try:
            return _confirm_project_stdio(name, command)
        finally:
            progress.start()

    try:
        with progress:
            summary = await mcp_servers.startup(confirm_stdio=confirm_stdio)
        if summary:
            console.print(summary + "\n", markup=False)
        watcher = asyncio.create_task(watch_jobs(state, repl))
        try:
            await repl.run(on_submit, on_system)
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
    finally:
        try:
            killed = await asyncio.to_thread(state.job_registry.shutdown)
            if killed:
                console.print(f"退出时终止了 {killed} 个运行中的任务。", style="dim")
            await state.job_registry.drain()
        except OSError as exc:
            console.print(f"退出时清理后台任务失败：{exc}", style="yellow", markup=False)
        finally:
            try:
                await background.drain()
            finally:
                await mcp_servers.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, EOFError):
        pass
