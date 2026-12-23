#!/usr/bin/env python3
"""Extension modules for ut-agent-bridge: role presets, explicit file context, declarative agents.json, threads, and background jobs."""
from __future__ import annotations

import datetime
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import acp_client

ROLES: dict[str, str] = {
    "default": "",
    "planner": (
        "[角色：独立规划专家]\n"
        "请独立给出可执行的实现方案，不要假设已有方案正确。输出结构：\n"
        "1. 核心思路与关键架构取舍；\n"
        "2. 分步实施计划与明确边界；\n"
        "3. 主要风险、前置假设与可验证的验收标准。\n"
    ),
    "reviewer": (
        "[角色：代码与方案审查专家]\n"
        "请严格审查下方材料，按严重级别（Critical / High / Medium / Low）列出具体、可复现的问题。\n"
        "每条问题需注明依据（文件路径/逻辑点）、影响与建议修复；明确区分“已核实事实”与“推断/待确认项”，不要编造未看到的细节。\n"
    ),
    "adversarial": (
        "[角色：对抗式挑战审查者]\n"
        "请主动质疑当前方案与实现的默认假设，重点排查：边界条件、并发/竞态、状态一致性、权限与安全漏洞、数据丢失与回滚成本。\n"
        "指出是否存在更简单或更稳妥的替代路线；不要客套附和。\n"
    ),
    "second-opinion": (
        "[角色：中立第二意见顾问]\n"
        "请独立客观分析核心权衡点、盲区与备选路线，不预设结论；明确指出做出决策前仍需核实的关键问题。\n"
    ),
}

DEFAULT_ATTACH_BUDGET = 150_000


def data_dir() -> Path:
    override = os.environ.get("UT_AGENT_BRIDGE_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".local" / "share" / "ut-agent-bridge").resolve()


def agents_config_path() -> Path:
    override = os.environ.get("UT_AGENT_BRIDGE_AGENTS_CONFIG", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".config" / "ut-agent-bridge" / "agents.json").resolve()


def load_custom_agents(config_path: Path | None = None) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Load optional declarative agent definitions from ~/.config/ut-agent-bridge/agents.json."""
    path = config_path or agents_config_path()
    if not path.exists():
        return {}, None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("top-level JSON must be an object mapping agent names to configs")
        parsed: dict[str, dict[str, Any]] = {}
        for name, cfg in raw.items():
            if not isinstance(name, str) or not name.strip() or "," in name:
                raise ValueError(f"invalid agent name: {name!r}")
            if not isinstance(cfg, dict):
                raise ValueError(f"agent {name!r} config must be an object")
            kind = cfg.get("type")
            if kind not in ("cli", "acp"):
                raise ValueError(f"agent {name!r} type must be 'cli' or 'acp'")
            cmd = cfg.get("command")
            if not isinstance(cmd, list) or not cmd or any(not isinstance(x, str) or not x for x in cmd):
                raise ValueError(f"agent {name!r} command must be a non-empty list of non-empty strings")
            work_enabled = bool(cfg.get("work_enabled", False))
            if work_enabled and kind != "acp":
                raise ValueError(f"agent {name!r} work_enabled is only supported for type 'acp'")
            default_model = cfg.get("default_model")
            if default_model is not None and (not isinstance(default_model, str) or not default_model.strip()):
                raise ValueError(f"agent {name!r} default_model must be a non-empty string")
            env_map = cfg.get("env")
            if env_map is not None:
                if not isinstance(env_map, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in env_map.items()):
                    raise ValueError(f"agent {name!r} env must be a string-to-string object")
            scrub_env = cfg.get("scrub_env")
            if scrub_env is not None:
                if not isinstance(scrub_env, list) or any(not isinstance(k, str) or not k for k in scrub_env):
                    raise ValueError(f"agent {name!r} scrub_env must be a list of env var names")
            parsed[name.strip()] = {
                "type": kind,
                "command": list(cmd),
                "work_enabled": work_enabled,
                "default_model": default_model.strip() if isinstance(default_model, str) else None,
                "env": dict(env_map) if env_map else None,
                "scrub_env": list(scrub_env) if scrub_env else [],
            }
        return parsed, None
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        return {}, f"invalid agents.json: {exc}"


def apply_env_policy(
    base_env: dict[str, str] | None = None,
    *,
    extra_env: dict[str, str] | None = None,
    scrub_env: list[str] | None = None,
) -> dict[str, str]:
    env = acp_client.build_runtime_env(base_env)
    for key in scrub_env or []:
        env.pop(key, None)
    if extra_env:
        env.update(extra_env)
    return env


def load_attached_files(
    file_paths: list[str] | None,
    *,
    base_dir: str | None = None,
    max_bytes: int = DEFAULT_ATTACH_BUDGET,
) -> tuple[str, list[str]]:
    """Read explicitly listed UTF-8 reference files with strict path and size bounds."""
    if not file_paths:
        return "", []
    base = Path(base_dir).expanduser().resolve() if base_dir else Path.cwd().resolve()
    blocks: list[str] = []
    attached: list[str] = []
    total_bytes = 0
    seen: set[Path] = set()

    for raw in file_paths:
        p = Path(raw).expanduser()
        resolved = (p if p.is_absolute() else (base / p)).resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if ".git" in resolved.parts:
            raise ValueError(f"refusing to attach .git internal path: {raw}")
        if not resolved.exists():
            raise ValueError(f"attached file not found: {raw}")
        if resolved.is_dir():
            raise ValueError(f"attached path must be a file, not a directory: {raw}")
        data = resolved.read_bytes()
        total_bytes += len(data)
        if total_bytes > max_bytes:
            raise ValueError(f"attached files exceed {max_bytes} bytes limit")
        try:
            text = data.decode("utf-8")
        except UnicodeError as exc:
            raise ValueError(f"attached file is not valid UTF-8: {raw}") from exc
        try:
            display = str(resolved.relative_to(base))
        except ValueError:
            display = str(resolved)
        attached.append(display)
        blocks.append(f"#### File: {display}\n```\n{text.rstrip()}\n```")

    section = "### 附加参考文件（显式指定，只读）\n\n" + "\n\n".join(blocks)
    return section, attached


def compose_prompt(
    brief: str,
    *,
    role: str = "default",
    attached_section: str = "",
    thread_context: str = "",
    max_bytes: int = 200_000,
) -> str:
    if role not in ROLES:
        raise ValueError(f"unsupported role: {role}")
    parts: list[str] = []
    role_prefix = ROLES[role]
    if role_prefix:
        parts.append(role_prefix.strip())
    if thread_context.strip():
        parts.append(thread_context.strip())
    parts.append(brief.strip())
    if attached_section.strip():
        parts.append(attached_section.strip())
    composed = "\n\n".join(parts)
    if len(composed.encode("utf-8")) > max_bytes:
        raise ValueError(f"composed prompt exceeds {max_bytes} bytes limit")
    return composed


# ---------------------------------------------------------------------------
# P2: Cross-agent thread continuity store
# ---------------------------------------------------------------------------

THREAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DEFAULT_THREAD_CONTEXT_BYTES = 24_000


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_thread_id(thread_id: str) -> str:
    tid = (thread_id or "").strip()
    if not tid or ".." in tid or not THREAD_ID_RE.fullmatch(tid):
        raise ValueError("thread_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ without '..'")
    return tid


def _threads_dir() -> Path:
    d = data_dir() / "threads"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _thread_path(thread_id: str) -> Path:
    tid = validate_thread_id(thread_id)
    return _threads_dir() / f"{tid}.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def load_thread(thread_id: str) -> dict[str, Any] | None:
    path = _thread_path(thread_id)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def list_threads() -> list[dict[str, Any]]:
    d = data_dir() / "threads"
    if not d.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for p in sorted(d.glob("*.json")):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            turns = doc.get("turns") if isinstance(doc.get("turns"), list) else []
            last = turns[-1] if turns and isinstance(turns[-1], dict) else {}
            items.append(
                {
                    "thread_id": doc.get("thread_id", p.stem),
                    "created_at": doc.get("created_at"),
                    "updated_at": doc.get("updated_at"),
                    "turn_count": len(turns),
                    "last_kind": last.get("kind"),
                    "last_agents": last.get("agents", []),
                }
            )
        except (OSError, ValueError):
            continue
    items.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
    return items


def delete_thread(thread_id: str) -> bool:
    path = _thread_path(thread_id)
    if not path.exists():
        return False
    path.unlink()
    return True


def append_thread_turn(
    thread_id: str,
    *,
    kind: str,
    brief: str,
    agents: list[str],
    results: list[dict[str, Any]],
    role: str = "default",
    worktree: str | None = None,
) -> dict[str, Any]:
    tid = validate_thread_id(thread_id)
    path = _thread_path(tid)
    now = _utc_now_iso()
    doc = load_thread(tid) or {"thread_id": tid, "created_at": now, "updated_at": now, "turns": []}
    turns = doc.setdefault("turns", [])
    compact_results: list[dict[str, Any]] = []
    for r in results:
        entry: dict[str, Any] = {
            "agent": r.get("agent"),
            "status": r.get("status"),
        }
        for key in ("transport", "model", "mode", "changed_files", "outside_allowed", "head_changed"):
            if key in r and r[key] is not None:
                entry[key] = r[key]
        if isinstance(r.get("answer"), str) and r["answer"].strip():
            entry["answer"] = r["answer"].strip()[:8000]
        if isinstance(r.get("error"), str) and r["error"].strip():
            entry["error"] = r["error"].strip()[:1000]
        compact_results.append(entry)

    turn: dict[str, Any] = {
        "turn": len(turns) + 1,
        "timestamp": now,
        "kind": kind,
        "role": role,
        "agents": list(agents),
        "brief": brief.strip()[:4000],
        "results": compact_results,
    }
    if worktree:
        turn["worktree"] = worktree
    turns.append(turn)
    doc["updated_at"] = now
    _atomic_write_json(path, doc)
    return doc


def render_thread_context(
    thread_id: str,
    *,
    max_bytes: int = DEFAULT_THREAD_CONTEXT_BYTES,
    max_turns: int = 6,
) -> str:
    doc = load_thread(thread_id)
    if not doc:
        return ""
    turns = doc.get("turns") if isinstance(doc.get("turns"), list) else []
    if not turns:
        return ""
    recent = turns[-max_turns:]
    header = f"### 前序跨助手线程上下文（thread: {doc.get('thread_id', thread_id)}，仅作参考，请核实关键事实）\n"
    rendered_turns: list[str] = []
    budget = max_bytes - len(header.encode("utf-8"))

    for turn in reversed(recent):
        if not isinstance(turn, dict):
            continue
        lines = [
            f"#### Turn {turn.get('turn')} ({turn.get('kind')}, role={turn.get('role', 'default')}, agents={','.join(turn.get('agents', []))})",
            f"- Brief: {str(turn.get('brief', ''))[:1200]}",
        ]
        for r in turn.get("results", []):
            if not isinstance(r, dict):
                continue
            label = f"{r.get('agent')} [{r.get('status')}]"
            if r.get("model"):
                label += f" ({r['model']})"
            if r.get("changed_files"):
                lines.append(f"- {label} changed_files: {', '.join(r['changed_files'])}")
            if r.get("answer"):
                lines.append(f"- {label}: {str(r['answer'])[:2500]}")
            elif r.get("error"):
                lines.append(f"- {label} error: {str(r['error'])[:400]}")
        block = "\n".join(lines) + "\n"
        block_bytes = len(block.encode("utf-8"))
        if block_bytes > budget and rendered_turns:
            break
        if block_bytes > budget:
            block = block.encode("utf-8")[: max(256, budget)].decode("utf-8", errors="ignore") + "\n"
        rendered_turns.append(block)
        budget -= len(block.encode("utf-8"))
        if budget <= 0:
            break

    if not rendered_turns:
        return ""
    rendered_turns.reverse()
    return header + "\n".join(rendered_turns)


# ---------------------------------------------------------------------------
# P3: Background async job store & independent verification runner
# ---------------------------------------------------------------------------

JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


def validate_job_id(job_id: str) -> str:
    jid = (job_id or "").strip()
    if not jid or ".." in jid or not JOB_ID_RE.fullmatch(jid):
        raise ValueError("job_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$ without '..'")
    return jid


def _jobs_dir() -> Path:
    d = data_dir() / "jobs"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _job_dir(job_id: str) -> Path:
    return _jobs_dir() / validate_job_id(job_id)


def _pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def create_and_launch_job(
    bridge_script: Path,
    *,
    kind: str,
    request_payload: dict[str, Any],
    summary: dict[str, Any],
) -> dict[str, Any]:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
    job_id = f"{kind}-{stamp}-{secrets.token_hex(3)}"
    jdir = _job_dir(job_id)
    jdir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(jdir, 0o700)
    except OSError:
        pass

    now = _utc_now_iso()
    _atomic_write_json(jdir / "request.json", {"kind": kind, "payload": request_payload})
    meta: dict[str, Any] = {
        "job_id": job_id,
        "kind": kind,
        "status": "running",
        "pid": None,
        "created_at": now,
        "updated_at": now,
        "finished_at": None,
        "summary": summary,
    }
    _atomic_write_json(jdir / "meta.json", meta)

    log_path = jdir / "worker.log"
    with open(log_path, "ab") as log_fh:
        proc = subprocess.Popen(
            [sys.executable, str(bridge_script.resolve()), "_job", job_id],
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=(os.name == "posix"),
            close_fds=True,
            env=acp_client.build_runtime_env(),
        )
    meta["pid"] = proc.pid
    meta["updated_at"] = _utc_now_iso()
    _atomic_write_json(jdir / "meta.json", meta)
    return meta


def load_job_request(job_id: str) -> dict[str, Any]:
    path = _job_dir(job_id) / "request.json"
    return json.loads(path.read_text(encoding="utf-8"))


def finish_job(job_id: str, result_payload: dict[str, Any], *, succeeded: bool, error: str | None = None) -> dict[str, Any]:
    jdir = _job_dir(job_id)
    meta_path = jdir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {"job_id": job_id}
    _atomic_write_json(jdir / "result.json", result_payload)
    now = _utc_now_iso()
    if meta.get("status") != "cancelled":
        meta["status"] = "completed" if succeeded else "failed"
    meta["updated_at"] = now
    meta["finished_at"] = now
    if error:
        meta["error"] = error
    _atomic_write_json(meta_path, meta)
    return meta


def get_job_status(job_id: str) -> dict[str, Any] | None:
    jdir = _job_dir(job_id)
    meta_path = jdir / "meta.json"
    if not meta_path.exists():
        return None
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta.get("status") == "running":
        result_path = jdir / "result.json"
        if result_path.exists():
            meta["status"] = "completed"
        elif meta.get("pid") and not _pid_alive(meta.get("pid")):
            meta["status"] = "failed"
            meta["error"] = meta.get("error") or "background worker exited unexpectedly"
            meta["updated_at"] = _utc_now_iso()
            meta["finished_at"] = meta["updated_at"]
            _atomic_write_json(meta_path, meta)
    meta["has_result"] = (jdir / "result.json").exists()
    return meta


def get_job_result(job_id: str) -> dict[str, Any]:
    status = get_job_status(job_id)
    if status is None:
        return {"status": "not_found", "job_id": job_id}
    jdir = _job_dir(job_id)
    result_path = jdir / "result.json"
    if not result_path.exists():
        return {"job_id": job_id, "status": status["status"], "ready": False, "meta": status}
    result = json.loads(result_path.read_text(encoding="utf-8"))
    return {"job_id": job_id, "status": status["status"], "ready": True, "meta": status, "result": result}


def list_jobs(limit: int = 30) -> list[dict[str, Any]]:
    d = data_dir() / "jobs"
    if not d.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for entry in d.iterdir():
        if not entry.is_dir():
            continue
        try:
            st = get_job_status(entry.name)
            if st is not None:
                items.append(st)
        except (OSError, ValueError):
            continue
    items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return items[:limit]


def cancel_job(job_id: str) -> dict[str, Any]:
    status = get_job_status(job_id)
    if status is None:
        return {"status": "not_found", "job_id": job_id, "cancelled": False}
    jdir = _job_dir(job_id)
    meta_path = jdir / "meta.json"
    pid = status.get("pid")
    if status.get("status") != "running":
        return {"job_id": job_id, "status": status.get("status"), "cancelled": False, "message": "job is not running"}

    if isinstance(pid, int) and _pid_alive(pid):
        try:
            if os.name == "posix":
                os.killpg(pid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            pass
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and _pid_alive(pid):
            time.sleep(0.05)
        if _pid_alive(pid):
            try:
                if os.name == "posix":
                    os.killpg(pid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass

    now = _utc_now_iso()
    status["status"] = "cancelled"
    status["updated_at"] = now
    status["finished_at"] = now
    _atomic_write_json(meta_path, status)
    return {"job_id": job_id, "status": "cancelled", "cancelled": True}


def run_verify_command(command: str, cwd: Path, timeout: int = 300) -> dict[str, Any]:
    started = time.monotonic()
    effective_timeout = max(1, min(timeout, 600))
    proc = subprocess.Popen(
        command,
        shell=True,
        cwd=str(cwd),
        env=acp_client.build_runtime_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=(os.name == "posix"),
    )
    try:
        out, err = proc.communicate(timeout=effective_timeout)
        rc = proc.returncode
        return {
            "command": command,
            "exit_code": rc,
            "passed": rc == 0,
            "stdout": (out or "").strip()[-4000:],
            "stderr": (err or "").strip()[-4000:],
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
    except subprocess.TimeoutExpired as exc:
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            proc.kill()
        rem_out, rem_err = proc.communicate()
        out_text = ((exc.output or "") if isinstance(exc.output, str) else "") + (rem_out or "")
        err_text = ((exc.stderr or "") if isinstance(exc.stderr, str) else "") + (rem_err or "")
        return {
            "command": command,
            "exit_code": None,
            "passed": False,
            "timeout": True,
            "stdout": out_text.strip()[-4000:],
            "stderr": err_text.strip()[-4000:],
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
