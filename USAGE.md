# UT Agent Bridge 使用手册（Antigravity & Codex 桌面端版）

`ut-agent-bridge` 是面向 **Antigravity 桌面端** 与 **Codex 桌面端** 的跨助手协作桥接器（支持 Skill + 本地零依赖 MCP Server 双形态），用于多模型独立出方案、交叉审代码、对抗式挑战、跨模型线程续聊、后台异步长任务，以及在独立 Git worktree 中做受控代码委派与验收。

---

## 1. 当前本机就绪状态

| 类别 | 已配置 / 已就绪项 |
|---|---|
| **技能目录（已软链接统一）** | `/Users/tong/.codex/skills/ut-agent-bridge` ⇄ `/Users/tong/.agents/skills/ut-agent-bridge` |
| **Antigravity 桌面端 MCP** | 已写入 `~/.gemini/config/mcp_config.json`（服务名：`ut-agent-bridge`） |
| **Codex 桌面端 MCP** | 已写入 `~/.codex/config.toml`（服务名：`ut_agent_bridge`） |
| **可咨询成员（只读）** | `codex`（自动优先 `codex-acp`）、`codex-acp`、`antigravity`、`antigravity-acp`、`claude`、`gemini`、`gemini-acp`、`opencode-acp`、`hermes-acp`、`dsh-acp`、`deepseek`、自定义 `acp` |
| **可派活改代码成员（Worktree）** | `codex-acp`、`antigravity-acp`、`opencode-acp`、`hermes-acp`、`dsh-acp` |
| **默认允许 Worktree 根目录** | `~/.codex/worktrees` 与 `~/.gemini/antigravity/worktrees` |

> **首次生效提示**：写入配置后，重启 Antigravity 桌面端 / Codex 桌面端（或新开会话）即可加载新注册的 `ut-agent-bridge` MCP Server，直接调用 `bridge_*` 工具。

---

## 2. 桌面端日常用法（直接用自然语言即可）

在 Antigravity 或 Codex 桌面端中，你**不需要记命令或写临时文件**，直接说明想找谁、做什么、用什么角色即可：

### 场景 A：跨助手咨询 / 多模型对比（只读，不改代码）

- **独立出方案（`planner`）**
  > “用 `ut-agent-bridge` 让 **Codex** 和 **DeepSeek** 以 `planner` 角色独立给这个重构任务出方案，附带参考文件 `src/auth.ts`，线程 ID 叫 `auth-v2`。”
- **交叉代码审查（`reviewer`）**
  > “用 `ut-agent-bridge` 让 **Claude** 和 **Codex** 以 `reviewer` 角色审查我刚改的 `src/api.ts` 和 `src/store.ts`，按严重级别列出问题。”
- **对抗式压力测试（`adversarial`）**
  > “在 Codex 里用 `ut-agent-bridge` 找 **Antigravity (`antigravity-acp`)** 对这份数据库迁移方案做 `adversarial` 对抗式审查，重点挑并发、数据丢失和回滚漏洞。”
- **中立第二意见（`second-opinion`）**
  > “用 `ut-agent-bridge` 问一下 **Gemini** 和 **DeepSeek** 对这个缓存选型的 `second-opinion`。”

### 场景 B：跨模型连续对话（`thread_id`）

先多模型评审达成结论，再带着同一线程交给另一个助手继续深挖或实施：

1. **第 1 轮（方案评审）**：
   > “用 `ut-agent-bridge` 找 `codex` 和 `deepseek` 评审方案，角色 `adversarial`，线程 ID 用 `order-refactor`。”
2. **第 2 轮（带着共识继续细化或派活）**：
   > “继续使用 `ut-agent-bridge` 的线程 `order-refactor`，把修改派给 `codex-acp` 执行。”
3. **随时查看历史线程**：
   > “用 `bridge_threads_list` 看看最近有哪些跨助手线程” / “用 `bridge_thread_show` 看一下 `order-refactor` 的全部记录。”

### 场景 C：Antigravity ↔ Codex 受控委派改代码（独立 Git Worktree）

适用场景：你在 Antigravity 桌面端中想让 **Codex** 动手改某几个文件（或在 Codex 桌面端中想让 **Antigravity** / **OpenCode** / **Hermes** / **DeepSeek Harness** 改某几个文件），但希望**严格限制修改范围、不污染当前工作区、且自动验收**。

- **在 Antigravity 桌面端中派活给 Codex**：
  > “帮我建一个独立 worktree，用 `ut-agent-bridge` 把这个修复任务派给 `codex-acp`，只允许修改 `src/parser.py` 和 `tests/test_parser.py`，改完后自动跑 `pytest tests/test_parser.py` 验收，不要自动提交或合并，给我看 diff 和验证结果。”
- **在 Codex 桌面端中派活给 Antigravity**：
  > “建一个独立 worktree，用 `ut-agent-bridge` 派给 `antigravity-acp`，只允许改 `web/App.tsx`，完成后跑 `npm test` 验收。”

**安全保障机制**：
- 源仓库若有未提交改动默认拦截，防止在错误基线上干活（仅当主助手确认改动无关时才会显式传 `source_changes_independent: true`）。
- 仅开放 worktree 内只读（排除 `.git/`），仅放行 `allow` 白名单内的普通文件写与单次 `edit` 权限（禁止写穿符号链接）。
- 结束后自动审计 `changed_files`、`outside_allowed`、`ignored_created`、`head_changed`、`diff_stat`；若越界直接标为 `scope_violation` 并自动跳过验证命令。
- 验证命令（`verify`）由桥接器本身在 worktree 内执行，不轻信被委派助手的口头汇报。

### 场景 D：耗时 2–5 分钟的长任务（后台异步模式）

遇到大文件深度审查或复杂派活时，加一句“后台执行”避免阻塞桌面端超时：

1. **启动后台任务**：
   > “用 `ut-agent-bridge` 后台运行（`background: true`）：让 `codex` 和 `deepseek` 对 `src/` 核心模块做 `adversarial` 审查。”
2. **查进度 / 取结果 / 取消**：
   > “用 `bridge_job_status` 看一下任务进度” / “用 `bridge_job_result` 取回结果” / “如果卡住了用 `bridge_job_cancel` 取消它。”

---

## 3. MCP 工具速查表（10 个工具）

| 工具名 | 用途 | 关键参数 |
|---|---|---|
| `bridge_doctor` | 全面诊断桌面端环境、可用成员、配置文件与 worktree 根目录 | `codex_acp_cmd`（可选） |
| `bridge_list` | 列出所有 CLI / ACP / 自定义成员及 `DEEPSEEK_API_KEY` 状态 | `codex_acp_cmd`（可选） |
| `bridge_consult` | 向一个或多个助手发起只读咨询 | `agents`、`brief`、可选 `role` / `files` / `thread_id` / `cwd` / `codex_transport` / `codex_model` / `acp_model` / `deepseek_model` / `deepseek_thinking` / `scrub_env` / `timeout` / `background` |
| `bridge_work` | 在干净独立 Git worktree 中委派受控代码修改 | `agent`、`repo`、`worktree`、`brief`、`allow`、可选 `verify` / `thread_id` / `source_changes_independent` / `worktree_root` / `acp_model` / `timeout` / `background` |
| `bridge_threads_list` | 列出已保存的跨助手线程 | 无 |
| `bridge_thread_show` | 查看某个线程的完整轮次记录 | `thread_id` |
| `bridge_jobs_list` | 列出最近的后台异步任务 | `limit`（默认 30） |
| `bridge_job_status` | 查看后台任务实时状态与进程存活 | `job_id` |
| `bridge_job_result` | 获取后台任务完整结果 JSON | `job_id` |
| `bridge_job_cancel` | 终止运行中的后台任务（按进程组清理） | `job_id` |

---

## 4. 角色预设（`role`）对照表

| `role` 值 | 适用场景 | 注入的行为要求 |
|---|---|---|
| `default` | 通用自由提问 | 不附加额外模板 |
| `planner` | 独立出架构/实现方案 | 输出核心思路与取舍、分步计划、风险假设与可验证验收标准 |
| `reviewer` | 代码审查 / 方案评审 | 按 `Critical / High / Medium / Low` 分级，给依据与修复建议，区分事实与推断 |
| `adversarial` | 上线前挑刺 / 压力测试 | 主动质疑默认假设，排查边界、竞态、安全、数据丢失与回滚成本并给替代方案 |
| `second-opinion` | 关键决策第二意见 | 中立对比利弊与盲区，不预设结论，列出决策前待核实问题 |

---

## 5. 自定义扩展配置（可选）

### 5.1 声明式新增/覆写成员：`~/.config/ut-agent-bridge/agents.json`

无需改 Python 代码，创建 `~/.config/ut-agent-bridge/agents.json` 即可注册或覆写成员：

```json
{
  "my-custom-acp": {
    "type": "acp",
    "command": ["/path/to/my-agent", "acp"],
    "work_enabled": true,
    "default_model": "my-model-id",
    "env": {
      "MY_AGENT_PROFILE": "strict"
    },
    "scrub_env": ["OPENAI_API_KEY", "GH_TOKEN"]
  }
}
```

### 5.2 已有本机专用配置

- `~/.config/ut-agent-bridge/dsh-acp.json`：为 DeepSeek Harness（`dsh-acp`）指定兼容的 `node` 与 `node_path`（不存密钥）。
- `~/.config/ut-agent-bridge/hermes-acp.json`：为 Hermes（`hermes-acp`）指定隔离的 `hermes_home`，避免改动默认 Hermes 用户配置。

### 5.3 数据存储目录

- 会话线程：`~/.local/share/ut-agent-bridge/threads/<thread_id>.json`（权限 `0600`）
- 后台任务：`~/.local/share/ut-agent-bridge/jobs/<job_id>/`（含 `meta.json`、`request.json`、`result.json`、`worker.log`）

---

## 6. 常用排障与手动 CLI 命令

如果某个助手调用异常，在桌面端直接说 **“跑一下 `bridge_doctor`”**，或在终端执行以下命令排查：

```bash
BRIDGE=/Users/tong/.codex/skills/ut-agent-bridge/scripts/bridge.py

# 1. 环境体检（检查 PATH 兜底、所有 CLI/ACP、配置与 worktree 根目录）
python3 "$BRIDGE" doctor

# 2. 查看两端即用 MCP 配置片段
python3 "$BRIDGE" mcp-config

# 3. 跑全量自动化自检（28 项单元与集成测试）
python3 /Users/tong/.codex/skills/ut-agent-bridge/scripts/test_bridge_acp.py

# 4. 管理历史线程与后台任务
python3 "$BRIDGE" threads list
python3 "$BRIDGE" jobs list
```

### 常见桌面端问题排查

1. **DeepSeek 提示 `DEEPSEEK_API_KEY is not set`**：
   - macOS 桌面应用从 Dock/Spotlight 启动时可能不继承 `~/.zshrc` 中的环境变量。
   - 解决：在 Antigravity 的 `~/.gemini/config/mcp_config.json` 对应 server 的 `env` 中配置，或在终端配置环境变量后启动桌面应用。
2. **某个 ACP 成员报认证错误（`authMethods`）**：
   - `bridge_list` 仅检查可执行文件存在，不代表已登录。需先在终端完成对应工具的登录（如 `codex login`、`agy login`、`claude`、`gemini`）。
3. **返回 `permission_denied: true`**：
   - 咨询模式下会故意拒绝所有工具/写文件权限请求；派活模式下会拒绝白名单外的文件或终端执行请求。请检查返回答案是否因此不完整。
4. **安全边界提醒**：
   - CLI 保守参数与 ACP 拒权**不等于操作系统级强沙箱**；仅在可信仓库与可信程序中使用，外发到云端模型前先对敏感信息脱敏；任何派活改动必须由主助手复核 diff 与验证结果后再决定是否合并。
