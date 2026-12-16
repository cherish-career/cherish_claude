# Cherish Code

一个可以在终端读代码、改文件、运行测试的编程助手。按 [labuladong「实现 Claude Code」系列](https://labuladong.online/zh/ai-coding/coding-agent/cli/) 的 22 篇组织，使用 Python、Pydantic AI 和可替换的模型接口独立实现。它不包含 Anthropic 的模型权重或 Claude Code 源码。

**从 [逐篇验收表](ACCEPTANCE.md) 开始。** 每一篇都有操作、预期结果、代码位置和独立测试编号。离线验收用测试模型驱动同一套工具和权限逻辑，实际推理交给配置的模型。

## 快速上手

推荐 Python 3.13，最低 3.11。Windows 用户在 PowerShell 中执行以下命令。

```powershell
git clone https://github.com/cherish-career/cherish_claude.git
Set-Location .\cherish_claude
.\setup.cmd
.\start.cmd --demo --root .\examples\playground
```

### 先离线试读文件

在 `default ›` 后逐行输入以下内容。演示模式只识别显式工具调用，执行的是本地真实文件和权限逻辑，无需 API 密钥。普通自然语言会原样回显。

```text
!read_file {"path":"maths.py"}
/status
/api-detail
/exit
```

你会看到带行号的 Python 源码、模拟调用的 token 估算以及每次请求的详情。

### 接入千问，让模型修复代码

首次配置时，将 `.env.example` 复制为 `.env`。在本机编辑器中填写自己的 `DASHSCOPE_API_KEY`，或通过系统环境变量设置它。已有配置请跳过复制步骤。不要把真实密钥写进示例、提交记录或问题描述。

```powershell
if (-not (Test-Path -LiteralPath .\.env)) { Copy-Item .\.env.example .\.env }
# 填好密钥之后启动
.\start.cmd --root .\examples\playground
```

看到 `default ›` 后输入下面这句话。练习里的 `add` 故意写成了减法。

> 请检查 @maths.py 的 add 函数，用 edit_file 修好它，只改有问题的一行。不要执行命令。

1. 阅读编辑请求。输入 `y` 允许这一次，或者输入 `n` 拒绝。
2. 输入 `/status` 查看当前模型、消息数和累计用量。`/api-detail` 可展开最近一轮请求及响应。
3. 如果刚才批准了编辑，输入 `/rewind 1 both` 并确认 `y`，检查 `maths.py` 是否还原为 `return a - b`。
4. `/exit` 退出。使用 `.\start.cmd` 在当前目录工作，或者用 `.\start.cmd --root "D:\my-project"` 指定其他项目。

```powershell
.\start.cmd --demo             # 本地演示，不需要模型
.\start.cmd -p "/status"       # 单条命令，不产生推理费用
.\verify.cmd                   # 所有离线回归测试
.\verify.cmd 07                # 单独检查第 7 篇
.\verify.cmd --live            # 千问真实联调，计入 API 用量
```

## 模型底座

应用负责组织上下文、执行工具、请用户审批和保存会话。模型决定下一步、生成代码和解释结果。使用已有的云端接口就能工作，无需训练模型或安装 GPU。更换底座时应检查模型的工具调用能力，图片验收还需要视觉能力。

示例配置使用 [阿里云百炼的 OpenAI 兼容接口](https://help.aliyun.com/zh/model-studio/qwen-api-via-openai-chat-completions/)。主模型为 `qwen3.8-flash`，在 `auto` 模式下用 `qwen3.7-plus` 发起独立的风险审查请求。密钥从环境变量 `DASHSCOPE_API_KEY` 或本机 `%USERPROFILE%\.cherish\qwen.key` 读取。后者是用户目录下的明文文件，请限制访问。已通过系统环境变量或独立文件配置密钥时，`.env` 中保留模型选择即可。

**费用与数据。** 输入自然语言、后台事件唤醒、`/btw`、`/compact`、自动审批和子任务等都可能发起额外模型调用。项目目录、Git 状态、项目规范、引用的文件、工具结果以及对话中使用的图片可能发给选定的服务。`/api-detail` 用于本机调试，内容可能包括代码和用户输入，分享前请检查。`/status` 记录成功响应上报的 token，最终账单以服务商为准。

## 在终端直接输入 cherish

激活虚拟环境后，`cherish` 命令在当前 PowerShell 窗口中可用。切换工作目录时，配置仍然来自安装目录的 `.env`，环境变量优先。历史记录按工作目录隔离。恢复对话时，权限回到 `default`，需要重新确认写入。

```powershell
. .\.venv\Scripts\Activate.ps1
cherish --help
cherish --root .\examples\playground -c     # 继续该项目最近一次会话
cherish --root .\examples\playground -r ID  # 把 ID 换成 /status 显示的唯一会话前缀
```

### macOS 与 Linux

在克隆后的仓库目录运行以下命令。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
.venv/bin/python main.py --demo
.venv/bin/python verify.py
```

## 切换模型

| CHERISH_PROVIDER | 模型与密钥 | 用法 |
| --- | --- | --- |
| `qwen` | `CHERISH_MODEL`、`DASHSCOPE_API_KEY` | 示例使用百炼中国内地官方兼容端点 |
| `deepseek` | `deepseek-flash`、`DEEPSEEK_API_KEY` 或 `API_KEY` | 教程使用的模型系列 |
| `openai` | 自定模型名、`OPENAI_API_KEY` | Chat Completions，使用兼容服务时设置 `CHERISH_BASE_URL` |
| `anthropic` | 自定 Claude 模型名、`ANTHROPIC_API_KEY` | 使用 Anthropic SDK |
| `local` | 已部署的本地模型名，可选 `CHERISH_LOCAL_KEY` | 默认连接 `http://127.0.0.1:11434/v1` |
| `demo` | 无 | 接受 `!工具名 JSON参数`，其他文本作回显示例 |

切换提供商请同步更改 `CHERISH_MODEL`，删除旧的 `CHERISH_REVIEW_MODEL` 或改成同一提供商的可用模型。`CHERISH_COMPACT_AT` 控制轮次开始前的自动摘要阈值，默认 48000。`CHERISH_AUTO_MEMORY=1` 打开额外的后台记忆提炼与周期整理，默认关闭。修改设置后重启。

## 交互与权限

| 操作 | 命令 |
| --- | --- |
| 帮助、用量和 API 调试 | `/help`、`/status`、`/api-detail`、`/api-detail on`、`/api-detail off` |
| 会话 | `/new`、`/resume`、`/resume ID前缀`、`/compact`、`/rewind`、`/exit` |
| 权限与计划 | `/mode default`、`/mode acceptEdits`、`/plan`、`/mode auto`、`/mode bypass` |
| 任务、记忆与扩展 | `/tasks`、`/memory`、`/memory 名称`、`/skills`、`/mcp` |
| 后台与分支 | `/jobs`、`/jobs ID`、`/stop ID`、`/agent explore 任务`、`/fork 任务` |
| 临时提问与中断 | `/btw 问题`、`/btw clear`、`/cancel` |

输入 `@` 弹出文件补全，含空格使用 `@"my file.py"`。Ctrl+V 读取剪贴板位图，若终端拦截快捷键，请用 `@截图.png`。Shift+Tab 在 default、acceptEdits、plan 之间切换。命令审批时 `a` 只记住本会话内完全相同的操作参数。

- **default** 自动允许项目内的普通读取，改文件、执行命令和使用 MCP 工具需要批准。
- **acceptEdits** 还会直接允许文件编辑和记忆写入、删除。命令仍需确认。
- **plan** 只可写会话专用的计划文件。模型提交计划后，`y` 批准并返回先前模式，其他文字作为修改意见。用户可以主动切换模式。
- **auto** 提交独立审查，结果为允许、拒绝或转人工。离线演示和审查异常时转人工。
- **bypass** 跳过常规工具审批。与 auto 一样，进入前需要人手输入完整模式名确认。

**边界。** 命令由当前系统用户执行，Windows 使用 PowerShell，其他系统使用 `/bin/sh`。审批不能提供操作系统级隔离。只在可信仓库授权运行命令或 MCP 服务。只读子任务无法执行 shell 或写入。`/rewind` 的文件回退范围为主会话 `write_file`、`edit_file` 记录的文件，不覆盖后续外部修改，也无法撤回命令、MCP 或长期记忆的副作用。切换会话或退出会停止本进程管理的后台任务。

## 扩展与存储

- 首次使用 MCP 示例，在本项目根目录执行 `Copy-Item .\examples\mcp.json .\.mcp.json`，仅在尚无配置时使用。重启并核对命令后同意连接。用户目录 `~/.cherish/.mcp.json` 和项目 `.mcp.json` 都支持 `mcpServers`，同名优先项目配置，支持 stdio 或 Streamable HTTP URL。
- `.claude/skills/check-python/SKILL.md` 展示按需加载技能，`.claude/agents/reviewer.md` 演示自定义只读助手。也可将定义放在 `~/.cherish` 或项目 `.cherish` 的对应子目录。打开项目时会读取根目录 `AGENTS.md`。
- 默认状态目录是 `~/.cherish/projects/<项目路径摘要>/`，可用 `CHERISH_HOME` 切换。`sessions` 保存增量 JSONL，`versions` 保存内容备份，`plans` 保存方案，`memory` 保存跨会话 Markdown，`jobs` 保存日志和子对话。它们可能包含代码、提示和图片。新建、压缩、回退会保留原始日志，均不等同于删除数据。请避免多个进程同时写同一个会话。

## 代码入口

`main.py` → `cherish/cli.py` → `runtime.py` 的 `Agent.iter` → `models.py` 的请求记录和重试 → `permissions.py` 的工具审批 Hook → `tools.py`。文件读写和检查点分别由 `workspace.py`、`storage.py` 实现。后台调度见 `jobs.py`，MCP、技能和记忆见 `extensions.py`。

测试及手动验收步骤详见 [ACCEPTANCE.md](ACCEPTANCE.md)。项目按公开可见的教程目标独立编写，部分页面只展示导言或小节目录。接口细节以本项目代码和验收表为准。
