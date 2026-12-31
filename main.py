if __name__ == "__main__":
    from cherish_code.cli import main as launch

    raise SystemExit(launch())


import asyncio

from pydantic_ai import Agent
from pydantic_ai.messages import PartDeltaEvent, PartStartEvent, TextPart, TextPartDelta
from pydantic_ai.usage import UsageLimits
from pydantic_graph import End

import compact
import images
import mcp_servers
import permissions
import plan_mode
import session
import skills
import subagents
from agent import MODEL_NAME, agent, api_call_log
from agent.reminders import build_job_notifications
from background_jobs import JobRegistry
from file_history import FileHistory
from memory import background, recall, store
from mentions import (
    build_mention_messages,
    extract_at_mentions,
    replace_image_mentions,
)
from tasks_store import TasksStore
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
    返回 'pass'：不是命令，交给 Agent；
    返回 'continue'：命令已处理，进入下一轮；
    返回 'break'：命令要求退出程序。
    """
    if not user_input.startswith("/"):
        return "pass"
    cmd_name, _, args = user_input[1:].partition(" ")
    command = COMMANDS.get(cmd_name)
    if command is None:
        console.print(f"未知命令：/{cmd_name}，输入 /help 查看可用命令\n")
        return "continue"
    # 声明接收参数的命令（如 /compact），把命令名后面的整段文本传给它
    if command.takes_args:
        result = command.handler(state, args.strip())
    else:
        result = command.handler(state)
    # 个别命令（如 /resume）要弹交互式列表，是异步的，需要 await
    if asyncio.iscoroutine(result):
        result = await result
    return "continue" if result else "break"


def apply_result(state, result):
    """
    跑完一轮 Agent 后，把结果同步到 SessionState。
    """
    state.history += result.new_messages()
    usage = result.usage
    state.input_tokens += usage.input_tokens
    state.output_tokens += usage.output_tokens
    state.last_api_calls = list(api_call_log)
    # 把本轮新增的消息追加到会话文件
    session.append_messages(state.session_id, result.new_messages())


def inject_at_mentions(user_input, state, first_image_index):
    """
    解析 @path：文本文件作为 read_file 调用写入历史，图片路径换成占位符。
    返回换好图片占位符的用户输入和图片附件。
    """
    paths = extract_at_mentions(user_input)
    if not paths:
        return user_input, []
    mention_messages, attachments, image_paths = build_mention_messages(
        paths, state.read_file_state
    )
    user_input = replace_image_mentions(user_input, image_paths, first_image_index)
    if not mention_messages:
        return user_input, attachments
    # 塞进历史：模型下一轮就能看到这些「读文件」记录，以为是自己读的
    state.history += mention_messages
    # 持久化，/resume 恢复会话时能连同引用进来的文件内容一起还原
    session.append_messages(state.session_id, mention_messages)
    # 终端里也回显一下注入了哪些文件，让用户看到 @ 引用确实生效了
    for msg in mention_messages:
        for part in msg.parts:
            print_part(part)
    return user_input, attachments


async def text_chunks(stream):
    """只消费一次文本事件，避免把重试钩子预读的首段再输出一遍。"""
    async for event in stream:
        if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
            yield event.part.content
        elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
            yield event.delta.content_delta


async def run_agent_loop(user_input, state, attachments=None, *, preview_line=None):
    """逐节点推进 Agent，模型生成正文时就显示，工具参数收齐后再展示。"""
    api_call_log.clear()
    # 用 [Image #N] 的位置组装有序的文本和图片内容块
    if attachments:
        user_input = images.build_user_content(user_input, attachments)

    # deps 注入工具层，工具内通过 ctx.deps.* 访问本会话的各项状态
    deps = state.agent_deps()
    try:
        async with agent.iter(
            user_input, message_history=state.history, deps=deps,
            toolsets=mcp_servers.active_toolsets(),
            # 不设请求上限：不传的话，pydantic-ai 默认一轮对话最多只能发 50 次请求
            usage_limits=UsageLimits(request_limit=None),
        ) as run:
            # 运行期间挂在 state 上，/btw 从这里取主对话此刻的快照
            state.live_run = run
            node = run.next_node

            # 逐个节点推进 Agent 循环，直到这一轮对话结束
            while not isinstance(node, End):
                printed_text = False
                if Agent.is_model_request_node(node):
                    async with node.stream(run.ctx) as stream:
                        printed_text = await print_text_stream(text_chunks(stream), preview_line)

                # run.next 复用流结束后的完整响应，保留工具调用和会话记录。
                node = await run.next(node)

                if Agent.is_call_tools_node(node):
                    for part in node.model_response.parts:
                        if printed_text and part.part_kind == "text":
                            continue
                        print_part(part)

                elif Agent.is_model_request_node(node):
                    for part in node.request.parts:
                        if part.part_kind == "tool-return":
                            print_part(part)
    finally:
        # 跑完或被打断都要清掉
        state.live_run = None

    # 跑完才写回 state.history
    apply_result(state, run.result)
    # 把本轮结果交回给调用方，后台记忆提炼要用本轮新增的消息判断该不该跑
    return run.result


async def main():
    session_id = session.new_session_id()
    # 启动时建好记忆目录，system prompt 里承诺过「目录已存在」，模型就不必浪费回合去确认
    store.ensure_memory_dir()
    plan_mode.ensure_plans_dir()
    # 本会话的 TasksStore 落盘在 ~/.cherish-code/tasks/<session_id>/，会话级隔离
    tasks_store = TasksStore(session_id=session_id)
    state = SessionState(
        model_name=MODEL_NAME,
        session_id=session_id,
        tasks_store=tasks_store,
        file_history=FileHistory(session_id=session_id),
        job_registry=JobRegistry(session_id=session_id),
    )
    print_welcome_banner("Cherish Code")

    # 加载工作目录 .cherish-code/agents/ 下的自定义 agent 定义
    custom_agents = subagents.load_agent_types()
    if custom_agents:
        names = "、".join(a.name for a in custom_agents)
        console.print(f"[dim]已加载 {len(custom_agents)} 个自定义 agent：{names}[/]\n")

    # 启动时只发现 skill 的名称和描述，完整指令等任务真正匹配后再读取
    available_skills = skills.discover_skills()
    if available_skills:
        names = "、".join(skill.name for skill in available_skills)
        console.print(f"[dim]发现 {len(available_skills)} 个 skill：{names}[/]\n")

    # 转圈提示连接进度，否则冷启动拉包时用户会以为卡死了
    with console.status("正在连接 MCP server..."):
        mcp_summary = await mcp_servers.startup()
    if mcp_summary:
        console.print(mcp_summary + "\n")

    # 常驻输入区：输入框整个会话期间不消失。task 面板通过 state.tasks_store 拉数据，所以 /new、/resume 换会话时不需要重新接线
    repl = Repl(state)

    async def on_submit(user_input, attachments):
        # 每次回车提交一行输入，都走这里；attachments 是这轮粘贴进来的图片
        # 先处理 / 开头的命令
        action = await handle_command(user_input, state)
        if action == "break":
            # 命令要求退出，结束常驻输入区
            repl.exit()
            return
        if action == "continue":
            return

        # 发请求前检查上下文水位，越过阈值就先自动压缩再继续
        await compact.auto_compact_if_needed(state)

        # 建检查点：此刻 @ 引用和记忆召回还没注入，len(history) 就是干净的回退下标
        state.file_history.make_checkpoint(len(state.history), user_input)

        # 文本文件塞进历史，图片 @path 原地换成图片占位符
        agent_input, mentioned_images = inject_at_mentions(
            user_input, state, len(attachments) + 1
        )
        attachments = attachments + mentioned_images

        # 核心 Agent 循环：开请求时显示 working...，结束 / 被打断后由 Repl 统一隐藏；中途按 ESC / Ctrl+C 会打断
        repl.start_working()
        # 召回相关记忆塞进历史，模型带着过去积累的经验处理本轮输入
        await recall.inject_memories(user_input, state)
        result = await run_agent_loop(agent_input, state, attachments, preview_line=repl.preview_line)
        # 本轮结束后由后台提炼记忆，并顺带检查是否到了该定期合并的时候
        background.schedule(state, result.new_messages())

    async def on_system(text, attachments=None):
        # 系统触发的对话轮（后台 job 完成通知）：跳过检查点、@ 解析和记忆召回，直接跑 Agent
        await compact.auto_compact_if_needed(state)
        repl.start_working()
        result = await run_agent_loop(text, state, preview_line=repl.preview_line)
        background.schedule(state, result.new_messages())

    async def watch_jobs():
        # 空闲唤醒：REPL 闲着时 job 完成或 monitor 出了新事件，就把通知作为一轮系统输入提交，模型自己开口汇报
        try:
            while True:
                await asyncio.sleep(1)
                if not repl.is_idle:
                    continue
                text = build_job_notifications(state.job_registry)
                if text:
                    repl.submit_system(text)
        except asyncio.CancelledError:
            pass

    async def watch_approvals():
        # sub agent 冒泡上来的审批请求：主界面空闲时弹出审批 picker，答复回填给挂起等待的 sub agent
        try:
            while True:
                await asyncio.sleep(0.5)
                if not repl.is_idle:
                    continue
                req = subagents.pop_pending_approval()
                if req is None:
                    continue
                choice = await permissions.prompt_approval(
                    req.tool_name, req.args,
                    requester=f"sub agent「{req.job.description}」（job {req.job.id}）请求：",
                )
                if not req.future.done():
                    req.future.set_result(choice)
        except asyncio.CancelledError:
            pass

    job_watcher = asyncio.ensure_future(watch_jobs())
    approval_watcher = asyncio.ensure_future(watch_approvals())
    try:
        await repl.run(on_submit, on_system)
    finally:
        job_watcher.cancel()
        approval_watcher.cancel()

    # 退出前给后台记忆任务留收尾时间，提炼写到一半被杀会留下半截记忆
    await background.drain()
    # 后台 job 是真进程，不等待、直接终止，不让它们活过本次会话
    killed = state.job_registry.shutdown()
    if killed:
        console.print(f"[dim]退出时终止了 {killed} 个还在运行的后台 job[/]")
    await mcp_servers.shutdown()
