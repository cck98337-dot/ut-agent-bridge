#!/usr/bin/env python3
"""Minimal stdlib-only Agent Client Protocol (ACP v1) stdio client for ut-agent-bridge.

Speaks JSON-RPC 2.0 over newline-delimited stdio (NDJSON) with any ACP v1
adapter (e.g. codex-acp, agy acp, opencode acp, hermes acp, dsh --profile acp, gemini --acp).

Supports two postures:
  1. Consultation mode (default, allowed_files=None):
     - Advertises no host filesystem or terminal capabilities.
     - Passes an empty `mcpServers` list on `session/new`.
     - Negotiates a read-only mode when exposed via `configOptions` or `modes`.
     - Denies every inbound `session/request_permission` request and rejects
       unsupported agent-to-client RPC methods instead of blocking.
  2. Bounded work mode (allowed_files is a set of relative file paths):
     - Advertises `fs.readTextFile` and `fs.writeTextFile` (no `terminal`).
     - Restricts reads to the worktree root (excluding `.git/`) and restricts
       writes / `edit` permission approvals strictly to `allowed_files` (never
       writing through symlinks).
     - Denies all other permission requests and tracks denial counts.
"""
from __future__ import annotations

import json
import os
import queue
import shlex
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = 1
CLIENT_INFO = {
    "name": "ut-agent-bridge",
    "title": "UT Agent Bridge",
    "version": "1.3.0",
}
READ_ONLY_MODE_CANDIDATES = ("read-only", "readonly", "read_only", "ask", "plan")
STDERR_MAX_CHARS = 16_000


def desktop_fallback_bin_dirs() -> list[str]:
    """Standard user/macOS bin directories often missing from GUI desktop app PATH."""
    home = Path.home()
    candidates = [
        home / ".local" / "bin",
        home / ".npm-global" / "bin",
        home / ".bun" / "bin",
        home / ".gemini" / "antigravity" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/opt/homebrew/sbin"),
        Path("/usr/local/bin"),
    ]
    return [str(p) for p in candidates if p.is_dir()]


def build_runtime_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of env with missing standard desktop user bin directories appended to PATH."""
    env = dict(os.environ if base_env is None else base_env)
    current = env.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    seen = set(parts)
    for d in desktop_fallback_bin_dirs():
        if d not in seen:
            parts.append(d)
            seen.add(d)
    env["PATH"] = os.pathsep.join(parts)
    return env


def resolve_executable(token: str, env: dict[str, str] | None = None) -> str | None:
    """Resolve an executable path, tolerating minimal desktop GUI PATHs."""
    if not token:
        return None
    if os.path.sep in token or (os.path.altsep and os.path.altsep in token):
        path = Path(token).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return None
    runtime_env = build_runtime_env(env)
    return shutil.which(token, path=runtime_env.get("PATH"))


class _ACPTimeout(Exception):
    def __init__(self, stage: str):
        super().__init__(stage)
        self.stage = stage


class _ACPRemoteError(Exception):
    def __init__(self, stage: str, code: Any, message: str, data: Any = None):
        super().__init__(message)
        self.stage = stage
        self.code = code
        self.message = message
        self.data = data


class _ACPProcessClosed(Exception):
    def __init__(self, stage: str):
        super().__init__(stage)
        self.stage = stage


def resolve_acp_command(cmd_override: str | None = None) -> tuple[list[str] | None, str | None]:
    """Resolve the Codex ACP server argv list from CLI override, CODEX_ACP_CMD, or PATH."""
    raw = (cmd_override or "").strip() or os.environ.get("CODEX_ACP_CMD", "").strip()
    if raw:
        try:
            parts = shlex.split(raw)
        except ValueError as exc:
            return None, f"invalid CODEX_ACP_CMD/--codex-acp-cmd syntax: {exc}"
        if not parts:
            return None, "empty ACP command"
        exe = resolve_executable(parts[0])
        if not exe:
            return None, f"ACP executable not found: {parts[0]}"
        return [exe, *parts[1:]], None

    exe = resolve_executable("codex-acp")
    if not exe:
        return None, (
            "codex-acp not found on PATH; install `@agentclientprotocol/codex-acp` "
            "(e.g. `npm i -g @agentclientprotocol/codex-acp`) or set CODEX_ACP_CMD / --codex-acp-cmd"
        )
    return [exe], None


def _extract_option_items(option: dict[str, Any]) -> list[dict[str, Any]]:
    raw_options = option.get("options")
    if not isinstance(raw_options, list):
        return []
    items: list[dict[str, Any]] = []
    for entry in raw_options:
        if not isinstance(entry, dict):
            continue
        nested = entry.get("options")
        if isinstance(nested, list):
            items.extend(x for x in nested if isinstance(x, dict))
        else:
            items.append(entry)
    return items


def _find_config_option(config_options: Any, category: str) -> dict[str, Any] | None:
    if not isinstance(config_options, list):
        return None
    for opt in config_options:
        if isinstance(opt, dict) and opt.get("category") == category:
            return opt
    for opt in config_options:
        if isinstance(opt, dict) and opt.get("id") == category:
            return opt
    return None


def _pick_read_only_value(items: list[dict[str, Any]], key: str = "value") -> str | None:
    by_lower: dict[str, str] = {}
    for item in items:
        val = item.get(key)
        if isinstance(val, str) and val:
            by_lower.setdefault(val.lower(), val)
    for candidate in READ_ONLY_MODE_CANDIDATES:
        if candidate in by_lower:
            return by_lower[candidate]
    for item in items:
        val = item.get(key)
        name = str(item.get("name") or "").lower()
        if isinstance(val, str) and val and ("read-only" in name or "readonly" in name or "read only" in name):
            return val
    return None


def _match_model_value(items: list[dict[str, Any]], requested: str, key: str = "value") -> str:
    req = requested.strip()
    req_lower = req.lower()
    for item in items:
        val = item.get(key)
        if isinstance(val, str) and val == req:
            return val
    for item in items:
        val = item.get(key)
        name = item.get("name")
        if isinstance(val, str) and (val.lower() == req_lower or (isinstance(name, str) and name.lower() == req_lower)):
            return val
    return req


def _extract_content_text(content: Any) -> str:
    if isinstance(content, dict):
        if content.get("type") == "text" and isinstance(content.get("text"), str):
            return content["text"]
        return ""
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "".join(parts)
    return ""


def _extract_update_text(update: Any) -> str:
    if not isinstance(update, dict):
        return ""
    kind = update.get("sessionUpdate") or update.get("type")
    if kind not in ("agent_message_chunk", "agent_message"):
        return ""
    return _extract_content_text(update.get("content"))


def _select_permission_rejection(params: dict[str, Any]) -> dict[str, Any]:
    options = params.get("options")
    if isinstance(options, list):
        for preferred_kind in ("reject_once", "reject_always"):
            for opt in options:
                if isinstance(opt, dict) and opt.get("kind") == preferred_kind and isinstance(opt.get("optionId"), str):
                    return {"outcome": {"outcome": "selected", "optionId": opt["optionId"]}}
        for opt in options:
            opt_id = opt.get("optionId") if isinstance(opt, dict) else None
            if isinstance(opt_id, str) and any(tok in opt_id.lower() for tok in ("reject", "deny")):
                return {"outcome": {"outcome": "selected", "optionId": opt_id}}
    return {"outcome": {"outcome": "cancelled"}}


def _terminate_process(proc: subprocess.Popen[str]) -> None:
    try:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
    except OSError:
        pass
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except (ProcessLookupError, OSError):
        pass
    try:
        proc.wait(timeout=1.5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, OSError):
        pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _has_symlink_component_within(root: str, target_path: str) -> bool:
    """Return True if target_path or any existing path component under root is a symlink."""
    norm_root = os.path.normpath(root)
    norm_target = os.path.normpath(target_path)
    try:
        rel = os.path.relpath(norm_target, norm_root)
    except ValueError:
        return True
    if rel == "." or rel.startswith(".." + os.sep) or rel == "..":
        return True
    cur = norm_root
    for part in Path(rel).parts:
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return True
    return False


class _ACPConn:
    def __init__(
        self,
        proc: subprocess.Popen[str],
        deadline: float,
        *,
        abs_cwd: str,
        allowed_files: set[str] | None = None,
    ):
        self.proc = proc
        self.deadline = deadline
        self.abs_cwd = abs_cwd
        self.real_root = os.path.realpath(abs_cwd)
        self.allowed_files = set(allowed_files) if allowed_files is not None else None
        self._next_id = 1
        self._inbox: queue.Queue[str | None] = queue.Queue()
        self._stderr_chunks: list[str] = []
        self._stderr_len = 0
        self._stderr_lock = threading.Lock()
        self.answer_chunks: list[str] = []
        self.denied_permissions = 0
        self.active_mode: str | None = None
        self.active_model: str | None = None
        self.non_json_lines: list[str] = []

        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self._inbox.put(line)
        except OSError:
            pass
        finally:
            self._inbox.put(None)

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        try:
            for line in self.proc.stderr:
                with self._stderr_lock:
                    self._stderr_chunks.append(line)
                    self._stderr_len += len(line)
                    while self._stderr_len > STDERR_MAX_CHARS and len(self._stderr_chunks) > 1:
                        removed = self._stderr_chunks.pop(0)
                        self._stderr_len -= len(removed)
        except OSError:
            pass

    def close_streams(self) -> None:
        self._stdout_thread.join(timeout=0.5)
        self._stderr_thread.join(timeout=0.5)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass

    def stderr_tail(self, limit: int = 4000) -> str:
        with self._stderr_lock:
            text = "".join(self._stderr_chunks).strip()
        return text[-limit:]

    def in_scope(self, path: Any, *, writing: bool = False) -> tuple[bool, str | None]:
        if self.allowed_files is None or not isinstance(path, str) or not os.path.isabs(path):
            return False, None
        resolved = os.path.realpath(path)
        try:
            if os.path.commonpath([self.real_root, resolved]) != self.real_root:
                return False, None
        except ValueError:
            return False, None
        if resolved == self.real_root:
            return False, None
        rel = os.path.relpath(resolved, self.real_root)
        parts = Path(rel).parts
        if not parts or ".git" in parts or ".." in parts:
            return False, None
        if writing:
            if os.path.islink(path) or os.path.isdir(resolved):
                return False, None
            # Reject writes traversing any symlink component inside the worktree
            if _has_symlink_component_within(self.real_root, os.path.join(self.real_root, rel)):
                return False, None
            if rel not in self.allowed_files:
                return False, None
        return True, resolved

    def send(self, payload: dict[str, Any], stage: str = "send") -> None:
        assert self.proc.stdin is not None
        wire = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        done: queue.Queue[BaseException | None] = queue.Queue(maxsize=1)

        def _write() -> None:
            try:
                assert self.proc.stdin is not None
                self.proc.stdin.write(wire)
                self.proc.stdin.flush()
                done.put(None)
            except (BrokenPipeError, OSError, ValueError) as exc:
                done.put(exc)

        threading.Thread(target=_write, daemon=True).start()
        remaining = max(0.0, self.deadline - time.monotonic())
        try:
            err = done.get(timeout=remaining)
        except queue.Empty as exc:
            raise _ACPTimeout(stage) from exc
        if err is not None:
            raise _ACPProcessClosed(stage) from err

    def notify(self, method: str, params: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        wire = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}, ensure_ascii=False, separators=(",", ":")) + "\n"
        done: queue.Queue[None] = queue.Queue(maxsize=1)

        def _write() -> None:
            try:
                assert self.proc.stdin is not None
                self.proc.stdin.write(wire)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                done.put(None)

        threading.Thread(target=_write, daemon=True).start()
        try:
            done.get(timeout=0.5)
        except queue.Empty:
            pass

    def request(self, method: str, params: dict[str, Any], stage: str | None = None) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        stage_name = stage or method
        self.send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}, stage=stage_name)

        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise _ACPTimeout(stage_name)
            try:
                line = self._inbox.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                if self.proc.poll() is not None and self._inbox.empty():
                    raise _ACPProcessClosed(stage_name)
                continue

            if line is None:
                raise _ACPProcessClosed(stage_name)
            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except ValueError:
                if len(self.non_json_lines) < 20:
                    self.non_json_lines.append(stripped[:500])
                continue
            if not isinstance(msg, dict):
                continue

            # Inbound JSON-RPC request from agent (has both id and method)
            if "method" in msg and "id" in msg:
                self._handle_inbound_request(msg, stage=stage_name)
                continue

            # Inbound JSON-RPC notification from agent (has method, no id)
            if "method" in msg:
                self._handle_notification(msg)
                continue

            # JSON-RPC response
            if msg.get("id") == req_id:
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    if isinstance(err, dict):
                        raise _ACPRemoteError(
                            stage_name,
                            err.get("code"),
                            str(err.get("message") or "ACP error"),
                            err.get("data"),
                        )
                    raise _ACPRemoteError(stage_name, None, str(err))
                result = msg.get("result")
                return result if isinstance(result, dict) else {}

    def _safe_reply(self, payload: dict[str, Any], stage: str) -> None:
        try:
            self.send(payload, stage=stage)
        except (_ACPProcessClosed, _ACPTimeout):
            pass

    def _handle_inbound_request(self, msg: dict[str, Any], stage: str) -> None:
        req_id = msg["id"]
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if method == "session/request_permission":
            if self.allowed_files is not None:
                call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
                locations = call.get("locations") if isinstance(call.get("locations"), list) else []
                choices = params.get("options") if isinstance(params.get("options"), list) else []
                once = next(
                    (
                        o
                        for o in choices
                        if isinstance(o, dict) and o.get("kind") == "allow_once" and isinstance(o.get("optionId"), str)
                    ),
                    None,
                )
                approved = (
                    call.get("kind") == "edit"
                    and bool(locations)
                    and all(isinstance(x, dict) and self.in_scope(x.get("path"), writing=True)[0] for x in locations)
                    and once is not None
                )
                if approved:
                    self._safe_reply(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"outcome": {"outcome": "selected", "optionId": once["optionId"]}},
                        },
                        stage=stage,
                    )
                    return

            self.denied_permissions += 1
            result = _select_permission_rejection(params)
            self._safe_reply({"jsonrpc": "2.0", "id": req_id, "result": result}, stage=stage)
            return

        if method in ("fs/read_text_file", "fs/write_text_file") and self.allowed_files is not None:
            path = params.get("path")
            writing = method == "fs/write_text_file"
            ok, resolved = self.in_scope(path, writing=writing)
            if not ok or resolved is None:
                self.denied_permissions += 1
                self._safe_reply(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32600, "message": "Path outside allowed scope"},
                    },
                    stage=stage,
                )
                return

            try:
                if writing:
                    content = params.get("content")
                    if not isinstance(content, str):
                        raise ValueError("content must be text")
                    parent = os.path.dirname(resolved)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    if os.path.islink(resolved):
                        raise ValueError("refusing to write through symlink")
                    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(resolved, flags, 0o644)
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(content)
                    fs_result: dict[str, Any] = {}
                else:
                    with open(resolved, encoding="utf-8") as fh:
                        lines = fh.readlines()
                    start = params.get("line", 1)
                    limit = params.get("limit")
                    if not _is_strict_int(start) or start < 1 or (limit is not None and (not _is_strict_int(limit) or limit < 0)):
                        raise ValueError("invalid line range")
                    end = None if limit is None else start - 1 + limit
                    fs_result = {"content": "".join(lines[start - 1 : end])}
                self._safe_reply({"jsonrpc": "2.0", "id": req_id, "result": fs_result}, stage=stage)
            except (OSError, UnicodeError, ValueError):
                self._safe_reply(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32603, "message": "File operation failed"},
                    },
                    stage=stage,
                )
            return

        self._safe_reply(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32601,
                    "message": f"Method {method!r} is not supported by ut-agent-bridge client",
                },
            },
            stage=stage,
        )

    def _handle_notification(self, msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/update":
            return
        params = msg.get("params")
        if not isinstance(params, dict):
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        text = _extract_update_text(update)
        if text:
            self.answer_chunks.append(text)
            return
        kind = update.get("sessionUpdate") or update.get("type")
        if kind == "current_mode_update" and isinstance(update.get("currentModeId"), str):
            self.active_mode = update["currentModeId"]
        elif kind == "config_option_update":
            self.track_config_options(update.get("configOptions"))

    def track_config_options(self, config_options: Any) -> None:
        mode_opt = _find_config_option(config_options, "mode")
        if mode_opt and isinstance(mode_opt.get("currentValue"), str):
            self.active_mode = mode_opt["currentValue"]
        model_opt = _find_config_option(config_options, "model")
        if model_opt and isinstance(model_opt.get("currentValue"), str):
            self.active_model = model_opt["currentValue"]

    def drain_briefly(self, seconds: float = 0.8) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                line = self._inbox.get(timeout=max(0.05, end - time.monotonic()))
            except queue.Empty:
                break
            if line is None:
                break
            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(msg, dict) and "method" in msg and "id" not in msg:
                self._handle_notification(msg)


def run_acp(
    agent_name: str,
    command: list[str],
    brief: str,
    cwd: str | None,
    timeout: int,
    *,
    env: dict[str, str] | None = None,
    model: str | None = None,
    model_flag: str = "--acp-model",
    allowed_files: set[str] | None = None,
    negotiate_read_only: bool | None = None,
) -> dict[str, Any]:
    """Run a single ACP v1 turn against a stdio server command."""
    started = time.monotonic()
    if not command:
        return {
            "agent": agent_name,
            "transport": "acp",
            "status": "unavailable",
            "error": "empty ACP command",
        }

    runtime_env = build_runtime_env(env)
    exe = resolve_executable(command[0], env=runtime_env)
    if not exe:
        return {
            "agent": agent_name,
            "transport": "acp",
            "status": "unavailable",
            "error": f"ACP executable not found: {command[0]}",
        }
    argv = [exe, *command[1:]]

    abs_cwd = str(Path(cwd or os.getcwd()).expanduser().resolve())
    if not Path(abs_cwd).is_dir():
        return {
            "agent": agent_name,
            "transport": "acp",
            "status": "error",
            "error": f"working directory does not exist: {abs_cwd}",
        }

    is_work_mode = allowed_files is not None
    if negotiate_read_only is None:
        negotiate_read_only = not is_work_mode

    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=abs_cwd,
            env=runtime_env,
            start_new_session=(os.name == "posix"),
        )
    except OSError as exc:
        return {
            "agent": agent_name,
            "transport": "acp",
            "status": "error",
            "error": f"failed to launch ACP server: {exc}",
        }

    deadline = started + timeout
    conn = _ACPConn(proc, deadline, abs_cwd=abs_cwd, allowed_files=allowed_files)
    session_id: str | None = None
    agent_info: dict[str, Any] | None = None
    auth_methods: list[Any] = []

    try:
        init_res = conn.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {
                    "fs": {
                        "readTextFile": is_work_mode,
                        "writeTextFile": is_work_mode,
                    },
                    "terminal": False,
                },
                "clientInfo": CLIENT_INFO,
            },
            stage="initialize",
        )
        if init_res.get("protocolVersion") != PROTOCOL_VERSION:
            raise _ACPRemoteError(
                "initialize",
                None,
                f"ACP agent did not negotiate protocol version {PROTOCOL_VERSION}",
            )
        if isinstance(init_res.get("agentInfo"), dict):
            agent_info = init_res["agentInfo"]
        if isinstance(init_res.get("authMethods"), list):
            auth_methods = init_res["authMethods"]

        session_res = conn.request(
            "session/new",
            {"cwd": abs_cwd, "mcpServers": []},
            stage="session/new",
        )
        sid = session_res.get("sessionId")
        if not isinstance(sid, str) or not sid:
            return _with_meta(
                {
                    "agent": agent_name,
                    "transport": "acp",
                    "status": "error",
                    "error": "ACP session/new did not return a valid sessionId",
                },
                conn,
                agent_info,
                started,
            )
        session_id = sid

        config_options = session_res.get("configOptions")
        conn.track_config_options(config_options)
        modes = session_res.get("modes") if isinstance(session_res.get("modes"), dict) else None
        if modes and isinstance(modes.get("currentModeId"), str) and not conn.active_mode:
            conn.active_mode = modes["currentModeId"]

        if negotiate_read_only:
            _configure_read_only_mode(conn, session_id, config_options, modes)

        if model and model.strip():
            _configure_model(
                conn,
                session_id,
                model.strip(),
                config_options,
                session_res.get("models"),
                model_flag=model_flag,
            )

        prompt_res = conn.request(
            "session/prompt",
            {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": brief}],
            },
            stage="session/prompt",
        )

        answer = "".join(conn.answer_chunks).strip()
        if not answer:
            fallback = _extract_content_text(prompt_res.get("content")) or (
                prompt_res.get("text") if isinstance(prompt_res.get("text"), str) else ""
            )
            answer = fallback.strip()

        stop_reason = prompt_res.get("stopReason") if isinstance(prompt_res.get("stopReason"), str) else None
        if stop_reason in ("max_tokens", "max_turn_requests"):
            res: dict[str, Any] = {
                "agent": agent_name,
                "transport": "acp",
                "status": "incomplete",
                "stop_reason": stop_reason,
                "error": f"ACP turn ended early ({stop_reason})",
                "answer": answer,
            }
            return _with_meta(res, conn, agent_info, started)

        if stop_reason in ("cancelled", "refusal") and not answer:
            return _with_meta(
                {
                    "agent": agent_name,
                    "transport": "acp",
                    "status": "error",
                    "stop_reason": stop_reason,
                    "error": f"ACP turn stopped with {stop_reason}",
                },
                conn,
                agent_info,
                started,
            )

        if stop_reason and stop_reason != "end_turn":
            return _with_meta(
                {
                    "agent": agent_name,
                    "transport": "acp",
                    "status": "incomplete",
                    "stop_reason": stop_reason,
                    "error": f"ACP stop reason: {stop_reason}",
                    "answer": answer,
                },
                conn,
                agent_info,
                started,
            )

        if not answer:
            err_tail = conn.stderr_tail()
            return _with_meta(
                {
                    "agent": agent_name,
                    "transport": "acp",
                    "status": "error",
                    "error": err_tail or "empty ACP response",
                },
                conn,
                agent_info,
                started,
            )

        return _with_meta(
            {
                "agent": agent_name,
                "transport": "acp",
                "status": "ok",
                "answer": answer,
            },
            conn,
            agent_info,
            started,
        )

    except _ACPTimeout as exc:
        if session_id:
            conn.notify("session/cancel", {"sessionId": session_id})
            conn.drain_briefly(0.8)
        partial = "".join(conn.answer_chunks).strip()
        res = {
            "agent": agent_name,
            "transport": "acp",
            "status": "timeout",
            "stage": exc.stage,
            "error": f"exceeded {timeout} seconds during {exc.stage}",
        }
        if partial:
            res["partial_answer"] = partial
        err_tail = conn.stderr_tail()
        if err_tail:
            res["stderr"] = err_tail
        return _with_meta(res, conn, agent_info, started)

    except _ACPRemoteError as exc:
        msg = (
            f"ACP {exc.stage} error ({exc.code}): {exc.message}"
            if exc.code is not None
            else f"ACP {exc.stage} error: {exc.message}"
        )
        if exc.stage in ("initialize", "session/new") and auth_methods:
            method_ids = [m.get("id") for m in auth_methods if isinstance(m, dict) and m.get("id")]
            if method_ids:
                msg += f" (available authMethods: {', '.join(str(x) for x in method_ids)})"
        res = {
            "agent": agent_name,
            "transport": "acp",
            "status": "error",
            "stage": exc.stage,
            "error": msg,
        }
        err_tail = conn.stderr_tail()
        if err_tail:
            res["stderr"] = err_tail
        return _with_meta(res, conn, agent_info, started)

    except _ACPProcessClosed as exc:
        rc = proc.poll()
        err_tail = conn.stderr_tail()
        detail = err_tail or (
            f"ACP process exited (code {rc}) during {exc.stage}"
            if rc is not None
            else f"ACP stream closed during {exc.stage}"
        )
        res = {
            "agent": agent_name,
            "transport": "acp",
            "status": "error",
            "stage": exc.stage,
            "error": detail,
        }
        if rc is not None:
            res["exit_code"] = rc
        return _with_meta(res, conn, agent_info, started)

    finally:
        _terminate_process(proc)
        conn.close_streams()


def consult(
    name: str,
    command: list[str],
    brief: str,
    cwd: str | None,
    timeout: int,
    env: dict[str, str] | None = None,
    allowed_files: set[str] | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Compatibility wrapper for running any ACP command list (consult or work mode)."""
    return run_acp(
        name,
        command,
        brief,
        cwd,
        timeout,
        env=env,
        model=model,
        model_flag="--acp-model",
        allowed_files=allowed_files,
    )


def consult_acp(
    agent_name: str,
    brief: str,
    timeout: int,
    *,
    cmd_override: str | None = None,
    model: str | None = None,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    allowed_files: set[str] | None = None,
) -> dict[str, Any]:
    """Run a single turn against a Codex ACP adapter (resolved via override/env/PATH)."""
    argv, resolve_err = resolve_acp_command(cmd_override)
    if not argv:
        return {
            "agent": agent_name,
            "transport": "acp",
            "status": "unavailable",
            "error": resolve_err or "ACP command unavailable",
        }
    return run_acp(
        agent_name,
        argv,
        brief,
        cwd,
        timeout,
        env=env,
        model=model,
        model_flag="--codex-model",
        allowed_files=allowed_files,
    )


def _configure_read_only_mode(
    conn: _ACPConn,
    session_id: str,
    config_options: Any,
    modes: dict[str, Any] | None,
) -> None:
    mode_opt = _find_config_option(config_options, "mode")
    if mode_opt and isinstance(mode_opt.get("id"), str):
        items = _extract_option_items(mode_opt)
        target = _pick_read_only_value(items, key="value")
        if target and target != mode_opt.get("currentValue"):
            res = conn.request(
                "session/set_config_option",
                {"sessionId": session_id, "configId": mode_opt["id"], "value": target},
                stage="session/set_config_option(mode)",
            )
            conn.track_config_options(res.get("configOptions"))
            if not conn.active_mode:
                conn.active_mode = target
        return

    if modes and isinstance(modes.get("availableModes"), list):
        avail = [m for m in modes["availableModes"] if isinstance(m, dict)]
        target = _pick_read_only_value(avail, key="id")
        if target and target != modes.get("currentModeId"):
            conn.request(
                "session/set_mode",
                {"sessionId": session_id, "modeId": target},
                stage="session/set_mode",
            )
            conn.active_mode = target


def _configure_model(
    conn: _ACPConn,
    session_id: str,
    requested_model: str,
    config_options: Any,
    legacy_models: Any,
    *,
    model_flag: str = "--acp-model",
) -> None:
    model_opt = _find_config_option(config_options, "model")
    if model_opt and isinstance(model_opt.get("id"), str):
        items = _extract_option_items(model_opt)
        target = _match_model_value(items, requested_model, key="value")
        if target != model_opt.get("currentValue"):
            res = conn.request(
                "session/set_config_option",
                {"sessionId": session_id, "configId": model_opt["id"], "value": target},
                stage="session/set_config_option(model)",
            )
            conn.track_config_options(res.get("configOptions"))
            if not conn.active_model:
                conn.active_model = target
        return

    if isinstance(legacy_models, dict) and isinstance(legacy_models.get("availableModels"), list):
        avail = [m for m in legacy_models["availableModels"] if isinstance(m, dict)]
        target = _match_model_value(avail, requested_model, key="modelId")
        if target != legacy_models.get("currentModelId"):
            conn.request(
                "session/set_model",
                {"sessionId": session_id, "modelId": target},
                stage="session/set_model",
            )
            conn.active_model = target
        return

    raise _ACPRemoteError(
        "session/set_model",
        None,
        f"ACP agent did not expose a configurable model option; cannot honor {model_flag}={requested_model}",
    )


def _with_meta(
    result: dict[str, Any],
    conn: _ACPConn,
    agent_info: dict[str, Any] | None,
    started: float,
) -> dict[str, Any]:
    result["duration_ms"] = int((time.monotonic() - started) * 1000)
    if conn.active_model and "model" not in result:
        result["model"] = conn.active_model
    if conn.active_mode:
        result["mode"] = conn.active_mode
    if agent_info:
        name = agent_info.get("name")
        version = agent_info.get("version")
        if name:
            result["agent_info"] = f"{name} {version}".strip() if version else str(name)
    result["permission_denied"] = conn.denied_permissions > 0
    if conn.denied_permissions:
        result["denied_permissions"] = conn.denied_permissions
    return result
