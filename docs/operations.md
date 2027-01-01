# 运行、排查和恢复

第一次安装按 [README](../README.md#首次运行) 操作。在 PowerShell 进入项目根目录，运行 `.\start.cmd`。下文以 Windows、Python 3.13 为例。

## 从一条提问看执行过程

输入 `看看 @main.py 里用户按回车后会调用哪些函数，只解释，不修改。`

1. [main.py](../main.py) 的 `on_submit()` 分流命令和普通问题。`run_agent_loop()` 准备会话、恢复记录与回退点，`_run_nodes()` 处理本轮输入。
2. [mentions.py](../mentions.py) 读取引用文件，把内容和读取范围交给本轮。引用太长时按提示续读。[mcp_servers.py](../mcp_servers.py) 根据问题决定这轮加载哪些外部工具。
3. [agent/execution.py](../agent/execution.py) 的 `drive_nodes()` 推进主 Agent 和子 Agent 的节点。[agent/hooks.py](../agent/hooks.py) 在模型请求前注入提醒、控制输入预算，并在调用工具前检查权限。
4. 如果模型还想搜索函数，`glob` 找文件，`grep` 找匹配行，`read_file` 读取具体内容。工具返回给模型后才产生下一次模型请求。回答会逐段显示。
5. 输入 `/api-detail`，逐次看工具名、请求尝试次数、结束原因和 token。输入 `/status` 查看本会话累计用量、压缩阈值、回退点、权限及计划状态。

## 遇到问题时

| 现象 | 怎么处理 |
| --- | --- |
| 模型提示限流或服务暂不可用 | [重试策略](../agent/resilience.py) 对尚未开始流式响应的连接错误、429 和 5xx 做有限退避。服务端要求等待太久时直接停止。余额不足、认证失败、已开始输出的请求不自动重试。 |
| 工具报错或反复调用 | `ModelRetry` 提示模型纠正参数。普通错误字符串作为工具结果进入下一次请求。这两种都不会触发网络退避。连续失败或反复出现同一组调用会停止本轮。检查最近的工具输出再继续。 |
| 中断后想继续 | 重新启动，输入 `/resume` 选择会话。若有恢复记录，检查回填的问题和中断前的部分回复，核对 `/jobs` 和工作区后再提交。已启动的命令不会自动重放。需要时重新添加剪贴板附件。 |
| 会话尾部损坏 | 交互式恢复会询问是否备份原件并保留可验证的完整前缀。取消时保留原件。若提示会话正被占用，先结束另一个写入这一会话的进程。 |
| 窗口快满 | 输入 `/compact 保留接口约束、未完成任务和验证结果`。摘要校验失败会保留原历史。自动压缩连续失败三次会暂停，可手动重试。 |
| 想撤回某次修改 | 用 `/rewind` 选择压缩前或压缩后的提问，再选只退对话、只退代码或两者。先让后台任务结束。对话回退会恢复相应任务和计划状态。代码回退只能覆盖有文件快照的改动，命令、外部服务产生的副作用需另行核对。 |
| 要切换模型 | `/model` 查看模型，空闲时用 `/model <模型名>` 切换当前服务商的模型。只对本次运行生效，下一次请求才验证服务端可用性。长期默认值由 `MODEL` 指定。 |
| 只想临时追问 | `/btw 这个函数的返回值是什么？` 复用主对话副本，保留有限的临时问答，不执行工具。`/subtask 查一下测试覆盖了哪些入口` 会创建后台分支，可用 `/jobs` 跟踪。 |

### 计划审批与权限

- 按 Shift+Tab 切换到 `plan`。本地文件编辑只放行当前计划文件。模型提交计划后，界面显示送审版本。拒绝后需要更改内容才能重新送审，取消会暂停本轮。手动离开规划不会把计划标成已批准。
- [审批记录](../plan_state.py) 校验计划内容。中断的审批和内容已变化的旧批准都会回到草稿。摘要、技能和外部工具返回的内容都不能替用户批准。
- `/revoke run_command` 撤销指定工具授权，`/revoke` 撤销本会话的全部工具授权。编辑授权区分路径，命令授权区分命令与前后台参数。子任务还受到派发时权限的限制。
- 默认以项目目录为工作区。普通外部文件需要逐次确认，搜索和批量编辑只接受允许的目录。`CODING_AGENT_ALLOWED_ROOTS` 可配置额外的绝对目录，Windows 用分号分隔。敏感文件仍受限制。
- 默认规划模式仍可能询问是否执行命令。需要收紧命令和外部工具时，在启动前设 `CODING_AGENT_PLAN_STRICT=1`。命令预检无法提供操作系统级隔离，只批准你理解的命令。

### 文件、任务和工具

- 阅读超长文本时，`read_file` 的 `offset` 从第 1 行开始，`char_offset` 是行内从 0 开始的字符位置。`read_command_output` 的 `offset` 以字节计。按返回的下一页位置读取即可，避免再次执行命令。
- 搜索结果不计作已读。覆盖前需要完整读取原文件，并通过版本校验。`commit_edits` 可同时提交 2 至 12 个文件。发生异常时尝试回滚已经写入且未被其他程序改过的文件。突然断电、强制结束进程或外部并发写入时仍需检查磁盘。
- [任务管理](../tasks_store.py) 同步前置和后续关系，拒绝不存在的依赖和循环依赖。`/jobs` 查看后台命令、监控和子任务。重启后可恢复任务记录和待通知结果，无法接管旧进程。后台通知在对话成功保存后确认，异常恢复时可能再次出现。
- `/agents` 查看可用子 Agent。派发工具 `run_agent` 可用 `write_scope` 限定写入范围。并发已满时任务排队，队列已满时返回提示。
- 默认按需连接 MCP。问题中明确写服务名时，该轮和紧接着的一次追问可用对应工具。写 `MCP` 会尝试连接全部可用服务。`/mcp` 会在本次运行持续启用已允许的服务。连接失败后可以重连，调用失败不会自动重放工具。
- `/memory` 查看记忆，`/dream` 检查并整理记忆，整理可能请求模型并写入记忆文件。规划期间暂停写入。过期条目退出常规召回，文件仍保留。技能清单按需刷新，项目中的有效同名技能覆盖个人技能。

## 调整资源预算

在启动前设置环境变量。下面的示例只影响当前 PowerShell 和其启动的子进程。

```powershell
$env:CODING_AGENT_REQUESTS = "40"
$env:CODING_AGENT_TURN_TIMEOUT = "600"
$env:CODING_AGENT_PLAN_STRICT = "1"
.\start.cmd
```

下表省略公共前缀 `CODING_AGENT_`。数字按十进制填写，超出允许范围的值回退到默认值。各项实现见 [settings.py](../settings.py) 及对应模块。

| 用途 | 变量和默认值 |
| --- | --- |
| 主对话单轮上限 | `REQUESTS=100` 次，`TURN_TOKENS=1000000`，`TURN_TIMEOUT=1200` 秒 |
| 重复调用和连续失败 | `REPEAT_LIMIT=6`，`TOOL_FAILURES=5` |
| 额外重试次数及服务端等待上限 | `RETRIES=3`，`RETRY_MAX_SECONDS=60` 秒 |
| 上下文和输出预留 | `CONTEXT_WINDOW` 默认按模型判断，`OUTPUT_RESERVE=8192`，预留最多为窗口的四分之一 |
| 文件、引用和项目指令 | `READ_CHARS=32000`，`READ_TOKENS=32768`，`MENTION_CHARS=48000`，`INSTRUCTION_CHARS=16000` |
| 图片数量、大小、像素及缩放边长 | `MAX_IMAGES=6`，`IMAGE_BYTES=8388608`，`TOTAL_IMAGE_BYTES=25165824`，`IMAGE_PIXELS=24000000`，`IMAGE_EDGE=2048` |
| 审查模型及超时 | `REVIEW_MODEL` 默认跟随当前模型，`REVIEW_TIMEOUT=15` 秒 |
| 搜索时间、单文件字节和结果字符数 | `SEARCH_TIMEOUT=8` 秒，`SEARCH_FILE_BYTES=2000000`，`SEARCH_CHARS=16000` |
| 前台命令等待和分页字节 | `COMMAND_TIMEOUT=10` 秒，`SHELL_PAGE_BYTES=24000` |
| 进程、后台命令和监控 | `MAX_PROCESSES=8`，`SHELL_TIMEOUT=1800` 秒，`MONITOR_TIMEOUT=3600` 秒 |
| 日志轮转 | `JOB_LOG_BYTES=4194304`，`JOB_LOG_BACKUPS=2` |
| 子任务并发、队列、超时 | `SUBAGENT_CONCURRENCY=3`，`SUBAGENT_QUEUE=16`，`SUBAGENT_TIMEOUT=600` 秒 |
| 子任务预算 | `SUBAGENT_REQUESTS` 普通任务上限默认 100，fork 默认 200，具体任务可更低。`SUBAGENT_TOKENS=500000`，`SUBAGENT_REPORT_CHARS=12000` |
| 临时问答和分支 | `BTW_HISTORY_TURNS=8`，`BTW_HISTORY_CHARS=16000`，`FORK_HISTORY_CHARS=120000` |
| 记忆和技能 | `MEMORY_CANDIDATES=20`，`MEMORY_TTL_DAYS=365`，`SKILL_LIST_CHARS=4000`，`SKILL_BYTES=32000` |
| MCP | `MCP_LAZY=1`，`MCP_CONNECT_TIMEOUT=30` 秒，`MCP_TOOL_TIMEOUT=30` 秒，`MCP_RECONNECT_DELAY=3` 秒，`MCP_RESULT_CHARS=16000` |

窗口依次采用模型专用配置、全局配置、SDK 提供的模型窗口。都不可用时按 131072 处理。模型名转大写，非字母数字转下划线，例如 `demo-v1` 对应 `CODING_AGENT_CONTEXT_WINDOW_DEMO_V1`。若实际接口限制更小，应按接口限额配置。

[请求预算](../agent/context_budget.py) 按 UTF-8 文本字节数和图片数量估算，计入指令和工具定义。先在请求副本中合并重复输出，再缩短旧工具结果和旧回复。仍无法容纳时停止发送，保留用户提问。实际 token 以服务端返回为准，辅助请求和子任务有各自的预算，主轮上限不能用作账户费用上限。

## 存储清理和离线验证

会话、备份和日志可能含有本地文件内容。常见敏感字段会脱敏，存档仍是明文。不要公开上传用户目录下的 `.my-claude-code`。在项目根目录运行以下命令预览可清理项。

```powershell
.\.venv\Scripts\python.exe -m maintenance --days 30 --max-mb 512 --remind-days 90
```

默认只预览。确认清单后，在相同命令末尾加 `--apply` 才会删除。容量限制只针对可清理的数据，按最旧优先，至少保留一天。主会话、回退点引用的数据和待处理通知受到保护，有未恢复数据、锁冲突或索引异常的会话会跳过。`--remind-days` 只提醒。

本地检查可依次执行以下命令，最后一条在 Git 仓库中运行。

```powershell
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m unittest discover -s tests
.\.venv\Scripts\python.exe tools/check_secrets.py
```

测试使用临时目录、模拟模型和本地模拟服务。通过离线测试无法验证真实供应商额度、网络连通性或外部 MCP 服务行为。
