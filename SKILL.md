---
name: ut-agent-bridge
description: 按用户要求在 Antigravity 桌面端、Codex 桌面端与其他本机 AI 助手（Codex ACP/exec、Antigravity ACP/print、Claude Code、Gemini CLI、OpenCode、Hermes、DeepSeek Harness）或 DeepSeek API 之间相互咨询、独立出方案、审方案/审代码、提供第二意见，并在独立 Git worktree 中委派受控的代码修改任务；同时提供零依赖本地 MCP Server、角色模板、跨模型会话线程、后台异步任务与独立验收钩子。仅用于明确要求其他助手或跨模型协作的任务。
---

# 跨助手协作（支持 Antigravity 与 Codex 桌面端互通）

主助手负责理解目标、整理材料、核实结论和最终交付。仅在用户明确要求其他助手、跨模型或多助手协作时调用；用户指定了成员就使用指定成员，不悄悄换人。不要把一个助手的结论当成事实或把共识当成验证。

本 Skill 同时服务于 **Antigravity 桌面端** 与 **Codex 桌面端**（两处目录通过软链接保持一致，脚本已自动补齐 macOS 桌面应用常见缺失的用户 `PATH`）：
- **在 Antigravity 桌面端中调用 Codex**：咨询用 `--agents codex`（自动优先 `codex-acp`）或 `--agents codex-acp`；受控委派改代码用 `work --agent codex-acp`。
- **在 Codex 桌面端中调用 Antigravity**：咨询用 `--agents antigravity-acp`（`agy acp --sandbox`）或 `--agents antigravity`（`agy --print --mode plan --sandbox`）；受控委派改代码用 `work --agent antigravity-acp`。
- **零依赖本地 MCP Server（桌面端推荐）**：也可直接将 `scripts/mcp_server.py` 注册到 Antigravity 和 Codex 桌面端，直接调用 `bridge_doctor` / `bridge_list` / `bridge_consult` / `bridge_work` / `bridge_thread_*` / `bridge_job_*`，无需手工落盘临时 brief 文件。运行 `python3 <skill目录>/scripts/bridge.py mcp-config` 可打印两端即用配置片段。

## 选择工作方式

- 独立方案（`--role planner`）：给目标、约束和验收标准，不给主助手已有方案；并列比较思路，核查关键依据。
- 审方案 / 审代码（`--role reviewer`）：提供方案、相关差异和必要上下文，按严重级别列出可复现问题，区分已核实与推断。
- 对抗式挑战审查（`--role adversarial`）：质疑默认假设、并发/安全/回滚风险与更简替代路线。
- 第二意见（`--role second-opinion`）：把问题、背景和待判断点说清楚，避免暗示期望结论。
- 跨助手实施（`work`）：仅在用户明确要求其他助手完成修改时使用下面的派活流程；主助手负责验收和任何后续合并。

## 派活修改代码

首版只支持 Git 项目、单个执行者、明确的文件列表：`codex-acp`、`antigravity-acp`、`opencode-acp`、`hermes-acp`、`dsh-acp`（或 `~/.config/ut-agent-bridge/agents.json` 中 `work_enabled: true` 的自定义 ACP 成员）。先阅读源项目状态和任务，确定目标、允许修改的具体文件、验收标准和不该改变的内容。检查是否有未提交或未跟踪的改动；如有，不要忽略或擅自提交。先判断任务是否依赖这些改动，并在不破坏现有工作的前提下为其准备包含所需内容的干净基线；无法安全准备时说明阻碍。

以源项目 HEAD 创建独立 worktree：
- 默认允许的 worktree 根目录同时包含 `/Users/tong/.codex/worktrees` 与 `/Users/tong/.gemini/antigravity/worktrees`（如需其他目录，可通过 `--worktree-root` 或环境变量 `UT_AGENT_BRIDGE_WORKTREE_ROOT` 指定）。
- 在 Codex 桌面端中，创建在 `~/.codex/worktrees/<任务名>/<仓库名>` 后可调用 Codex 的 worktree attachment 工具关联当前对话；在 Antigravity 桌面端中，可创建在 `~/.gemini/antigravity/worktrees/<任务名>/<仓库名>`（或 `~/.codex/worktrees/...`）并向用户汇报路径与 diff。

将任务写入工作区内的 UTF-8 文本文件（或通过 MCP `bridge_work` 直接传 `brief`），调用：

```bash
# 例：在 Antigravity 桌面端中向 Codex 委派受控修改，并附加线程上下文与独立验收命令
python3 <skill目录>/scripts/bridge.py work --agent codex-acp \
  --repo <源项目路径> --worktree <独立worktree路径> \
  --brief <任务文件路径> --allow <精确相对文件路径> \
  --thread <线程ID> --verify "<独立验证命令>" --timeout 180
```

关键约束与审计能力：
- 每个允许修改的文件各写一个 `--allow`；不支持通配符、目录或符号链接（允许新建 worktree 内子目录普通文件，写入拒绝穿过符号链接）。
- 源工作区有未提交改动时默认拦截；仅在主助手确认任务不依赖这些改动时才可加 `--source-changes-independent`（结果标明 `source_dirty: true`）。
- ACP 文件读取限 worktree 内且排除 `.git/`，文件写入与 `edit` 权限请求仅在白名单内放行一次，其余权限请求拒绝（优先返回 `reject_once`）。
- 完成后返回 `diff_stat`、`changed_files`、`outside_allowed`、`ignored_created`（本次新增的 `.gitignore` 忽略文件）、`head_changed`、`permission_denied` / `denied_permissions`。若存在越界或 HEAD 变动，`status` 置为 `scope_violation`（保留 `original_status`）并跳过 `--verify`。
- 若指定 `--verify`，由桥接脚本自身在 worktree 中运行验证命令并记录 `verification`（失败时 `status: verification_failed`，保留现场不自动回滚）。
- 长任务可加 `--background`，立即返回 `job_id`，通过 `jobs status/result/cancel` 追踪。

无论对方声称什么，都要核实 diff、验证输出与越界字段；`status: ok` 不等于无需人工复核。只在验收成功且符合当前任务授权时交付或合并；不自动提交、推送或发布。

## 外部助手咨询

先运行 `python3 <skill目录>/scripts/bridge.py list`（或桌面端排障运行 `bridge.py doctor`）查看可执行程序、自定义配置和 `DEEPSEEK_API_KEY` 状态。仅发送完成任务所需、用户允许发送的材料；敏感数据先缩小或脱敏。

```bash
python3 <skill目录>/scripts/bridge.py consult \
  --agents codex,deepseek --role reviewer \
  --files <只读参考文件> --thread <线程ID> \
  --brief <任务文件路径> --timeout 180
```

增强选项：
- `--role default|planner|reviewer|adversarial|second-opinion`：注入结构化角色提示词。
- `--files <路径>`（可重复）：显式附加只读 UTF-8 参考文件（拒绝目录与 `.git/`，受总大小限制保护，绝不自动打包整个仓库）。
- `--thread <ID>`：将前序跨助手线程（保存在 `~/.local/share/ut-agent-bridge/threads/`）的精简上下文带入本轮并追加记录；可用 `bridge.py threads list|show|delete` 管理。
- `--background`：后台异步执行并立即返回 `job_id`；可用 `bridge.py jobs list|status|result|cancel` 查看、取结果或终止进程组。
- `--scrub-env KEY1,KEY2`：启动子进程前显式剥离指定环境变量。
- `~/.config/ut-agent-bridge/agents.json`：可选声明式配置，用于注册或覆写自定义 `cli` / `acp` 成员（支持 `command`、`work_enabled`、`default_model`、`env`、`scrub_env`）。

### Codex（ACP 与 exec）

- `--codex-transport auto|acp|exec`（默认 `auto`）：检测到 `codex-acp`（`--codex-acp-cmd` > `CODEX_ACP_CMD` > `PATH`）时优先走 ACP，否则回退 `codex exec`；显式 `acp` 无适配器时直接报 `unavailable`。
- `--codex-model <model>` 在 ACP 下通过 `session/set_config_option` / `session/set_model` 协商（不支持则报错），`exec` 下传 `-m <model>`。

### Antigravity 与通用 ACP 成员

预设包含 `codex-acp`、`antigravity-acp`（`agy acp --sandbox`）、`gemini-acp`、`opencode-acp`、`kimi-acp`、`qwen-acp`、`dsh-acp`、`codebuddy-acp`、`minimax-acp`、`hermes-acp`、`pi-acp`；本机 CLI 另含 `antigravity`（`agy --print --mode plan --sandbox --output-format text --disable-slash-commands`）。自定义程序用 `--agents acp --acp-command-json '["program","acp"]' --cwd <可信目录>`，可选 `--acp-model <model>`。

- **咨询模式**：不开放宿主 `fs`/`terminal`，传空 `mcpServers`，优先协商 `read-only` mode，拒绝所有入站权限请求。
- **超时与诊断**：超时先发 `session/cancel` 再终止进程组，返回 `stage`、`partial_answer`、`stderr` 与 `duration_ms`。
- **特定本机配置**：`~/.config/ut-agent-bridge/dsh-acp.json`（仅保存 `node` 与 `node_path`，不存密钥）和 `hermes-acp.json`（注入独立 `HERMES_HOME`，使用 `DEEPSEEK_API_KEY`）。出错时报告原因，不静默替换成员或用户默认配置。

### DeepSeek API

直接调用官方 API，使用进程环境变量 `DEEPSEEK_API_KEY`，默认 `deepseek-flash` 思考模式（可用 `--deepseek-model` / `--deepseek-thinking` 覆盖）；`--timeout` 透传至 HTTP 超时与子进程终止。桌面应用未继承环境变量时，用 `bridge.py doctor` 核实并提示用户配置，不声称 Key 一定可用。

### 安全与交付边界

ACP 的权限拒绝仅约束经过 ACP 的权限请求，不限制 Agent 自己的进程权限、预配置的工具、网络、环境变量或外部副作用；CLI 保守参数也不等于系统级强沙箱。只在可信目录与可信程序上运行，不开启自动批准或强行解除沙箱。

结果需标明哪些来自其他助手（含实际 `transport` / `model`）、哪些已由主助手核实及未核实的关键点；使用了外部服务时明确告知，不把未运行的检查说成通过。
