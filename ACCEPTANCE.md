# 逐篇验收表

编号与[教程侧栏的「实现 Claude Code」](https://labuladong.online/zh/ai-coding/coding-agent/cli/)一致。每行的标题可打开原文。按公开可见的目标编写验收场景，测试编号与 `tests/test_lessons.py` 中的 `test_01_` 至 `test_22_` 一一对应。

## 运行方式

- `.\verify.cmd` 在临时目录里运行全部离线用例，包含 22 篇功能和终端交互。退出码 0 表示通过。
- `.\verify.cmd 13` 只运行第 13 篇。可替换为 01 至 22 的任意编号。断言失败时会给出具体用例与源码位置。
- `.\verify.cmd --live` 会使用本机千问配置和 API 额度。四个用例分别检查拒绝编辑与旁路追问、独立审批与回退、视觉识别、代码编辑与压缩恢复。使用临时文件，模型输出有随机性。
- 以下手动操作默认在项目根目录执行 `.\start.cmd --demo`，`!` 表示指定一次真实的工具调用。部分步骤需要用 `.\start.cmd` 连接大模型，已单独标明。示例创建的文件一律放进练习目录或单独的临时目录。每项可用 `/new` 重新开始。实际用量、请求内容和文件变更比模型口头报告更适合作为验收依据。

## 第一组　交互、会话和授权

| 编号与原文 | 操作 | 通过标准 | 源码 |
| --- | --- | --- | --- |
| 01 [命令系统](https://labuladong.online/zh/ai-coding/coding-agent/cli/) | `/help`，输入 `!list_files {}`，再看 `/api-detail`、`/status`、`/new`、`/status`、`/exit` | 帮助列全命令，读工具产生两次请求，详情可看到消息、工具定义与用量，新会话计数归零，退出正常 | cli、models |
| 02 [逐步输出](https://labuladong.online/zh/ai-coding/coding-agent/realtime-output/) | `!read_file {"path":"main.py"}` | 依次显示请求、工具名与参数、带行号结果、第二次请求、最终回答。按节点输出，模型私有推理不展示 | runtime |
| 03 [错误处理](https://labuladong.online/zh/ai-coding/coding-agent/error-handling/) | `!read_file {"path":"absent.txt"}`，接着输入 `/status`，另跑 `.\verify.cmd 03` | 已知和未知工具异常能作为结果返回，主循环继续。注入网络超时会重试，参数或凭据错误不会盲目重试 | models、permissions、cli |
| 04 [会话恢复](https://labuladong.online/zh/ai-coding/coding-agent/resume/) | 输入两轮消息后记下 `/status` 的会话 ID，重启并执行 `/resume ID前缀`，或直接用 `cherish -c`、`cherish -r ID前缀` | 会话 ID、消息和累计用量恢复，继续聊时增量追加 JSONL。另一个项目不显示本会话 | storage |
| 05 [权限审批](https://labuladong.online/zh/ai-coding/coding-agent/permission/) | 默认模式下尝试 `!run_command {"command":"Write-Output OK"}`，先拒绝，再用 `a` 批准，重复相同命令。用 Shift+Tab 切换 | 拒绝不执行。完全一致的调用免重复审批，改参数重新询问。acceptEdits 自动允许编辑。bypass 通过自动测试验证 | permissions、cli |
| 06 [自动审批](https://labuladong.online/zh/ai-coding/coding-agent/auto-mode/) | 真机用 `.\verify.cmd --live` 的 auto 用例，再跑 `.\verify.cmd 06` | 候选操作和用户目标单独传给 Plus。自动用例覆盖 ALLOW、DENY、非规范响应和服务故障，后两种必须转人工 | permissions、models |

## 第二组　文件、上下文和协作

| 编号与原文 | 操作 | 通过标准 | 源码 |
| --- | --- | --- | --- |
| 07 [可靠编辑](https://labuladong.online/zh/ai-coding/coding-agent/file-edit/) | `.\verify.cmd 07`，再试下方“编辑及回退” | 拒绝盲写、并发覆盖、缺失原文和非唯一替换。可显式全替换，串行执行，保留 CRLF 与 UTF-8 BOM，拒绝越界路径 | workspace、tools |
| 08 [引用文件](https://labuladong.online/zh/ai-coding/coding-agent/file-mention/) | 输入 `@mai` 选择 main.py，提交后打开 `/api-detail` | 请求已包含匹配的 read_file 调用与结果，无需先请求模型决定读什么。支持带空格的文件名与多文件。敏感路径拒绝读取 | cli、runtime |
| 09 [上下文注入](https://labuladong.online/zh/ai-coding/coding-agent/context-injection/) | 用 `--root .\examples\playground` 启动并引用 `@maths.py`。运行 `.\verify.cmd 09` 模拟外部改动 | 系统信息有日期、目录、项目规范，在 Git 根目录含状态。外部变化以 system-reminder 进入下一次请求 | workspace、runtime |
| 10 [主动提问](https://labuladong.online/zh/ai-coding/coding-agent/ask-user-question/) | `!ask_user_question {"questions":[{"question":"哪些功能","options":["搜索","编辑","导出"],"multi_select":true},{"question":"偏好配色"}]}`，依次答 `1,3` 和 `蓝色` | 终端暂停等待解答，两道题一起返回，能单选、多选、自由输入或空行取消 | tools |
| 11 [任务管理](https://labuladong.online/zh/ai-coding/coding-agent/task-management/) | `!task_create {"subject":"补测试"}`，`!task_update {"task_id":"1","status":"in_progress"}`，`!task_get {"task_id":"1"}`，`!task_list {}`，`/compact`，`/tasks` | 四个工具可用，状态在对话外保存。压缩与恢复后步骤仍在，变化时注入提醒 | tools、storage |
| 12 [长期记忆](https://labuladong.online/zh/ai-coding/coding-agent/memory/) | `!memory_write {"name":"demo","title":"提交约定","body":"用 feat 前缀"}`，确认后 `/new`、`/memory`、`!memory_read {"name":"demo"}`。结束后 `!memory_delete {"name":"demo"}` | 新会话只常驻标题索引，正文按需加载。测试 12 另验证同名更新、后台提炼与周期合并归档。真实自动提炼需显式启用 | extensions、tools |
| 13 [回退](https://labuladong.online/zh/ai-coding/coding-agent/rewind/) | 运行下方“编辑及回退”，再运行 `.\verify.cmd 13` | 可选仅对话、仅文件、两者。支持恢复旧内容、撤销新文件，外部修改时中止覆盖。文件回退范围见 README | storage |
| 14 [上下文压缩](https://labuladong.online/zh/ai-coding/coding-agent/compact/) | 进行多轮交互后 `/compact`、`/status`。在线验证见 live 的 edit_compact_resume | 历史切换到摘要与近期文件，原始记录保留。超过阈值时下一轮开始前自动触发。离线模式仅生成索引 | runtime、storage |

### 编辑及回退

在 `.\start.cmd --demo --root .\examples\playground` 的新会话里逐行输入。先确认目录里没有自己的 `trial.txt`。

```text
/mode acceptEdits
!write_file {"path":"trial.txt","content":"A"}
!edit_file {"path":"trial.txt","old_string":"A","new_string":"B"}
/rewind 2 both
y
!read_file {"path":"trial.txt"}
/rewind 1 both
y
```

第一次回退后应读到 A，第二次回退后文件应不存在。两个文件工具执行的写入均有版本记录。回退不会退还已经消耗的 token。

## 第三组　扩展、后台工作和分支

| 编号与原文 | 操作 | 通过标准 | 源码 |
| --- | --- | --- | --- |
| 15 [注册 MCP](https://labuladong.online/zh/ai-coding/coding-agent/mcp/) | `.\verify.cmd 15` 启动真实本地 stdio 示例，也可按 README 配置后执行 `/mcp`、`!mcp__lesson__echo {"text":"OK"}` | 项目配置覆盖同名用户配置。完成连接、工具发现、服务说明、名称前缀、调用审批与回显 | extensions、examples |
| 16 [后台命令](https://labuladong.online/zh/ai-coding/coding-agent/background/) | `!run_command {"command":"Start-Sleep 1; Write-Output READY","run_in_background":true}`，批准后输入 `/jobs` 与 `/jobs ID` | 先返回 ID，命令完成后收到通知，可按需查日志。可通过 `/stop ID` 中止运行中的任务 | jobs、cli |
| 17 [子任务](https://labuladong.online/zh/ai-coding/coding-agent/subagent/) | `/agent explore 查找入口`，也可用 `/agent reviewer 审查 main.py`。真机可要求模型调用 run_agent | 子任务不带主历史，单独保存对话，报告通过通知回传。自定义类型读取 Markdown。子任务默认强制只读 | runtime、extensions |
| 18 [事件监听](https://labuladong.online/zh/ai-coding/coding-agent/monitor/) | `!monitor {"command":"Write-Output one; Start-Sleep 3; Write-Output two"}`，批准后等待 | 非空行逐次入队，结束时另发通知。忙时下一次请求注入，空闲时自动唤醒。按批合并并限制队列，日志可查 | jobs、cli |
| 19 [图片输入](https://labuladong.online/zh/ai-coding/coding-agent/image/) | 真机用 `@文件.png` 或 Ctrl+V 位图，也可 `!read_file` 离线读取工作区图片 | 可接收 PNG、JPEG、WebP、GIF。请求详情隐藏图片字节。live 测试实际识别红色样本，剪贴板依赖操作系统与终端 | cli、workspace |
| 20 [渐进式技能](https://labuladong.online/zh/ai-coding/coding-agent/skill/) | `/skills`，`!load_skill {"name":"check-python"}`，`!load_skill {"name":"check-python","resource":"checklist.md"}` | 先展示轻量目录，再按名称读正文、按相对路径读附属资料，拒绝越出技能目录 | extensions |
| 21 [规划审批](https://labuladong.online/zh/ai-coding/coding-agent/plan/) | `/plan`，`!write_file {"path":"PLAN.md","content":"先测试后修改"}`，`!exit_plan_mode {}`，输入修改意见。再次提交，答 `y` | 计划写入会话专属位置。批准前禁止改项目、运行命令和调用 MCP。拒绝保留规划状态，批准回原模式，支持模型主动进入 | permissions、runtime、tools |
| 22 [旁路提问和分支](https://labuladong.online/zh/ai-coding/coding-agent/fork/) | 输入 `我的代号是梨子`。连续 `/btw 代号是什么`、`/btw 翻译为英文`，再 `/fork 总结当前任务`。自然语言用真机 | 旁路提问仅调用一次模型，支持连续追问，不增加主历史消息数。fork 继承主对话与相同工具定义，单独执行并回传报告。缓存实际命中取决于服务商 | runtime、cli |

## 验收记录与边界

在 Windows、Python 3.13.5 环境下验证了 30 项离线测试与 4 项千问联调。`tests/test_terminal.py` 用输入管道验证 Shift+Tab、拒绝审批、空闲唤醒、运行中旁路提问和中断。工具调用和文件回退断言检查真实磁盘内容。

测试覆盖本项目定义的行为。没有逐一用真实模型跑遍所有自然语言场景。操作系统真实剪贴板、第三方远程 MCP 服务、其他模型提供商与缓存命中率仍需在对应环境体验。真实调用产生的 token 数量和模型措辞会变化。
