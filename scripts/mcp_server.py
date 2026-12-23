#!/usr/bin/env python3
"""Zero-dependency stdlib MCP stdio server exposing ut-agent-bridge tools to Antigravity and Codex Desktop."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

import bridge  # noqa: E402
import bridge_ext  # noqa: E402

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "ut-agent-bridge", "version": "2.0.0"}
SERVER_INSTRUCTIONS = (
    "UT Agent Bridge connects Antigravity Desktop, Codex Desktop, local coding CLIs/ACP agents, "
    "and DeepSeek API for independent consultations, cross-agent threads, background jobs, and "
    "bounded Git worktree delegations. Never treat another assistant's output as verified fact."
)


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "bridge_doctor",
            "description": "Diagnose available local CLI/ACP agents, desktop PATH fallback, worktree roots, and config files.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "codex_acp_cmd": {"type": "string", "description": "Optional override command for codex-acp."},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "bridge_list",
            "description": "List available local CLI/ACP agent presets, custom agents, and DeepSeek API key presence.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "codex_acp_cmd": {"type": "string", "description": "Optional override command for codex-acp."},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "bridge_consult",
            "description": (
                "Send an explicit UTF-8 brief to one or more local assistants (codex, antigravity, antigravity-acp, "
                "codex-acp, claude, gemini, opencode-acp, hermes-acp, dsh-acp, deepseek, etc.) in read-only mode. "
                "Supports role presets, explicit reference files, cross-agent thread continuity, and background execution."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["agents", "brief"],
                "properties": {
                    "agents": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "description": "Distinct agent member names (use bridge_list to inspect).",
                    },
                    "brief": {"type": "string", "description": "Explicit UTF-8 task/brief text to send."},
                    "role": {
                        "type": "string",
                        "enum": list(bridge_ext.ROLES.keys()),
                        "default": "default",
                        "description": "Structured consultation role preset.",
                    },
                    "files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Explicit read-only UTF-8 reference file paths to attach.",
                    },
                    "thread_id": {"type": "string", "description": "Optional thread ID for cross-agent context continuity."},
                    "cwd": {"type": "string", "description": "Trusted working directory for CLI/ACP sessions."},
                    "timeout": {"type": "integer", "minimum": 1, "maximum": 3600, "default": 180},
                    "codex_transport": {"type": "string", "enum": ["auto", "acp", "exec"], "default": "auto"},
                    "codex_acp_cmd": {"type": "string"},
                    "codex_model": {"type": "string"},
                    "acp_model": {"type": "string"},
                    "acp_command": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Custom ACP argv array (required exactly when 'acp' is in agents).",
                    },
                    "deepseek_model": {"type": "string", "default": "deepseek-flash"},
                    "deepseek_thinking": {"type": "string", "enum": ["enabled", "disabled"], "default": "enabled"},
                    "scrub_env": {"type": "array", "items": {"type": "string"}},
                    "background": {"type": "boolean", "default": False, "description": "Run asynchronously and return a job_id."},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "bridge_work",
            "description": (
                "Delegate bounded code edits in an existing clean isolated Git worktree to an allowed ACP worker "
                "(codex-acp, antigravity-acp, opencode-acp, hermes-acp, dsh-acp, or work_enabled custom agent). "
                "Enforces exact file allowlist, audits diff/HEAD/ignored artifacts, and optionally runs an independent verification command."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["agent", "repo", "worktree", "brief", "allow"],
                "properties": {
                    "agent": {"type": "string", "description": "Delegated ACP worker name."},
                    "repo": {"type": "string", "description": "Absolute path to source Git repository."},
                    "worktree": {"type": "string", "description": "Absolute path to clean isolated Git worktree."},
                    "brief": {"type": "string", "description": "Explicit UTF-8 task description."},
                    "allow": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "description": "Exact relative file paths allowed to be modified.",
                    },
                    "source_changes_independent": {"type": "boolean", "default": False},
                    "worktree_root": {"type": "string", "description": "Optional override for permitted worktree parent root."},
                    "codex_acp_cmd": {"type": "string"},
                    "acp_model": {"type": "string"},
                    "thread_id": {"type": "string", "description": "Optional thread ID to inject prior context and record outcome."},
                    "verify": {"type": "string", "description": "Optional verification command run independently by bridge in worktree."},
                    "timeout": {"type": "integer", "minimum": 1, "maximum": 3600, "default": 180},
                    "background": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "bridge_threads_list",
            "description": "List saved cross-agent conversation threads.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "bridge_thread_show",
            "description": "Read full saved turn history of a cross-agent conversation thread.",
            "inputSchema": {
                "type": "object",
                "required": ["thread_id"],
                "properties": {"thread_id": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "bridge_jobs_list",
            "description": "List recent background consult/work jobs.",
            "inputSchema": {
                "type": "object",
                "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 30}},
                "additionalProperties": False,
            },
        },
        {
            "name": "bridge_job_status",
            "description": "Check live status of a background job.",
            "inputSchema": {
                "type": "object",
                "required": ["job_id"],
                "properties": {"job_id": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "bridge_job_result",
            "description": "Read the result of a completed background job.",
            "inputSchema": {
                "type": "object",
                "required": ["job_id"],
                "properties": {"job_id": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        {
            "name": "bridge_job_cancel",
            "description": "Cancel a running background job and terminate its process group.",
            "inputSchema": {
                "type": "object",
                "required": ["job_id"],
                "properties": {"job_id": {"type": "string"}},
                "additionalProperties": False,
            },
        },
    ]


def _validate_brief_str(brief: Any) -> str:
    if not isinstance(brief, str) or not brief.strip():
        raise ValueError("brief must be a non-empty UTF-8 string")
    if len(brief.encode("utf-8")) > bridge.LIMIT:
        raise ValueError(f"brief exceeds {bridge.LIMIT} bytes")
    return brief


def _validate_timeout(value: Any, default: int = 180) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 3600:
        raise ValueError("timeout must be an integer between 1 and 3600")
    return value


def _call_tool(name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    if name == "bridge_doctor":
        return bridge.doctor_report(args.get("codex_acp_cmd")), True

    if name == "bridge_list":
        return bridge.list_agents(args.get("codex_acp_cmd")), True

    if name == "bridge_threads_list":
        return {"threads": bridge_ext.list_threads()}, True

    if name == "bridge_thread_show":
        tid = bridge_ext.validate_thread_id(str(args.get("thread_id") or ""))
        doc = bridge_ext.load_thread(tid)
        if doc is None:
            return {"status": "not_found", "thread_id": tid}, False
        return doc, True

    if name == "bridge_jobs_list":
        limit = args.get("limit", 30)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be an integer between 1 and 200")
        return {"jobs": bridge_ext.list_jobs(limit=limit)}, True

    if name == "bridge_job_status":
        jid = bridge_ext.validate_job_id(str(args.get("job_id") or ""))
        st = bridge_ext.get_job_status(jid)
        if st is None:
            return {"status": "not_found", "job_id": jid}, False
        return st, True

    if name == "bridge_job_result":
        jid = bridge_ext.validate_job_id(str(args.get("job_id") or ""))
        res = bridge_ext.get_job_result(jid)
        return res, res.get("status") != "not_found"

    if name == "bridge_job_cancel":
        jid = bridge_ext.validate_job_id(str(args.get("job_id") or ""))
        res = bridge_ext.cancel_job(jid)
        return res, res.get("status") != "not_found"

    if name == "bridge_consult":
        raw_agents = args.get("agents")
        if not isinstance(raw_agents, list) or not raw_agents or any(not isinstance(x, str) or not x.strip() for x in raw_agents):
            raise ValueError("agents must be a non-empty list of agent names")
        names = [x.strip() for x in raw_agents]
        cli_map, acp_map, _, _ = bridge._all_registries()
        valid_agents = set(cli_map) | set(acp_map) | {"deepseek", "acp"}
        if any(n not in valid_agents for n in names) or len(set(names)) != len(names):
            raise ValueError("agents must contain distinct supported names; call bridge_list first")

        brief = _validate_brief_str(args.get("brief"))
        role = args.get("role", "default")
        if role not in bridge_ext.ROLES:
            raise ValueError(f"unsupported role: {role}")
        timeout = _validate_timeout(args.get("timeout"), 180)
        cwd = args.get("cwd")
        if cwd is not None and (not isinstance(cwd, str) or not Path(cwd).expanduser().is_dir()):
            raise ValueError(f"working directory does not exist: {cwd}")

        acp_command = args.get("acp_command")
        if acp_command is not None:
            if not isinstance(acp_command, list) or not acp_command or any(not isinstance(x, str) or not x for x in acp_command):
                raise ValueError("acp_command must be a non-empty list of non-empty strings")
        if ("acp" in names) != (acp_command is not None):
            raise ValueError("acp_command is required exactly when 'acp' is in agents")

        thread_id = args.get("thread_id")
        if thread_id is not None:
            thread_id = bridge_ext.validate_thread_id(str(thread_id))

        files = args.get("files")
        if files is not None and (not isinstance(files, list) or any(not isinstance(x, str) or not x for x in files)):
            raise ValueError("files must be a list of file path strings")

        # Validate attached files and prompt size upfront even for background mode
        attached_section, _ = bridge_ext.load_attached_files(files, base_dir=cwd)
        bridge_ext.compose_prompt(
            brief,
            role=role,
            attached_section=attached_section,
            thread_context=bridge_ext.render_thread_context(thread_id) if thread_id else "",
            max_bytes=bridge.LIMIT,
        )

        req = {
            "agents": names,
            "brief": brief,
            "role": role,
            "files": files,
            "thread_id": thread_id,
            "cwd": cwd,
            "timeout": timeout,
            "acp_command": acp_command,
            "codex_transport": args.get("codex_transport", "auto"),
            "codex_acp_cmd": args.get("codex_acp_cmd"),
            "codex_model": args.get("codex_model"),
            "acp_model": args.get("acp_model"),
            "deepseek_model": args.get("deepseek_model", "deepseek-flash"),
            "deepseek_thinking": args.get("deepseek_thinking", "enabled"),
            "scrub_env": args.get("scrub_env"),
        }
        if args.get("background"):
            meta = bridge_ext.create_and_launch_job(
                SCRIPTS_DIR / "bridge.py",
                kind="consult",
                request_payload=req,
                summary={"agents": names, "role": role, "thread_id": thread_id},
            )
            return meta, True
        return bridge.execute_consult_request(req)

    if name == "bridge_work":
        agent = str(args.get("agent") or "").strip()
        valid_work = bridge._work_agents_set()
        if agent not in valid_work:
            raise ValueError(f"agent must be one of: {', '.join(sorted(valid_work))}")
        repo = args.get("repo")
        worktree = args.get("worktree")
        if not isinstance(repo, str) or not repo.strip() or not isinstance(worktree, str) or not worktree.strip():
            raise ValueError("repo and worktree must be non-empty paths")
        allow = args.get("allow")
        if not isinstance(allow, list) or not allow or any(not isinstance(x, str) or not x.strip() for x in allow):
            raise ValueError("allow must be a non-empty list of exact relative file paths")
        brief = _validate_brief_str(args.get("brief"))
        timeout = _validate_timeout(args.get("timeout"), 180)
        thread_id = args.get("thread_id")
        if thread_id is not None:
            thread_id = bridge_ext.validate_thread_id(str(thread_id))

        req = {
            "agent": agent,
            "repo": repo,
            "worktree": worktree,
            "brief": brief,
            "allow": [x.strip() for x in allow],
            "source_changes_independent": bool(args.get("source_changes_independent", False)),
            "worktree_root": args.get("worktree_root"),
            "codex_acp_cmd": args.get("codex_acp_cmd"),
            "acp_model": args.get("acp_model"),
            "thread_id": thread_id,
            "verify": args.get("verify"),
            "timeout": timeout,
        }
        if args.get("background"):
            meta = bridge_ext.create_and_launch_job(
                SCRIPTS_DIR / "bridge.py",
                kind="work",
                request_payload=req,
                summary={"agent": agent, "worktree": worktree, "allow": req["allow"]},
            )
            return meta, True
        return bridge.execute_work_request(req)

    raise KeyError(f"unknown tool: {name}")


def _write_message(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def handle_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    # Notifications (no id) must not receive a response
    if "id" not in msg:
        return None

    if method == "initialize":
        req_ver = params.get("protocolVersion")
        negotiated = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": SERVER_INSTRUCTIONS,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _tool_definitions()}}

    if method == "tools/call":
        tool_name = params.get("name")
        tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if not isinstance(tool_name, str) or not tool_name:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "tools/call requires a non-empty tool name"},
            }
        try:
            payload, ok = _call_tool(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": not ok,
                },
            }
        except KeyError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": str(exc)},
            }
        except ValueError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            _write_message({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        if not isinstance(msg, dict):
            _write_message({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
            continue
        resp = handle_message(msg)
        if resp is not None:
            _write_message(resp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
