# Cherish Code

Cherish Code 是一款使用千问的终端编程助手。在项目目录启动后，可以用自然语言请它读代码、编辑文件、执行命令，也可以先让它提出计划，确认后再动手。

## 在 Windows 上启动

需要 Python 3.11 或更高版本。在 PowerShell 中执行以下命令。

```powershell
git clone https://github.com/cherish-career/cherish_claude.git
Set-Location .\cherish_claude
.\setup.cmd
.\start.cmd --check
.\start.cmd
```

`setup.cmd` 会在项目目录创建虚拟环境并安装依赖。`--check` 只检查本地依赖和密钥是否能加载，不请求模型。第一次使用时，请先按照下文配置密钥。已有 `~/.cherish/qwen.key` 的用户可以直接启动。

看到 **Cherish Code** 欢迎页后，输入 `/help` 查看命令，或从一个只读任务开始。

> 请阅读 @main.py，解释从启动到接收第一条消息的调用过程。不要执行命令或修改文件。

在其他项目里使用时，先从安装目录激活虚拟环境，再切换工作目录。

```powershell
. .\.venv\Scripts\Activate.ps1
Set-Location D:\my-project
cherish
```

### macOS 和 Linux

在仓库目录运行以下命令。也可以在虚拟环境中执行 `python -m pip install -r requirements.txt` 后通过 `python main.py` 启动。

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
cherish --check
cherish
```

## 配置千问

Cherish Code 连接阿里云百炼中国内地的 OpenAI 兼容接口。按以下顺序查找密钥，找到第一个非空值即使用。

1. 环境变量 `DASHSCOPE_API_KEY`。
2. 安装目录 `.env` 中的 `DASHSCOPE_API_KEY`。从源码安装时可以复制 `.env.example` 创建此文件。
3. 用户目录的 `~/.cherish-code/qwen.key`。
4. 用户目录已有的 `~/.cherish/qwen.key`。

密钥文件只写一行密钥，保存在本机。不要将密钥粘贴到对话、代码或 Git 提交中。修改配置后重启程序。

| 配置项 | 默认值 | 用途 |
| --- | --- | --- |
| `CHERISH_MODEL` | `qwen3.8-flash` | 主对话、工具调用、自动审批、子任务、摘要和记忆共用的模型 |

主对话和子任务在响应开始前遇到网络连接错误或 HTTP 5xx 错误时，重试 Hook 会依次等待 1、2、4 秒，最多重试 3 次。HTTP 4xx 错误直接返回。SDK 内置重试已关闭。

模型会收到对话、工作目录信息、项目规范、所引用的文件、图片和工具结果。后台事件、记忆提炼、审批、压缩和分支任务也可能产生模型调用和费用。`/status` 的用量只反映当前主会话统计，完整用量以百炼账单为准。

## 终端操作

主对话默认使用流式输出。收到第一段正文后，文字会在 `● assistant` 下逐段显示，保留换行、代码缩进和 Markdown 标记。工具调用及其结果单独显示。按 Esc 或 Ctrl+C 打断，或中途断流时，已显示的文字会留在终端，程序不会重放请求，也不会把半截回答写入会话历史。

| 目标 | 操作 |
| --- | --- |
| 查看帮助和当前状态 | `/help`、`/status`、`/api-detail` |
| 新建或恢复会话 | `/new`、`/resume`，在列表中选择历史会话 |
| 回退或压缩 | `/rewind`，按提示选择对话、代码或两者。用 `/compact` 或 `/compact 保留测试结论` 生成摘要 |
| 旁路提问 | `/btw 问题`，可在主任务执行期间追问，回答不写入主对话 |
| 创建分支任务 | `/subtask 任务描述`，继承主对话上下文，在后台执行 |
| 查看后台工作 | `/jobs` 查看任务状态和日志，`/agents` 查看可用子助手 |
| 查看扩展与记忆 | `/mcp`、`/memory`、`/dream`，其中 `/dream` 会手动整理记忆 |
| 引用文件和图片 | 输入 `@` 后选择文件。Windows 用 Alt+V 粘贴剪贴板图片，其他系统用 Ctrl+V |
| 控制执行 | Ctrl+B 将前台命令转入后台。Esc 或 Ctrl+C 中断当前任务，`/exit` 退出 |

### 权限与回退

Shift+Tab 按下表顺序循环切换权限。当前模式显示在输入区下方。`/new` 和 `/resume` 会清空本次会话的工具授权，权限模式保持不变。

| 模式 | 行为 |
| --- | --- |
| default | 常规读取和部分工具直接执行。修改项目文件、运行需授权的命令时先询问 |
| acceptEdits | 自动允许文件编辑，其他审批规则沿用默认模式 |
| plan | 只允许文件工具修改指定计划文件。提交计划时可批准或反馈修改意见 |
| auto | 文件编辑自动放行，其余待审批操作交给千问审查。审查失败时转人工 |
| bypass | 跳过工具审批，只在可信环境中使用 |

选择“本会话不再询问”会按工具名称授权，下一次调用的参数可能不同。命令使用系统默认 shell，Windows 上通常是 `cmd.exe`。命令和 MCP 服务以当前用户权限运行，审批不能隔离操作系统。请先检查项目配置及请求执行的命令。

`edit_file` 只在上次读取的片段中检查匹配次数，写入时默认替换全文中的第一处匹配。分段读取时，如果其他位置也有相同文本，建议提供更多上下文来定位目标。`replace_all=true` 会替换全文所有匹配项。

`/rewind` 只跟踪通过 `write_file` 和 `edit_file` 记录的改动。它不能撤销命令和外部服务的副作用，恢复版本时可能覆盖后续手工编辑。请先检查改动清单。压缩会存档原对话，并清除旧的回退检查点。

## 数据与扩展

- 默认在 `~/.cherish-code/` 下保存会话、任务、计划、后台日志和剪贴板图片。会话目录名沿用原项目的规则，将工作路径中除英文字母和数字以外的字符替换为短横线。此前以哈希值命名的目录仍会保留，`/resume` 不会自动发现其中的会话。
- 工作目录的 `AGENTS.md` 会作为项目说明加载。`.cherish-code/agents/*.md` 可定义自定义子助手。
- 技能从用户目录和项目目录的 `.cherish-code/skills/` 中发现，先读取名称和描述，匹配后再加载正文。仓库包含 [代码审查示例](.cherish-code/skills/reviewing-code/SKILL.md)。
- MCP 启动时自动加载用户级 `~/.cherish-code/mcp.json` 和项目级 `.mcp.json`，同名服务以项目配置为准。两者都使用 `mcpServers` 字段。启动时会直接运行配置中的命令或连接远程服务，请先检查陌生项目中的 `.mcp.json`。

## 验证

在安装好依赖的虚拟环境里运行以下命令。测试会创建临时项目，用模拟响应检查千问请求参数、流式输出与中断、工具调用、记忆召回、子任务和终端交互，无需真实密钥。

```sh
python -m unittest discover -s tests -v
```
