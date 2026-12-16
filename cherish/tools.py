"""Small, typed tools. Policy.execute wraps every tool, including external ones."""

import json
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_ai import Tool
from pydantic_ai.messages import BinaryContent, ToolReturn

from .storage import atomic_write


class Question(BaseModel):
    question: str
    header: str = ""
    options: list[str] = Field(default_factory=list, max_length=8)
    multi_select: bool = False


def build_tools(app):
    def is_plan(path):
        return path == str(app.journal.plan) or path == "PLAN.md" and app.policy.mode == "plan"

    async def list_files(query: str = ""):
        """按路径片段查找工作区文件，最多 300 个。"""
        from itertools import islice

        return "\n".join(islice((s for s in app.ws.files() if query.lower() in s.lower()), 300))

    async def search_files(text: str, pattern: str = "*"):
        """在匹配 glob 的项目文本文件中做字面搜索，返回路径、行号和片段。"""
        from pathlib import Path

        found = []
        for name in app.ws.files():
            if not Path(name).match(pattern):
                continue
            try:
                data, _ = app.ws.load(app.ws.resolve(name))
                for n, line in enumerate(data.decode("utf-8-sig").splitlines(), 1):
                    if text in line:
                        found.append(f"{name}:{n} {line[:250]}")
                        if len(found) >= 60:
                            return "\n".join(found)
            except (OSError, ValueError):
                continue
        return "\n".join(found) or "无匹配"

    async def read_file(path: str, offset: int = 1, limit: int = 250):
        """读文本或图片。文本带行号，offset 从 1 开始。写现有文件前必须读取。"""
        if is_plan(path):
            return app.journal.plan.read_text(encoding="utf-8")
        result = app.ws.read(path, offset, limit)
        if isinstance(result, BinaryContent):
            return ToolReturn(return_value=f"已读取图片 {path}", content=[result])
        return result

    async def write_file(path: str, content: str):
        """新建或整体重写 UTF-8 文件。plan 模式下专用路径为 PLAN.md。"""
        if is_plan(path):
            atomic_write(app.journal.plan, content.encode())
            return "已保存计划 " + str(app.journal.plan)
        return app.ws.write(path, content)

    async def edit_file(path: str, old_string: str, new_string: str, replace_all: bool = False):
        """将唯一匹配的文本替换为新内容。不含行号。批量替换需显式 replace_all。"""
        if is_plan(path):
            before = await read_file(path)
            if (
                not old_string
                or not before.count(old_string)
                or before.count(old_string) > 1
                and not replace_all
            ):
                raise ValueError("请提供能唯一定位计划段落的文本")
            return await write_file(path, before.replace(old_string, new_string))
        return app.ws.write(path, new_string, old_string, replace_all)

    async def run_command(command: str, run_in_background: bool = False, timeout_seconds: int = 60):
        """在项目根目录执行系统命令。Windows 使用 PowerShell。长任务设 run_in_background。"""
        if run_in_background:
            return app.jobs.start("shell", lambda key: app.jobs.shell(command, key))
        return await app.jobs.shell(command, seconds=timeout_seconds)

    async def monitor(command: str):
        """持续监听命令非空输出，按行通知。请让命令自身先过滤无关输出。"""
        return app.jobs.start("monitor", lambda key: app.jobs.shell(command, key, True))

    async def job_output(job_id: str):
        """查询后台任务的日志尾部。"""
        return app.jobs.output(job_id)

    async def stop_job(job_id: str):
        """停止后台工作或监听器。"""
        await app.jobs.stop(job_id)
        return app.jobs.jobs[job_id].status

    async def ask_user_question(questions: list[Question]):
        """一次提出 1 到 4 个影响实现的关键问题，可选单选、多选或自由输入。"""
        if not 1 <= len(questions) <= 4:
            raise ValueError("请提供 1 到 4 个问题")
        answers = {}
        for q in questions:
            app.say(q.header + " · " + q.question)
            for i, v in enumerate(q.options, 1):
                app.say(f"  {i}. {v}")
            while True:
                raw = await app.ask(
                    ("选项编号，多个用逗号分隔" if q.multi_select else "选项编号")
                    + "或自定义回答，空行取消 > "
                )
                if not raw.strip():
                    return "用户取消，先停下等待指示"
                ids = [s.strip() for s in raw.replace("，", ",").split(",")]
                if not q.options or not all(x.isdecimal() for x in ids):
                    answers[q.question] = raw
                    break
                if (len(ids) == 1 or q.multi_select) and all(1 <= int(x) <= len(q.options) for x in ids):
                    answers[q.question] = [q.options[int(x) - 1] for x in ids]
                    break
        return json.dumps(answers, ensure_ascii=False)

    async def task_create(subject: str, description: str = ""):
        """为复杂任务建立一个独立步骤。"""
        key = str(max(map(int, app.journal.tasks), default=0) + 1)
        item = {"subject": subject, "description": description, "status": "pending"}
        app.journal.record("tasks", tasks={**app.journal.tasks, key: item})
        return "任务 #" + key

    async def task_update(
        task_id: str,
        status: Literal["pending", "in_progress", "completed", "deleted"],
        subject: str = "",
    ):
        """更新、完成或移除任务。"""
        tasks = dict(app.journal.tasks)
        item = tasks.pop(task_id)
        if status != "deleted":
            tasks[task_id] = {**item, "status": status, "subject": subject or item["subject"]}
        app.journal.record("tasks", tasks=tasks)
        return await task_list()

    async def task_get(task_id: str):
        """查看一个步骤的完整说明。"""
        return app.journal.tasks[task_id]

    async def task_list():
        """查看当前会话全部步骤和状态。"""
        return app.tasks()

    async def memory_read(name: str):
        """按索引名读取项目记忆正文。"""
        return app.memory.read(name)

    async def memory_write(name: str, title: str, body: str):
        """保存或更正用户明确要求记住的长期约定。name 为不含扩展名的短名。禁止秘密。"""
        return app.memory.write(name, title, app.requests.clean(body))

    async def memory_delete(name: str):
        """删除指定项目长期记忆。"""
        app.memory.path(name).unlink()
        return "已删除 " + name

    async def load_skill(name: str, resource: str = "SKILL.md"):
        """先加载选中技能正文，再按需读取技能目录下的相对路径资料。"""
        return app.catalog.load(name, resource)

    async def enter_plan_mode():
        """复杂改动需要先与用户确认方案时进入只读规划阶段。"""
        app.policy.change("plan")
        return "已进入 plan，先调查，再 write_file('PLAN.md', ...) 并 exit_plan_mode"

    async def exit_plan_mode():
        """把 PLAN.md 交给用户审阅，只有明确批准才退出规划。"""
        if app.policy.mode != "plan":
            return "当前没有开启 plan"
        plan = app.journal.plan
        if not plan.is_file() or not plan.read_text(encoding="utf-8").strip():
            return "请先写入 PLAN.md"
        body = plan.read_text(encoding="utf-8")
        app.say("待审批方案\n" + body)
        feedback = await app.ask("输入 y 批准并开始实施，或输入修改意见，空行暂停 > ")
        if feedback == "y" and body == plan.read_text(encoding="utf-8"):
            app.policy.change(app.policy.previous)
            return "方案获批，可以开始实施\n" + body
        return "未获批准，继续规划。" + (feedback or "暂停等待用户指示")

    async def run_agent(prompt: str, agent_type: str = "explore", description: str = ""):
        """派出空白上下文的只读后台助手，完成后自动收到报告。"""
        return app.spawn(prompt, agent_type, description)

    async def fork_agent(prompt: str):
        """复制当前会话到只读后台分支，完成后仅回传报告。"""
        return app.spawn(prompt, "fork")

    funcs = [
        read_file,
        write_file,
        edit_file,
        list_files,
        search_files,
        run_command,
        monitor,
        job_output,
        stop_job,
        ask_user_question,
        task_create,
        task_update,
        task_get,
        task_list,
        memory_read,
        memory_write,
        memory_delete,
        load_skill,
        enter_plan_mode,
        exit_plan_mode,
        run_agent,
        fork_agent,
    ]
    return [Tool(fn, sequential=True) for fn in funcs] + app.servers.tools
