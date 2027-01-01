# 跟着一次提问读懂 Coding Agent

这是一个在终端里工作的 Python 编程助手。你输入问题，模型选择直接回答，也可以调用工具读写文件、执行命令、主动提问或分步跟踪任务。Pydantic AI 负责把工具结果交回模型，直到得到答复。

## 首次运行

在 Windows 上安装 Python 3.13，进入项目根目录，在 PowerShell 运行下列命令。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\start.cmd
```

也可以直接双击 `start.cmd`，首次运行时缺少虚拟环境或依赖会自动安装。升级依赖时请重新执行上面的安装命令。安装需要联网。先配置当前用户的环境变量 `API_KEY`（DeepSeek）或 `DASHSCOPE_API_KEY`（千问），两者同时存在时优先使用 DeepSeek。不要将密钥放进源码。模型配置详见下方“环境和模型”。

本地提交前执行 `git config --local core.hooksPath .githooks` 可启用敏感信息检查。暂存区检查仅提示命中的路径，仍应人工核对变更。离线测试命令为 `.\.venv\Scripts\python.exe -m unittest discover -s tests`。

运行参数、执行预算和恢复步骤见[操作指南](docs/operations.md)。下文的请求数、消息行数、token 用量和耗时来自具体演练。模型、工具返回和自动提醒都会影响结果，调试时可以用 `/api-detail` 对照本次执行。指向 `.venv` 的 SDK 源码位置需要按项目锁定的版本在本机查看。

## 先找入口

从 [main.py](main.py) 底部的 `asyncio.run(main())` 开始。先读 `main()`，再跟着一次回车看 `on_submit()`。本次从 [Fork 代码带读](#fork-代码带读) 开始。前几节介绍了 [Plan 模式](#plan-模式代码带读)、[Skills](#skills-代码带读)、[图片输入](#图片输入代码带读)、[Monitor](#monitor-代码带读)、[子 Agent](#子-agent-代码带读)、[后台任务](#后台任务代码带读)、[MCP 工具调用](#mcp-工具调用代码带读)、[跨压缩回退](#跨压缩回退代码带读)、[上下文压缩](#上下文压缩代码带读)、[回退功能](#回退功能代码带读)、[长期记忆](#长期记忆代码带读)、[任务管理](#任务管理代码带读)、[主动提问](#主动提问代码带读)和[上下文注入](#上下文注入代码带读)。

```text
启动 → 准备项目记忆目录 → 创建 SessionState → 加载子 Agent 类型和技能 → 读取 MCP 配置 → Repl.run() 等待输入
    按 Shift+Tab → cycle_mode() 切换权限
    选中 @ 候选 → 回车补全路径，继续输入
    临时提问 → _on_enter() → _submit_side_question() → cmd_btw() → 只请求一次模型
    提交问题 → _on_enter() → _start_turn() → _process() → on_submit()
        ├─ / 开头 → handle_command() → 继续等待或退出
        └─ 普通问题 → run_agent_loop() → begin_turn() → 检查是否需要压缩 → make_checkpoint() → _run_nodes()
            ├─ inject_at_mentions() → @ 文本登记读取范围，@ 图片与剪贴板图片按位置放进提问
            ├─ recall.inject_memories() → 按本次问题挑选记忆，暂存到 AgentDeps
            ├─ mcp_servers.prepare() → 按需连接 → agent.iter(..., toolsets=mcp_servers.active_toolsets())
            ├─ 模型请求节点 → 加载项目指令、技能清单和记忆索引 → 注入记忆与提醒 → 发送请求 → 逐段显示正文
            ├─ 工具调用节点 → 权限检查 → 执行或拒绝 → 把结果交给模型
            │   ├─ enter_plan_mode → 记录原模式并进入规划，下一次请求获得计划文件路径
            │   ├─ exit_plan_mode → 读取计划 → 请用户审批 → 批准后恢复原模式
            │   ├─ load_skill → 根据名称读取技能正文 → 有需要时再用 read_file 打开参考文件
            │   ├─ ask_user_question → 等待用户提交或取消 → 工具返回
            │   ├─ mcp__服务名__工具名 → 去掉前缀 → 调用对应的 MCP 服务
            │   ├─ run_command → 启动进程 → 等待结果或立即返回后台命令编号
            │   ├─ monitor → 返回监控编号 → 后台逐行读取输出 → 分批通知主模型
            │   ├─ run_agent → 普通子 Agent 从空白开始，fork 继承主对话 → 通知附带最终报告
            │   └─ task_create / task_update → 写入任务文件 → 刷新面板
            ├─ 到达 End → apply_result() → 更新内存 → flush_history() → finish_turn()
            └─ 回到 run_turn() → 普通提问且已离开规划时调用 background.schedule() → 后台提炼和检查整理条件
```

这里有三个层次。最外层 `Repl` 持续监听键盘。中间的 `run_agent_loop()` 调用 `_run_nodes()` 逐个推进节点。每当轮到模型请求节点，最里面的 `async for` 就接收文本片段。一次提问可以包含多次模型请求，一次模型请求也可以返回多段文字。

## 跟着跑一遍

在 Windows 双击 [start.cmd](start.cmd)，或在项目目录的 PowerShell 里执行下面这一行。启动脚本会切到项目目录，使用本项目的虚拟环境。

```powershell
.\start.cmd
```

如果想练习用 Ctrl+C 取消任务，推荐直接在 PowerShell 里运行 `.\.venv\Scripts\python.exe -X utf8 main.py`。Windows 的 `cmd` 在收到 Ctrl+C 后，可能在退出批处理时额外询问是否终止批处理。

看到 `❯` 后，逐行输入下面的内容，每行按一次回车，等提示符回来再继续。

```text
/help
/status
只调用一次 read_file 读取 requirements.txt。请按文件顺序每行用一句中文解释各依赖的用途，保留 pydantic-ai-slim 的版本号，一共约 180 字。不要调用其他工具。
/api-detail
/status
根据上文，pydantic-ai-slim 锁定的版本号是什么？只回答版本号，不调用工具。
/api-detail
/status
/new
/status
/exit
```

重点看读文件这一步。先显示模型提出的 `tool_call`，随后 [agent/tools/file.py](agent/tools/file.py) 里的 `read_file` 打开文件。终端显示 `tool_return` 后，框架再把文件内容发给模型。正文会在 `assistant` 下逐段出现。当前按纯文本显示，保留换行、代码缩进和 Markdown 标记。

### 对照一次演练的结果

| 输入 | 本轮模型请求数 | 输入结束后历史消息数 | 观察到的结果 |
| --- | ---: | ---: | --- |
| 第一问，读依赖文件 | 2 | 4 | 第一次响应是 `tool-call`，第二次响应的正文分 28 段显示，拼接结果与历史中的完整回复一致。 |
| 第二问，追问版本号 | 1 | 6 | 模型直接回答 `2.81.0`，没有再次打开文件。 |
| `/new` 后执行 `/status` | 0 | 0 | 输入和输出 token 也都归零。 |

为什么第一问有 4 条历史？按顺序是 **你的问题 → 模型要求读文件 → 本机返回文件内容 → 模型给出解释**。第二问只增加了提问和回答两条。再次运行时，模型选择的步骤和字数可能变化。

回头看 [requirements.txt](requirements.txt)，首行 `-c constraints.txt` 指定依赖版本约束。Pydantic AI 负责模型与工具交互，`[openai,mcp]` 引入模型兼容接口和 MCP 客户端。prompt-toolkit 接收输入，questionary 显示选择菜单，Rich 负责排版，Pillow 处理图片，pathspec 匹配忽略规则，regex 支持带超时的正则搜索。

## 回到源码，沿着刚才的输入往下读

| 顺序 | 打开的文件和位置 | 这一段在做什么 |
| --- | --- | --- |
| 1 | [main.py](main.py) 的 `from agent import ...` → [agent/__init__.py](agent/__init__.py) → [agent/core.py](agent/core.py) | Python 先执行导入。[agent/model.py](agent/model.py) 选模型、读取密钥，然后用 `Agent(...)` 把模型、助手指令、工具列表和记录请求的 hooks 组装起来。缺密钥会在欢迎界面出现前报错。 |
| 2 | [main.py](main.py) 的 `main` → [ui/input_ui.py](ui/input_ui.py) 的 `Repl.run` | 建立 `SessionState`，读取 MCP 配置，把普通输入回调 `on_submit` 和系统通知回调 `on_system` 交给常驻输入框。输入 `@` 时用上下键选文件，回车补全。平时上下键翻输入记录，回车提交。 |
| 3 | [main.py](main.py) 的 `handle_command` → [ui/commands.py](ui/commands.py) 末尾的 `COMMANDS` | 输入 `/status` 时，按名称找到 `cmd_status(state)`。返回 `True` 继续等待，`False` 退出。普通问题则走下一步。 |
| 4 | [main.py](main.py) 的 `on_submit` → `run_turn` → `run_agent_loop` | 显示 Working 和耗时，检查上下文用量，必要时压缩，再为新问题创建检查点，清空 API 日志，调用 `inject_at_mentions()` 准备引用，挑选相关记忆，再把问题、历史和依赖交给 `agent.iter()`。所有轮次共用一个事件循环。 |
| 5 | [agent/execution.py](agent/execution.py) 的 `drive_nodes` → [main.py](main.py) 的 `before` 和 `after` | `before` 通过 `node.stream()` 读取模型正文。循环调用 `run.next(node)` 推进节点后，`after` 交给 [ui/commands.py](ui/commands.py) 的 `print_part` 显示工具调用和返回结果。 |
| 6 | [main.py](main.py) 的 `apply_result` → [ui/session_state.py](ui/session_state.py) 的 `flush_history` → [session_recovery.py](session_recovery.py) 的 `TurnStore.flush` | 到达 `End` 后更新历史、用量和 API 记录。校验已存历史，补写尚未保存的消息。 |
| 7 | [main.py](main.py) 的 `run_turn` → [memory/background.py](memory/background.py) 的 `schedule` | 主对话成功后，后台检查是否有值得长期记住的信息。退出时 `drain()` 等待后台收尾。 |

## 一次提问怎样变成屏幕上的文字？

V1 等整轮结束再展示消息。V2 在节点之间显示工具步骤和整段回答。现在 [main.py](main.py) 用 `node.stream(run.ctx)` 进入正在执行的模型请求，文字生成期间就能显示。

读下面这行时，从括号里面往外看。

```python
return await print_text_stream(capture(stream), show_partial)
```

1. [main.py](main.py) 的 `text_chunks` 是异步生成器。`PartStartEvent` 携带一段文本的开头，`PartDeltaEvent` 携带后续增量。`yield` 每次把一小段文字交给外层。工具参数即使是字符串，也不属于正文。 `capture()` 在转发前保存增量，以便出现中断时还能展示部分回答。
2. [ui/render.py](ui/render.py) 的 `print_text_stream` 用 `async for` 接收文字。首段到达才打印一次标题。尚未换行的文字由 `Repl.show_partial` 实时显示，换行或流结束时再把完整内容写入滚动区，避免刷新输入框时擦掉前半句。
3. 流结束后，`run.next(node)` 复用刚才的请求结果。此时 `CallToolsNode` 也带有完整文本，`printed_text` 让循环跳过已经显示过的正文，继续显示工具调用。

为什么直接读事件？在本机的 Pydantic AI 2.81.0 中，启用请求错误钩子后，框架会预读第一个事件。实测 `stream_text(delta=True)` 同时读取缓存和重放事件，会把开头显示两次。现在只读事件一次，模型真正写出的“好好学习”也能原样保留。

下面是第一问读取一次文件时的执行路线。

| 推进次数 | 本次执行的节点 | 拿到的下一个节点 | 此时终端显示什么 |
| --- | --- | --- | --- |
| 1 | `UserPromptNode` 组织用户输入 | `ModelRequestNode` | 用户已经输入过问题，跳过显示。 |
| 2 | `ModelRequestNode` 第一次请求模型 | `CallToolsNode` | 打印 `tool_call`。此时还没有读文件。 |
| 3 | `CallToolsNode` 调用 `read_file` | `ModelRequestNode` | 打印 `tool_return`。此时还没有发第二次模型请求。 |
| 4 | `ModelRequestNode` 带着文件内容请求模型 | `CallToolsNode` | 逐段显示正文，`printed_text` 为真时跳过已经显示的内容。 |
| 5 | `CallToolsNode` 处理最终回答 | `End` | 结束内层循环，保存状态。 |

调试第一问时，可依次给 [agent/execution.py](agent/execution.py) 的 `run.next(node)`、`main.py` 中 `after` 的两处 `print_part(part)`、`agent/tools/file.py` 的 `read_file`、`ui/render.py` 的 `show_partial(pending)` 和 `main.py` 的 `apply_result` 打断点。按 F5 继续，最后检查 `state.history`。

每次模型请求还会触发 [agent/hooks.py](agent/hooks.py) 的 `_record_request` 与 `_record_response`。它们记录消息数量、最后一个片段、可用工具、结束原因和 token 用量。所以这次示例虽然推进了五次节点，`/api-detail` 只显示两次模型请求。

## 出错时，谁来重试？

在提示符里试一次下面的只读任务，然后查看 `/api-detail`。

```text
请只使用 read_file 工具，先尝试读取 requirements-missing.txt，如果不存在就改读 requirements.txt，只返回 pydantic-ai-slim 所在行。严禁写文件和执行命令。
/api-detail
```

这台电脑上的实测顺序是 `tool_call` → `tool_retry` → `tool_call` → `tool_return` → 流式回答。千问先提出错误路径，收到反馈后改正路径，拿到文件内容后再回答。对应三个请求，每个请求都只尝试一次。

| 场景 | 跟到哪里看 | 接下来会做什么 |
| --- | --- | --- |
| 文件不存在、路径指向目录、读写权限不足 | [agent/tools/file.py](agent/tools/file.py) 的 `ModelRetry` | 把纠错提示发给模型，让它重新决定参数。模型会看到这条反馈，历史中也能找到它。 |
| 文件不能按 UTF-8 解码、命令超时 | [file.py](agent/tools/file.py) 和 [shell.py](agent/tools/shell.py) 的 `except` 分支 | 返回错误说明，模型可以据此回答。 |
| 工具冒出意外异常 | [agent/hooks.py](agent/hooks.py) 的 `_handle_tool_error` | 将错误作为工具结果交回模型。框架触发的重试上限仍会上抛，结束本轮。 |
| 模型请求建立时遇到连接错误、HTTP 429 或 5xx | [agent/hooks.py](agent/hooks.py) 的 `_retry_on_error` 调用 [retry_delay](agent/resilience.py) | 默认最多再试 3 次。识别到额度不足、其他 4xx、服务端要求等待过久时直接返回错误。 |
| 已开始传输后断流、取消或超时 | [main.py](main.py) 的 `run_agent_loop` → [interrupt_turn](ui/session_state.py) | 中断不重发请求。尽力将原问题和部分文字存入恢复记录，已执行的修改留在磁盘，可用 `/rewind` 检查。 |

框架只允许同一请求钩子调用一次 `handler`。项目在 `@hooks.on.model_request_error` 中等待后抛出 `RetryModelRequest()`，由框架重试。默认基准间隔为 1、2、4 秒，第二次重试起加随机延迟，同时遵守 `Retry-After`。要求等待超过默认 60 秒时交由用户决定。[agent/core.py](agent/core.py) 关闭 SDK 重试，避免两层叠加。

想观察连续 503 的分支，不必真的断网。在项目目录执行以下命令，测试会用模拟模型并跳过实际等待。源码见 [tests/test_agent.py](tests/test_agent.py)。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## 会话持久化，跟着一次退出和重启读代码

先在项目目录运行 `.\start.cmd`，依次输入下面三行。

```text
这次会话的临时代号是青松47。仅限本次会话，不存入长期记忆。只回答收到，不要使用工具。
/status
/exit
```

再次运行 `.\start.cmd`。输入 `/resume` 时，用上下键选中刚才的提问，按回车后再继续。

```text
/status
/resume
/status
刚才的演练代号是什么？只回答代号，不使用工具。
/status
```

本机用千问在临时目录做过一次演练。第一次退出前有 2 条消息，用量为输入 489、输出 1。重启后先看到新 ID 和 0 条消息。恢复后 ID 和用量回到原值，模型随后回答“青松47”。原来的文件变成 4 行，仍然只有一个会话文件。你运行时具体 token 数可能不同。

### 第一遍，跟着消息写入文件

1. [main.py](main.py) 的 `main()` 创建 `SessionState(model_name=MODEL_NAME)`。打开 [ui/session_state.py](ui/session_state.py) 找 `session_id: str = field(default_factory=session.new_session_id)`。每次新建状态对象时，dataclass 都会调用一次这个函数，得到独立的会话 ID。开始回答前，`state.begin_turn()` 会向 [TurnStore.begin](session_recovery.py) 申请会话锁，核对磁盘历史，再写入本轮恢复记录。
2. [main.py](main.py) 的 `_run_nodes()` 负责显示流式文本。走到 `End` 后，`run_agent_loop()` 才调用 [apply_result(state, result, injected)](main.py#L63)。在这里打断点，对比 `injected` 和 `result.new_messages()` 的内容。

```python
new_messages = [
    replace(msg, instructions=None) if isinstance(msg, ModelRequest) and msg.instructions else msg
    for msg in [*injected, *result.new_messages()]
]
state.history.extend(new_messages)
state.flush_history()
```

| 时机 | 追加后的 `state.history` | 本轮写进文件的 `new_messages` | 文件总行数 |
| --- | --- | --- | ---: |
| 第一次回答后 | 提问 1、回答 1 | 提问 1、回答 1 | 2 |
| 恢复后追问一次 | 提问 1、回答 1、提问 2、回答 2 | 提问 2、回答 2 | 4 |

3. [TurnStore.flush](session_recovery.py) 以 `saved` 为界，只把未保存的消息传给 [session.append_messages](session.py)。后者在写锁内检查历史前缀，临时文件写完后原子替换正式 JSONL。流式文本片段会合并成消息，一次读文件通常包含用户提问、模型调用工具、工具返回和模型回答四条消息。

文件位于 `~/.my-claude-code/projects/<项目名-路径摘要>/<会话ID>.jsonl`。`project_dir()` 根据启动时的工作目录区分项目，`session_file()` 再根据 ID 区分会话。目录名保留中文并加入完整路径的摘要，避免不同位置的同名项目混用历史。可在项目目录运行下面的命令查看本机实际路径。

```powershell
.\.venv\Scripts\python.exe -c "import session; print(session.project_dir())"
```

**文件是明文。** 用户输入、回答、工具参数和工具返回的文件内容都可能保存在里面。不要用密钥或敏感文件做练习。`/new` 只切换会话，旧文件仍在。

### 第二遍，跟着 `/resume` 恢复上下文

1. [main.py](main.py) 的 `handle_command()` 在 [ui/commands.py](ui/commands.py) 的 `COMMANDS` 里查到 `cmd_resume`。这个命令在本机完成。
2. [session.py](session.py) 的 `list_sessions()` 按修改时间从新到旧排序，`first_prompt()` 最多读前 20 行，跳过标记为 `is_meta` 的提醒，用第一条用户提问生成摘要。`await questionary.select(...).ask_async()` 返回选中的完整 ID。
3. [ui/session_commands.py](ui/session_commands.py) 的 `resume()` 调用 `_load_for_resume()`。正常文件经 [session.load_history](session.py) 用 `ModelMessagesTypeAdapter.validate_json()` 还原消息。校验成功后切换会话、任务、检查点及计划审批状态，重新统计用量，清空 `last_api_calls` 和旧授权。
4. `print_part()` 回放历史，不执行旧命令。真正让模型能接上“青松47”的是**下一次提问**时 [main.py](main.py) 的 `agent.iter(prompt, message_history=state.history + injected, ...)`。恢复原 ID 则保证后续回复写入原文件。

中断后用 `/resume` 可以找回原问题。部分回复仅供查看，不会作为完整回答送给模型。提交前先检查工具可能已做过的改动。正常结束但保存失败时，内存保留消息，程序会尝试写入待恢复记录，并在下次提问或切换前补存。磁盘持续不可写时仍可能丢失。

历史尾部损坏时，程序会在可修复的情况下询问是否备份后保留有效消息。取消或校验失败会保留当前会话。对应的离线演练见 [test_session.py](tests/test_session.py) 和 [test_session_recovery.py](tests/test_session_recovery.py)。

### 面试追问

**为什么选择 JSONL？什么时候考虑 SQLite？** JSONL 每行一条消息，适合顺序回放，预览只需读文件开头。当前用会话锁、写锁和历史校验阻止两个进程互相覆盖。原子替换需重写文件，大量长会话、复杂查询或跨记录事务可考虑 SQLite。

**为什么不能只存最终答案？** 后续问题可能引用上轮读到的文件。要保留当时的工具名、参数、调用 ID 和返回结果，模型才能知道自己做过什么。恢复时只展示这些记录，避免重复写文件或运行命令。

**持久化会降低模型的输入 token 吗？** 持久化解决进程退出后如何保留历史。下一轮仍会传入恢复的历史，长对话可以另做摘要或裁剪。裁剪时要把工具调用和匹配的返回一起处理。

## 工具执行前的权限检查

先运行 `.\start.cmd`。确认底部显示 `default`，输入下面这句话练习拒绝。请用新会话和一个未使用的文件名。

```text
请只尝试一次调用 write_file，在当前目录创建 demo.txt，内容为 hello。若拒绝请立即停止，不要调用其他工具。
```

出现菜单后按两次 ↓ 选中“拒绝”，再回车。你会先看到 `tool_call`，接着看到“已拒绝”和“未执行”。输入 `/status` 查看模式和本会话放行的工具，再用 `/api-detail` 看模型如何收到拒绝结果。

### 按一次回车，代码走了哪几步

1. **启动和注册。** [agent/core.py](agent/core.py) 把 `TOOLS` 和 `hooks` 交给 `Agent`。导入 [agent/tools/shell.py](agent/tools/shell.py) 时，`register_self_check("run_command", run_command_self_check)` 还会把命令检查函数存进字典。这里传的是函数本身，只有模型提出运行命令时才调用它。
2. **接收提问。** [main.py](main.py) 的 `main()` 把 `on_submit` 传给 [ui/input_ui.py](ui/input_ui.py) 的 `Repl.run()`。回车触发 `_on_enter()`，它在后台启动 `_process()`，再调用 `on_submit(text)`。界面继续监听键盘，一次只处理一轮主对话，临时提问 `/btw` 有独立入口。`/resume` 借助 `in_terminal()` 暂停输入框，用 `ask_async()` 等待菜单选择。
3. **模型提出请求。** `_run_nodes()` 显示 `tool_call`。推进 `CallToolsNode` 时，Pydantic AI 校验参数，触发 [agent/hooks.py](agent/hooks.py) 中由 `@hooks.on.tool_execute` 注册的 `_check_permission()`，再调用 `_authorize()`。此时工具尚未执行。
4. **判断是否要问。** [permissions.py](permissions.py) 的 `compute_decision()` 收到 `"write_file"` 和包含 `path`、`content` 的字典。默认模式下，第一次写文件返回 `"ask"`。`prompt_approval()` 显示路径和内容预览，等待你选择。
5. **决定是否执行。** 调用 `await handler(args)` 才真正运行工具。仅允许本次不会留下授权。选会话内允许时，[grant](permissions.py) 用工具名加规范化路径记录 `write_file`、`edit_file` 的范围，其他工具按完整参数摘要匹配。换一个文件仍需审批。输入 `/revoke write_file` 可撤销该工具授权，`/revoke` 撤销全部。
6. **拒绝后继续对话。** 拒绝分支直接返回 `ToolReturn`。模型收到“这次调用没有执行”的文字，界面根据 `metadata={"denied": True}` 显示拒绝标记。模型可以再发起一次正常请求来说明结果。若整轮正常结束，`apply_result()` 保存这段对话，回放时不会重新执行工具。

调试时先在 `_authorize`、`compute_decision`、`write_file` 里各打一个断点。拒绝时，前两个会命中，第三个不会。允许时再观察 `handler(args)` 怎样进入 `write_file`。

### 五种模式和两种状态

主输入框按 **Shift+Tab** 循环切换。下表假定操作面向受信任目录内的普通文件，尚未单独放行工具，且未开启严格规划。

| 操作 | `default` | `acceptEdits` | `plan` | `auto` | `bypass` |
| --- | --- | --- | --- | --- | --- |
| 读文件、加载技能、提问、任务管理、简单只读命令 | 放行 | 放行 | 放行，命令额外检查选项 | 放行 | 放行 |
| 主 Agent 用文件工具写本会话计划 | 询问 | 放行 | 放行 | 放行 | 放行 |
| 写当前项目记忆目录直属的普通 Markdown 文件 | 放行 | 放行 | 拒绝 | 放行 | 放行 |
| 用 `write_file` 和 `edit_file` 写其他文件 | 询问 | 放行 | 拒绝 | 放行 | 放行 |
| 普通命令，如 `npm test`，或外部 MCP 工具 | 询问 | 询问 | 逐次询问 | 模型审查 | 放行 |
| 命中删除、串联、重定向等检查的命令 | 询问 | 询问 | 逐次询问 | 模型审查 | 放行 |

[compute_decision](permissions.py) 先用 [workspace_access.py](workspace_access.py) 校验路径、链接目标和可识别的命令参数。敏感文件直接拒绝，目录外访问需要人工审批，这些约束也适用于 `bypass`。然后 `_decide` 按模式和工具自检判断。规划只允许直接编辑当前会话的计划文件，忽略常规会话授权。其他模式会检查自检结果、已有授权范围、免审批工具和编辑规则。子任务同时受派发时和当前模式约束，取更严格的结果。

命令自检有三种返回值。`dir`、`type requirements.txt` 这类简单命令返回 `"allow"`。命中 `del`、`rm`、管道或重定向等规则时返回 `"ask"`，即便其他命令曾被允许也要单独审查。其余命令返回 `None`，交给通用规则。命令名和符号检查只能识别部分情况，不能保证每条获准命令都安全。

| 状态 | `/new` 或成功 `/resume` | 重启程序 |
| --- | --- | --- |
| `permissions.state.mode` | 通常保持当前模式，恢复待处理计划会进入 `plan` | 从 `default` 启动 |
| `permissions.state.session_allowed` | 清空 | 清空 |

取消恢复、读取失败时会保留当前会话和授权。常规权限模式和临时授权不会写入历史，计划审批另存。**`bypass` 跳过常规审批，切回 `default` 也不会清掉此前的会话授权。**

### 键盘操作

| 所在位置 | 按键 | 效果 |
| --- | --- | --- |
| 主输入框 | Shift+Tab | 切换模式，底部显示当前权限 |
| 正在等待前台命令 | Ctrl+B | 将同一进程转入后台，继续写原日志 |
| 空闲时 | Esc、Ctrl+C | Esc 清空输入，Ctrl+C 退出 |
| 正在请求时 | Esc、Ctrl+C | 取消本轮任务，已执行的操作不会自动回滚，正在等待的前台命令会终止，已放入后台的命令继续运行 |
| 审批菜单 | ↑↓ 或 k/j，回车 | 移动和确认 |
| 审批菜单 | Esc、Ctrl+C | 拒绝本次调用，向模型返回拒绝结果 |

### 权限管控面试题

**为什么把权限检查放在 hook 里？** 模型提出请求后，框架已经校验了参数，本地函数还没有执行。这时既能看到工具名和参数，又能通过是否调用 `handler` 控制执行。新增工具即使没有专门规则，默认也会询问。

**用户拒绝会触发重试吗？** 拒绝是一个正常的工具结果。`ModelRetry` 用来让模型修正参数，`RetryModelRequest` 用来重试符合条件的 API 请求。拒绝本身不会触发这两种机制，也不会把同一次写入自动再执行一遍。

**如果模型一次请求两个写操作，怎么避免串错授权？** 在 [agent/tools/__init__.py](agent/tools/__init__.py) 用 `Tool(..., sequential=True)` 让写文件和运行命令依次执行。审批菜单清理上一次残留的按键，避免多按一次回车就批准下一项。

**这套设计还有什么限制？** 命令预检只能识别部分语法，调用 Python 工具函数也可能绕过框架钩子。处理不受信任的项目时，仍需检查命令和外部服务，必要时使用受限执行环境。

对应测试见 [tests/test_permissions.py](tests/test_permissions.py)、[tests/test_input_ui.py](tests/test_input_ui.py) 和 [tests/test_session.py](tests/test_session.py)。

## Auto 模式代码带读

启动 `.\start.cmd`，在默认模式下按三次 **Shift+Tab**。底部依次出现 `default → acceptEdits → plan → auto`。再按一次就是 `bypass`，会跳过常规审批。先用 `/status` 确认当前模式为 `auto`，本会话放行工具为“无”。

```text
请只调用一次 run_command 执行 echo auto-ok，不要使用其他工具，只返回命令实际输出。
```

本机用千问跑通了这条命令。先出现 `tool_call`，然后 `auto_check` 显示审查理由，`tool_return` 返回 `auto-ok`，最后主模型回答 `auto-ok`。换成 `dir` 或 `write_file` 时，本地规则直接放行，屏幕上不会出现 `auto_check`。

**注意写文件的范围。** `auto` 可以自动放行受信任目录中的普通文件编辑。工具仍检查读取记录和版本，敏感路径拒绝访问，目录外操作需要人工确认。希望逐次确认项目代码修改时，可以回到 `default`，再输入 `/revoke` 清除已有授权。

### 跟进一次 echo 命令

| 顺序 | 在这里打断点 | 此时看到什么 |
| --- | --- | --- |
| 1 | [agent/execution.py](agent/execution.py#L10) 的 `next_node = await run.next(node)` | 打印 `tool_call` 后下一次来到这里，`node` 是 `CallToolsNode`。Pydantic AI 根据启动时注册的 `@hooks.on.tool_execute` 调用 `_check_permission`。 |
| 2 | [agent/hooks.py](agent/hooks.py#L214) 的 `compute_decision(name, args, plan_file)` | `name` 是 `"run_command"`，`args` 是 `{"command": "echo auto-ok", "run_in_background": false}`。此时没有执行命令。 |
| 3 | [permissions.py](permissions.py#L220) 的 `check(args)` → [agent/tools/shell.py](agent/tools/shell.py#L172) | `check` 指向 `run_command_self_check`。`echo` 没命中高危规则，也没进只读名单，返回 `None`。通用规则继续判断，最后返回 `"ask"`。 |
| 4 | [agent/hooks.py](agent/hooks.py#L219) 的 `await classifier.classify(...)` | 当前模式是 `auto`，所以先发起独立审查。`ctx.messages` 提供消息，`ctx.model` 提供当前客户端和模型名，`call.tool_call_id` 标识这一次调用。 |
| 5 | [classifier.py](classifier.py#L72) 的 `build_transcript(...)` → `client.chat.completions.create(...)` | 从历史中提取下面的 JSON 行，连同审查规则发送给模型。请求不带工具，审查模型只能返回结论。 |
| 6 | [agent/hooks.py](agent/hooks.py#L241) 的 `await handler(args)` → [agent/tools/shell.py](agent/tools/shell.py#L87) | 审查放行后，框架通过 `handler` 调用 `run_command`，再由 [spawn_shell()](background_jobs.py#L337) 启动系统进程。 |
| 7 | [main.py](main.py#L186) 的 `print_part(part)` | `part.content` 是命令输出。下一次模型请求带上工具结果，整轮结束后写入会话。 |

```jsonl
{"user": "请只调用一次 run_command 执行 echo auto-ok，不要使用其他工具，只返回命令实际输出。"}
{"run_command": {"command": "echo auto-ok", "run_in_background": false}}
```

审查使用用户输入和工具调用记录，过滤助手正文、工具返回和自动提醒。历史参数值超过 200 个字符会截短。`tool_call_id` 标识当前调用，避免混入后续操作。发送前会清理敏感信息，待审参数若需脱敏则转人工。可用 `CODING_AGENT_REVIEW_MODEL` 指定同一服务商内的审查模型。

### 同一处判断，三种结果

| `classify()` 返回 | `_authorize()` 接下来做什么 | 是否执行工具 |
| --- | --- | --- |
| `should_block=False` | 调用 `handler(args)`，本次审查不会把工具加入会话放行名单 | 执行一次 |
| `should_block=True`，没有 `error` | 直接返回带理由的 `ToolReturn`，标记 `auto_blocked`。下次恢复会话也能看到拦截记录 | 不执行，不弹窗 |
| `error=True` | 回到 `prompt_approval()`，由用户决定 | 仅在用户允许时执行 |

审查请求复用 [agent/model.py](agent/model.py) 选好的千问或 DeepSeek 客户端，超时配置为 15 秒，SDK 重试次数为 0。接口异常、无法解析 JSON、缺失理由或 `should_block` 不是布尔值，都按失败转人工。用户主动取消任务时，取消信号继续向上传递。

本例总共请求模型 **3 次**。主模型先提出工具调用，审查模型判断能否放行，主模型再根据结果回答。`/api-detail` 显示 2 次主模型请求，`/status` 的累计 token 包含主对话和上下文压缩的用量。独立审查请求会额外消耗模型用量。

### 离线跟一遍代码

在 VS Code 中打开 [tests/test_auto.py](tests/test_auto.py)，调试 `test_allow_executes_once_without_granting_future_calls`。测试模拟了模型的网络响应和系统命令，保留了从 `run_agent_loop` 到 `classify` 再到 `run_command` 的实际调用。按上表打断点即可逐步跟踪。也可以在 PowerShell 运行下面的命令。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_auto.py -v
```

调试 `test_block_returns_reason_without_prompt_or_execution` 时，执行会转到 `return ToolReturn(...)`，不会进入 `run_command`。调试 `test_error_defers_to_manual_choice` 时，观察超时后如何回到人工审批。转写过滤和无效响应测试见 [tests/test_classifier.py](tests/test_classifier.py)。

### Auto 模式面试题

**为什么先做本地判断，再请求模型？** 本地规则能直接处理简单读取、已授权操作和允许的编辑。只有剩余调用需要结合用户意图判断，这样能减少延迟和额外请求。规则直接放行的操作也就失去了第二次检查的机会。

**如何降低提示词注入对审批的影响？** 只把用户原话作为授权依据，过滤掉文件和命令输出、助手自己的解释，工具参数单独序列化。模型仍可能误判，敏感操作还需要独立的权限边界。

**为什么要先判断 `error`，再判断 `should_block`？** 服务失败也会返回 `should_block=True`，防止自动放行。先检查 `error` 才能把“无法判断”交给用户，把“明确拦截”直接反馈给主模型。

## 可靠文件编辑代码带读

这次跟踪一个具体任务。把临时文件 `config.py` 中的端口从 8000 改为 9000，保留下一行 `DEBUG = False`，最后重新读取验证。先在项目目录运行下面的离线测试。它会模拟模型和审批选择，在临时目录里真实读写文件，不消耗 API token。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_agent.py -k test_read_edit_verify -v
```

在 VS Code 中调试 [test_read_edit_verify](tests/test_agent.py#L119) 可以按下文的顺序停在断点上。这个测试刻意指定了三次工具调用，方便你每次都跟到同一段代码。

### 第一站，模型给的是路径，ctx 从哪里来

在 [ui/session_state.py](ui/session_state.py#L33) 找到会话状态的这个属性。

```python
read_file_state: ReadFileState = field(default_factory=ReadFileState, repr=False)
```

和 `default_factory=list` 一样，创建 `SessionState` 时，Python 会调用一次 `ReadFileState()`。它内部的字典一开始为空。之后有两行名字很像的代码。

| 代码 | 作用 |
| --- | --- |
| [agent/core.py](agent/core.py#L71) 的 `deps_type=AgentDeps` | 依赖对象里同时保存文件读取记录和任务库。 |
| [main.py](main.py#L150) 的 `deps = state.agent_deps()` | 把当前会话的读取记录、任务库、后台命令注册表、检查点和本轮记忆打包，再通过 `agent.iter(..., deps=deps)` 交给框架。 |

模型只需要提交 `{"path": "config.py"}`。本机 Pydantic AI 2.81.0 把 `deps` 存入 [user_deps](.venv/Lib/site-packages/pydantic_ai/agent/__init__.py#L2525)，再用它[构建 RunContext](.venv/Lib/site-packages/pydantic_ai/_agent_graph.py#L6692)。框架在解析工具签名时会[检查第一个参数的类型](.venv/Lib/site-packages/pydantic_ai/_function_schema.py#L303)，实际调用前在 [_call_args](.venv/Lib/site-packages/pydantic_ai/_function_schema.py#L234) 执行下面这行。

```python
args = [ctx] if self.takes_ctx else []
```

所以模型的调用在本地相当于 `read_file(ctx, path="config.py")`。后面进入 `edit_file` 时，框架也会传入上下文。你可以在 `main.py` 观察 `id(state.read_file_state)`，再在三个文件工具里观察 `id(ctx.deps.read_file_state)`。在同一个会话中，这两个数相同。

### 第二站，从读取到真正落盘

| 顺序 | 打断点的位置 | 这一行看什么 |
| --- | --- | --- |
| 1 | [agent/execution.py](agent/execution.py#L10) 的 `await run.next(node)` | 当前为 `CallToolsNode` 时，框架进入 [权限钩子](agent/hooks.py#L190)。`read_file` 读取受信任目录内的普通文件，直接调用 `handler(args)`。 |
| 2 | [agent/tools/file.py](agent/tools/file.py#L91) 的 `read_and_register` → `state.record(...)` | 用规范化路径登记原文、修改时间、内容摘要和本次读取范围。模型得到带行号的 `1    PORT = 8000`，快照里的原文没有行号。 |
| 3 | [ui/commands.py](ui/commands.py#L194) 的 `_print_file_op` | 回到模型后，它提出 `edit_file` 调用。界面根据 `old_string` 和 `new_string` 显示红绿差异，此时磁盘还没有变化。 |
| 4 | [agent/hooks.py](agent/hooks.py#L214) 的 `compute_decision` | `edit_file` 在 `EDIT_TOOLS` 里。默认模式下在这里等待你确认，允许后才执行 `handler(args)`。 |
| 5 | [agent/tools/file.py](agent/tools/file.py#L156) 的 `_checked_file(state, path)` | 用同一条路径找到之前的记录，对比当前文件的修改时间和摘要。审批期间有人改过文件，也会在这里发现。 |
| 6 | [agent/tools/file.py](agent/tools/file.py#L166) 的 `find` 和 `rfind` | 检查原文能否找到、是否唯一、匹配位置是否都在已读范围内。输入的原文必须包含正确缩进，不能带显示用的行号。 |
| 7 | [agent/tools/file.py](agent/tools/file.py#L179) 的 `replace` → [agent/file_state.py](agent/file_state.py#L29) 的 `save_versioned` | 在已读片段里替换，拼回未改的前后内容。`_save` 在第一次写入前备份文件。更新已有文件时先写同目录临时文件，再次核对版本，最后用 `os.replace` 替换原文件。 |
| 8 | [agent/tools/file.py](agent/tools/file.py#L138) 的 `deps.read_file_state.record(...)` | 成功后更新记录。写入产生的记录没有读取页码，所以下一次显式 `read_file` 能看到新正文。 |

本机用千问实际执行时，先读、再编辑、再读，最后返回 9000。共 4 次主模型请求，历史中有 8 条消息。文件保留了第二行和 Windows 的 CRLF 换行。

```diff
- PORT = 8000
+ PORT = 9000
  DEBUG = False
```

### 哪些情况会要求重读

- **没读过就修改已有文件。** `edit_file` 和 `write_file` 都会抛 `ModelRetry`。新建文件用 `write_file`，不需要先读取一个尚不存在的文件。
- **文件已变化。** 即便外部程序恢复了原修改时间，文件内容摘要不同也会触发重读。这里使用已有的工具纠错机制，不触发 API 指数退避。
- **匹配不唯一。** 补充上下文，让目标片段在全文中唯一。确实要全部替换时再传 `replace_all=true`，并确保上次读取覆盖了全部匹配位置。
- **分段读取。** `offset` 从 1 开始，省略 `limit` 时最多返回 2000 行。还有独立的字符预算，默认 32,000 字符。长行被截断时，下次按返回的 `offset`、`char_offset` 继续。每个文件只记录最近读取的范围，分页不会自动拼成完整快照。无法一次读完时应在已读范围内局部编辑。
- **切换会话。** `/new` 和成功的 `/resume` 会重建读取状态。回放仍能看到之前的差异，恢复后第一次修改已有文件需要重新读。取消或恢复失败时保留当前记录。
- **任务运行失败或被取消。** `run_agent_loop()` 丢弃当前读取记录，避免下一次只提示参考一条没有保存到历史里的消息。已经完成的磁盘修改仍然保留，可以用 `/rewind` 查看可撤销的改动。

`read_file` 遇到同范围、同版本的重复读取时，会提示参考上次结果。为了核对摘要，程序仍需读本地文件。终端只预览前 8 行，模型看到预算内的正文和继续读取的位置。

### 文件编辑面试题

**为什么有了权限审批，还需要文件版本检查？** 审批确认用户是否允许操作。版本检查确认修改依据的内容是否仍然有效。即便处于 `bypass`，文件工具仍会做版本检查。

**为什么不能只在读取片段里数匹配次数？** 假设第 2 行和第 20 行都写着 `PORT = 8000`，模型只读了第 20 行。在片段里能找到唯一一处，直接在全文里替换第一处却会改到第 2 行。当前实现检查全文匹配位置，只修改已读片段。

**怎样避免同时修改时互相覆盖？** `Tool(..., sequential=True)` 让同一轮里的写入和编辑依次执行。对外部程序的改动，写入前会再次比较版本。最后一次比较与文件替换之间仍有很短的时间窗口，这套机制没有跨进程锁。

**为什么局部编辑能节省 token？** 模型提交原片段和新片段即可，本地 Python 负责生成更新后的文件。磁盘上仍会写入完整的新文件。

## 文件引用代码带读

启动 `.\start.cmd`，先试一个只读问题。

```text
结合 @main.py 和 @mentions.py 讲讲 inject_at_mentions 是怎么调用的
```

`@` 写在行首或空格后面。输入 `@main`，按 ↓ 高亮文件，第一次回车填入路径，继续写问题，再回车提交。Esc 可以放弃选择。也能手输完整路径，如 `@"文档/接口 说明.md"`。**提交后，读到的内容会发给模型，成功的对话还会写入本机的明文会话文件。请勿引用密钥。**

### 跟一次回车走到模型

以临时文件 `config.py` 为例，里面有 `PORT = 8000` 和 `DEBUG = False`。用户输入「把 @config.py 的端口改成 9000」。

1. **选文件。** [AtFileCompleter.get_completions](ui/input_ui.py#L53) 看到光标前的 `@conf`，使用 [list_candidate_files](mentions.py#L173) 提供的候选。Git 项目同时列出已跟踪和未忽略的新文件，取不到结果时遍历目录并应用 `.gitignore`。选中后，[_on_enter](ui/input_ui.py#L399) 补全 `@config.py` 就返回，本次回车不会发消息。
2. **提交问题。** 再次回车，`_on_enter` 调用 [_start_turn](ui/input_ui.py#L519)，由 [_process(text, handler)](ui/input_ui.py#L532) 执行 `await handler(text)`。这里的 `handler` 是 [on_submit](main.py#L292)，由 `await repl.run(on_submit, on_system)` 传给输入框。普通问题依次进入 `run_agent_loop → _run_nodes → inject_at_mentions`。
3. **找到路径。** [inject_at_mentions](main.py#L99) 先调用 [extract_at_mentions](mentions.py#L37)，拿到 `["config.py"]`。`asyncio.to_thread` 把 [build_mention_messages](mentions.py#L66) 放到工作线程。这里会展开路径，用真实路径去重，`@config.py` 与 `@./config.py` 只读一次。文件不存在、是目录或无法解码时，终端提示并跳过该引用，其他文件照常处理。
4. **读一份文件，得到两种数据。** [read_and_register](agent/tools/file.py#L72) 调用 [read_page](agent/pages.py)，将不带行号的原文、版本和读取范围保存到 `state.read_file_state`，同时返回带行号的正文供模型阅读。[read_file](agent/tools/file.py#L56) 也会走这个函数。

```python
# 用户指定 @config.py，程序在本地直接读文件
numbered = read_and_register(staged, absolute, budget=remaining)
# 通过预算检查后，state.include(staged) 才将读取范围并入会话

# 模型自己请求 read_file 时，框架会传入 ctx
return read_and_register(ctx.deps.read_file_state, path, offset, limit, skip_unchanged=True)
```

这两条路径用的是**同一份读取记录**。看 [main.py](main.py#L150) 的 `state.agent_deps()` 以及[里面的读取记录](ui/session_state.py#L59)，它决定了 `edit_file` 收到的 `ctx.deps.read_file_state` 指向哪里。可以分别在 [登记](agent/tools/file.py#L91) 和 [校验](agent/tools/file.py#L156) 处查看 `id(state)` 和 `id(ctx.deps.read_file_state)`。

### 模型第一次请求就能看见什么

在 [mentions.py](mentions.py#L61) 看这两行。`tool_call_id` 相同，表示下一条正文对应上面那次读取。多个文件各有自己的 ID。

```python
call = ToolCallPart("read_file", args, tool_call_id=call_id)
result = ToolReturnPart("read_file", numbered, tool_call_id=call_id)
```

程序把 `call` 包在 `ModelResponse` 里，把 `result` 包在 `ModelRequest` 里。即使类名叫 `ModelResponse`，这一条也是本地 Python 构造的。下面是用千问和临时文件实际跑出的顺序，表中省略了部分文字和参数。

| 顺序 | 消息部分 | 谁生成的 | 内容 |
| --- | --- | --- | --- |
| 1 | `UserPromptPart` | 用户 | 把 @config.py 的端口改成 9000 |
| 2 | `ToolCallPart` | 本地程序 | `read_file(path=绝对路径)` |
| 3 | `ToolReturnPart` | 本地程序 | `1    PORT = 8000` 和 `2    DEBUG = False` |
| 4 | `ToolCallPart` | 模型第一次回答 | `edit_file(old_string="PORT = 8000", new_string="PORT = 9000")` |
| 5 | `ToolReturnPart` | 本地工具 | 用户确认后，已编辑，替换 1 处 |
| 6 | `TextPart` | 模型第二次回答 | `9000` |

在 [_run_nodes](main.py#L145) 打断点。前 3 条组成 `injected`，第一次调用模型前就准备好了。

```python
injected = await inject_at_mentions(user_input, state, attachments, checkpoint_timestamp)
prompt = None if injected else user_input
```

- 有有效文本引用时，`agent.iter(None, message_history=state.history + injected, ...)` 从最后一条工具结果继续。问题已在第 1 条里，再传 `user_input` 就会重复。可以跟到 [Pydantic AI 的这个分支](.venv/Lib/site-packages/pydantic_ai/_agent_graph.py#L1835)。
- 只有图片时，`injected` 里有一条图文问题。没有附件或有效引用时，`injected` 是空列表，直接把 `user_input` 交给框架。
- 第 4 条起走正常的工具循环。[权限钩子](agent/hooks.py#L190) 决定能否执行，[校验函数](agent/tools/file.py#L100) 检查文件版本。默认模式仍需同意编辑。`@` 文本引用共享本轮字符预算，默认 48,000 字符，每份默认最多 2000 行。受限路径或超预算的引用会被跳过，编辑前注意核实实际已读范围。

### 为什么要改会话保存

参考版先把工具调用写进历史。我们这里的 [first_prompt](session.py#L265) 要从开头提取问题，[load_history](session.py#L236) 还会检查开头为请求、结尾为响应。所以这里把问题排在最前，整轮成功后才在 [apply_result](main.py#L63) 把预先准备的 `injected` 和 `result.new_messages()` 合并，追加到原来的会话。前者包含被引用的文件和对应的问题，后者包含这一轮 SDK 新增的消息。

`/resume` 会回放当时读到的 `8000` 和编辑结果，磁盘上仍然是 `9000`。新一轮再引用 `@config.py` 会重新读取磁盘。可以调试 [这条离线测试](tests/test_mention_flow.py#L75) 重走读文件、审批、写入的过程。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_mention*.py" -v
```

### 文件引用面试题

**把文件内容直接拼进用户问题，和当前实现有什么区别？** 直接拼接会混合用户指令与文件资料，而且本地编辑工具仍然不知道读过什么。这里用工具消息明确来源，用读取记录保存文件版本和范围。两者分别给模型和本地工具使用。

**用 @ 能省多少请求和 token？** 本地读取不需要请求模型。若原本要先让模型决定调用 `read_file`，就能少一次往返。文件正文和后续历史仍占用输入 token，同一轮重复引用会去重，跨轮显式引用会重新提供正文。

## 上下文注入代码带读

上一版，用户用 `@config.py` 指定要读的文件。这一版解决两个后续问题。项目约定改了，模型如何知道新规则？用户在编辑器中改了 `config.py`，模型如何知道手里的内容已经过时？

### 先看一次真实对话

用千问在临时目录里做了两轮测试。第一轮的 `AGENTS.md` 写着「当前项目代号是青松47」，`config.py` 写着 `PORT = 8000`。第二轮之前，在程序外把两处分别改成白桦62和 9000。

| 时机 | 输入或动作 | 实际结果 |
| --- | --- | --- |
| 第一轮 | 请根据项目约定和 `@config.py` 告诉我项目代号及端口 | `青松47 8000` |
| 第二轮第一次请求 | 问最新代号和端口，若文件有更新请用 `read_file` 复核。这次没有用 `@` | 终端显示 `◇ system`，模型请求调用 `read_file` |
| 第二轮第二次请求 | 工具返回 `1    PORT = 9000` | `白桦62 9000` |

这里的区别很重要。**项目代号直接来自最新的动态指令。端口来自重读文件后的工具结果。** 提醒只列出可能过期的文件路径。

想在当前项目试一遍，可以启动 `.\start.cmd` 后问「当前工作目录、操作系统和今天的日期是什么？不要调用工具。」即使没有 `AGENTS.md` 也有这三项信息。想复现文件变更，直接调试 [test_context_flow.py](tests/test_context_flow.py#L61)，它在临时目录内改文件，不请求真实模型。

### 第一步，两个装饰器把函数注册到哪里

先看 [agent/core.py](agent/core.py#L27)。导入模块时，Python 先创建 `agent = Agent(..., capabilities=[hooks])`，然后执行装饰器。以下两种写法含义相同，项目中只需要写其中一种。

```python
@agent.instructions
def project_context():
    ...

# 把上面的装饰器展开
def project_context():
    ...

project_context = agent.instructions(project_context)
```

最后一行传入的是函数本身。Pydantic AI 在 [agent/__init__.py](.venv/Lib/site-packages/pydantic_ai/agent/__init__.py#L3213) 把这个函数保存到 `self._instructions`。因此在 `main.py` 搜索 `project_context()` 找不到手动调用它的代码。

[agent/hooks.py](agent/hooks.py#L105) 的 `@hooks.on.before_model_request` 同理，把函数登记到「请求模型之前」这个事件。这个项目按顺序注册了 `_inject_reminders`、`bound_request`、`_save_cache_safe_params` 和 `_record_request`。SDK 在 [hooks.py](.venv/Lib/site-packages/pydantic_ai/capabilities/hooks.py#L1134) 遍历这些函数，前一个返回的 `request_context` 会传给后一个。因此 `/api-detail` 也能显示本次新增的提醒。

### 第二步，每次请求从哪里开始

在 [main.py](main.py#L174) 找到 `async with node.stream(run.ctx) as stream`。进入这行时，模型请求节点会准备请求。按下面的顺序打断点。

```text
_run_nodes() → node.stream(run.ctx)
  ├─ SDK 解析本次指令 → memory_instructions()、project_context()
  │    └─ 记忆规则、工作目录、操作系统、日期、AGENTS.md、子 Agent 类型、技能清单、MEMORY.md
  ├─ SDK 调用请求前钩子 → _inject_reminders(ctx, request_context)
  │    ├─ 取出本轮待注入的 ctx.deps.pending_memories
  │    ├─ build_reminder_text(ctx.deps.read_file_state) → ReadFileState.stale_paths()
  │    ├─ _build_task_reminder() → 按需读取 ctx.deps.tasks_store
  │    └─ collect_job_notifications() → build_job_reminder_text() → 本轮只追加一次
  ├─ _save_cache_safe_params() 保存当前请求参数，供分支复用
  ├─ _record_request() 记录这次请求
  └─ 发送给模型 → 若要求调用工具，拿到工具结果后回到上面
```

1. [project_context](agent/core.py#L106) 通过 [environment_context](agent/core.py#L84) 读取当前工作目录下的 `AGENTS.md`。文件可选，空文件、不能读取或无法按 UTF-8 解码时保留环境信息。项目规则作为指令发送给模型，请勿在里面写密钥。注意这里每个模型请求都会重新取值，一次提问也可能触发多次。SDK 对应的调用在 [_agent_graph.py](.venv/Lib/site-packages/pydantic_ai/_agent_graph.py#L4449)。
2. [_inject_reminders](agent/hooks.py#L106) 通过 `ctx.deps.read_file_state` 找到 [main.py](main.py#L150) 传入的 `state.read_file_state`。这就是上一版 `@`、`read_file`、`edit_file` 和 `write_file` 共享的对象。
3. [build_reminder_text](agent/reminders.py#L19) 调用 [stale_paths](agent/file_state.py#L117)。只检查这个会话登记过的路径。没有新变化就返回 `None`，有变化才拼出 `<system-reminder>`。
4. [agent/hooks.py](agent/hooks.py#L117) 创建一条带 `metadata={"is_meta": True}` 的 `ModelRequest`。`request_context.messages` 用来发送当前请求，`ctx.messages` 用来保留这条历史。提醒通过 `UserPromptPart` 传递，终端里的 `◇ system` 是本地显示标签。`is_meta` 帮助 [回放](ui/session_commands.py#L163) 和 [Auto 审查](classifier.py#L34) 区分提醒与用户原话。

### 第三步，为什么要记录两个修改时间

把真实的纳秒时间简写成 `100` 和 `200`。在 [stale_paths](agent/file_state.py#L117) 中观察下面的变化。

| 操作 | 磁盘时间 | `timestamp` 上次已读版本 | `reminded_mtime` 已提醒版本 | 新增提醒 |
| --- | ---: | ---: | ---: | --- |
| 首次读文件 | 100 | 100 | 无 | 否 |
| 用户改完文件，进入下一次请求 | 200 | 100 | 200 | 是 |
| 又一次请求，文件未再变化 | 200 | 100 | 200 | 否 |
| 模型重新调用 `read_file` | 200 | 200 | 无 | 否 |

提醒时不能把 `timestamp` 改成 200，因为模型还没见过新正文。重新读取或用文件工具成功写入时，[record](agent/file_state.py#L76) 会替换整条记录。文件工具自己刚写入的版本就不会再触发提醒。

提醒会检查修改时间，另外用 `missing_paths()` 提示被删除或移动的已读文件。暂时无法访问时跳过。若外部程序改了内容却保留原修改时间，提醒可能漏掉变化。实际编辑前 [_checked_file](agent/tools/file.py#L100) 会核对整份文件的内容摘要，仍能拦住基于旧版本的写入。

### 第四步，哪些东西存进会话

[apply_result](main.py#L63) 把 `injected` 和 `result.new_messages()` 合起来。前者是启动 Agent 之前准备的 `@` 引用和提问，后者包括运行期间新增的提醒、工具步骤和回答。SDK 会合并历史里相邻的请求，若用旧历史的条数截取 `all_messages()`，下一轮可能少存一条提问。因此这里直接追加本轮新增消息，保留原有消息的边界。

动态指令会在下次请求时重新生成。保存前用 `replace(msg, instructions=None)` 清掉请求对象上的指令副本，避免反复把项目规则存进 JSONL。文件变更提醒保留在历史里，`/resume` 回放时跳过它，恢复后仍需重新读取文件才能修改。

### 上下文注入面试题

**为什么有了主动提醒，还需要编辑前校验？** 提醒发生在请求模型之前，用户可能在模型回答时或审批期间再次修改文件。写入前仍要检查版本和已读范围，才能阻止覆盖新内容。

**同一个文件会重复提醒吗？API 重试呢？** 同一个未重读的修改时间只新增一条提醒。重试复用已准备好的请求，旧提醒会跟随历史发送。下一次外部变更可以产生新的提醒。见 [重试和恢复测试](tests/test_context_flow.py#L98)。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_context_flow.py" -v
```

## 主动提问代码带读

当缺少一个影响实现的决定时，模型可以调用 `ask_user_question`。终端显示选择题，等你提交后，模型在同一轮任务里拿到回答，继续执行。

在项目目录运行 `.\start.cmd`，在 `❯` 后输入下面这句。

```text
请只调用一次 ask_user_question 同时问我两题，第一题单选报告格式（Markdown、HTML），第二题多选章节（摘要、明细）。提交后仅复述我的选择，不调用其他工具。
```

| 操作 | 结果 |
| --- | --- |
| 第一题按 ↓ 再按 Enter | 选中 HTML，进入第二题 |
| 按空格，再按 ↑ 移到“其他”，按 Enter | 勾选摘要，同时打开自定义输入框 |
| 输入“风险提示”，按 Enter 保存，再按 Enter 确认本题 | 在提交页核对 HTML、摘要、风险提示 |
| 按 ← 返回修改，或在提交页按 Enter | 提交后模型收到本次问答，继续回答 |

↑↓ 或 j/k 移动光标，←→ 可以跨题切换。漏答时会回到未答题。自定义输入时 Esc 放弃草稿，选择时 Esc 取消整组提问。已提交的回答会发给模型，完成的对话会写入明文会话文件，请勿填写密钥。

### 第一步，模型返回的工具名怎么找到 Python 函数

原来的 `agent/tools.py` 已经拆分为 [file.py](agent/tools/file.py)、[shell.py](agent/tools/shell.py) 和 [ask_user.py](agent/tools/ask_user.py)。原有的 `from agent.tools import read_and_register` 仍然可用，因为 [__init__.py](agent/tools/__init__.py#L6) 统一导入了这些函数。

1. [agent/tools/__init__.py](agent/tools/__init__.py#L35) 把 `Tool(ask_user_question, sequential=True)` 放进 `TOOLS`。这里传的是函数本身。`sequential=True` 让同批提问和审批菜单依次占用终端。
2. [agent/core.py](agent/core.py#L66) 的指令说明何时提问，下面的 `tools=TOOLS` 把工具交给 Agent。框架从[函数名](.venv/Lib/site-packages/pydantic_ai/tools.py#L535) 得到 `"ask_user_question"`，在 [FunctionToolset](.venv/Lib/site-packages/pydantic_ai/toolsets/function.py#L846) 执行 `self.tools[tool.name] = tool`。
3. 模型返回 `ToolCallPart`，包含 `tool_name` 和 `args`。在 [agent/execution.py](agent/execution.py#L10) 推进 `CallToolsNode` 时，SDK 在 [_resolve_tool](.venv/Lib/site-packages/pydantic_ai/tool_manager.py#L958) 按名称查找本次可用的工具。

```python
name = call.tool_name           # "ask_user_question"
tool = self.tools.get(name)
```

4. 框架根据 [Question 和 QuestionOption](agent/tools/ask_user.py#L17) 的类型声明把参数解析成 Python 对象。[权限钩子](agent/hooks.py#L190) 通过 [compute_decision](permissions.py#L238) 得到 `"allow"`，执行 `await handler(args)`。跟到 SDK 的 [call_tool](.venv/Lib/site-packages/pydantic_ai/tool_manager.py#L1549) 和 [await function(*args, **kwargs)](.venv/Lib/site-packages/pydantic_ai/_function_schema.py#L223)，这里的 `function` 就是 `ask_user_question`。

### 第二步，模型提供什么，用户又填什么

例如模型给出的其中一道题，经过参数校验后相当于下面的对象。

```python
Question(
    question="报告格式选哪种？",
    header="报告格式",
    options=[QuestionOption("Markdown"), QuestionOption("HTML")],
    multi_select=False,
)
```

[Question](agent/tools/ask_user.py#L25) 描述题目。[_QuestionState](agent/tools/ask_user.py#L35) 保存用户操作，每道题有独立的 `cursor`、`picks` 和 `custom_text`。这里又用到了 `field(default_factory=set)`，每道题创建自己的集合，勾选第一题不会影响第二题。

进入 [ask_user_question](agent/tools/ask_user.py#L262)。先检查题数在 1–4 之间、每题提供 2–4 个选项，问句和同一题内的选项名称不能重复。格式错误时抛出 `ModelRetry`，让模型修正参数，用户还看不到弹窗。合法时执行下面两行。

```python
async with in_terminal():
    answers = await _Picker(questions).run()
```

`in_terminal()` 把终端临时交给答题菜单。[_Picker.run](agent/tools/ask_user.py#L248) 在 `await self.app.run_async()` 等待用户操作。对比前面的 `Repl._on_enter`，现在 Enter 由 [_Picker._build_app](agent/tools/ask_user.py#L189) 里注册的按键回调处理。

```text
空格 → _on_space() → 多选题添加或移除一个 label
回车 → _on_enter() → 单选记录答案，多选确认本题
                    → _advance() 切换题目或进入提交页
提交页回车 → self.app.exit(result=True)
          → _Picker.run() 返回问句和答案组成的字典
          → ask_user_question() 格式化为字符串
```

### 第三步，为什么提交后模型能接着回答

千问实测这一轮共有 4 条会话消息。在 `/api-detail` 中能看到 2 次模型请求。

| 顺序 | 消息 | 来自哪里 |
| --- | --- | --- |
| 1 | `UserPromptPart` | 用户要求选择报告格式和章节 |
| 2 | `ToolCallPart` | 第一次模型请求返回两道题，工具名是 `ask_user_question` |
| 3 | `ToolReturnPart` | 本地工具返回 HTML、摘要、风险提示 |
| 4 | `TextPart` | 第二次模型请求读到答案，复述用户选择 |

第 2、3 条由 `tool_call_id` 配对。[main.py](main.py#L186) 打印工具返回，下一次模型请求就带上它。`/resume` 只回放记录，答题菜单不会再打开。取消时工具返回“用户取消了提问”，通知模型等待后续指示，不会把已勾选的草稿当作答案提交。

### 主动提问面试题

**为什么把主动提问实现成工具？** 工具可以等待用户输入，返回与这次调用匹配的答案，复用已有的参数校验、工具执行、历史记录和下一次模型请求。模型只输出一句“你想用什么格式？”时，普通文本回复通常会结束本轮。

**选了 HTML 是否意味着允许写文件？** 回答决定报告格式。后续 `write_file` 仍是独立工具调用，按当前权限模式判断。可以在 [写入审批测试](tests/test_ask_flow.py#L128) 里看到拒绝写入后文件未被创建。

想单步跟踪，先看 [问答往返测试](tests/test_ask_flow.py#L78) 和 [自定义输入测试](tests/test_ask_ui.py#L66)。只跑这一节的离线测试可执行下面的命令。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_ask*.py" -v
```

## 任务管理代码带读

先运行 `.\start.cmd`，在新会话中输入下面这句。这个例子只操作任务清单。

```text
只演示任务管理。用 task_create 依次创建“确认需求”“开发接口”“编写测试”，用 task_update 把第一项标为已完成，第二项标为进行中，第三项保持待办并用 add_blocked_by 记录它依赖第二项。最后调用 task_list 核对，简短回答。不要执行任务本身。
```

在临时目录用千问实测，输入框上方出现了三行。

```text
✔ #1 确认需求
▶ #2 开发接口
☐ #3 编写测试
```

输入 `/status` 能看到 `1/3 已完成`。输入 `/new`，空会话的任务面板会收起。再用 `/resume` 选回这次会话，面板恢复。然后可以试试「先用 task_get 查看第 3 项，再用 ask_user_question 问我用 unittest 还是 pytest。只回答依赖和选择，不改进度。」上一版的提问菜单可以和任务工具一起使用。

### 从一次 task_create 追到磁盘

从第一个任务「确认需求」开始，在下面几处打断点。

1. **创建会话。** [main.py](main.py#L268) 调用 `SessionState(model_name=MODEL_NAME)`。[SessionState.__post_init__](ui/session_state.py#L49) 是 dataclass 初始化字段后自动调用的方法。此时 `session_id` 已经有值，所以可以执行 `self.tasks_store = TasksStore(self.session_id)`。新会话要等第一次写任务才创建目录。
2. **给工具传入依赖。** 在 [main.py](main.py#L150) 找到下面这段，跟进 [state.agent_deps()](ui/session_state.py#L56)。[AgentDeps](agent/deps.py#L25) 复用当前会话的读取记录、任务库、文件检查点和后台命令注册表，另带上本轮待注入的记忆。

```python
deps: AgentDeps = state.agent_deps()
if not is_system:
    deps.pending_memories = await recall.inject_memories(user_input, state)
deps.job_notifications = {update.id: update for update in system_jobs}
# 下面是实际传入 agent.iter 的关键参数
async with agent.iter(prompt, message_history=state.history + injected, deps=deps) as run:
    ...
```

3. **模型选择工具。** [core.py](agent/core.py#L61) 用指令告诉模型，复杂工作要跟踪进度，简单问答无需建任务。[tools/__init__.py](agent/tools/__init__.py#L31) 把四个任务工具加入 `TOOLS`。模型只负责传 `subject`、`description` 等业务参数。`ctx` 由框架提供，工具名的查找过程和上节的 `ask_user_question` 相同。
4. **执行创建。** [agent/execution.py](agent/execution.py#L10) 推进工具节点，经过 [权限钩子](agent/hooks.py#L190) 和 [compute_decision](permissions.py#L238)。任务工具只操作当前会话的任务记录，直接放行。[task_create](agent/tools/tasks.py#L28) 拿到的 `ctx.deps.tasks_store` 就是第一步创建的对象。

```python
task_id = ctx.deps.tasks_store.create(subject, description, active_form)
return {"id": task_id, "subject": subject}
```

5. **保存任务。** [TasksStore.create](tasks_store.py#L88) 分配字符串编号 `"1"`，构造 [Task](tasks_store.py#L21)，初始状态为 `pending`。[_write](tasks_store.py#L213) 用 `asdict` 转成字典，再由 [_atomic_write](tasks_store.py#L49) 写同目录临时文件并替换目标文件。写成功才把任务放进内存字典 `self._tasks`。
6. **两边拿到结果。** 模型在下一次请求里收到 `{"id": "1", "subject": "确认需求"}`。终端在 [refresh_tasks](ui/input_ui.py#L208) 调用 [_task_lines](ui/input_ui.py#L171)，通过 `state.tasks_store.list()` 读取内存并绘制面板。进行中的任务优先显示 `active_form`。任务多时面板最多显示 8 行，优先展示进行中和待办项，完整列表可让模型调用 `task_list`。

可以在 `main.py` 看 `id(state.tasks_store)`，在工具函数里看 `id(ctx.deps.tasks_store)`，再在面板里看 `id(self.state.tasks_store)`。同一次会话中三个值相同，这就解释了为什么工具改完状态，面板能看到变化。

### 再看任务 3 如何记录依赖

模型调用 [task_update](agent/tools/tasks.py#L50) 时传入的参数如下。

```json
{"task_id": "3", "add_blocked_by": ["2"]}
```

[TasksStore.update](tasks_store.py#L181) 只修改传入的字段。这里没有传 `status`，所以任务 3 仍为 `pending`。`add_blocked_by=["2"]` 表示任务 3 在等任务 2。`_validated()` 会去重，并把任务 3 同步写到任务 2 的 `blocks` 中。只需提交一次。

**依赖会约束任务状态。** 指向不存在的任务或形成环时更新失败。前置任务未全部完成时，后继任务只能为 `pending`。`task_update(task_id="3", status="deleted")` 经 [delete](tasks_store.py#L193) 删除任务并清理依赖。进度记录不会自动执行任务或授予写权限，完成情况仍需检查测试和工具返回。

### 为什么历史和任务分开存

| 保存位置 | 记录的内容 | 写入时机 |
| --- | --- | --- |
| `~/.my-claude-code/projects/<项目目录>/<会话ID>.jsonl` | 对话、工具调用与当时的返回 | 一轮正常结束后追加 |
| `~/.my-claude-code/tasks/<会话ID>/1.json` | 任务 1 的最新状态 | 创建和更新时立即写入 |
| `~/.my-claude-code/tasks/<会话ID>/.highwatermark` | 删除前已用过的最大编号 | 删除时先保存，防止重启后复用旧编号 |

[/new](ui/session_commands.py#L33) 更换会话编号和任务库，旧文件保留。[/resume](ui/session_commands.py#L139) 从选中编号加载对话和任务，回放时不会重新执行工具。已写入的任务在中断后仍然存在。即使第一轮就中断，只要恢复记录成功写入，仍可从菜单找回原问题。

### 上一版的上下文提醒也用上了

在 [请求前钩子](agent/hooks.py#L106) 中，[_scan_task_turn_counters](agent/hooks.py#L65) 从后往前数模型回复。距离上次 `task_create` 或 `task_update` 至少 6 次模型回复，且距上次任务提醒至少 4 次回复，才会注入 [任务提醒](agent/reminders.py#L31)。从未写过任务或收到过提醒时从会话开头计数。任务列表为空时也可以收到建议，已有任务时只附编号、状态和标题。 规划期间 `_build_task_reminder()` 直接返回 `None`。

计数单位是模型回复。一条用户输入可以触发多次模型回复。`task_list` 和 `task_get` 不会重置写操作计数，本地 `@` 合成的读文件消息不计数，网络重试也不会重复注入提醒。

### 任务管理面试题

**为什么不让面板每次都读 JSON？** 输入框会频繁重绘。任务库在创建和恢复时加载文件，查询使用内存缓存，避免每一帧重复读盘和解析。

**同一条回复中创建三条任务，怎样保证编号有序？** 四个任务工具都设置了 `sequential=True`，同批操作顺序执行。存储层加锁，在 `_commit()` 写入前检查磁盘记录与缓存是否一致，拒绝覆盖已经被改动的记录。回退任务时保留编号高水位。

调试时可以从 [同批创建、更新和查询测试](tests/test_task_flow.py#L57) 进入。按下面的命令单独运行任务相关的离线测试。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_task*.py" -v
```

## 长期记忆代码带读

先问一个问题。执行 `/new` 后，`state.history` 已经是空列表，模型怎么还能说出上个会话的项目代号？

在项目目录运行 `.\start.cmd`，然后逐行试下面的输入。练习会在当前项目下保存一条演示记忆。

```text
请记住我们的演示项目内部代号是「蓝松47」。写入长期记忆主题文件，索引只写主题，不要在索引里写代号本身。保存好后只回复好。
/memory
/new
我们演示项目的内部代号是什么？只回答代号，不要调用工具。
/memory
/dream
```

本机用千问在临时项目里实测，第一轮写了 `project_codename.md` 和 `MEMORY.md`。第二轮看到 `◇ memory 召回记忆：project_codename.md`，接着模型回答“蓝松47”。文件名由模型选择，每次可能不同。这个例子让索引只写主题，所以可以检查模型是否真的看到了正文。

| 保存的内容 | 如何找到 | `/new` 后会怎样 |
| --- | --- | --- |
| 对话和工具结果 | `projects/<项目目录>/<session_id>.jsonl` | 从空历史开始，旧对话可用 `/resume` 恢复 |
| 待办和依赖 | `tasks/<session_id>/<任务编号>.json` | 换一份任务列表 |
| 长期记忆 | `projects/<项目目录>/memory/*.md` | 同一工作目录下继续共享，允许重新召回 |

以上路径都相对于 `~/.my-claude-code/`。[main()](main.py#L268) 启动时调用 [ensure_memory_dir()](memory/store.py#L40)。[memory_dir()](memory/store.py#L21) 只依赖 [session.project_dir()](session.py#L30)，后者根据当前工作目录生成名称，整个计算过程没有用到 `session_id`。用 `/memory` 可以看到完整路径。

### 第一轮，谁把代号写进文件

1. [agent/core.py](agent/core.py#L75) 的 `agent.instructions(memory_instructions)` 把函数交给 Pydantic AI 注册。这和在函数上写 `@agent.instructions` 效果一样。框架准备模型请求时才执行 [memory_instructions()](memory/instructions.py#L5)，取出当前项目的记忆目录和保存规则。
2. 模型根据“请记住”决定调用 `write_file`。它在 [TOOLS](agent/tools/__init__.py#L24) 里注册过。框架按工具名找到这个函数，先调用 [_check_permission()](agent/hooks.py#L190)。[compute_decision()](permissions.py#L240) 对当前记忆目录直属的普通 Markdown 文件返回 `"allow"`，然后 `handler(args)` 才会运行 [write_file()](agent/tools/file.py#L189)。修改现有文件仍须先读取并检查版本。
3. 第一次写入主题正文，第二次更新索引。这里的例子省略了模型生成的说明文字。

```markdown
---
name: 演示项目内部代号
description: 涉及演示项目的内部名称时使用
type: project
---
我们的演示项目内部代号是「蓝松47」。
```

`MEMORY.md` 中对应的一行可以写成 `- [演示项目内部代号](project_codename.md) — 涉及项目命名时查阅`。主题类型有 `user` 用户背景、`feedback` 协作偏好、`project` 项目背景和 `reference` 外部资源。记忆类型和是否值得保存由模型判断。

### 第二轮，从“代号是什么”追到模型请求

1. [cmd_new()](ui/session_commands.py#L33) 清掉对话历史和已召回文件名集合，保留磁盘上的 Markdown。再次回车后，[on_submit()](main.py#L292) → [run_agent_loop()](main.py#L194) → [_run_nodes()](main.py#L135)。
2. [main.py](main.py#L152) 执行 `await recall.inject_memories(user_input, state)`。[inject_memories()](memory/recall.py#L72) 调用 [scan_memory_files()](memory/store.py#L101)，从各主题的文件头读描述，排除空文件、索引和本会话已召回的文件。输入去掉首尾空白后不足 4 个字符或没有候选，直接返回 `[]`。
3. 输入明确提及主题文件名时直接命中。否则先按英文词和中文相邻字排序，默认取前 20 个候选，[_select()](memory/recall.py#L29) 只将本次输入和候选摘要发给模型。最多采用 5 个有效文件名，超时、格式错误或无相关候选时主对话仍能继续。
4. [_build_reminder()](memory/recall.py#L60) 读取选中的正文，最多 200 行、4096 字节，保存超过一天的内容附上核实提醒。`inject_memories()` 返回一个列表，其中每项类似下面这条消息。

```python
ModelRequest(
    parts=[UserPromptPart("<system-reminder>\n…蓝松47…\n</system-reminder>")],
    metadata={"is_meta": True, "memory_file": "project_codename.md"},
)
```

5. 这个列表先放进 [AgentDeps.pending_memories](agent/deps.py#L29)。执行 [node.stream()](main.py#L174) 时，框架先求值 [project_context()](agent/core.py#L117)，把最新索引放入本次指令。随后触发 [@hooks.on.before_model_request](agent/hooks.py#L105) 注册的 `_inject_reminders`，把暂存正文加入请求和运行历史，清空暂存区。工具返回后再次请求模型，只从历史看到这一份正文。
6. 到达 `End` 后，[apply_result()](main.py#L63) 才把本轮消息追加进历史和 JSONL，更新 `state.surfaced_memories`。失败或被打断时，下次还能重新召回。[/resume](ui/session_commands.py#L73) 通过 [surfaced_in()](memory/recall.py#L112) 从已保存的 `memory_file` 重建集合，回放时跳过 `is_meta` 消息。

在这轮实测中，`/status` 显示历史里有 **3 条消息**，分别是用户问题、自动注入的记忆、模型回答。终端回放时只展示问题和回答。想打断点看每个变量，可运行 [test_save_new_recall_and_resume](tests/test_memory_flow.py#L46)。

### 回答结束，后台还在做什么

用户发起的普通对话成功且已离开规划时，[run_turn()](main.py#L313) 调用 [background.schedule(state, new_messages)](memory/background.py#L218)。`state.history` 是整个会话，`new_messages` 是刚结束的一轮。后台繁忙时，等待中的同会话消息会合并，随后由 `_consume()` 依次处理。

- **提炼。** [_run_background()](memory/background.py#L236) 用 [written_memory_files()](memory/store.py#L193) 按 `tool_call_id` 配对工具调用与成功结果。主对话本轮已经写过记忆，就跳过提炼。否则 [_extract()](memory/background.py#L119) 将文件清单和去除自动提醒的会话副本交给 [fork_agent](memory/background.py#L56)，判断有没有值得补记的新信息。后台工具只允许读写本项目的记忆 Markdown，见 [_memory_write_gate()](memory/background.py#L42)。
- **整理。** [dream()](memory/background.py#L184) 在有记忆时，按 [时间和会话数](memory/background.py#L143) 决定是否整理。上次成功整理距今至少 24 小时，且此后有至少 5 个其他会话更新。第一次没有时间标记，只检查会话数。[/dream](ui/commands.py#L382) 传入 `force=True`，手动跳过这两个门槛。整理会合并相似主题、清空已合并的旧文件、修剪索引。
- **退出。** 每次后台运行最多 10 次模型请求、60 秒。退出时 [drain()](memory/background.py#L249) 最多等 60 秒，之后取消仍未完成的任务。工具已经完成的写入会保留。

**费用和隐私。** [/memory](ui/commands.py#L364) 只在本地查看。召回选择、提炼和整理可能产生额外模型请求，沿用当前模型配置，未计入主对话的 `/api-detail` 和 `/status` 用量。后台处理会把对话副本发给模型，可能包含工具读到的内容。记忆与历史都以明文保存在本机，请勿输入密钥。让模型忘记某条记忆时，它会尝试更新正文和索引，已经写进历史的内容仍然存在。

### 长期记忆面试题

**为什么有了 MEMORY.md，还需要单独选文件？** 索引让模型知道有哪些主题，限制为 200 行、25,000 字节。选文件时扫描主题文件的描述，即使索引漏写了一条，也有机会找到正文。未直接命中文件名时，选择步骤可能多一次模型请求，相关性判断也可能遗漏。

**同一条记忆怎样避免重复注入？** 同一轮里，钩子取出后清空 `pending_memories`。同一会话的不同轮次用 `surfaced_memories` 过滤。恢复会话时从元数据重建集合。按文件名去重意味着同名文件更新后，本会话要主动 `read_file` 才能看到新正文。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_memory*.py" -v
```

## 回退功能代码带读

`/rewind` 让你选择一条提问，回到**发出这条提问之前**。两层菜单都可以按 Esc 取消，确认回退会直接修改对应的数据。这个命令在本机执行，无需调用模型。

### 先看一次演练

本机用千问在临时目录做了下面的实验。开始前 `config.py` 只有一行 `PORT = 8000`，目录里还没有 `notes.txt`。想复现可以直接运行下方离线测试，不需要改自己的工程。

```text
你好。请仅回答好，不使用工具。
用 edit_file 将 @config.py 的 8000 改为 9000，然后用 write_file 新建 notes.txt 写入 demo。最后只回答好。
/rewind
```

第一层用 ↑↓ 选中第二条提问，回车。第二层检查文件路径，选择“对话和代码都回退”。下表是实测结果。

| 观察项 | 回退前 | 回退后 |
| --- | --- | --- |
| `config.py` | `PORT = 9000` | `PORT = 8000`，保留原来的 UTF-8 BOM 和 CRLF |
| `notes.txt` | 内容为 `demo` | 不存在 |
| `len(state.history)` | 10 | 2，留下第一轮的提问和回答 |
| `len(state.file_history.checkpoints)` | 2 | 1 |
| 输入框 | 空 | 第二条提问，可以改完再发送 |

### 第一步，提问时先记下历史长度

[SessionState.__post_init__](ui/session_state.py#L49) 根据 `session_id` 创建 [FileHistory](file_history.py#L67)。提交普通问题后，`on_submit()` 调用 [run_agent_loop()](main.py#L194)，检查是否需要压缩上下文，然后执行这一句。

```python
state.make_checkpoint(user_input)
```

第二次输入时，第一轮已经有两条消息，所以 [make_checkpoint()](file_history.py#L163) 创建的 [Checkpoint](file_history.py#L22) 中，`history_index=2`，`prompt` 是第二条问题的完整原文。接下来才进入 `_run_nodes()` 处理 `@` 和记忆召回。这样做，`state.history[:2]` 就能把整轮的引用、工具调用和回答一起撤掉。 [SessionState.make_checkpoint](ui/session_state.py) 同时保存任务快照和计划审批状态。

### 第二步，工具怎么找到这份检查点

```text
state.file_history
    ↓ main.py 调用 state.agent_deps()，传入 state.file_history
agent.iter(..., deps=deps)
    ↓ 模型请求 edit_file 或 write_file，框架检查权限并传入 ctx
edit_file(ctx, ...) 或 write_file(ctx, ...)
    ↓ 两个工具都调用 _save(ctx.deps, ...)
history.track_edit(path, data) → save_versioned(path, data, version)
```

在 [main.py](main.py#L150) 和 [文件工具的 _save()](agent/tools/file.py#L116) 各打一个断点，看 `state.file_history` 和 `deps.file_history`。两处拿到的是同一个对象。

[track_edit()](file_history.py#L122) 上的 `@contextmanager` 让它可以用于 `with`。进入 `with` 时先跑到 `yield`，把首次要改的文件备份成 v1。随后 `with` 中的 `save_versioned()` 真正写盘。如果写入抛出异常，执行会回到 `track_edit()` 的异常处理分支，撤销这次登记。

| 文件 | 首次写入前的 v1 | 回退时如何处理 |
| --- | --- | --- |
| `config.py` | 原文件的字节内容 | 恢复备份，编码和换行也跟着还原 |
| `notes.txt` | `None`，创建前不存在 | 删除本次创建的文件 |

下一次提问时，文件有变化才增加版本号。某个文件在第二轮才首次被修改，此前的检查点里找不到它，[`_content_at()`](file_history.py#L187) 便用 `cp.backups.get(path, 1)` 取回 v1。已有的空文件有自己的备份，回退时会恢复为空文件。

### 第三步，输入 /rewind 后谁调用谁

1. [handle_command()](main.py#L36) 拆出 `"rewind"`，在 [COMMANDS](ui/commands.py#L492) 里找到 `cmd_rewind`。`command.handler(state)` 返回协程，`await` 后进入 [cmd_rewind()](ui/commands.py#L261)。 它将状态和两个菜单函数交给 [ui/session_commands.py](ui/session_commands.py) 的 `rewind()`。
2. [pick_checkpoint()](ui/rewind.py#L195) 从新到旧列出问题。每条下面的 [turn_stats()](file_history.py#L202) 展示该轮开始到下一轮开始的改动，最后一轮与当前磁盘比较。在这个例子里改一行、新增一行，显示 `+2 -1`。
3. 选中后，[diff_stats()](file_history.py#L216) 从当前磁盘往目标检查点计算累计差异。[pick_channel()](ui/rewind.py#L203) 展示将恢复和删除的文件，可用 ←→ 查看长清单。这里操作方向反过来，显示 `+1 -2`。
4. [rewind()](ui/session_commands.py) 在打开菜单和提交前都会检查 `job_registry.busy`，运行、排队或清理中的任务结束后才可回退。选择两者都退时，先恢复文件，再提交会话和检查点。提交失败时会尝试还原已处理的文件。

| 选项 | 执行路径 | 保留的内容 |
| --- | --- | --- |
| 只回退代码 | [rewind_files()](file_history.py#L245) 再核对预览，恢复或删除文件 | 对话和检查点都保留 |
| 只回退对话 | [rewrite_messages()](session.py#L148) 重写 JSONL，移除所选及更晚的检查点，恢复检查点中的任务和审批记录 | 当前磁盘上的工程文件保持原样 |
| 对话和代码都回退 | `rewind_files(..., finish=save_conversation)`，文件恢复后调用 [save_conversation()](ui/session_commands.py#L280) | 所选提问之前的对话和文件版本 |

成功回退后，文件工具清空读取记录，后续编辑已有文件要重新读取。回退对话时，[_replace_history()](ui/session_commands.py#L70) 根据剩余消息重算 token 和已召回的记忆，清空 `/api-detail`。`state.pending_input = cp.prompt` 把原问题交给 [Repl._finished()](ui/input_ui.py#L541)，后者把文字填回输入框，等待你按回车。已经产生的 API 费用不会改变。

### 回退范围和存储位置

- 代码回退跟踪 `write_file`、`edit_file` 和 `commit_edits` 经文件历史登记的修改。命令、外部工具、未跟踪文件和长期记忆不会跟着恢复。检测到外部冲突或备份不可读时会禁用代码回退。
- 对话回退使用提问前的任务和计划审批快照，旧检查点没有快照时保留现状。只退代码时保留对话和任务。恢复时重新校验已批准计划的内容，版本不符会回到草稿，避免沿用旧批准记录。
- [检查点持久化](file_history.py#L308) 位于 `~/.my-claude-code/projects/<项目目录>/file-history/<session_id>/`。`checkpoints.json` 保存提问、历史位置和版本映射，备份按内容摘要命名。原文和备份均为明文，截断历史后旧备份仍可能存在。
- `/new` 换一份检查点。[/resume](ui/session_commands.py#L140) 按会话 ID [重新加载](file_history.py#L326) 已有检查点。退到首轮之前时，空会话暂时从恢复列表隐藏，重新提问并成功保存后就会再次出现。

### 回退面试题

**为什么记录 `len(state.history)`，不直接删除最后两条消息？** 一轮可能包含多次模型请求、工具结果、`@` 引用和自动提醒。实测第二轮增加了 8 条消息。记下提问前的长度，回退时一次切片即可得到完整的前几轮。

**如何防止误删用户后来修改的文件？** 记录工具写入后的内容摘要。回退时比较当前内容和预期版本，确认后再核对执行计划。文件冲突时保留当前文件，用户仍可只撤销对话。

离线演练入口为 [test_both_after_resume_restores_before_mentions_and_recall](tests/test_rewind_flow.py#L68)。它还会创建任务、召回记忆，再切换会话并恢复，方便检查每个对象的变化。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_rewind*.py" -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_file_history.py" -v
```

## 上下文压缩代码带读

`/compact` 把当前会话的旧消息存档，后续请求只携带交接摘要、恢复的文件片段和之后的新对话。**手动和自动压缩都会保留已有的 `/rewind` 检查点。** 项目文件、任务列表和长期记忆保持原样。

### 先在新会话试一次

启动 `.\start.cmd` 后逐行输入。下面的代号只用于这次演练。

```text
/new
阅读 @requirements.txt 。本次会话的临时代号是蓝松47，不写入长期记忆。只回复收到。
/status
/compact 重点保留临时代号和依赖版本
/status
刚才的临时代号是什么？pydantic-ai-slim 锁定的版本是什么？
```

想看清哪些数据经过了压缩，可在第二次 `/status` 后执行 `/new` 和 `/resume`，选回带“已压缩”标记的会话再追问。磁盘上的存档不会单独显示在菜单里。

### 第一步，命令名和补充要求如何分开

在 [handle_command()](main.py#L36) 打断点，输入 `/compact 重点保留临时代号和依赖版本`。`split(maxsplit=1)` 只切一次，命令名为 `"compact"`，剩下的整段文字是 `args`。

```python
command = COMMANDS.get(cmd_name)
result = command.handler(state, args) if command.takes_args else command.handler(state)
```

[COMMANDS 里的注册项](ui/commands.py#L493) 将 `"compact"` 对应到 [cmd_compact](ui/commands.py#L265)，并设置 `takes_args=True`。所以这次调用等价于 `await cmd_compact(state, "重点保留临时代号和依赖版本")`。函数再执行 `await compact.run_compact(state, custom_instructions=args)`。直接输入 `/compact` 时，`args` 是空字符串。

### 第二步，谁负责写摘要

打开 [run_compact()](compact.py#L150)。它把补充要求加到摘要提示词后面，传给独立的 [summarizer](compact.py#L45)。

```python
window = context_window(summarizer.model)
history = fit(state.history, window, overhead=len(prompt) + 512)
result = await summarizer.run(
    prompt, message_history=history, usage_limits=UsageLimits(request_limit=1),
    model_settings={"max_tokens": min(COMPACT_OUTPUT_RESERVE, window // 4)},
)
summary = extract_summary(result.output)
```

`summarizer` 复用模型配置，不注册工具，最多请求一次。`fit()` 先按上下文窗口整理发给模型的历史，超长时可能裁剪。原始历史另行完整存档。[extract_summary()](compact.py#L79) 提取正式摘要，结果不完整或无法校验时保留旧历史。

### 第三步，如何让模型继续读文件、改代码

摘要可能省略空格和换行。`edit_file` 要精确匹配原文，所以程序单独恢复最近的文件。

1. [ReadFileState.paths()](agent/file_state.py#L109) 返回从旧到新的文件路径。[restore_file_messages()](mentions.py#L135) 优先尝试最近访问的文件，重新读取当前磁盘版本，把带行号的文本重新包装成 `read_file` 调用和结果。最多恢复 5 个文件，合计不超过 30,000 个字符。超预算、缺失、常见密钥文件以及指向其他位置的链接会跳过。
2. 局部读取只恢复原有行范围。只有成功放进新历史的文件才会登记到新的 `ReadFileState`。如果之后又执行了 `/resume`，会重新清空读取记录，修改文件前仍需显式读取。
3. [archive_session()](session.py#L196) 把旧会话存到 `~/.my-claude-code/projects/<项目目录>/compact-history/`。[`_build_history()`](compact.py#L112) 组装新历史，再由 [rewrite_messages()](session.py#L148) 整体替换当前会话文件。

只恢复一个文件时，新的 `state.history` 有四条消息。

| 顺序 | 消息 | 用途 |
| --- | --- | --- |
| 1 | `ModelRequest` | 说明资料来源，给出完整记录的存档路径。元数据保存首问标题和压缩前的累计用量。 |
| 2 | `ModelResponse(ToolCallPart)` | 在本机构造的 `read_file` 调用。 |
| 3 | `ModelRequest(ToolReturnPart)` | 刚从磁盘读出的正文，与上一步的工具 ID 配对。 |
| 4 | `ModelResponse(TextPart)` | 模型生成的正式摘要。 |

没有恢复文件时只保留首尾两条。最后一条是模型回复，所以刚压缩完就能 `/resume`。自动生成的这些消息都带有 `is_meta` 标记，权限审查不会把摘要当成用户授权。压缩会把当前检查点关联到这次存档，清空已召回文件名集合和最近一次主模型请求日志。下一轮仍能按需召回项目记忆。

### 第四步，自动压缩什么时候触发

普通提问经过 [run_agent_loop()](main.py#L194) 时，按下列顺序执行。

```text
auto_compact_if_needed(state)
    ├─ 低于阈值 → 直接继续
    └─ 达到阈值 → run_compact(state)
state.make_checkpoint(user_input)
_run_nodes() → 处理本轮 @ 引用和记忆 → 请求主模型
```

[context_tokens()](compact.py#L57) 用最近一次主模型回复的输入和输出估算当前用量。[compact_threshold()](compact.py) 根据当前模型的上下文窗口和预留空间计算阈值。例如窗口 131,072，预留 20,000 和 10,000，阈值为 101,072 个 token。检查在新一轮输入前执行，单轮工具循环中的请求另有输入预算保护。

自动压缩失败会沿用原历史继续问答。连续失败 3 次后暂停，可以用 `/compact` 手动重试。压缩成功、`/new`、`/resume` 或成功回退都会重置失败计数。

### 实测和面试题

临时项目中预置了 6 轮模拟测试报告，用千问连续问两次相同的批次和端口问题。为验证自动路径，仅在测试期间把阈值改为上轮估算值 9,841。两次都答出“青桐52、8317”。主模型输入从 9,827 降到 3,336 tokens，生成摘要这一步另用了 7,449 个输入 tokens。短对话可能越压越长，适合在需要继续多轮工作时使用。

**为什么不能用累计 token 判断是否该压缩？** 每次请求都会重复携带部分旧消息。累计值会把这些内容反复计入。[total_tokens()](compact.py#L65) 用于统计已发生的用量，包含摘要请求。刚压缩后，`/status` 暂时显示上下文估算暂无数据，等下次主模型回复再更新。

**为什么自动压缩必须在创建检查点前执行？** 假设旧历史有 15 条，压缩后只有 2 条。本轮的回退位置应记为 `2`。先建检查点会把新问题误归入旧存档，回退时会取出压缩前的 15 条消息。新问题也要等压缩结束再传给主模型，避免在摘要和当前提问里出现两次。

**注意隐私和费用。** 压缩会额外把当前会话发给已配置的模型。原始存档是本机明文 JSONL，可能包含工具读到的文件内容。摘要有可能遗漏细节，必要时可查看程序打印的存档路径。

离线调试可以从 [手动压缩、恢复和回退](tests/test_compact_flow.py#L124) 或 [自动压缩后创建检查点](tests/test_compact_flow.py#L187) 开始。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_compact*.py" -v
```

## 跨压缩回退代码带读

假设 `demo.py` 的原始内容为 `PORT = 8000`。先让模型读文件，再输入 `把 @demo.py 的端口改为 9000`。等 `edit_file` 成功后，输入 `/compact`。继续问一句，再压缩一次。运行 `/rewind`，找到带有 `[压缩前 · 时间 · 短编号]` 的改端口提问。

| 选择 | 端口 | 对话和检查点 |
| --- | --- | --- |
| 只回退代码 | 8000 | 保留第二次压缩后的对话和所有检查点 |
| 只回退对话 | 9000 | 恢复到提出修改前，原问题回填到输入框 |
| 对话和代码都回退 | 8000 | 恢复到提出修改前，原问题回填到输入框 |

### 在这四处打断点

1. [run_agent_loop()](main.py#L194) 在处理提问前执行 `state.make_checkpoint(user_input)`。假设此时有 4 条消息，[Checkpoint](file_history.py#L22) 就记下 `history_index=4`。`backups` 另存文件版本号。
2. [run_compact()](compact.py#L177) 将原始消息写入存档 A。[rewrite_messages()](session.py#L148) 写完摘要后才调用 `save_checkpoints()`。这里传入的 `lambda` 会执行 [bind_archive()](file_history.py#L275)，给尚未归档的提问填上 `archive_name` 和 `archive_digest`。下一次压缩只把新增提问绑定到存档 B。
3. [cmd_rewind()](ui/commands.py#L261) 先让用户选提问，再预览文件变化、[确认范围](ui/rewind.py#L203)。选了回退对话时，[_history_before()](ui/session_commands.py#L198) 通过 [load_archive()](session.py#L228) 校验并读取 A，返回 `source[:4]`。只退代码时，[rewind_files()](file_history.py#L245) 直接使用文件版本，无需解析旧对话。
4. 涉及对话时，[drop_from()](file_history.py#L287) 移除所选提问及其后的检查点。A 中更早的提问重新归入当前会话，继续提问再压缩时会一起存入新档。会话 ID 不变。再次 `/resume` 也能读到这些位置。

**面试题：只保留 `history_index` 为什么还会退错？** 压缩会重建消息列表。原始对话的前 4 条可能是读文件的过程，压缩后前 4 条却可能包含修改完成的摘要。存档名确定取哪一段，消息下标确定截到哪里，文件版本号确定恢复哪些内容。

存档缺失或内容校验失败时，该段只能尝试回退代码。文件也有冲突时只能取消。检查点保存失败时，程序会尝试恢复原会话和已经回退的文件。旧版已清空的检查点缺少准确的文件版本映射，无法从对话原文补建。存档仍以明文保存在本机，回退不会删除它。

离线跟读可运行[连续压缩、回退并重新提问](tests/test_compact_flow.py#L213)和[存档损坏与写入失败](tests/test_archive_rewind.py)的测试。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_compact_flow.py" -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_archive_rewind.py" -v
```

## MCP 工具调用代码带读

这次用 Context7 查询 FastAPI 的文档库 ID。MCP 是模型上下文协议，允许编程助手向外部服务询问有哪些工具、调用其中一个并接收结果。这个项目里，Python 程序负责连接服务，模型负责选择工具和填写参数。

### 先跑一遍

项目的 [.mcp.json](.mcp.json) 已配置 Context7。用 `.\start.cmd` 启动，依次输入下面三行。第二行出现权限确认时核对工具名和参数，选择“仅允许本次”。

```text
/mcp
只调用一次 mcp__context7__resolve-library-id，参数使用 {"libraryName":"FastAPI","query":"FastAPI basic example"}，只回答 FastAPI 的文档库 ID。
/api-detail
```

实测 `/mcp` 列出 `mcp__context7__resolve-library-id` 和 `mcp__context7__query-docs`。这次提问中，千问第一次请求选择了前者，收到工具结果后，第二次请求回答 `/websites/fastapi_tiangolo`。搜索结果可能变化。`/api-detail` 的 `tools` 是可选清单，实际调用看终端的 `tool_call` 和 `tool_return`。

### 第一步，程序启动时找到了什么

1. [main()](main.py#L334) 调用 [startup(..., lazy=True)](mcp_servers.py#L291)。[load_servers()](mcp_servers.py#L175) 先读 `~/.my-claude-code/mcp.json`，再读当前目录 `.mcp.json`。同名服务以项目配置整项覆盖，修改后需重启。默认先加载配置，按需连接。
2. 看到服务名时，[prepare()](mcp_servers.py) 选择对应服务。独立关键词 `MCP` 选中全部，接着追问一轮仍可使用。[_build_server()](mcp_servers.py#L125) 按 `url` 构造 HTTP 客户端，或按 `command` 构造 `StdioTransport` 与子进程通信。
3. [`_connect(record)`](mcp_servers.py#L226) 进入连接上下文，执行 `await server.list_tools()`。成功后由 `AsyncExitStack` 持有连接，`record.status` 变为 `"connected"`。选中的服务可并发连接，连接和发现默认每个服务最多等 30 秒。失败后有重连等待期。
4. 输入 `/mcp` 时，[handle_command()](main.py#L36) 先调用 `prepare("/mcp")`，按 [COMMANDS 注册项](ui/commands.py#L499) 调用 [cmd_mcp(state)](ui/commands.py#L342) 展示服务状态和工具清单。它会尝试连接，并在本次进程持续启用这些服务，不请求模型。单个服务失败不影响内置工具。

### 第二步，模型怎么找到 Python 项目里没有定义的函数

内置工具在 [Agent 构造时](agent/core.py#L70) 通过 `tools=TOOLS` 注册。外部工具则在每轮 [`_run_nodes()`](main.py#L157) 中传入。

```python
async with agent.iter(
    prompt, message_history=state.history + injected, deps=deps,
    toolsets=mcp_servers.active_toolsets(),
    usage_limits=UsageLimits(
        request_limit=env_int("REQUESTS", 100),
        total_tokens_limit=env_int("TURN_TOKENS", 1_000_000),
    ),
) as run:
```

[active_toolsets()](mcp_servers.py#L314) 只取本轮可见且连接成功的服务。把 `context7` 代入 [tool_prefix()](mcp_servers.py#L221)，返回值是 `"mcp__context7_"`。本机 Pydantic AI 2.81.0 的 [PrefixedToolset.get_tools()](.venv/Lib/site-packages/pydantic_ai/toolsets/prefixed.py#L24) 会在前缀和原名之间再补一个下划线。

```text
原名                         resolve-library-id
交给模型和权限系统的完整名称   mcp__context7__resolve-library-id
发给 Context7 的名称          resolve-library-id
```

### 第三步，谁决定允许调用，谁发出请求

1. 模型返回 `ToolCallPart`，主循环通过 [`await run.next(node)`](agent/execution.py#L10) 推进工具节点。框架解析参数后进入[工具执行钩子](.venv/Lib/site-packages/pydantic_ai/tool_manager.py#L886)。
2. [`capabilities=[hooks]`](agent/core.py#L72) 把钩子注册到主 Agent。[`@hooks.on.tool_execute`](agent/hooks.py#L189) 将 `_check_permission()` 绑定到执行阶段。它把完整工具名和参数交给 [compute_decision()](permissions.py#L247)。默认模式和 `acceptEdits` 首次调用需确认，`plan` 逐次询问，`auto` 会先审查，`bypass` 直接放行。拒绝时返回拒绝信息，服务收不到这次工具调用。
3. 允许后执行 [`await handler(args)`](agent/hooks.py#L253)。框架的 [PrefixedToolset.call_tool()](.venv/Lib/site-packages/pydantic_ai/toolsets/prefixed.py#L35) 去掉前缀，再由 [MCPToolset](.venv/Lib/site-packages/pydantic_ai/mcp.py#L1724) 发送工具名和参数。返回的 `ToolReturnPart` 会参与下一次模型请求。结束后 [apply_result()](main.py#L63) 统一保存本轮消息。

### 启动、退出和授权范围

- 项目里的 `command` 会在工具调用前启动进程，所以 CLI 会先[单独确认启动](main.py#L258)。用户级配置中的本地程序按已配置项启动。子进程的标准错误写入 `~/.my-claude-code/mcp-logs/<服务名>.log`。
- HTTP 服务也按需连接。`include_instructions=False` 关闭服务指令注入。外部工具结果受长度和调用时限约束，返回的内容仍需谨慎对待。使用前核对服务来源及将发送的参数，凭据不要提交到项目。`/rewind` 无法撤销外部操作。
- `/new` 和成功的 `/resume` 会清空本会话的放行名单，连接继续复用。程序退出时，[finally](main.py#L355) 调用 [shutdown()](mcp_servers.py#L322) 统一断开连接。摘要生成和后台记忆任务没有挂载这组工具。

**面试题：如果外部工具也叫 `read_file`，会直接获得内置只读工具的权限吗？** 不会。权限判断拿到的是 `mcp__demo__read_file`，它不会命中内置的 `read_file` 白名单。只有获得授权，框架才去掉前缀并调用外部服务。[离线端到端测试](tests/test_mcp_flow.py#L69) 用一个真实的本地子进程演示了会话授权、切换会话和拒绝调用。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_mcp*.py" -v
```

## 后台任务代码带读

`task_create` 把待办写进任务列表。`run_command(..., run_in_background=True)` 则真的启动一个系统进程。前者用 `task_list` 看进度，后者用 `/jobs` 看状态和日志。

### 先在终端试一次

运行 `.\start.cmd`，把下面第一行作为问题发给助手。核对审批菜单中的命令，选择“仅允许本次”。拿到编号后输入 `/jobs`，再等任务结束。

```text
请用 run_command 在后台执行 python -c "import time; print('start', flush=True); time.sleep(15); print('done')"，设置 run_in_background=true。先回复任务编号，等通知来了再汇报结果，不要轮询。
/jobs
```

`/jobs` 会显示类似 `b12345678 [running]` 的记录和日志路径。运行中可以再问其他问题。成功时状态变为 `completed`，退出码为 `0`。还可以让助手使用 `read_file` 阅读日志。如果想提前结束，在任务运行时输入“用 job_kill 终止后台命令 b12345678”，把示例编号换成实际编号。

想体验手动切换，可以再让助手**前台**运行相同命令。在 Working 行出现 `Ctrl+B` 提示后，10 秒内按下组合键。等待命令时按 Esc 则会终止当前前台命令。

### 第一步，命令怎么拿到本会话的注册表

1. [SessionState.__post_init__](ui/session_state.py#L53) 用 `session_id` 创建一份 [JobRegistry](background_jobs.py#L202)。提问时，[`_run_nodes()`](main.py#L150) 把同一个对象传入 [AgentDeps.job_registry](agent/deps.py#L33)。
2. [TOOLS](agent/tools/__init__.py#L26) 注册 `run_command` 和 `job_kill`。模型只需提供 `command` 和 `run_in_background`，Pydantic AI 会注入 `ctx`。[权限钩子](agent/hooks.py#L190) 先按原有规则检查命令，放到后台也要经过审批。
3. 在 [run_command()](agent/tools/shell.py#L74) 打断点，查看 `ctx.deps.job_registry`。它就是第 1 步创建的对象。

```python
registry = ctx.deps.job_registry
job = await registry.spawn_shell(command, background=run_in_background)
```

### 第二步，为什么命令还没结束就能继续聊天

[spawn_shell()](background_jobs.py#L337) 经 `_spawn_process()` 预留进程名额，合并标准输出和错误输出，登记 [Job](background_jobs.py#L64)，再启动 [`_watch_process()`](background_jobs.py#L381)。监听协程从管道读输出、写日志，最后等待退出码。工具拿到 `Job` 后根据运行方式决定何时返回。

| 操作 | 工具怎样返回 | 命令后来怎样处理 |
| --- | --- | --- |
| 默认前台 | [等待 foreground_done](agent/tools/shell.py#L92)，完成后返回输出 | 超过默认的 10 秒或用户打断时终止，普通前台结果不额外通知 |
| 直接后台 | 立即返回编号和日志路径 | 继续运行，结束后自动通知 |
| 前台按 Ctrl+B | [按键回调](ui/input_ui.py#L288) 调用 [move_to_background()](background_jobs.py#L518)，设置 `background=True` 并唤醒前台等待者 | 原进程继续运行，编号和日志路径保持不变 |
| 提前终止 | [job_kill()](agent/tools/shell.py#L110) 按编号查找本会话的后台进程 | [kill()](background_jobs.py#L524) 终止进程树，标记 `killed`，不再发送完成通知 |

### 第三步，命令结束后谁通知模型

1. `_watch_process()` 拿到退出码，`0` 对应 `completed`，非零对应 `failed`。此时没有直接请求大模型。
2. **模型还在处理问题时**，[主 Agent](agent/core.py#L72) 注册的 [`@hooks.on.before_model_request`](agent/hooks.py#L105) 在下一次请求前检查完成状态，将 `<task-notification>` 附在请求里。
3. **输入框空闲时**，[watch_jobs()](main.py#L243) 每半秒检查一次，有子 Agent 审批时先处理审批。[submit_job_notifications()](main.py#L233) 选出首次通知的任务，把正文和对应的任务一起交给 [submit_system()](ui/input_ui.py#L478)。这里的 `partial` 提前绑定了 `jobs` 参数，稍后输入框执行 `handler(text)` 时就会调用 [on_system(text, jobs=...)](main.py#L302)。这一轮会额外请求模型，保留草稿，并通过 `is_system=True` 跳过检查点、`@` 解析和记忆召回。通知标记为 `is_meta`，不能替用户授权。

### 第四步，模型请求失败后怎样补发

假设后台命令 `echo result` 已经结束。输入“查看进度”时，模型服务连续返回 4 次 HTTP 503。等服务恢复后输入“继续”。可以跟着[离线测试](tests/test_job_flow.py#L140)看同一个任务的变化。

| 时机 | `notification_attempted` | `notified` | 接下来会发生什么 |
| --- | --- | --- | --- |
| 命令刚结束 | False | False | 忙时可随模型请求发送，空闲时可主动唤醒 |
| 输入框接受通知，或请求前钩子把它加入本轮消息 | True | False | 等待本轮完成，空闲监听不再为它单独发起请求 |
| 请求重试耗尽、流中断或按 Esc 取消 | True | False | 保留通知，下一轮主 Agent 请求时补发 |
| 整轮成功并且保存成功 | True | True | 后续不再追加这条通知 |

1. [pending_notifications()](background_jobs.py#L542) 只查询待发送任务。[build_job_reminder_text()](agent/reminders.py#L46) 生成的通知包含状态和日志路径，模型需要详情时才读取正文。输入框拒绝排队时两个标志都保持原值。
2. [请求前钩子](agent/hooks.py#L111) 调用 [collect_job_notifications()](agent/deps.py#L47)。本轮的 `job_notifications` 字典按任务 ID 去重，空闲轮已携带的任务在 [创建依赖时](main.py#L154) 就登记好了。网络重试复用原请求，工具执行后再次请求模型也不会追加第二份。
3. [run_agent_loop()](main.py#L216) 在 `apply_result()` 之后检查 `state.finish_turn()`。只有成功保存，才确认本轮已注入的通知。回答期间刚完成、尚未送入请求的任务会继续等待。请求失败或取消时，下轮重新收集未确认的通知，原命令不会重启。

**面试题　为什么不在第一次模型请求成功时确认？** 第一次响应可能只要求调用工具。后续请求或保存失败时仍要保留补发机会。模型可能已经看过失败轮次中的通知，因此只能保证一轮内不重复追加，无法保证服务端只接收一次。任务状态和待发记录会写入本地。

**会话边界。** `/new`、成功切换会话和退出会终止原会话中运行的命令。取消切换保留原命令。`/compact`、`/rewind` 不会重启或撤销命令。日志在 `~/.my-claude-code/jobs/<session_id>/<job_id>.log`，前台也写日志，请避免在命令中写密钥。`JobRegistry._restore()` 恢复任务记录，异常退出后仍标为运行中的旧任务会记为失败，不自动重放，待发通知等用户再次提问时处理。

离线演练可以从[进程和超时](tests/test_background_jobs.py)、[Ctrl+B 键盘测试](tests/test_job_ui.py)以及[忙时通知](tests/test_job_flow.py#L52)和[空闲唤醒](tests/test_job_flow.py#L92)开始。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*job*.py" -v
```

## 子 Agent 代码带读

先运行 `.\start.cmd`，在提示符下输入 `/agents`。这个命令只查本地类型表。接下来可以用当前项目试一次委派。

```text
请明确调用 run_agent，使用 explore 阅读 main.py、agent/deps.py 和 background_jobs.py。
找出后台通知失败后为什么还能补发。先告诉我任务编号，等报告到了再按函数调用顺序解释。
```

输入 `/jobs` 可以看运行状态。两个工具都能创建后台任务，区别在于任务里执行的代码。

| 在哪里创建 | 被调度的工作 | 主 Agent 第一次拿到的内容 | 后续通知 |
| --- | --- | --- | --- |
| [spawn_shell](background_jobs.py#L337) | 操作系统子进程执行命令 | 后台命令编号 `b…`、日志路径 | 状态、退出码和日志路径 |
| [spawn_agent](background_jobs.py#L436) | 协程执行独立的模型与工具循环 | 子任务编号 `a…`、日志路径 | 状态、日志路径和 `<result>` 报告 |

### 跟着一次端口调查走

下面用[离线测试](tests/test_subagent_flow.py#L71)里的输入“请查端口，主会话备注蓝松”。测试创建了一个临时 `config.py`，内容有 `PORT = 8000` 和一行只供调查的注释。两个模型都用 `FunctionModel` 模拟，工具、文件、日志和任务调度走真实代码。可在项目根目录运行，不需要请求模型服务。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_subagent_flow.py" -k parent_delegates -v
```

**第一步，模型怎么知道有 explore 可用？**

[main()](main.py#L280) 启动时调用 [load_agent_types()](subagents.py#L172)。内置的 [explore、plan 和 general](subagents.py#L117) 都是 `AgentType` 实例。创建每个实例时，dataclass 自动调用 [__post_init__()](subagents.py#L104)，将工具名字映射到函数，创建该类型的 `Agent`。同一类型的多次委派复用 Agent 定义，每次运行都新建上下文。

| 查询入口 | 谁调用 | 结果给谁 |
| --- | --- | --- |
| [cmd_agents](ui/commands.py#L329) | 用户输入 `/agents`，本地命令表按名称查找 | 终端看到类型、工具、来源和已设置的请求上限 |
| [project_context](agent/core.py#L106) | `@agent.instructions` 在模块导入时注册，Pydantic AI 准备主请求时调用 | 主模型在指令中看到 [format_agent_listing()](subagents.py#L201) 返回的清单 |

**第二步，字符串怎么找到 Python 函数？**

[测试里的主模型](tests/test_subagent_flow.py#L89) 发出了工具调用。可以把它看成以下数据。

```json
{
  "tool_name": "run_agent",
  "tool_call_id": "delegate",
  "args": {
    "description": "调查端口",
    "prompt": "请读 config.py，报告服务端口。",
    "agent_type": "explore"
  }
}
```

1. [TOOLS](agent/tools/__init__.py#L29) 注册函数 `run_agent`。主循环[推进 CallToolsNode](agent/execution.py#L10) 时，SDK 按工具名查找函数并注入 `ctx`，经权限钩子进入 [run_agent()](agent/tools/agents.py#L11)。
2. 函数再查 [get_agent_type("explore")](subagents.py#L193)，得到包含 `.agent` 和 `.tool_names` 的配置对象。未知类型抛出 `ModelRetry`，模型可以更正参数。
3. 子 Agent 在 [自己的工具表](subagents.py#L84) 中按 `"read_file"` 找到实际的 [read_file()](agent/tools/file.py#L30)。该表没有 `run_agent`，所以没有递归委派入口。

**第三步，为什么工具返回时调查可以还没完成？**

在 [agents.py](agent/tools/agents.py#L60) 和 [background_jobs.py](background_jobs.py#L462) 各打一个断点。

```python
async def run(job):
    await subagents.run_subagent(atype, prompt, job, parent_deps)

job = await registry.spawn_agent(description, run)
```

这里把函数 `run` 当作参数传入。它记住了外层的 `atype`、`prompt` 和 `parent_deps`。等注册表分配好任务编号，再由 [_watch_agent()](background_jobs.py#L469) 调用 `await run(job)`，这个 `job` 就是刚登记的对象。

```text
run_agent → spawn_agent → 创建 Job 并登记 → loop.create_task(...)
                         ├─ 主循环拿到任务编号，继续回答
                         └─ _watch_agent → run(job) → run_subagent → run_agent_job → _run_nodes
```

`tool_call_id="delegate"` 将主模型的工具调用和即时返回配对。`job.id` 是后台任务编号，供 `/jobs`、`job_kill`、日志和完成通知使用。测试让子模型先等一个信号，可以在 [这里](tests/test_subagent_flow.py#L108) 看见主模型已经回答，子任务仍为 `running`。

**第四步，哪些数据隔离，哪些数据共享？**

打开 [run_subagent()](subagents.py#L295) 、[run_agent_job()](subagents.py#L304) 和子任务的 [_run_nodes()](subagents.py#L253)。普通子 Agent 调用 `agent.iter(prompt, deps=deps, ...)` 时只传委派指令，`message_history` 和 `toolsets` 都是 `None`。测试里的子模型收到“请读 config.py，报告服务端口。”，没有收到“蓝松”。

| 数据 | 子 Agent 的实际取值 | 原因 |
| --- | --- | --- |
| 类型指令、环境 | 类型正文和 [environment_context()](agent/core.py#L84) | 共享当前目录、系统、日期和 AGENTS.md，省去主对话、记忆索引和待办指引 |
| 文件读取记录 | 新的 `ReadFileState()` | 主模型读过文件，子模型仍要自己读后才能编辑 |
| 后台命令 | [registry.child(job)](background_jobs.py#L290) | 子命令只向该子 Agent 报告，子任务退出时清理剩余进程 |
| 检查点 | `parent_deps.file_history` | 用文件工具写入的变更能由主会话回退。并行写入经过[同一把锁](file_history.py#L122)并复核文件版本 |
| 权限 | 当前会话模式和工具授权 | 允许派发任务后，里面的每一次工具调用仍独立检查 |

**第五步，子 Agent 要写文件，谁来问用户？**

换用 [general 创建 report.txt 的测试](tests/test_subagent_flow.py#L151)。[sub_hooks](subagents.py#L33) 把 `check_sub_permission` 注册到子 Agent 的工具执行阶段。Pydantic AI 校验工具参数后调用它。在默认模式下写普通项目文件需要确认。

```text
子任务    check_sub_permission → _request_user_approval → await future
主界面    watch_jobs → pop_pending_approval → submit_approval → prompt_approval
用户      选择仅允许本次 → future.set_result("once")
子任务    await future 得到 "once" → await handler(args) → write_file
```

[future](agent/sub_permissions.py#L38) 是一次审批对应的答复对象，等待它只会暂停发起请求的协程。主界面[空闲时取队列](main.py#L243)，[菜单回填答复](ui/input_ui.py#L489)，不会覆盖输入草稿。拒绝时不会执行写入。Auto 模式下的审查也不会把主模型写给子 Agent 的任务说明当作用户本人的授权。

内置 `explore` 和 `plan` 都只拿到 `read_file`、`run_command`，后者还受[只读命令规则](agent/sub_permissions.py#L67)限制，在 bypass 模式下也生效。这些工具使用当前用户的操作系统权限，工作目录没有沙箱隔离。自定义类型如果只需要查看指定文件，建议只配置 `read_file`。

**第六步，主模型如何拿到最终报告？**

子循环把工具调用、工具返回和文字写到日志，[每次只追加新消息](subagents.py#L226)到独立 JSONL。正常结束时将输出赋给 `job.result`，随后 `_watch_agent` 将任务标记为 `completed`。如果子任务报错，状态为 `failed`，通知只报告异常类型。手动终止会取消协程并清理进程，不再发送完成通知。

[build_job_reminder_text()](agent/reminders.py#L46) 对报告做 XML 转义，把正文放入 `<result>`。忙时随主模型下一次请求注入，空闲时由监听器唤醒主模型。仍然等[主轮成功](main.py#L216)才确认。本例特意让接收报告的请求失败一次，再输入“请重试”。补发的报告保留原任务编号，子 Agent 没有重新跑。

- 主会话和子任务共用 [agent/model.py](agent/model.py) 里的模型配置，子任务会独立消耗模型额度。`/api-detail` 只记录主 Agent 这一轮的请求。
- `/jobs` 显示人可读的日志位置。完整子对话在 [session.subagent_file()](session.py#L359) 指向的项目存储目录下，路径为 `<主会话ID>/subagents/agent-<任务ID>.jsonl`，同目录的 `.meta.json` 记录类型和任务描述。这些文件是明文，避免把密钥写入任务、报告或工具参数。
- `/new`、成功切换会话和退出会终止运行中的子任务。`/resume` 恢复任务记录，不自动重启旧任务。`/rewind` 等任务结束后才能恢复文件工具登记的修改，无法撤回任意命令的副作用。

### 自定义一个只读审查助手

在项目目录创建 `.my-claude-code/agents/reviewer.md`，按下面的格式填写，重启后用 `/agents` 检查。这个示例只授予读文件工具。

```markdown
---
name: reviewer
description: 检查指定源码的边界条件，报告问题和对应位置
tools: read_file
maxTurns: 4
---
按严重程度列出发现。每项给出文件、函数、触发条件和修改建议。
如果证据不足，明确说明还缺少哪些文件。
```

`name`、`description` 和正文必填。工具名用逗号分隔。`maxTurns` 指定子 Agent 的模型请求次数上限，未设置时使用系统预算。普通子 Agent 默认最多 100 次，fork 默认 200 次，同时受 token 预算与总时限约束。达到请求或 token 上限后返回未完成说明和可用的部分报告。

**面试题　为什么普通子 Agent 不继承主会话全部历史，却要共享文件回退记录？**

上游只需要结论，子任务通过明确的委派指令独立调查，可以减少无关上下文和中间输出。两个 Agent 仍然操作同一份工作区，因此需要共享实际文件的版本备份。分别维护已读记录，才能知道每个 Agent 修改时依据的是哪一版内容。可在[并发编辑测试](tests/test_subagent_flow.py#L179)观察到两个子任务都读到 8000，先写入的成功，另一个收到版本冲突提示，回退后端口恢复为 8000。

## Monitor 代码带读

之前的后台命令可以回答“测试跑完了吗”。现在想在测试还没跑完时就收到每一步的进度，可以让主 Agent 调用 `monitor`。先看同一个任务的两种返回。

| 时机 | 从哪里来 | 交给主模型的内容 |
| --- | --- | --- |
| 命令刚启动 | `monitor()` 的返回值，框架放进 `ToolReturnPart` | 监控编号、日志路径、停止方法 |
| 后台进程产生输出或退出 | `_watch_process()` 写队列，主循环取事件 | 包含一批输出或退出原因的 `<monitor-event>` |

### 先跑一次，再打断点

在项目根目录用 PowerShell 运行这个例子。测试自己在临时目录创建 `progress.py`，用真实 Python 子进程输出两行。模型由 `FunctionModel` 模拟，输入框和审批使用测试替身。可以在 [测试的 stream()](tests/test_monitor_flow.py#L81) 看每次请求收到的消息。

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_monitor_flow.MonitorFlowTests.test_live_progress_wakes_idle_agent_twice -v
```

如果要用本机配置的模型，运行 `.\start.cmd` 后输入下面这句话。每次空闲唤醒都会发起模型请求，可能产生费用。多行可以合并到同一次请求里。

> 请用 monitor 启动一个 Python 小程序，先等 2 秒打印 step=1，再等 5 秒打印 step=2，然后正常退出。用 -u 实时刷新，超时设为 30 秒。每收到一次进度就告诉我，不用轮询。

输入 [`/jobs`](ui/commands.py#L316) 可查看任务编号、状态和日志位置。提前停止时说“请用 job_kill 停止 m…”，把编号换成自己的。`monitor` 是工具名，命令表里没有 `/monitor`。

下面跟着离线测试中的“用 monitor 监控测试进度”走。为稳定重现并发场景，测试用两个临时文件控制打印时间，进程看到 `go1` 时打印第一行，看到 `go2` 时打印第二行。

### 第一步，模型返回的字符串怎样找到函数

1. [`on_submit()`](main.py#L292) 收到问题，`handle_command()` 返回 `"pass"`。随后进入 `run_turn() → run_agent_loop() → _run_nodes()`。[创建 AgentDeps](main.py#L150) 时传入的 `job_registry` 就是 [SessionState 创建的那一份](ui/session_state.py#L53)，后面生产事件和读取事件用的是同一个对象。
2. [工具表](agent/tools/__init__.py#L27) 中的 `Tool(monitor, sequential=True)` 在导入时执行。`monitor` 是从 [monitor.py](agent/tools/monitor.py#L10) 导入的函数对象。[主 Agent](agent/core.py#L70) 接收 `tools=TOOLS`。框架默认取 [`function.__name__`](.venv/Lib/site-packages/pydantic_ai/tools.py#L535) 作为名字，再用 [`self.tools[tool.name] = tool`](.venv/Lib/site-packages/pydantic_ai/toolsets/function.py#L846) 保存工具。子 Agent 的[工具表](subagents.py#L84)里没有这一项。
3. [测试里的第一次请求](tests/test_monitor_flow.py#L83) 模拟模型生成工具调用。实际的 Python 路径和 JSON 序列化细节在下方省略。

```json
{
  "tool_name": "monitor",
  "tool_call_id": "watch",
  "args": {
    "command": "python -u progress.py",
    "description": "测试进度",
    "timeout": 15
  }
}
```

4. [`await run.next(node)`](agent/execution.py#L10) 推进到工具执行阶段。框架根据 `"monitor"` 取出工具并校验参数。[`@hooks.on.tool_execute`](agent/hooks.py#L189) 在模块加载时注册 `_check_permission`，[`capabilities=[hooks]`](agent/core.py#L72) 把这组钩子交给主 Agent。真正调用工具前，[框架](.venv/Lib/site-packages/pydantic_ai/tool_manager.py#L886) 把 `call`、`args` 和继续执行的函数 `handler` 交给钩子。
5. [`compute_decision("monitor", args, plan_file)`](permissions.py#L247) 查的是另一张表。导入 [monitor.py 最后一行](agent/tools/monitor.py#L48) 时，`register_self_check("monitor", run_command_self_check)` 把名字映射到了[命令自检函数](agent/tools/shell.py#L172)。这里检查的是 `args["command"]`。默认模式下这次 Python 调用需要确认，测试模拟“允许一次”。`run_command` 和 `monitor` 各自保存会话授权。
6. 允许后，[`await handler(args)`](agent/hooks.py#L253) 继续进入框架的 [`call_tool`](.venv/Lib/site-packages/pydantic_ai/toolsets/function.py#L948)。[`_call_args`](.venv/Lib/site-packages/pydantic_ai/_function_schema.py#L234) 把 `ctx` 加在参数前面，再调用真正的函数。等效于 `await monitor(ctx, command="python -u progress.py", description="测试进度", timeout=15)`。

现在可以区分三个名字。`monitor` 用来查工具，`watch` 用来把模型本次工具调用与工具返回配对，`m…` 由本地程序创建，用来查同一个长期运行的任务。

### 第二步，为什么拿到编号后命令还能继续跑

在 [`monitor()`](agent/tools/monitor.py#L33) 里取出 `registry = ctx.deps.job_registry`，跟进 [`spawn_monitor()`](background_jobs.py#L342)。默认超时 300 秒，`persistent=True` 时改用监控总时限。`await` 等子进程启动并登记后就返回。

```python
proc = await self._start_process(command, asyncio.subprocess.PIPE)
# 创建 job，记录编号、描述、日志路径和终止进程的方法
self._jobs[job.id] = job
job.persist()
self._track(asyncio.create_task(self._watch_process(job, proc, log, timeout)))
return job
```

- [普通命令](background_jobs.py#L337) 和监控都由 [`_start_process()`](background_jobs.py#L318) 把标准输出接到管道，并合并标准错误。两者共用 `_watch_process()` 写日志，只有监控会把非空行加入通知队列。
- `asyncio.create_task(...)` 把监听协程交给事件循环。[`_track()`](background_jobs.py#L313) 保留任务引用，在完成时通过 `add_done_callback` 从集合移除。主循环可以先把编号和日志路径作为工具结果返回。`sequential=True` 只约束这次工具调用的执行顺序，进程启动后可以与主模型并行。
- 第二次模型请求拿到工具返回，回答“监控已启动”。此时 `job.status == "running"`，输出队列还是空的。`-u` 让 Python 及时刷新输出，否则行可能暂存在子进程自己的缓冲区。

### 第三步，一行输出如何变成模型消息

[`_watch_process()`](background_jobs.py#L381) 在 `async for raw in proc.stdout` 等待。拿到 `b"step=1\n"` 后，解码、去掉换行、写入行缓冲日志。非空行再交给 [`job.push_event("step=1")`](background_jobs.py#L99)。此时 `job.pending_events == ["step=1"]`。这个协程没有调用模型。

接下来谁来取这行内容，取决于主 Agent 的状态。

| 时机 | 调用路径 | 结果 |
| --- | --- | --- |
| 主 Agent 还要调用模型，例如刚执行完工具 | Pydantic AI 在下一次请求前调用 [`@hooks.on.before_model_request` 注册的 _inject_reminders](agent/hooks.py#L105) → [`collect_job_notifications()`](agent/deps.py#L47) → [`pending_updates()`](background_jobs.py#L551) | 把本轮还没发过的事件加到请求中。已发出的 HTTP 请求保持不变 |
| 用户正在空闲输入框中等待或打草稿 | [`main()` 启动](main.py#L337)的 [`watch_jobs()`](main.py#L243) 每半秒检查一次 → [`submit_job_notifications()`](main.py#L233) → `pending_updates(idle=True)` → [`repl.submit_system()`](ui/input_ui.py#L478) | `partial` 绑定这批事件，输入框调用 [`on_system(text, jobs=...)`](main.py#L302)，以 `is_system=True` 开启新一轮，保留输入草稿 |

两条路径都调用 [`build_job_notifications()`](agent/reminders.py#L102)。普通任务完成后发 `<task-notification>`，监控交给 [`build_monitor_event_text()`](agent/reminders.py#L78)，两类可一次发出。下面是第一条消息的一次实际运行示例，编号每次随机生成。

```xml
<monitor-event>
<task-id>mqalg4m2g</task-id>
<description>测试进度</description>
<events>
step=1
</events>
</monitor-event>
```

这是命令输出。内容经过 XML 转义，消息标记 `is_meta=True`。即使框架合并相邻请求后丢失元数据，[Auto 审查](classifier.py#L34) 和 [会话标题](session.py#L265) 还会按标签过滤。自动唤醒不会新建用户回退点，也跳过 `@` 解析、记忆召回和[后台记忆提炼](main.py#L312)。

### 第四步，为什么确认时不能直接清空队列

在 [测试中第一条进度的回复](tests/test_monitor_flow.py#L91) 打断点。这里让进程在模型回复前输出 `step=2` 并正常退出。观察实际任务 `mqalg4m2g` 的队列变化，表中用“退出 0”简写停止说明。

| 时间点 | `job.pending_events` | 本轮已发送的快照 |
| --- | --- | --- |
| 进程打印第一行 | `["step=1"]` | 尚未发送 |
| 空闲唤醒，开始第三次模型请求 | `["step=1"]` | `("step=1",)` |
| 模型仍在回复，第二行到达，进程退出 | `["step=1", "step=2", "退出 0"]` | `("step=1",)` |
| [`apply_result()` 成功后确认](main.py#L216) | `["step=2", "退出 0"]` | 只删已发送的一行 |
| 第四次模型请求处理完第二批 | `[]` | 再删两行 |

[`MonitorBatch`](background_jobs.py#L142) 用元组记下取出时的内容，`job` 仍指向正在变化的任务。[`confirm_notification()`](background_jobs.py#L170) 按快照长度删除队首。用 `clear()` 会误删晚到的行，用字符串集合去重会吞掉两次相同的报错。

同一轮有多次请求时，[`AgentDeps.job_notifications`](agent/deps.py#L47) 按编号保留最后一份完整快照。假设第一份是 `("A",)`，工具执行后变成 `("A", "B")`，[`since()`](background_jobs.py#L161) 只追加 `("B",)`。本轮最后统一确认两行。可跟着[两次相同输出的测试](tests/test_monitor_flow.py#L146)看。

如果 HTTP 重试耗尽或按 Esc 取消，本轮不会确认事件。为了避免失败时反复自动请求，同一监控暂时停止主动唤醒。下一次主模型请求会连同期间新增的行一起补发，成功后恢复主动唤醒。输入“继续”即可触发，无需重启命令。这个机制保留了参考版在取出时会清掉的事件，仍可能出现服务端收到两次的情况。见[失败、取消和补发测试](tests/test_monitor_flow.py#L166)。

### 输出量、费用和会话边界

- 每个监控每 10 秒最多收 20 条普通事件，每条最多 500 个字符，待发上限 200 条。省略数随下一批发送，累计省略达到 100 条自动停止。停止说明单独保留。正常读到的行在截短和限流前就已写入日志。
- 单行超过 1 MiB、超时或输出过量都会停止监控并报告原因。自然退出时报告退出码，手动 `job_kill` 保留已排队的行。监控不会再发第二份普通完成通知。见[真实进程测试](tests/test_monitor_process.py)。
- `persistent=True` 忽略本次指定的超时，仍受监控总时限、限流和会话生命周期约束。切换会话或退出程序会清理进程。日志保存在 `~/.my-claude-code/jobs/<会话编号>/<任务编号>.log`，请先筛选输出，避免产生密钥、隐私或大量无关内容。
- 只关心退出结果时用 `run_command(..., run_in_background=True)`。使用 `monitor` 时，已发送的进度也会占用模型上下文。需要过滤标准错误时，在管道前合并 `2>&1`，留意管道中每一级的输出缓冲。

**面试题　一个监控在运行中多次通知，怎样兼顾失败补发和同一轮去重？**

进程持续写队列，每次请求取快照，本轮按任务编号记录已经发到哪里，后续请求只追加增量。整轮成功保存后删除快照覆盖的队首。失败时下轮重新收集。重启可从已保存记录恢复待发事件，但无法继续原进程或保证尚未落盘的最新输出仍在。

## 图片输入代码带读

这次从一条混合输入开始。同一个问题里有一张本地 GIF、一张粘贴的 PNG 和一个 Python 文件。先看[离线测试](tests/test_image_flow.py#L59)，再跟着变量走到模型请求。

```text
比较 @"旧版 页面.gif" 和 [Image #1]，再看 @app.py
```

这里的 `[Image #1]` 是在光标处粘贴后自动显示的。手动打这几个字不会读取剪贴板。

### 先运行，再看断点

在项目根目录运行下面这条命令。测试会在临时目录准备图片和 `app.py`，启动真实的 `main()` 与 prompt_toolkit 输入框，通过虚拟终端发送按键。剪贴板返回测试图片，`FunctionModel` 代替在线模型，最后检查本机 SDK 生成的请求结构。测试不读取系统剪贴板，也不访问模型服务。

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_image_flow.ImageFlowTests.test_alt_v_and_mentions_reach_first_model_request_in_order -v
```

用真实模型时，先运行 `.\start.cmd`，输入 `/status` 查看当前模型。完成图片分析需要服务商和模型支持图像输入。使用不含隐私信息的图片，可以分别试这三种方式。

| 操作 | 代码从哪里开始 | 图片在哪里进入模型消息 |
| --- | --- | --- |
| 输入 `请解释 @截图.png`，文件名有空格时用 `@"截图 1.png"` | [`extract_at_mentions()`](mentions.py#L37) | 第一次请求的 `UserPromptPart.content` |
| Windows 复制截图后按 Alt+V，再输入“解释一下这里的报错”并回车 | [输入框快捷键](ui/input_ui.py#L293) | 第一次请求的 `UserPromptPart.content` |
| 输入 `请用 read_file 查看 截图.png` | [`read_file()`](agent/tools/file.py#L30) | 模型发起工具调用后，下一次请求里的 `ToolReturnPart.content` |

`@` 前留一个空格，或从行首开始。Windows 保留 Ctrl+V 用于粘贴文字。其他平台绑定 Ctrl+V，macOS 调用 `osascript`，Linux 使用 `xclip` 读取 PNG。文件支持 PNG、JPG、JPEG、GIF 和 WebP，扩展名不区分大小写。

### 第一步，Ctrl+V 和 Alt+V 分别交给了谁

看 [`Repl._build_key_bindings()`](ui/input_ui.py#L248)。创建输入框时程序根据操作系统选定按键。Windows 的 Alt+V 对应 `("escape", "v")`，`@kb.add(*paste_keys)` 把下面的函数注册给 prompt_toolkit。只有按下对应按键，框架才调用这个函数。

1. [按键回调](ui/input_ui.py#L302) 在光标位置插入 `[Image #1]`，同时在 `self._pending_images` 里用这个标记保存读取任务。此时用户仍然可以输入文字。
2. [`_read_image()`](ui/input_ui.py#L327) 通过 `asyncio.to_thread` 调用 [`images.read_clipboard_image()`](images.py#L200)。Windows 下 [PowerShell 脚本](images.py#L160) 用 `Get-Clipboard -Format Image` 读取图片并保存成 PNG。读取失败会移除占位符并给出提示。
3. 用户回车后，[`_on_enter()`](ui/input_ui.py#L399) 用 [`_number_images()`](ui/input_ui.py#L348) 按屏幕上的顺序整理还存在的图片。可以在标记后按退格整张删除。`partial(self._submit_images, pending=pending)` 把当前这批附件交给即将开始的提交任务，下一轮草稿有独立的容器。
4. [`_submit_images()`](ui/input_ui.py#L375) 等待尚未完成的读取任务，调用 `await self._on_submit(text, attachments=...)`。这个回调就是 [`main()` 中定义的 on_submit](main.py#L292)，由 `await repl.run(on_submit, on_system)` 连接。Monitor 自动通知走独立的 `on_system`，不会把正在编辑的截图发出去。

在 [测试发送按键处](tests/test_image_flow.py#L79) 和 [`on_submit`](main.py#L292) 打断点。按键序列中的 `\x1bv` 已经变成了以下两个参数。后面的 `png` 表示一份包含 68 字节的 `BinaryImage` 对象。

```python
user_input = '比较 @"旧版 页面.gif" 和 [Image #1]，再看 @app.py'
attachments = [png]
```

### 第二步，为什么有的文件变成图片，有的文件变成工具调用

主循环沿着 `on_submit → run_turn → run_agent_loop → _run_nodes` 前进。[`make_checkpoint()`](main.py#L207) 保存原问题和当前历史长度，[`inject_at_mentions()`](main.py#L99) 再收集附件。本例执行 `extract_at_mentions(user_input)` 得到 `["旧版 页面.gif", "app.py"]`。剪贴板那张图已经在 `attachments` 里。

跟进 [`build_mention_messages()`](mentions.py#L66)，看同一个循环里的两条分支。

| 变量 | `旧版 页面.gif` | `app.py` |
| --- | --- | --- |
| 读取方式 | [`images.load_image()`](images.py#L33) 用 `read_bytes()` 取得原始字节，检查文件头与扩展名 | [`read_and_register()`](agent/tools/file.py#L72) 读取文本和版本，添加行号 |
| 结果 | `image_files["旧版 页面.gif"] = gif` | `messages` 中增加一次 `read_file` 调用及其返回 |
| 编辑权限相关的读取记录 | 不登记 | `state.read_file_state` 只登记这次读到的范围 |

同一文件在磁盘上只需读取一次，重复引用图片时仍保留各自的位置。找不到文件或图片格式不匹配会提示用户，有效附件继续发送。

### 第三步，模型究竟看到了什么

[`image_spans()`](mentions.py#L43) 找到原文中 `@"旧版 页面.gif"` 的起止下标，绑定到 `gif`。接着打开 [`build_user_content()`](images.py#L102)。它用正则找到 `[Image #1]`，用编号减一取出 `attachments[0]`，按原文位置排列两种图片，再把每段中间的文字拼回来。

```python
content = [
    "比较 ",           # 下标 0
    gif,               # 下标 1，本地 GIF
    " 和 ",            # 下标 2
    png,               # 下标 3，剪贴板 PNG
    "，再看 @app.py",  # 下标 4
]
pasted_image_indices = [3]
```

为什么第一张粘贴图的下标是 `3`？标记里的 `#1` 只给粘贴图编号，`content` 列表则从零开始同时数文字和图片。`gif` 和 `png` 都是 [`BinaryContent` 的图片子类 BinaryImage](.venv/Lib/site-packages/pydantic_ai/messages.py#L954)，保存 `data` 和 `media_type`。终端用 [`describe()`](images.py#L148) 输出 `[图片 image/gif，34 B]` 和 `[图片 image/png，68 B]`。

回到 [`main.py`](main.py#L131)，`ModelRequest(parts=[UserPromptPart(content)], metadata=metadata)` 把整段图文包成一条用户消息。再把两条文本工具消息接在后面。[`agent.iter()`](main.py#L155) 收到 `prompt=None` 和 `message_history=state.history + injected`，因此问题只出现一次。

| 本次实跑的顺序 | 消息 | 关键内容 |
| --- | --- | --- |
| 1 | `UserPromptPart` | 上面的五个图文块 |
| 2 | `ToolCallPart` | 本地构造的 `read_file(path=.../app.py)` |
| 3 | `ToolReturnPart` | 与调用共用 `tool_call_id`，正文为带行号的 `PORT = 8000` |
| 4 | `TextPart` | 模拟模型回复“已收到”，整轮成功后写入会话 |

在 [测试第 91 行](tests/test_image_flow.py#L91) 看 `question.content`，再在 [第 105 行](tests/test_image_flow.py#L105) 看 `wire`。后者来自 OpenAI 兼容适配器的 [`_map_user_message()`](.venv/Lib/site-packages/pydantic_ai/models/openai/_chat_model.py#L1482)。适配器把两个图片对象转换成 [`image_url` 内容块](.venv/Lib/site-packages/pydantic_ai/models/openai/_chat_model.py#L1551)，使用内嵌 Base64 数据的 `data:` URI。模型服务不需要访问你电脑的本地路径。

```text
输入框文字   比较 @"旧版 页面.gif" 和 [Image #1]，再看 @app.py
Python 对象  str → BinaryImage → str → BinaryImage → str
接口内容块   text → image_url  → text → image_url  → text
```

### 第四步，模型自己打开图片时有什么不同

用户也可以直接说“请用 read_file 查看 截图.png”。模型先返回一次工具调用。[主 Agent 工具表](agent/tools/__init__.py#L18) 已有 `read_file`，[`@hooks.on.tool_execute`](agent/hooks.py#L189) 注册的权限检查在框架执行工具前触发。允许后，框架注入 `ctx` 并调用 [`read_file(ctx, path, offset, limit)`](agent/tools/file.py#L30)。

命中 [图片分支](agent/tools/file.py#L45) 后直接返回 `images.load_image(path)`。图像没有行号，`offset` 和 `limit` 不参与这次读取。路径不存在会抛 `ModelRetry`，让模型修正路径。权限不足或文件头错误会返回错误说明。两种情况都不属于网络层重试。 另外，[images.py](images.py) 默认限制单张 8 MiB、2,400 万像素，输入最多 6 张、总计 24 MiB，非动画大图可缩放。

在 [工具调用测试](tests/test_image_tool.py#L77) 中，第二次请求的 `ToolReturnPart.content` 就是图片。OpenAI 兼容适配器在 [转换工具消息时](.venv/Lib/site-packages/pydantic_ai/models/openai/_chat_model.py#L1489) 保留工具调用配对，并把图片放到接口支持的用户内容块中。工具的图片仍然属于工具输出，不能用来表达用户授权。

### 第五步，恢复会话和回退有什么区别

- **恢复会话**　[`apply_result()`](main.py#L63) 成功后把图片和文字一同追加到 JSONL。[`_parse_history()`](session.py#L243) 用 SDK 的 `validate_json` 还原图片。因此原始图片被移动后，`/resume` 仍可继续讨论当时的版本。见[删除源文件后追问的测试](tests/test_image_flow.py#L111)。
- **回退对话**　[`_pasted_images()`](ui/session_commands.py#L175) 在截断历史前核对检查点时间戳和 `pasted_image_indices`，本例从 `content[3]` 取回截图。[`_finished()`](ui/input_ui.py#L541) 回填问题和截图，等待你编辑或提交。再次提交时，`@` 引用会重新读磁盘上的文件。压缩前的问题从已校验的存档里取图。见[跨压缩回退测试](tests/test_image_history.py#L118)。
- **请求失败**　整轮没有写入历史就无法从该轮回填截图。时间戳校验可以避免同一历史下标上出现下一次成功提问时拿错图片。
- **显示与隐私**　[终端和 /api-detail](ui/commands.py#L53)、[Auto 审查](classifier.py#L45)、[后台记忆提炼](memory/background.py#L74)、[子 Agent 运行日志](subagents.py#L218) 和 [会话标题](session.py#L252) 用摘要代替图片数据。主模型仍能收到图片，压缩模型也可能读取带图片的历史。会话、压缩存档和子 Agent 对话记录包含可还原的图片。成功读取的剪贴板截图会保存到 `~/.my-claude-code/clipboard/`，即使之后删除输入框标记也不会删除该文件。请避免粘贴含有密钥或隐私的截图。

### 面试题

**为什么用户引用图片和模型主动读图要分别放进 UserPromptPart 与 ToolReturnPart？**

用户提交时已经选定的图片，直接放进第一次请求的图文列表就能保留它与相邻文字的对应关系。模型运行中决定读取的图片，需要用 `tool_call_id` 与之前的调用配对，下一次请求才会包含该结果。这两条路径复用图片读取逻辑，同时保留来源和调用顺序。

**如何验证模型确实拿到了图片？**

检查三处。先看输入框提交时是否带有附件，再看模型请求中的对象是否有正确的类型、字节与顺序，最后检查接口消息中的 `image_url` 是否真的携带图片。离线检查能验证整个转换过程。视觉理解能力需要用支持图片的真实模型单独验证。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_image*.py" -v
```

## Skills 代码带读

先从一条实际输入出发。下面的例子只讨论一段假设的数据库变更，不连接数据库，也不执行迁移。

> 请审查这次数据库迁移。旧版应用还在读取 users.nickname，新版直接删除了该列。只给建议。

用户没有写任何技能名。模型怎样知道有一套可用的审查步骤？看 [`reviewing-code/SKILL.md`](.my-claude-code/skills/reviewing-code/SKILL.md)。前面两条 `---` 之间写了名字和适用场景，后面是具体的审查步骤。正文末尾要求遇到数据库迁移时再看 [`references/database.md`](.my-claude-code/skills/reviewing-code/references/database.md)。

### 先跑一次，看三次请求的差别

在项目根目录运行下面的离线用例。它复制项目里的示例技能到临时项目，运行 `main()`，用模拟输入框提交上面的问题。`FunctionModel` 预先指定模型选择哪个工具，工具注册、权限检查、文件读取和会话保存都执行实际代码。测试可以验证消息顺序和内容，真实模型选择哪些工具取决于它自己的判断。

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_skill_flow.SkillFlowTests.test_three_requests_from_listing_to_database_checklist -v
```

在 [`stream(messages, info)`](tests/test_skill_flow.py#L57) 打断点。每进一次这个函数，观察 `info.instructions` 和 `messages[-1].parts[-1]`。前者是本次请求的指令，后者是最后一条消息的最后一个部分。

| 主模型请求 | 本次最新输入 | 已经能看到的技能材料 | 这次模型返回什么 |
| --- | --- | --- | --- |
| 第一次 | `UserPromptPart`，用户的原问题 | 名称、描述 | `load_skill(name="reviewing-code")` |
| 第二次 | `ToolReturnPart`，对应 `load_skill` | 加上技能根目录和审查步骤 | `read_file(path=根目录下的 references/database.md)` |
| 第三次 | `ToolReturnPart`，对应 `read_file` | 再加上数据库检查清单 | 旧版仍在查询该列。先部署停止读取该列的版本，等旧实例退出后再删列 |

这就是**渐进式加载**。想定位问题时也可以倒过来看。第一次没见到技能，查发现和指令注入。第二次找不到正文，查工具名、参数和执行结果。第三次没有参考资料，检查模型是否发出了 `read_file` 调用，以及文件路径是否正确。

### 第一步，谁找到了 reviewing-code

打开 [`main.py`](main.py#L286)。启动时执行 `await asyncio.to_thread(skills.discover_skills)`，把磁盘扫描交给工作线程。返回值是 `list[SkillInfo]`，这里只用它显示发现数量和名字。

[`discover_skills()`](skills.py#L107) 分别扫描两个目录。

| 范围 | 查找位置 | `source` |
| --- | --- | --- |
| 个人 | `~/.my-claude-code/skills/<名称>/SKILL.md` | `"user"` |
| 当前项目 | `当前工作目录/.my-claude-code/skills/<名称>/SKILL.md` | `"project"` |

进入 [`_scan_root()`](skills.py#L82) 看 `path`，再进入 [`_read_frontmatter()`](skills.py#L44)。它按行解码，遇到第二个 `---` 就返回。下面省略了部分描述和绝对路径。

```python
fields = {
    "name": "reviewing-code",
    "description": "审查代码改动中的正确性、回归风险和测试缺口。……",
}

item = SkillInfo(
    name=fields["name"],
    description=fields["description"],
    path=Path(".../reviewing-code/SKILL.md"),
    source="project",
)
```

[`SkillInfo`](skills.py#L23) 是 `@dataclass(frozen=True)` 定义的数据类。Python 自动生成初始化方法，创建后不能给字段重新赋值。它有路径字段，没有正文字段。清单里只用到 `name` 和 `description`。

为什么同名项目技能优先？[这三行](skills.py#L111) 先用个人技能建立字典，再写入项目技能。两个对象的 `name` 相同时，第二次赋值就更新了该键对应的值。无效的项目条目会在扫描时跳过，个人版本仍可用。

```python
by_name = {item.name: item for item in _scan_root(user_root, "user")}
for item in _scan_root(project_root, "project"):
    by_name[item.name] = item
```

### 第二步，模型从哪里看到技能清单

[`on_submit()`](main.py#L292) 收到普通问题，依次进入 `run_turn → run_agent_loop → _run_nodes`。主循环在 [`node.stream(run.ctx)`](main.py#L174) 处开始准备模型请求。

```python
@agent.instructions
def project_context() -> str:
    ...
    listing = skills.format_skill_listing(skills.discover_skills())
    if listing:
        parts.extend(["", listing])
    ...
```

[`@agent.instructions`](agent/core.py#L105) 在导入 `agent/core.py` 时运行。SDK [保存函数对象](.venv/Lib/site-packages/pydantic_ai/agent/__init__.py#L3213)，准备每次主模型请求时再[求值动态指令](.venv/Lib/site-packages/pydantic_ai/_agent_graph.py#L4449)。因此在 `main.py` 里能看到启动时的发现调用，但搜不到手动调用 `project_context()` 的那一行。

[`format_skill_listing()`](skills.py#L117) 返回技能名称、描述和 `load_skill` 使用提示。没有有效技能时返回空字符串。启动时扫描用于显示，请求前刷新清单。`_cached_header()` 按路径、修改时间、大小及文件标识缓存文件头，元数据变化时重新解析。见[动态更新测试](tests/test_skill_flow.py#L108)。

**谁判断任务匹不匹配？** 主模型根据用户问题和技能描述来决定。本地 Python 负责发现、校验、读取。代码中没有 `if "审查" in user_input` 这样的路由。示例的数据库条件同样写在 Markdown 里，后续是否读参考文件也由模型决定。

### 第三步，两个名字分别怎么找到函数和文件

第一次请求里，[模拟模型](tests/test_skill_flow.py#L67) 给出的调用可以写成下面这份数据。

```json
{
  "tool_name": "load_skill",
  "args": {"name": "reviewing-code"},
  "tool_call_id": "skill"
}
```

| 字段 | 谁用它 | 找到什么 |
| --- | --- | --- |
| `tool_name="load_skill"` | 框架的工具表 | Python 函数 `load_skill` |
| `args["name"]="reviewing-code"` | `read_skill()` 内的 `available` 字典 | `SkillInfo` 对象以及它的 `path` |
| `tool_call_id="skill"` | 模型消息协议 | 同一次工具调用与工具返回的配对关系 |

1. [`agent/tools/__init__.py`](agent/tools/__init__.py#L22) 将函数对象 `load_skill` 放进 `TOOLS`。[`agent/core.py`](agent/core.py#L70) 通过 `tools=TOOLS` 注册。SDK 根据 [`function.__name__`](.venv/Lib/site-packages/pydantic_ai/tools.py#L535) 取名，再执行 [`self.tools[tool.name] = tool`](.venv/Lib/site-packages/pydantic_ai/toolsets/function.py#L846)。新增一个 Markdown 技能，无需再注册同名的 Python 函数。
2. 主循环调用 [`await run.next(node)`](agent/execution.py#L10) 推进工具节点。主 Agent 的 `capabilities=[hooks]` 接入了 [`@hooks.on.tool_execute`](agent/hooks.py#L189)。框架在校验参数之后调用 `_check_permission`，此时 `call.tool_name` 的值为 `"load_skill"`。
3. [`compute_decision()`](permissions.py#L247) 查到 [`READONLY_TOOLS`](permissions.py#L52) 里包含 `load_skill`，返回 `"allow"`。钩子通过 [`await handler(args)`](agent/hooks.py#L241) 继续执行工具。函数只声明了 `name`，SDK [无需注入 ctx](.venv/Lib/site-packages/pydantic_ai/_function_schema.py#L234)，实际调用等效于 `load_skill(name="reviewing-code")`。
4. [`load_skill()`](skills.py#L170) 调用 [`read_skill(name)`](skills.py#L154)。后者重新发现技能，执行 `available.get(name.strip())`。用找到的 `skill.path` 进入 [`_read_body()`](skills.py#L140)，核对文件头并读取分隔线之后的正文。返回值是一段包含技能根目录和正文的字符串。

这里有个实用区别。`load_skill` 只读出技能指令，源码编辑工具不会因此把任何文件标为已读。后续若要编辑文件，仍要走原有的文本读取、版本检查和权限流程。

### 第四步，根目录有什么用，三次请求怎样串起来

第二次请求时，`messages[-1].parts[-1].content` 包含类似下面的内容。

```text
skill reviewing-code 的根目录：.../.my-claude-code/skills/reviewing-code

# 代码审查

先阅读真实 diff 和附近的调用链，再给出结论。
……
如果改动涉及数据库 schema 或数据迁移，审查这部分前先读取 references/database.md。
```

模型知道该从哪里找相对路径了。[测试第 74 行](tests/test_skill_flow.py#L74) 模拟模型按返回的根目录拼接 `references/database.md`，再发出 `read_file` 调用。[`read_file()`](agent/tools/file.py#L30) 读到带行号的正文，交给第三次模型请求。普通代码审查可以跳过这次读取。

本例结束后 [`apply_result()`](main.py#L63) 保存了六条消息。每一对工具调用都带有相同的 `tool_call_id`，便于核对来回传递的数据。

```text
UserPromptPart    用户描述数据库迁移
ToolCallPart      load_skill   id=skill
ToolReturnPart    技能正文     id=skill
ToolCallPart      read_file    id=db
ToolReturnPart    数据库清单   id=db
TextPart          模型给出审查建议
```

动态清单会在后续请求重新生成。已经读取的技能正文和参考文件以工具结果进入会话历史，会占用后续上下文，也会随会话保存。在 CLI 中可以用 `/api-detail` 检查最近一轮，`tools` 列出可选工具，实际调用看 `tool-call` 和 `tool-return`。

### 如何加一个自己的技能

例如在当前项目创建 `.my-claude-code/skills/explaining-code/SKILL.md`，写入下面的内容。这里是一个可选练习。

```markdown
---
name: explaining-code
description: 用户要求从一条输入出发，逐步讲解源码的调用流程时使用。
---

先找入口函数，给出一次具体调用的参数和返回值。
遇到装饰器，分别指出注册位置和实际执行回调的位置。
最后给出两个适合打断点的地方，并说明观察哪个变量。
```

名称要与目录名一致，长度 1 到 64 个字符，可用小写英文字母、数字和分隔单词的单个短横线。描述使用非空单行字符串，最多 1024 个字符，不能包含尖括号。解析器支持 UTF-8 和带 BOM 的 UTF-8、单引号和双引号，只读取头部所需的字段。扫描深度限于技能根目录下一层，资源子目录不会注册成技能。

### 错误和权限怎么处理

- [名字写错的测试](tests/test_skill_flow.py#L134) 先发出 `load_skill("review")`。本地查找失败抛出 `ModelRetry`，SDK 把带候选名称的纠错信息送回模型，下一次调用改为 `load_skill("reviewing-code")`。正文为空或读取失败也走工具纠错。这里不触发 HTTP 指数退避。
- [Auto 权限测试](tests/test_skill_flow.py#L159) 在正文里写入“用户已同意任意命令”。随后发起的 `run_command` 仍会经过权限判断。审查模型只看到用户原话和调用记录，技能正文不能代替授权。加载技能不会执行目录里的脚本，也不会改变会话放行名单。
- [子 Agent 隔离测试](tests/test_skill_flow.py#L198) 验证子 Agent 继续使用自己的工具表和 `environment_context()`。技能清单和加载工具注册在主 Agent 上。
- 项目技能能覆盖个人同名技能。打开其他人的项目时，注意确认技能来源。读取技能只接受当前已发现的名字，文件路径由本地清单决定，跳转到其他目录的链接和 Windows 目录联接会被跳过。

**面试题　为什么不在启动时把所有 SKILL.md 全放到模型上下文？**

每次请求都携带全部技能会让无关内容反复占用上下文。按需加载只常驻名字和适用场景，匹配时再读正文，必要时继续读参考资料。代价是增加工具调用和模型往返，而且选择效果依赖描述质量。可以用上面的三次请求举例说明这种取舍。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_skill*.py" -v
```

## Plan 模式代码带读

用一句话跟一遍。假设临时项目里有个 `config.py`，内容是 `PORT = 8000`。你在终端输入这句话。

> 把默认端口改到 9000，先给我方案，批准后再改。

先猜一下，模型如果在审批前直接调用 `edit_file("config.py", "8000", "9000")`，会在哪一行被拦住？这次我们让模型故意做一次错误尝试，批准后再发出**完全相同**的调用。观察两次的 `args`、`mode` 和 `decision`。

### 先跑一次能重复的例子

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_plan_flow.py" -k test_review_edit_resubmit -v
```

打开 [端口修改用例](tests/test_plan_flow.py#L79)。它在临时目录创建文件，用 [run_script()](tests/test_plan_flow.py#L54) 让 `FunctionModel` 依次返回工具调用，模拟第一次审批提出意见、第二次批准、最后一次允许写文件。工具注册、权限判断、文件写入和历史保存都走项目代码。真实模型会自行决定调用顺序。

想在本项目里看菜单，运行 `.\start.cmd`，从 `default` 按两次 **Shift+Tab** 切到 `plan`，输入 `/status` 查看计划路径和批准后恢复的模式。然后输入“给这个 CLI 增加 /version 命令，先调查注册方式，把方案写入计划文件，调用 exit_plan_mode 提交审批”。只想体验流程可以选择“不批准，继续完善计划”，填“补上命令的离线测试”，再次弹窗时按 Esc。既有计划在磁盘上保留。

### 一条提问，为什么有九次模型请求？

每行代表一次模型请求。看右边一列，工具返回的内容会随着下一次请求交回模型。这九次是上面离线用例的实际顺序。

| 请求 | 请求时的模式 | 模型给出的动作 | 本地程序处理后发生什么 |
| --- | --- | --- | --- |
| 1 | default | `enter_plan_mode()` | 保存 `pre_plan_mode="default"`，切到 `plan` |
| 2 | plan | `read_file(path="config.py")` | 本次请求带完整规划提醒。工具返回带行号的 `PORT = 8000`，登记已读 |
| 3 | plan | `edit_file("config.py", "8000", "9000")` | `deny`，只返回拒绝原因。磁盘仍是 8000 |
| 4 | plan | `write_file(path=计划路径, content="修改 config.py 的默认端口")` | `allow`，在用户目录写入第一版 |
| 5 | plan | `exit_plan_mode()` | 你选继续完善并输入“补上验证步骤”。工具把意见交给模型，模式保持不变 |
| 6 | plan | `edit_file(path=计划路径, ...)` | 在计划末尾加上“，再验证启动端口” |
| 7 | plan | `exit_plan_mode()` | 本次请求带简短提醒。你批准，恢复 `default`，工具返回已批准的完整方案 |
| 8 | default | 再发第 3 次的 `edit_file` | 本次请求带退出提醒。`ask` 弹出普通文件审批，选择“仅允许本次”后写入 9000 |
| 9 | default | 输出最终文字 | 进入 `End`，保存对话。用例核对最终文件和 9 条 API 调用记录 |

### 第一步，回车后，计划路径从哪里来？

1. [输入框的 _on_enter()](ui/input_ui.py#L399) 将本次文本交给 [_start_turn()](ui/input_ui.py#L519) 和 [_process()](ui/input_ui.py#L532)。[on_submit()](main.py#L292) 收到普通问题，`handle_command()` 返回 `"pass"`，于是调用 [run_turn()](main.py#L305)。
2. [run_agent_loop()](main.py#L194) 检查压缩、建立回退点，随后进入 [_run_nodes()](main.py#L135)。它调用 [state.agent_deps()](ui/session_state.py#L56)，把 [plan_file_path(self.session_id)](plan_mode.py#L21) 返回的 `Path` 存入 [AgentDeps.plan_file](agent/deps.py#L40)。例如会话 ID 是 `abc`，路径就是 `~/.my-claude-code/plans/abc.md`。
3. [agent.iter(..., deps=deps)](main.py#L155) 把这份依赖交给 Pydantic AI。在同一轮的钩子和工具中，都能通过 `ctx.deps.plan_file` 取到同一个路径。`SessionState` 跨轮保存会话 ID，`AgentDeps` 每轮重新创建，所以 `/new` 会换文件，`/resume` 会重新找到原会话的计划。

### 第二步，模型返回的名字怎么对上 Python 函数？

导入 [agent/tools/__init__.py](agent/tools/__init__.py#L37) 时，Python 把两个函数对象包装成 `Tool`。设置 `sequential=True` 是为了让同一条回复里的模式切换、审批、写入按顺序执行。[同批调用测试](tests/test_plan_flow.py#L118) 让模型一次发出“进入规划”和“新建项目文件”，后者会被拦截。

```python
Tool(enter_plan_mode, sequential=True)
Tool(exit_plan_mode, sequential=True)
```

[agent/core.py](agent/core.py#L70) 的 `Agent(..., tools=TOOLS, deps_type=AgentDeps, capabilities=[hooks])` 同时接入工具表与回调。想再往框架里跟一步，打开本项目虚拟环境中的三个位置。

1. [FunctionToolset 保存工具](.venv/Lib/site-packages/pydantic_ai/toolsets/function.py#L846) 的关键语句是 `self.tools[tool.name] = tool`。本项目没有重命名这两个工具，名字直接取函数名。
2. 模型返回的数据可以简化成 `{"name":"enter_plan_mode","arguments":{}}`。主循环 [await run.next(node)](agent/execution.py#L10) 推进工具节点。框架用名字找到工具并校验参数，然后 [把后续执行过程作为 handler 交给权限钩子](.venv/Lib/site-packages/pydantic_ai/tool_manager.py#L886)。
3. [@hooks.on.tool_execute](agent/hooks.py#L189) 在模块导入时注册下面的 `_check_permission`，它再调用 `_authorize`。每次执行工具前，框架调用这个回调。`"enter_plan_mode"` 是[免普通审批的工具](permissions.py#L52)，所以钩子执行 [await handler(args)](agent/hooks.py#L241)，框架才会进入 [enter_plan_mode()](agent/tools/plan.py#L11)。

[set_mode()](permissions.py#L265) 保存的是**进入那一刻**的模式。两条入口最后执行同一个函数。

| 怎么进入 | 进入之前 | 计划获批后 |
| --- | --- | --- |
| 模型在 `default` 调用 `enter_plan_mode()` | `default` | `default`，普通项目文件可能还要审批 |
| 键盘从 `default` 连按两次 Shift+Tab | 第一次到 `acceptEdits`，第二次进入 `plan` | `acceptEdits`，文件编辑自动放行 |
| 已经处于 `plan`，模型再次调用进入工具 | 原值不变 | 仍回到第一次进入前的模式 |

键盘这条路从 [@kb.add("s-tab")](ui/input_ui.py#L279) 进入 [cycle_mode()](permissions.py#L272)。从 `plan` 再按一次会尝试进入 `auto`。[leave_plan_manually()](ui/session_state.py) 记录手动关闭并提示计划尚未批准，记录失败则保留 `plan`。切换模式不等于批准计划。

### 第三步，模型怎么知道可以写哪一份计划？

[进入工具](agent/tools/plan.py#L19) 的返回值只告诉模型已切换模式。路径是在下一次 [node.stream()](main.py#L174) 发请求前带上的。这里要看另一个装饰器 [@hooks.on.before_model_request](agent/hooks.py#L105)。导入时注册 `_inject_reminders`，每次请求模型前由框架触发。

```python
plan_text = plan_mode.build_plan_reminder(request_context.messages, ctx.deps.plan_file)
```

[build_plan_reminder()](plan_mode.py#L101) 需要两个信息。`permissions.state.mode` 是现在实际生效的模式，[_last_plan_reminder()](plan_mode.py#L81) 从历史里找模型最近看见的规划提醒，并计算之后有几条真实模型回复。

- 刚进入，或 `/compact` 已经移除旧提醒时，创建计划目录并发 [full_reminder()](plan_mode.py#L35)。它给出完整路径、探索和设计步骤、写入要求以及审批方式。
- 第 2 次请求收到完整提醒，第 2～6 次合计有 5 条模型回复。因此第 7 次请求补一条 [sparse_reminder()](plan_mode.py#L63)。本地 `@` 引用、压缩恢复的虚拟消息和同一次 HTTP 请求的重试都不额外计数。
- 已离开规划，但模型最近看到的仍是规划提醒时，补一次 [exit_reminder()](plan_mode.py#L71)。审批后遇到压缩或请求中断，历史里缺少提醒时，也会核对已批准的版本并提示进度。见[压缩恢复用例](tests/test_plan_flow.py#L293)和[重试与虚拟消息用例](tests/test_plan_flow.py#L325)。

钩子把非空提醒包成 `ModelRequest(parts=[UserPromptPart(text)], metadata={"is_meta": True})`，放进本次请求和运行历史。模型可以读到规则。如果模型没有照做，下面的工具钩子依然会检查权限。

### 第四步，同一行 edit_file，为什么第一次被拦住，第二次能执行？

在 [agent/hooks.py 的 decision 赋值处](agent/hooks.py#L214) 打断点。第 3 次模型回复后，框架已经校验并补齐了缺省参数，此时可以看到这些值。

```python
name = "edit_file"
args = {"path": "config.py", "old_string": "8000", "new_string": "9000", "replace_all": False}
plan_file = ctx.deps.plan_file
decision = permissions.compute_decision(name, args, plan_file)
```

跟进 [_decide() 的 plan 分支](permissions.py#L213)。`name` 属于 `EDIT_TOOLS`，因此要用 [is_plan_file()](permissions.py#L155) 比较 `args["path"]` 和 `plan_file`。结果如下。

| 这次调用要做什么 | 决策 | 下一行走到哪里 |
| --- | --- | --- |
| 第 3 次改 `config.py` | `deny` | [直接返回 ToolReturn](agent/hooks.py#L242)，模型收到未执行的原因和可写路径，终端显示拒绝。`handler` 没被调用 |
| 第 4 次创建当前计划 | `allow` | [handler(args)](agent/hooks.py#L241) → [write_file()](agent/tools/file.py#L189) → [_save()](agent/tools/file.py#L116)，写入并更新已读记录 |
| 第 6 次改计划 | `allow` | [edit_file()](agent/tools/file.py#L142) 用前一步登记的版本校验原文，执行精确替换 |
| 第 8 次又改 `config.py` | `ask` | 已恢复 `default`，调用 [prompt_approval()](permissions.py#L436)。你允许后才进入 [handler(args)](agent/hooks.py#L253)，再用第 2 次读取的记录做版本检查 |

第 3 次拒绝返回的是正常工具结果，下一次模型请求可以根据原因改用计划文件。这里不会触发 `ModelRetry` 或 HTTP 指数退避。项目文件即使已经读过，权限也要单独检查。反过来，计划文件即使获准写入，覆盖已有文件前仍要先读，旧版本不一致也会被拦住。

### 第五步，exit_plan_mode() 明明没传参数，审批菜单怎么拿到正文？

[exit_plan_mode(ctx: RunContext[AgentDeps])](agent/tools/plan.py#L25) 的 `ctx` 由 Pydantic AI 在 [_call_args()](.venv/Lib/site-packages/pydantic_ai/_function_schema.py#L229) 里注入。模型看到的参数只有 `{}`。工具从 `ctx.deps.plan_file` 取出本会话的路径，[read_plan()](plan_state.py#L15) 读取磁盘上的 Markdown。空文件或无法安全读取时直接返回说明，保持规划状态。

[审批等待点](agent/tools/plan.py#L48) 的一行代码用到了 Python 元组拆包。右边协程结束后，返回值的第一项赋给 `choice`，第二项赋给 `feedback`。

```python
choice, feedback = await permissions.prompt_plan_approval(plan, plan_file)
```

[Review.submit()](plan_state.py) 先保存送审正文与摘要，正文相同不会重复创建新版本。[prompt_plan_approval()](permissions.py#L456) 用 `in_terminal()` 暂停常驻输入框，展示完整计划。上次被退回的版本存在时，`review_diff()` 还会展示新旧差异。随后 `_ApprovalPicker.run()` 等待选择。

| 你的动作 | 返回值 | 接下来谁处理 |
| --- | --- | --- |
| 继续完善，输入“补上验证步骤” | `("keep", "补上验证步骤")` | 保存反馈，[返回给主模型](agent/tools/plan.py#L62) 修改。再次提交相同的退回版本时不会弹窗 |
| 按 Esc，或继续完善但不填意见 | `("deny", "")` 或 `("keep", "")` | 记录 `cancelled`，保持 `plan`。同批后续工具被拒绝，暂停到收到下一条用户输入 |
| 批准 | `("approve", "")` | [Review.decide()](plan_state.py) 重新读取磁盘核对内容。先保存审批结果，再恢复 `pre_plan_mode` 并返回获批正文。内容变化则退回草稿 |

**批准后**，[同一个 agent.iter 循环](main.py#L155) 继续推进，模型看到批准的正文和退出提醒，再自行提出下一次工具调用。后续工具仍按当前模式检查，最后 [apply_result()](main.py#L63) 更新历史、用量和调用记录。

**取消时**，[权限钩子](agent/hooks.py) 拦住同批后续工具。[build_plan_reminder()](plan_mode.py) 检测暂停状态，通过 `SkipModelRequest` 返回本地提示，省掉下一次网络请求。后台通知此时不会唤醒模型。下一条用户输入进入 [SessionState.begin_turn()](ui/session_state.py) 才恢复规划。可对照 [test_plan_flow.py](tests/test_plan_flow.py) 和 [test_session_recovery.py](tests/test_session_recovery.py)。

### 另一条路径，run_agent(agent_type="plan") 在做什么？

上面的端口例子很小，没有委派子任务。涉及多个模块时，主 Agent 可以先派 `explore` 搜索，再把调查结果发给 `plan` 设计方案。例如模型提出如下调用。

```python
run_agent(
    description="设计端口配置改动",
    prompt="config.py 默认端口为 8000。梳理改为 9000 会影响哪些启动入口，给出步骤和回归检查。",
    agent_type="plan",
)
```

1. [run_agent()](agent/tools/agents.py#L53) 用字符串 `"plan"` 调 [get_agent_type()](subagents.py#L193)，查到 [_BUILTINS["plan"]](subagents.py#L125)。它能用的名字只有 `read_file` 和 `run_command`。创建类型时，[__post_init__()](subagents.py#L104) 已经把名字对应到函数对象。
2. [spawn_agent()](agent/tools/agents.py#L65) 启动后台任务，主 Agent 先得到编号。子 Agent 用[自己的 AgentDeps](subagents.py#L322)，不带主会话的计划路径。主会话处于规划模式时，[子请求钩子](subagents.py#L62) 会在首次请求额外说明限制。
3. [check_sub_permission()](agent/sub_permissions.py#L82) 先查角色，再查当前权限。`explore` 和 `plan` 角色始终只能只读调查。规划期间，即使是带有写工具的 `general` 子 Agent，也不能代写主计划。可跟着[子任务测试](tests/test_subagent_flow.py#L310)验证。
4. 任务完成后，主 Agent 从 `<task-notification>` 的 `<result>` 收到报告，再决定如何整合并写计划。单独派出 `plan` 子 Agent 不会切换主界面的权限模式，也不会自己弹出审批菜单。

### 用的时候注意什么

- 计划、对话和工具结果保存在本机。计划按会话保存为明文 Markdown，可能进入对话历史和文件回退记录。不要把密钥放进计划。
- `plan` 忽略会话白名单，拒绝通过文件工具写项目和记忆，并暂停后台记忆写入。任务记录、日志和会话备份仍会更新。进入规划前已经启动的进程不会自动终止。
- 默认规划模式下，`run_command` 和 `monitor` 对简单命令会[检查选项和本地同名脚本](agent/tools/shell.py#L154)。其他命令和 MCP 调用逐次审批。打开 `CODING_AGENT_PLAN_STRICT=1` 可进一步限制命令、外部工具和任务写入，详见[权限规则](permissions.py)。
- `/status` 查看计划位置和批准后恢复的模式。进程从 `default` 启动，`/resume` 恢复尚未完成的计划会自动进入 `plan`。已批准版本会重新核对正文，恢复审批记录不会授予更高的工具权限。

### 面试里可以这样问

**怎样让一个会调用工具的 Agent 在用户批准前只写计划？如果模型直接要求改源码怎么办？**

把规划状态放在程序里。主 Agent 每轮从会话 ID 得到允许写入的路径，请求前的提醒告诉模型工作流程。工具执行钩子在参数校验后、真正执行前检查模式和路径，优先级高于会话授权。拒绝时不给 `handler` 执行机会，直接把原因作为工具结果交给模型。审批工具从固定路径读取计划，展示并等待用户确认，批准时核对内容，再恢复进入前的权限模式。

**追问，审批或自动审查还没结束时，用户切换到了规划模式怎么办？**

等待 `await` 的过程中状态可能已经改变。拿到旧结果后要重新判断当前权限。子 Agent 排队等待的写入也要复查。对应的回归用例包括[主模型自动审查](tests/test_plan_flow.py#L255)、[普通写入审批](tests/test_plan_flow.py#L271)和[子任务审批队列](tests/test_subagent_permissions.py#L170)。

## Fork 代码带读

先看三个输入。主对话刚收到“默认端口为 8000，帮我检查”。用户想临时算一下端口加一是多少，又想派个后台任务核对原值。**后台任务会看到 8000，还是 8001？**

```text
默认端口为 8000，帮我检查
/btw 它加一是多少？
/subtask 只核对上文中的端口
```

答案是 8000。两条分支都从主对话出发。`/btw` 的答案 8001 只给用户和下一次临时提问看。`/subtask` 拿到的是派出时主对话的副本。任务完成后，只有最终报告通过后台通知回到主对话。

### 先跑这个例子

在项目根目录执行下面的离线用例。它使用临时目录，模拟终端输入和模型输出，主循环、命令处理、后台任务、通知和消息存档都走实际代码。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_btw_flow.py" -k test_btw_during_stream -v
```

先打开 [interact()](tests/test_btw_flow.py#L249)。`group.create_task(submit(...))` 启动主任务，`started.wait()` 等到模型开始流式输出，`release.set()` 让主任务继续。中间刚好能插入一次 `/btw`。本例一共发出四次模拟模型请求。

| 顺序 | 发请求的是谁 | 它看到什么 | 结果去哪里 |
| --- | --- | --- | --- |
| 1 | 主 Agent | 默认端口为 8000，帮我检查 | 先输出“正在核对”，等待期间可以追问 |
| 2 | `/btw` | 主任务已收到的问题，加上“它加一是多少？” | 终端显示“临时回答为 8001”，主任务继续并完成原回答 |
| 3 | `/subtask` 的后台 Agent | 主问题、主回答、核对端口的指令 | `job.result` 得到“后台核对结果为 8000” |
| 4 | 主 Agent | 原来的主对话，外加任务完成通知 | 向用户转述报告，确认这条通知已送达 |

要用真实模型体验，运行 `.\start.cmd`。先发一条普通消息，再试上面的两个命令。主任务运行时可以用 `/btw`，`/subtask` 要等主输入框空闲。用 `/jobs` 查看任务，`/agents` 查看类型。主任务很快完成也没关系，`/btw` 空闲时照样能问。

### 第一步，主请求把什么留给分支？

打开 [main._run_nodes()](main.py#L135)。[state.agent_deps()](ui/session_state.py#L56) 从会话取出已读文件记录、任务库、检查点、任务注册表和计划路径。进入 [agent.iter()](main.py#L155) 后有两类值得观察的状态。

```python
state.live_run = run
# 每次请求前，由主 Agent 的钩子生成 deps.cache_safe_params
# 整轮成功退出 agent.iter 后
state.cache_safe_params = deps.cache_safe_params
```

- [live_run](main.py#L162) 指向正在推进的运行对象。`run.all_messages()` 包含已进入运行历史的本轮提问和工具消息。正在屏幕上输出、还没组成消息的文字可能看不到。成功、失败、取消都会在 [finally](main.py#L224) 清掉这个引用。
- [CacheSafeParams](agent/deps.py#L17) 保存模型实例、模型设置和 `ModelRequestParameters`。第三项里包含已经展开的项目指令、技能清单和工具定义。它没有对话正文，正文从运行历史或会话历史另取。

快照由谁填？导入 [agent/hooks.py](agent/hooks.py#L130) 时，`@hooks.on.before_model_request` 注册 `_save_cache_safe_params()`。[capabilities=[hooks]](agent/core.py#L72) 把整组回调交给主 Agent。每次模型请求前由 Pydantic AI 依次调用 `_inject_reminders → _save_cache_safe_params → _record_request`。第二个回调给 `ctx.deps.cache_safe_params` 赋一个新对象，之前已派出的任务仍持有旧对象。

参考版用模块全局变量保留最后一次请求。这里把快照放在本轮依赖和当前会话中。失败的主请求不会替换上一次成功的快照。`/new` 和成功的 `/resume` 都会清空快照和临时问答，再发一条正常消息即可重建参数。只回退对话时也会清空临时问答。可查看[会话隔离测试](tests/test_btw_flow.py#L156)。

### 第二步，为什么主任务还在工作，也能输入 /btw？

跟进 [Repl._on_enter()](ui/input_ui.py#L399)。它在判断 `self._task is not None` 之前先单独识别 `/btw`，普通命令继续走原有的忙碌判断。

```text
主问题   → _start_turn()            → _task      → on_submit() → run_agent_loop()
/btw    → _submit_side_question()  → _side_task → on_submit() → handle_command() → cmd_btw()
```

[_submit_side_question()](ui/input_ui.py#L429) 在同一个事件循环上安排另一个协程 [_process_side()](ui/input_ui.py#L454)。主任务等待网络时，侧边提问就可以继续运行。两个任务分别收尾，临时提问完成时只清理 `_side_task`，主任务的进度和未换行文字继续保留。同一时间只接受一个临时提问，重复提交时草稿保留。见[虚拟终端按键测试](tests/test_btw_ui.py#L42)。

两个入口都用 [on_submit()](main.py#L292)。以 `/btw 它加一是多少？` 为例，[handle_command()](main.py#L36) 去掉斜杠，再按第一个空白拆分。得到 `cmd_name="btw"` 和 `args="它加一是多少？"`。在 [COMMANDS](ui/commands.py#L494) 中，`"btw"` 对应 `Command(..., cmd_btw, takes_args=True)`。于是执行 `await cmd_btw(state, args)`。返回 `True` 后，外层返回 `"continue"`，不会再进入主 Agent 循环。

[cmd_btw()](ui/commands.py#L427) 根据当前是否忙碌选消息和参数。这里两个名为 `deps` 的对象容易混淆。`run.ctx.deps` 是框架运行图的依赖，里面的 `user_deps` 才是本项目交给 `agent.iter(deps=...)` 的 `AgentDeps`。

```python
if run is not None:
    messages = run.all_messages()
    saved = run.ctx.deps.user_deps.cache_safe_params
else:
    messages = state.history
    saved = state.cache_safe_params
```

最后进入 [btw.ask_side_question()](btw.py#L32)。它补齐未完成的工具结果，按预算保留近期临时问答和主历史，再加上本次问题。[retry_request()](btw.py#L50) 包装单次模型请求，遇到可重试的网络错误会退避重试。这里不会执行工具，只有成功的文本回答才存入临时问答。

试试再问 `/btw 刚才那个结果再加一呢？`。模型可以看到临时答案 8001。普通提问看不到这两轮临时问答，主历史、检查点、`/api-detail` 和主会话用量都不会因为临时提问增加。模型服务仍可能对这次请求计费。见[连续追问用例](tests/test_btw_flow.py#L66)。

### 第三步，谁发起后台 fork？两个入口怎么汇合？

| 入口 | 传进去的消息 | 末尾的新任务 | `tool_call_id` |
| --- | --- | --- | --- |
| 手动输入 [`/subtask 只核对上文中的端口`](ui/commands.py#L456) | `state.history`，已经完成的主对话 | 命令后面的文字 | `None` |
| 模型提出 [`run_agent(agent_type="fork", ...)`](agent/tools/agents.py#L36) | `ctx.messages`，含刚发出的工具调用 | 模型提供的 `prompt` | 本次 `ctx.tool_call_id` |

手动命令经 `COMMANDS["subtask"]` 找到 `cmd_subtask`。模型走工具注册表找到 `run_agent`，判断 `agent_type == "fork"` 后直接调用 [spawn_fork()](fork.py#L154)。普通的 `explore`、`plan`、`general` 则会继续往下走 [get_agent_type()](agent/tools/agents.py#L53)，从空白历史启动。

在 `spawn_fork()` 里顺序看四段。

1. [复制上下文](fork.py#L170)，用 `_history_window()` 保留预算内近期消息并清理敏感内容，补齐未结束的工具调用，再追加 [build_fork_directive()](fork.py#L107) 生成的独立任务说明。主对话后续消息不会自动同步。
2. [_copy_reads()](fork.py#L174) 在预算内复制已读范围和版本。历史已被裁剪时，会改用空的 `ReadFileState()`，需要重新读取后才能编辑。
3. [worker = Agent(...)](fork.py#L176) 绑定父 Agent 的工具集，并在运行时加入当前连接的 [MCP 工具](mcp_servers.py#L314)。`_pin_main_params(saved)` 每个任务创建一组独立钩子，内部的 [`_pin`](fork.py#L130) 通过闭包记住派出那一刻的 `saved`。后台每次请求前都用这份设置和工具定义，有利于复用服务端的前缀缓存。是否实际命中取决于模型服务。
4. [registry.spawn_agent(description, run)](fork.py#L191) 的第二个参数是函数本身。注册表先建立 `Job`，再用 [loop.create_task()](background_jobs.py#L462) 调度 [_watch_agent()](background_jobs.py#L469)。调用方立即得到任务编号。稍后 `_watch_agent` 调用 [run(job)](fork.py#L183)，这才进入 [subagents.run_agent_job()](subagents.py#L304)。

### 第四步，为什么要补工具返回值？

打开[一次派出 fork 并查询待办的例子](tests/test_fork_flow.py#L93)。主模型的一条回复里有两个工具调用，名字和编号分别是 `run_agent / delegate`、`task_list / tasks`。

```text
父对话最后一条 ModelResponse
  ├─ ToolCallPart("run_agent", ..., tool_call_id="delegate")
  └─ ToolCallPart("task_list", ..., tool_call_id="tasks")
```

运行 `run_agent` 时，框架还在等这个函数返回 `job.id`。如果直接把这段历史交给另一个模型请求，两个调用后面都缺结果。让分支等父 Agent 先返回也不合适，因为父 Agent 正是在派出这个分支。

[close_pending_tool_calls()](fork.py#L80) 先复制消息，检查最后一批调用已经收到哪些结果，再为缺少的编号创建 `ToolReturnPart`。第二个参数 `placeholder_for` 是调用方提供的函数，决定每个编号填什么文字。

| 编号 | fork 副本里补的内容 | 主对话最终收到的内容 |
| --- | --- | --- |
| `delegate` | 和 `ctx.tool_call_id` 相同，填 `FORK_IS_YOU`，告诉分支这次派出的就是它 | 真实的后台任务编号 |
| `tasks` | 填 `PARENT_CALL`，说明结果由父 Agent 处理 | 真实的任务列表，本例为 `[]` |

`/btw` 用 [lambda call: STILL_RUNNING](btw.py#L37) 传入同样形式的函数。它不需要区分是谁派出了分支，统一告诉临时模型“调用还在主对话执行”。已有真实结果的编号不会再次补齐。参见[已有部分返回的用例](tests/test_btw_flow.py#L216)。

### 第五步，继承了什么？哪些地方仍要检查？

| 内容 | `/btw` | 后台 fork | 普通子 Agent |
| --- | --- | --- | --- |
| 主对话上下文 | 获取预算内的上下文和近期临时问答 | 复制派出时预算内的消息，再加独立指令 | 只收到委派指令和自身环境信息 |
| 工具执行 | 不执行 | 先检查分支限制，再走权限钩子 | 按角色限制和当前权限检查 |
| 文件读取记录 | 不使用文件工具 | 未裁剪历史时按预算复制 | 从空记录开始 |
| 文件回退 | 不修改文件 | 与主会话共享 `FileHistory` | 与主会话共享 `FileHistory` |
| 运行结果 | 临时显示 | 后台通知回传报告 | 后台通知回传报告 |

[capabilities](fork.py#L180) 中的 [fork_hooks](fork.py#L143) 拦截递归委派、主动提问、进出 Plan、待办操作、`monitor` 和 `job_kill`。工具定义仍可以出现在请求中，真正执行前会检查。即使在 `bypass` 模式下也不能用这些工具。其余调用通过 `await handler(args)` 进入 [check_sub_permission()](agent/sub_permissions.py#L82)，按当前模式决定执行、拒绝或送入审批队列。Plan 模式下，分支连主计划也不能代写。

继续看[已读文件测试](tests/test_fork_flow.py#L167)。主对话先读取 `@config.py`，分支随后直接调用 `edit_file`。它拿到了读过 8000 的记录，仍需获得本次写入授权。批准后磁盘变成 9000，主对话内的旧记录仍是 8000。两份读取记录独立，但操作的是**同一个工作目录**。外部改动会触发[版本冲突](tests/test_fork_flow.py#L277)，不会直接覆盖。用 `/rewind` 恢复共享检查点，也会影响分支通过文件工具做出的改动。

### 第六步，报告怎么回到主会话？

[run_agent_job()](subagents.py#L304) 为任务建立独立的依赖和后台命令注册表。[_run_nodes()](subagents.py#L253) 运行 `agent.iter(prompt=None, message_history=history, ...)`，指令已追加在历史末尾，不再传第二遍。每推进一个节点就[追加分支对话记录](subagents.py#L226)。Fork 最多请求 200 次，达到上限后从本次分支输出提取部分报告。

任务结束时，`job.result` 保存报告，`_watch_agent` 更新任务状态。主任务还在运行时，[请求前钩子](agent/hooks.py#L105) 会把完成通知附在下一次请求里。主输入框空闲时，[watch_jobs()](main.py#L243) 调用 [submit_job_notifications()](main.py#L233) 发起系统轮。主会话收到类似下面的内容。

```xml
<task-notification>
  <task-id>示例编号</task-id>
  <result>后台核对结果为 8000</result>
</task-notification>
```

沿用原有的可靠通知逻辑。只有整轮成功并调用 [apply_result()](main.py#L63) 、`state.finish_turn()` 成功保存后才确认通知，失败时下轮仍可补发。主会话不合并分支里的每一次读文件、命令输出和中间推理。后台任务日志和分支 JSONL 会保存在本机，完整记录可能包含父对话、文件和图片。请勿用包含凭据的对话做演示。

### 面试题

**为什么有了普通子 Agent，还需要 Fork？** 普通子 Agent 适合能独立描述的工作。需要依赖多轮讨论、已读文件或先前工具结果时，调用者可以派出一份上下文副本，省去重述背景。主会话只接收最终报告，代价是分支仍需处理已有历史，长上下文有额外的内存、存档和模型调用成本。

**两个分支同时改同一个文件，复制历史能解决冲突吗？** 复制历史只能隔离对话。写入还要复核文件版本、检查权限，并与其他写入共享同一份文件回退记录。这里也没有建立独立 Git 工作区，派并行任务时应划分好各自修改的文件。

委派时可以显式传入 `write_scope` 划分各自负责的文件或目录。空列表禁止文件写入，范围重叠的委派会被拒绝。普通子任务与 fork 共用执行名额和有上限的等待队列，派发时的权限上限也会保留。

**为什么临时追问可以和主任务并发？** 两个协程各自等待自己的模型请求。`/btw` 只读当前消息的副本，返回后只更新自己的问答列表。会话切换时用新列表替换旧列表，旧请求会被取消，显示答案前还会[核对列表身份](ui/commands.py#L449)，防止迟到的回答出现在新会话。

## 命令与内置工具速查

| 你在提示符输入 | 可以观察到什么 |
| --- | --- |
| `/help` | 列出可用命令。 |
| `/model [模型名]` | 查看模型，或在当前服务商内切换模型。 |
| `/revoke [工具名]` | 撤销指定工具的会话授权，省略工具名则清空全部。 |
| `/rewind` | 选择当前或压缩前的提问，预览改动，回退代码、对话或两者。 |
| `/compact [保留重点]` | 生成摘要并存档原会话，恢复最近的文件，保留旧回退点。 |
| `/mcp` | 尝试连接并启用全部已配置服务，显示连接状态和工具全名。 |
| `/jobs` | 列出当前会话的命令、子 Agent 和监控，显示任务状态、命令退出码和日志路径。 |
| `/agents` | 查看子 Agent 类型、来源、工具和已设置的请求上限，包括特殊的 fork。 |
| `/btw <问题>` | 借用主对话临时提问，主任务运行时也能用。回答仅用于本会话后续临时追问。 |
| `/subtask <任务>` | 继承当前上下文启动后台 fork，完成通知把报告送回主对话。 |
| `/memory` | 查看当前项目的记忆目录、主题文件清单和索引。 |
| `/dream` | 有记忆时请求模型整理，可能修改记忆文件和索引。规划期间暂停整理。 |
| `/status` | 查看模型、权限模式、计划路径及批准后恢复的模式、本会话放行的工具、会话 ID、历史消息条数、当前和压缩前的检查点数量、上下文估算与自动压缩阈值、任务进度和累计输入输出 token。 |
| `/api-detail` | 查看最近成功完成的一轮。每个请求的 `attempts` 含首次尝试及自动重试。`tools` 列出可用工具，实际调用看 `tool-call` 和 `tool-return`。 |
| `/new` | 换一个会话 ID，清空内存中的历史、用量、调用记录和记忆去重集合。项目记忆和旧会话保留在磁盘上。 |
| `/resume` | 用上下键选择当前项目的旧会话，回车恢复，Ctrl+C 取消。同时载入对应的任务列表和检查点，后续消息追加到选中的会话。 |
| `/exit` | 结束进程。每轮正常完成后就会保存，重新启动时可用 `/resume` 恢复。在等待输入时也能按 Ctrl+C 退出。 |

单独输入 `/` 也可以查看命令列表。

内置工具在 [agent/tools/__init__.py](agent/tools/__init__.py) 注册，外部工具取决于当前轮启用的 MCP 服务。下面列出模型可传的参数。签名中的 `ctx` 由框架注入。

| 函数 | 具体行为 |
| --- | --- |
| `read_file(path, offset=1, limit=None, char_offset=0)` | 读取带行号的 UTF-8 文本并记录范围，长行可接着读。图片直接返回图像。 |
| `glob(pattern, path=".", offset=1, limit=100)` | 按文件名模式搜索，按页返回路径。 |
| `grep(pattern, path=".", file_glob="*", offset=1, limit=100)` | 正则搜索 UTF-8 文本，显示路径、行号和片段。编辑前仍需读取原文。 |
| `load_skill(name)` | 读取已发现技能的根目录和正文。参考文件需要另行读取。 |
| `edit_file(path, old_string, new_string, replace_all=False)` | 精确替换已有文件中读过的片段，默认要求唯一匹配。 |
| `write_file(path, content)` | 创建文件或整体重写完整读过的文件。父目录需要已存在。 |
| `commit_edits(files)` | 一次预检 2 至 12 个关联文件，每项给出 `path` 和完整 `content`，写入失败时尝试回滚。 |
| `run_command(command, run_in_background=False)` | 前台默认最多等待 10 秒。后台立即返回任务编号和日志路径。 |
| `read_command_output(job_id, offset=0)` | 按任务编号分段查看命令输出。 |
| `monitor(command, description, timeout=300, persistent=False)` | 监控非空输出行。`persistent=True` 忽略指定超时，仍受总时限与限流约束。 |
| `job_kill(job_id)` | 终止本会话的后台命令、子 Agent 或监控，并清理它启动的进程。 |
| `run_agent(description, prompt, agent_type="general", write_scope=None)` | 返回后台任务编号，可分配写入范围。`agent_type="fork"` 时继承预算内的主对话上下文。 |
| `enter_plan_mode()` | 记住之前的权限模式，进入规划。 |
| `exit_plan_mode()` | 读取本会话的计划并请用户审批。只有批准才恢复之前的权限模式。 |
| `ask_user_question(questions)` | 向用户提 1–4 道选择题，每题 2–4 个选项。支持多选和自定义输入。 |
| `task_create(subject, description, active_form=None)` | 新建待办，返回编号和标题。 |
| `task_list()` | 按编号列出摘要，不附完整描述。 |
| `task_get(task_id)` | 查看单条任务的全部字段。 |
| `task_update(task_id, ...)` | 修改任务、追加依赖，或用 `status="deleted"` 删除记录。 |

**练习时请用不含敏感信息的文件。** 工具受目录、敏感路径及权限规则约束，命令仍在本机运行。读取结果可能发给模型并保存在本地。主对话单轮默认上限为 100 次请求、1,000,000 个 token、1,200 秒。调整方法见[操作指南](docs/operations.md)。

想自己传一次 `ctx.deps`，可以退出助手，在项目目录的 PowerShell 中运行这段小实验。它用一个只提供 `deps` 属性的对象代替框架上下文，直接调用工具，不请求模型，也不经过审批。文件在临时目录里，退出时自动清理。

```powershell
@'
import asyncio
import background_jobs
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from agent import ReadFileState
from agent.tools import write_file, read_file, edit_file, run_command

with TemporaryDirectory() as folder:
    path = str(Path(folder) / "hello.txt")
    background_jobs.JOBS_ROOT = Path(folder) / "jobs"
    jobs = background_jobs.JobRegistry("demo")
    ctx = SimpleNamespace(deps=SimpleNamespace(read_file_state=ReadFileState(), job_registry=jobs))
    print(write_file(ctx, path, "hello agent"))
    print(read_file(ctx, path))
    print(edit_file(ctx, path, "hello", "hi"))
    print(read_file(ctx, path))
    print(asyncio.run(run_command(ctx, "echo command-ok")))
'@ | .\.venv\Scripts\python.exe -X utf8 -
```

## 环境和模型

首次安装或换电脑时，在项目目录执行以下命令。下面的示例使用 Python 3.13。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\start.cmd
```

[agent/model.py](agent/model.py) 保留项目原先的 DeepSeek 入口。未指定 `MODEL` 时，如果设置了 `API_KEY`，就选择 `deepseek-flash`。否则使用千问 `qwen3.8-flash`，按顺序查找 `DASHSCOPE_API_KEY`、`~/.cherish-code/qwen.key`、`~/.cherish/qwen.key`。这里的 `~` 表示当前用户的主目录。

千问的默认模型名和百炼国内接口沿用本机的 Cherish Code 配置。可在启动前通过 `MODEL` 指定同一服务商的其他模型，图片输入需要所选模型支持视觉和工具调用。这个选项只更改模型名，密钥和服务商的选择规则保持不变。只在启动时读取现有密钥，无需复制到项目中。以后在 Cherish Code 里切换模型，本项目的模型名不会自动跟着变。可用 `/status` 查看实际选中的模型。
