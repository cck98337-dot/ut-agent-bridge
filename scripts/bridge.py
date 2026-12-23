#!/usr/bin/env python3
"""Run independent consultations or bounded Git worktree delegations through local CLIs, ACP adapters, or DeepSeek API."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import acp_client  # noqa: E402
import bridge_ext  # noqa: E402

LIMIT = 200_000
COMMANDS = {
    "codex": ["codex", "exec", "--sandbox", "read-only", "--ephemeral", "--skip-git-repo-check", "-"],
    "antigravity": ["agy", "--print", "--mode", "plan", "--sandbox", "--output-format", "text", "--disable-slash-commands"],
    "claude": ["claude", "--print", "--output-format", "text", "--tools", "", "--safe-mode", "--strict-mcp-config", "--no-session-persistence"],
    "gemini": ["gemini", "--approval-mode", "plan", "--output-format", "text", "-p", "请回答标准输入中的任务。"],
}
ACP_COMMANDS = {
    "codex-acp": ["codex-acp"],
    "antigravity-acp": ["agy", "acp", "--sandbox"],
    "gemini-acp": ["gemini", "--acp"],
    "opencode-acp": ["opencode", "acp"],
    "kimi-acp": ["kimi", "acp"],
    "qwen-acp": ["qwen", "--acp"],
    "dsh-acp": ["dsh", "--profile", "acp"],
    "codebuddy-acp": ["codebuddy", "--acp"],
    "minimax-acp": ["mcode", "acp"],
    "hermes-acp": ["hermes", "acp"],
    "pi-acp": ["pi-acp"],
}
WORK_AGENTS = ("codex-acp", "antigravity-acp", "opencode-acp", "hermes-acp", "dsh-acp")
AGENTS = (*COMMANDS, "deepseek", *ACP_COMMANDS, "acp")


def deepseek_worker(model: str, thinking: str, timeout: int = 180) -> None:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        print(json.dumps({"agent": "deepseek", "status": "unavailable", "error": "DEEPSEEK_API_KEY is not set"}))
        return
    data = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": sys.stdin.read()}],
            "thinking": {"type": thinking},
            "stream": False,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        data=data,
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            choice = json.load(response)["choices"][0]
        answer = choice["message"].get("content") or ""
        if not answer.strip():
            result: dict[str, Any] = {"agent": "deepseek", "status": "error", "error": "empty response"}
        elif choice.get("finish_reason") == "length":
            result = {
                "agent": "deepseek",
                "status": "incomplete",
                "error": "response reached output limit",
                "answer": answer,
            }
        else:
            result = {"agent": "deepseek", "status": "ok", "model": model, "answer": answer}
    except urllib.error.HTTPError as exc:
        result = {"agent": "deepseek", "status": "error", "error": f"DeepSeek API HTTP {exc.code}"}
    except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        result = {"agent": "deepseek", "status": "error", "error": f"DeepSeek request failed: {type(exc).__name__}"}
    print(json.dumps(result, ensure_ascii=False))


def _check_config_dsh() -> tuple[dict[str, str] | None, str | None]:
    config = Path.home() / ".config" / "ut-agent-bridge" / "dsh-acp.json"
    if not config.exists():
        return None, None
    try:
        settings = json.loads(config.read_text(encoding="utf-8"))
        node, node_path = settings["node"], settings["node_path"]
        if not isinstance(node, str) or not isinstance(node_path, str) or not os.path.isfile(node) or not os.path.isdir(node_path):
            raise ValueError("configured runtime or module directory is missing")
        return {"node": node, "node_path": node_path}, None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return None, f"invalid dsh-acp runtime configuration: {exc}"


def _check_config_hermes() -> tuple[str | None, str | None]:
    config = Path.home() / ".config" / "ut-agent-bridge" / "hermes-acp.json"
    if not config.exists():
        return None, None
    try:
        settings = json.loads(config.read_text(encoding="utf-8"))
        hermes_home = settings["hermes_home"]
        if not isinstance(hermes_home, str) or not os.path.isdir(hermes_home):
            raise ValueError("configured Hermes home is missing")
        return hermes_home, None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return None, f"invalid hermes-acp runtime configuration: {exc}"


def _all_registries() -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, dict[str, Any]], str | None]:
    custom, cfg_err = bridge_ext.load_custom_agents()
    cli_map = dict(COMMANDS)
    acp_map = dict(ACP_COMMANDS)
    for name, cfg in custom.items():
        if cfg["type"] == "cli":
            cli_map[name] = list(cfg["command"])
            acp_map.pop(name, None)
        else:
            acp_map[name] = list(cfg["command"])
            cli_map.pop(name, None)
    return cli_map, acp_map, custom, cfg_err


def _work_agents_set(custom: dict[str, dict[str, Any]] | None = None) -> set[str]:
    if custom is None:
        custom, _ = bridge_ext.load_custom_agents()
    allowed = set(WORK_AGENTS)
    for name, cfg in custom.items():
        if cfg.get("work_enabled"):
            allowed.add(name)
    return allowed


def _prepare_acp_runtime(
    name: str,
    acp_command: list[str] | None,
    *,
    codex_acp_cmd: str | None = None,
    custom_cfg: dict[str, Any] | None = None,
    scrub_env: list[str] | None = None,
) -> tuple[list[str] | None, dict[str, str] | None, dict[str, Any] | None]:
    combined_scrub = list(scrub_env or [])
    extra_env: dict[str, str] | None = None
    if custom_cfg:
        combined_scrub.extend(custom_cfg.get("scrub_env") or [])
        extra_env = custom_cfg.get("env")

    if name == "codex-acp" and not custom_cfg:
        argv, err = acp_client.resolve_acp_command(codex_acp_cmd)
        if not argv:
            return None, None, {"agent": name, "transport": "acp", "status": "unavailable", "error": err or "codex-acp unavailable"}
        env = bridge_ext.apply_env_policy(extra_env=extra_env, scrub_env=combined_scrub) if (extra_env or combined_scrub) else None
        return argv, env, None

    if custom_cfg:
        command = list(custom_cfg["command"])
    elif name in ACP_COMMANDS:
        command = list(ACP_COMMANDS[name])
    else:
        command = list(acp_command or [])
    env: dict[str, str] | None = bridge_ext.apply_env_policy(extra_env=extra_env, scrub_env=combined_scrub) if (extra_env or combined_scrub) else None

    if name == "dsh-acp" and not custom_cfg:
        dsh_cfg, err = _check_config_dsh()
        if err:
            return None, None, {"agent": name, "transport": "acp", "status": "error", "error": "invalid dsh-acp runtime configuration"}
        if dsh_cfg is not None:
            executable = acp_client.resolve_executable("dsh")
            if not executable:
                return None, None, {"agent": name, "transport": "acp", "status": "unavailable", "error": "dsh executable not found"}
            node, node_path = dsh_cfg["node"], dsh_cfg["node_path"]
            command = [node, executable, "--profile", "acp"]
            env = bridge_ext.apply_env_policy(env, scrub_env=combined_scrub)
            env["PATH"] = os.path.dirname(node) + os.pathsep + env.get("PATH", "")
            env["NODE_PATH"] = node_path + (os.pathsep + env["NODE_PATH"] if env.get("NODE_PATH") else "")

    if name == "hermes-acp" and not custom_cfg:
        hermes_home, err = _check_config_hermes()
        if err:
            return None, None, {"agent": name, "transport": "acp", "status": "error", "error": "invalid hermes-acp runtime configuration"}
        if hermes_home is not None:
            env = bridge_ext.apply_env_policy(env, scrub_env=combined_scrub)
            env["HERMES_HOME"] = hermes_home

    return command, env, None


def _consult_codex(
    brief: str,
    timeout: int,
    *,
    transport: str = "auto",
    acp_cmd: str | None = None,
    codex_model: str | None = None,
    cwd: str | None = None,
) -> dict[str, Any]:
    acp_argv, _ = acp_client.resolve_acp_command(acp_cmd)
    use_acp = transport == "acp" or (transport == "auto" and acp_argv is not None)
    if use_acp:
        return acp_client.consult_acp(
            "codex",
            brief,
            timeout,
            cmd_override=acp_cmd,
            model=codex_model,
            cwd=cwd,
        )

    command = list(COMMANDS["codex"])
    if codex_model and codex_model.strip():
        command = [*command[:-1], "-m", codex_model.strip(), command[-1]]
    result = _run_cli("codex", command, brief, timeout, cwd=cwd)
    result["transport"] = "exec"
    if codex_model and codex_model.strip() and "model" not in result:
        result["model"] = codex_model.strip()
    return result


def _run_cli(
    name: str,
    command: list[str],
    brief: str,
    timeout: int,
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    runtime_env = acp_client.build_runtime_env(env)
    executable = acp_client.resolve_executable(command[0], env=runtime_env)
    if not executable:
        return {"agent": name, "status": "unavailable", "error": "executable not found"}
    try:
        process = subprocess.Popen(
            [executable, *command[1:]],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
            env=runtime_env,
            start_new_session=(os.name == "posix"),
        )
        try:
            output, error = process.communicate(brief, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            partial_out, partial_err = process.communicate()
            out_text = ((exc.output or "") if isinstance(exc.output, str) else "") + (partial_out or "")
            err_text = ((exc.stderr or "") if isinstance(exc.stderr, str) else "") + (partial_err or "")
            res: dict[str, Any] = {
                "agent": name,
                "status": "timeout",
                "error": f"exceeded {timeout} seconds",
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
            if out_text.strip():
                res["partial_answer"] = out_text.strip()[-4000:]
            if err_text.strip():
                res["stderr"] = err_text.strip()[-4000:]
            return res
    except OSError as exc:
        return {"agent": name, "status": "error", "error": str(exc), "duration_ms": int((time.monotonic() - started) * 1000)}

    duration_ms = int((time.monotonic() - started) * 1000)
    if name == "deepseek" and process.returncode == 0:
        try:
            parsed = json.loads(output)
            if isinstance(parsed, dict):
                parsed.setdefault("duration_ms", duration_ms)
            return parsed
        except (ValueError, TypeError):
            return {"agent": name, "status": "error", "error": "invalid DeepSeek worker response", "duration_ms": duration_ms}
    if process.returncode or not output.strip():
        return {
            "agent": name,
            "status": "error",
            "exit_code": process.returncode,
            "error": (error.strip() or "empty response")[-4000:],
            "duration_ms": duration_ms,
        }
    return {"agent": name, "status": "ok", "answer": output.strip(), "duration_ms": duration_ms}


def consult(
    name: str,
    brief: str,
    timeout: int,
    model: str = "deepseek-flash",
    thinking: str = "enabled",
    acp_command: list[str] | None = None,
    acp_cwd: str | None = None,
    allowed_files: set[str] | None = None,
    *,
    codex_transport: str = "auto",
    codex_acp_cmd: str | None = None,
    codex_model: str | None = None,
    acp_model: str | None = None,
    cwd: str | None = None,
    scrub_env: list[str] | None = None,
) -> dict[str, Any]:
    effective_cwd = cwd or acp_cwd
    cli_map, acp_map, custom, _ = _all_registries()
    custom_cfg = custom.get(name)

    if name == "codex" and not custom_cfg:
        return _consult_codex(
            brief,
            timeout,
            transport=codex_transport,
            acp_cmd=codex_acp_cmd,
            codex_model=codex_model,
            cwd=effective_cwd,
        )
    if name in acp_map or name == "acp":
        command, env, err = _prepare_acp_runtime(
            name,
            acp_command,
            codex_acp_cmd=codex_acp_cmd,
            custom_cfg=custom_cfg,
            scrub_env=scrub_env,
        )
        if err is not None:
            return err
        effective_model = acp_model or (custom_cfg.get("default_model") if custom_cfg else None)
        return acp_client.consult(
            name,
            command or [],
            brief,
            effective_cwd or os.getcwd(),
            timeout,
            env=env,
            allowed_files=allowed_files,
            model=effective_model,
        )
    if name == "deepseek":
        command = [sys.executable, str(Path(__file__).resolve()), "_deepseek", model, thinking, str(timeout)]
        return _run_cli(name, command, brief, timeout, cwd=effective_cwd)
    command = cli_map[name]
    combined_scrub = list(scrub_env or [])
    extra_env = None
    if custom_cfg:
        combined_scrub.extend(custom_cfg.get("scrub_env") or [])
        extra_env = custom_cfg.get("env")
    env = bridge_ext.apply_env_policy(extra_env=extra_env, scrub_env=combined_scrub) if (extra_env or combined_scrub) else None
    return _run_cli(name, command, brief, timeout, cwd=effective_cwd, env=env)


def list_agents(codex_acp_cmd: str | None = None) -> dict[str, Any]:
    cli_map, acp_map, custom, _ = _all_registries()
    available: dict[str, Any] = {name: acp_client.resolve_executable(cmd[0]) for name, cmd in cli_map.items()}
    acp_argv, _ = acp_client.resolve_acp_command(codex_acp_cmd)
    available["codex_acp"] = " ".join(acp_argv) if acp_argv else None
    available["codex_default_transport"] = "acp" if acp_argv else "exec"
    available["deepseek"] = "API key set" if os.environ.get("DEEPSEEK_API_KEY", "").strip() else "API key not set"
    for name, cmd in acp_map.items():
        if name == "codex-acp" and name not in custom:
            available[name] = " ".join(acp_argv) if acp_argv else None
        else:
            available[name] = acp_client.resolve_executable(cmd[0])
    available["acp"] = "custom command via --acp-command-json"
    return available


def doctor_report(codex_acp_cmd: str | None = None) -> dict[str, Any]:
    raw_path_parts = set(p for p in os.environ.get("PATH", "").split(os.pathsep) if p)
    missing_from_gui_path = [d for d in acp_client.desktop_fallback_bin_dirs() if d not in raw_path_parts]
    dsh_cfg, dsh_err = _check_config_dsh()
    hermes_home, hermes_err = _check_config_hermes()
    custom, agents_err = bridge_ext.load_custom_agents()
    agents = list_agents(codex_acp_cmd)
    work_agents = sorted(_work_agents_set(custom))
    return {
        "python": sys.version.split()[0],
        "agents": agents,
        "custom_agents": sorted(custom.keys()),
        "work_agents_ready": [name for name in work_agents if agents.get(name)],
        "permitted_worktree_roots": [str(p) for p in _default_worktree_roots()],
        "roles": list(bridge_ext.ROLES.keys()),
        "configs": {
            "dsh-acp.json": "error: " + dsh_err if dsh_err else ("configured" if dsh_cfg else "not configured"),
            "hermes-acp.json": "error: " + hermes_err if hermes_err else ("configured" if hermes_home else "not configured"),
            "agents.json": "error: " + agents_err if agents_err else (f"configured ({len(custom)} agents)" if custom else "not configured"),
        },
        "desktop_path_fallback_added": missing_from_gui_path,
        "deepseek_api_key_set": bool(os.environ.get("DEEPSEEK_API_KEY", "").strip()),
    }


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        timeout=30,
        env=acp_client.build_runtime_env(),
    ).stdout


def _default_worktree_roots() -> list[Path]:
    override = os.environ.get("UT_AGENT_BRIDGE_WORKTREE_ROOT", "").strip()
    if override:
        return [Path(p).expanduser().resolve() for p in override.split(os.pathsep) if p.strip()]
    return [
        (Path.home() / ".codex" / "worktrees").resolve(),
        (Path.home() / ".gemini" / "antigravity" / "worktrees").resolve(),
    ]


def run_work(args: argparse.Namespace, brief: str) -> dict[str, Any]:
    repo, worktree = Path(args.repo).expanduser().resolve(), Path(args.worktree).expanduser().resolve()
    try:
        root = Path(git(repo, "rev-parse", "--show-toplevel").strip()).resolve()
        actual = Path(git(worktree, "rev-parse", "--show-toplevel").strip()).resolve()
        permitted_roots = (
            [Path(args.worktree_root).expanduser().resolve()]
            if getattr(args, "worktree_root", None)
            else _default_worktree_roots()
        )
        if actual != worktree or root == worktree or not any(pr in worktree.parents for pr in permitted_roots):
            roots_text = ", ".join(str(p) for p in permitted_roots)
            raise ValueError(f"worktree must be a separate checkout under: {roots_text}")
        common = lambda p: (p / git(p, "rev-parse", "--git-common-dir").strip()).resolve()
        if common(root) != common(worktree):
            raise ValueError("worktree does not belong to the source repository")
        source_dirty = bool(git(root, "status", "--porcelain", "--untracked-files=all").strip())
        if source_dirty and not args.source_changes_independent:
            raise ValueError("source workspace is dirty; verify whether task depends on these changes")
        if git(worktree, "status", "--porcelain", "--untracked-files=all").strip():
            raise ValueError("worktree is not clean")
        base = git(root, "rev-parse", "HEAD").strip()
        if git(worktree, "rev-parse", "HEAD").strip() != base:
            raise ValueError("worktree HEAD differs from source HEAD")

        allowed: set[str] = set()
        for item in args.allow:
            path = Path(item)
            raw_target = worktree / path
            target = raw_target.resolve()
            if (
                path.is_absolute()
                or not path.parts
                or ".." in path.parts
                or ".git" in path.parts
                or worktree not in target.parents
                or target.is_dir()
                or acp_client._has_symlink_component_within(str(worktree), str(raw_target))
            ):
                raise ValueError(f"invalid allowed file: {item}")
            allowed.add(str(target.relative_to(worktree)))
        if not allowed:
            raise ValueError("at least one allowed file is required")

        ignored_before = set(git(worktree, "ls-files", "--others", "--ignored", "--exclude-standard", "-z").split("\0"))
        ignored_before.discard("")

        thread_id = getattr(args, "thread", None)
        thread_context = ""
        if thread_id:
            thread_id = bridge_ext.validate_thread_id(thread_id)
            thread_context = bridge_ext.render_thread_context(thread_id)

        constraints = (
            "你是受委派的执行者。只修改下列文件："
            + ", ".join(sorted(allowed))
            + "。不要提交、推送、发布、发消息或继续转派；不得修改其他文件。完成后报告改动、验证与未完成事项。\n\n"
        )
        work_prompt = constraints + (thread_context + "\n\n" if thread_context else "") + brief
        if len(work_prompt.encode("utf-8")) > LIMIT:
            raise ValueError(f"composed work prompt exceeds {LIMIT} bytes")

        result = consult(
            args.agent,
            work_prompt,
            args.timeout,
            cwd=str(worktree),
            allowed_files=allowed,
            codex_acp_cmd=getattr(args, "codex_acp_cmd", None),
            acp_model=getattr(args, "acp_model", None),
        )
        after = git(worktree, "rev-parse", "HEAD").strip()
        changed = set(git(worktree, "diff", "--no-renames", "--name-only", "-z", "HEAD").split("\0"))
        changed.update(git(worktree, "ls-files", "--others", "--exclude-standard", "-z").split("\0"))
        changed.discard("")
        ignored_after = set(git(worktree, "ls-files", "--others", "--ignored", "--exclude-standard", "-z").split("\0"))
        ignored_after.discard("")
        ignored_created = sorted(ignored_after - ignored_before)
        outside = sorted(changed - allowed)
        diff_stat = git(worktree, "diff", "--stat", "HEAD").strip()
        result.update(
            {
                "worktree": str(worktree),
                "base": base,
                "source_dirty": source_dirty,
                "changed_files": sorted(changed),
                "outside_allowed": outside,
                "ignored_created": ignored_created,
                "diff_stat": diff_stat,
                "head_changed": after != base,
                "review_required": True,
            }
        )
        scope_violated = bool(outside or after != base)
        if scope_violated:
            if result.get("status") != "ok":
                result["original_status"] = result.get("status")
            result["status"] = "scope_violation"

        verify_cmd = getattr(args, "verify", None)
        if verify_cmd and isinstance(verify_cmd, str) and verify_cmd.strip():
            if scope_violated:
                result["verification"] = {
                    "command": verify_cmd.strip(),
                    "skipped": True,
                    "passed": False,
                    "reason": "scope_violation",
                }
            else:
                v_res = bridge_ext.run_verify_command(verify_cmd.strip(), worktree, timeout=args.timeout)
                result["verification"] = v_res
                if not v_res.get("passed") and result.get("status") == "ok":
                    result["status"] = "verification_failed"

        if thread_id:
            bridge_ext.append_thread_turn(
                thread_id,
                kind="work",
                brief=brief,
                agents=[args.agent],
                results=[result],
                worktree=str(worktree),
            )
            result["thread_id"] = thread_id
        return result
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError) as exc:
        return {"agent": args.agent, "status": "error", "error": str(exc), "review_required": True}


def execute_consult_request(req: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Execute a validated consult payload (used by CLI, background worker, and MCP server)."""
    names: list[str] = list(req["agents"])
    brief: str = req["brief"]
    role: str = req.get("role") or "default"
    files: list[str] | None = req.get("files")
    thread_id: str | None = req.get("thread_id")
    effective_cwd: str | None = req.get("cwd")
    timeout: int = int(req.get("timeout", 180))
    acp_command: list[str] | None = req.get("acp_command")
    codex_transport: str = req.get("codex_transport") or "auto"
    codex_acp_cmd: str | None = req.get("codex_acp_cmd")
    codex_model: str | None = req.get("codex_model")
    acp_model: str | None = req.get("acp_model")
    deepseek_model: str = req.get("deepseek_model") or "deepseek-flash"
    deepseek_thinking: str = req.get("deepseek_thinking") or "enabled"
    scrub_env: list[str] | None = req.get("scrub_env")

    thread_context = ""
    if thread_id:
        thread_id = bridge_ext.validate_thread_id(thread_id)
        thread_context = bridge_ext.render_thread_context(thread_id)

    attached_section, attached_files = bridge_ext.load_attached_files(files, base_dir=effective_cwd)
    composed_brief = bridge_ext.compose_prompt(
        brief,
        role=role,
        attached_section=attached_section,
        thread_context=thread_context,
        max_bytes=LIMIT,
    )

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(names)) as pool:
        results = list(
            pool.map(
                lambda name: consult(
                    name,
                    composed_brief,
                    timeout,
                    deepseek_model,
                    deepseek_thinking,
                    acp_command,
                    effective_cwd,
                    codex_transport=codex_transport,
                    codex_acp_cmd=codex_acp_cmd,
                    codex_model=codex_model,
                    acp_model=acp_model,
                    cwd=effective_cwd,
                    scrub_env=scrub_env,
                ),
                names,
            )
        )
    payload: dict[str, Any] = {"results": results}
    if role != "default":
        payload["role"] = role
    if attached_files:
        payload["attached_files"] = attached_files
    if thread_id:
        bridge_ext.append_thread_turn(
            thread_id,
            kind="consult",
            brief=brief,
            agents=names,
            results=results,
            role=role,
        )
        payload["thread_id"] = thread_id
    return payload, all(r.get("status") == "ok" for r in results)


def execute_work_request(req: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Execute a validated work payload (used by CLI, background worker, and MCP server)."""
    ns = argparse.Namespace(
        agent=req["agent"],
        repo=Path(req["repo"]),
        worktree=Path(req["worktree"]),
        allow=list(req["allow"]),
        source_changes_independent=bool(req.get("source_changes_independent", False)),
        worktree_root=Path(req["worktree_root"]) if req.get("worktree_root") else None,
        codex_acp_cmd=req.get("codex_acp_cmd"),
        acp_model=req.get("acp_model"),
        thread=req.get("thread_id"),
        verify=req.get("verify"),
        timeout=int(req.get("timeout", 180)),
    )
    res = run_work(ns, req["brief"])
    return res, res.get("status") == "ok"


def _run_background_job_worker(job_id: str) -> int:
    try:
        req_doc = bridge_ext.load_job_request(job_id)
        kind = req_doc.get("kind")
        payload = req_doc.get("payload") or {}
        if kind == "consult":
            result, ok = execute_consult_request(payload)
        elif kind == "work":
            result, ok = execute_work_request(payload)
        else:
            raise ValueError(f"unknown job kind: {kind!r}")
        bridge_ext.finish_job(job_id, result, succeeded=ok)
        return 0 if ok else 1
    except Exception as exc:  # noqa: BLE001
        bridge_ext.finish_job(job_id, {"status": "error", "error": str(exc)}, succeeded=False, error=str(exc))
        return 1


def _read_brief(parser: argparse.ArgumentParser, brief_path: Path) -> str:
    try:
        data = brief_path.read_bytes()
        if len(data) > LIMIT:
            parser.error(f"brief exceeds {LIMIT} bytes")
        brief = data.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        parser.error(f"cannot read UTF-8 brief: {exc}")
    if not brief.strip():
        parser.error("brief is empty")
    return brief


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)

    lst = commands.add_parser("list", help="show CLI/ACP paths and DeepSeek API key availability")
    lst.add_argument("--codex-acp-cmd", default=None, help="override ACP adapter command for Codex")

    doc = commands.add_parser("doctor", help="diagnose desktop PATH, configs, worktree roots, and available agents")
    doc.add_argument("--codex-acp-cmd", default=None, help="override ACP adapter command for Codex")

    commands.add_parser("mcp-config", help="print ready-to-paste MCP server config snippets for Antigravity and Codex Desktop")

    run = commands.add_parser("consult", help="send one explicit text brief to selected agents")
    run.add_argument("--agents", required=True, help="comma-separated member names; use list to see available members")
    run.add_argument("--brief", required=True, type=Path, help="UTF-8 text file to send")
    run.add_argument("--role", choices=tuple(bridge_ext.ROLES.keys()), default="default", help="structured consultation role preset")
    run.add_argument("--files", action="append", default=None, help="explicit read-only UTF-8 reference file to attach; repeatable")
    run.add_argument("--thread", default=None, help="conversation thread ID to load prior cross-agent context and append this turn")
    run.add_argument("--scrub-env", default=None, help="comma-separated env var names to remove from child processes")
    run.add_argument("--background", action="store_true", help="run consultation asynchronously and return a job_id immediately")
    run.add_argument("--timeout", type=int, default=180)
    run.add_argument("--cwd", default=None, help="trusted working directory for CLI/ACP sessions (defaults to current directory)")
    run.add_argument("--acp-cwd", default=None, help="alias for --cwd for ACP sessions")
    run.add_argument(
        "--codex-transport",
        choices=("auto", "acp", "exec"),
        default="auto",
        help="Codex transport: auto (prefer ACP if available), acp (require ACP), or exec (legacy CLI)",
    )
    run.add_argument(
        "--codex-acp-cmd",
        default=None,
        help="command to launch Codex ACP server (overrides CODEX_ACP_CMD and PATH lookup)",
    )
    run.add_argument("--codex-model", default=None, help="explicit Codex model override")
    run.add_argument("--acp-model", default=None, help="explicit model override for ACP preset/custom members")
    run.add_argument("--deepseek-model", default="deepseek-flash")
    run.add_argument("--deepseek-thinking", choices=("enabled", "disabled"), default="enabled")
    run.add_argument("--acp-command-json", help='custom ACP argv JSON array, e.g. ["opencode","acp"]')

    work = commands.add_parser("work", help="delegate bounded edits in an existing isolated Git worktree")
    work.add_argument("--agent", required=True, help="delegated ACP worker (built-in or work_enabled in agents.json)")
    work.add_argument("--repo", required=True, type=Path)
    work.add_argument("--worktree", required=True, type=Path)
    work.add_argument("--brief", required=True, type=Path)
    work.add_argument("--allow", action="append", required=True, help="exact relative file path; repeat for each file")
    work.add_argument(
        "--source-changes-independent",
        action="store_true",
        help="source has uncommitted changes, confirmed irrelevant to this task",
    )
    work.add_argument("--worktree-root", default=None, type=Path, help="override permitted worktree parent root")
    work.add_argument("--codex-acp-cmd", default=None, help="override ACP adapter command when --agent codex-acp")
    work.add_argument("--acp-model", default=None, help="explicit model override for the delegated ACP agent")
    work.add_argument("--thread", default=None, help="optional thread ID to carry prior consultation context into work and record outcome")
    work.add_argument("--verify", default=None, help="optional verification shell command run independently by bridge in worktree")
    work.add_argument("--background", action="store_true", help="run delegated work asynchronously and return a job_id immediately")
    work.add_argument("--timeout", type=int, default=180)

    threads_cmd = commands.add_parser("threads", help="list, inspect, or delete cross-agent conversation threads")
    threads_sub = threads_cmd.add_subparsers(dest="threads_action", required=True)
    threads_sub.add_parser("list", help="list saved threads")
    t_show = threads_sub.add_parser("show", help="show full thread JSON")
    t_show.add_argument("--thread", required=True)
    t_del = threads_sub.add_parser("delete", help="delete a saved thread")
    t_del.add_argument("--thread", required=True)

    jobs_cmd = commands.add_parser("jobs", help="list, inspect, read results of, or cancel background jobs")
    jobs_sub = jobs_cmd.add_subparsers(dest="jobs_action", required=True)
    jobs_sub.add_parser("list", help="list recent background jobs")
    j_status = jobs_sub.add_parser("status", help="check background job status")
    j_status.add_argument("--job", required=True)
    j_result = jobs_sub.add_parser("result", help="read background job result")
    j_result.add_argument("--job", required=True)
    j_cancel = jobs_sub.add_parser("cancel", help="cancel a running background job")
    j_cancel.add_argument("--job", required=True)

    args = parser.parse_args()

    if args.action == "list":
        print(json.dumps(list_agents(args.codex_acp_cmd), ensure_ascii=False, indent=2))
        return 0

    if args.action == "doctor":
        print(json.dumps(doctor_report(args.codex_acp_cmd), ensure_ascii=False, indent=2))
        return 0

    if args.action == "mcp-config":
        server_path = str((Path(__file__).resolve().parent / "mcp_server.py").resolve())
        python_bin = "/usr/bin/python3" if os.path.isfile("/usr/bin/python3") else sys.executable
        snippet = {
            "antigravity_mcp_json": {
                "mcpServers": {
                    "ut-agent-bridge": {
                        "command": python_bin,
                        "args": [server_path],
                    }
                }
            },
            "codex_config_toml": (
                "[mcp_servers.ut_agent_bridge]\n"
                f'command = "{python_bin}"\n'
                f'args = ["{server_path}"]\n'
            ),
        }
        print(json.dumps(snippet, ensure_ascii=False, indent=2))
        return 0

    if args.action == "threads":
        if args.threads_action == "list":
            print(json.dumps({"threads": bridge_ext.list_threads()}, ensure_ascii=False, indent=2))
            return 0
        try:
            tid = bridge_ext.validate_thread_id(args.thread)
        except ValueError as exc:
            parser.error(str(exc))
        if args.threads_action == "show":
            doc = bridge_ext.load_thread(tid)
            if doc is None:
                print(json.dumps({"status": "not_found", "thread_id": tid}, ensure_ascii=False, indent=2))
                return 1
            print(json.dumps(doc, ensure_ascii=False, indent=2))
            return 0
        deleted = bridge_ext.delete_thread(tid)
        print(json.dumps({"thread_id": tid, "deleted": deleted}, ensure_ascii=False, indent=2))
        return 0 if deleted else 1

    if args.action == "jobs":
        if args.jobs_action == "list":
            print(json.dumps({"jobs": bridge_ext.list_jobs()}, ensure_ascii=False, indent=2))
            return 0
        try:
            jid = bridge_ext.validate_job_id(args.job)
        except ValueError as exc:
            parser.error(str(exc))
        if args.jobs_action == "status":
            st = bridge_ext.get_job_status(jid)
            if st is None:
                print(json.dumps({"status": "not_found", "job_id": jid}, ensure_ascii=False, indent=2))
                return 1
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0
        if args.jobs_action == "result":
            res = bridge_ext.get_job_result(jid)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("status") != "not_found" else 1
        res = bridge_ext.cancel_job(jid)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("status") != "not_found" else 1

    if args.action == "work":
        valid_work_agents = _work_agents_set()
        if args.agent not in valid_work_agents:
            parser.error(f"--agent must be one of: {', '.join(sorted(valid_work_agents))}")
        if not 1 <= args.timeout <= 3600:
            parser.error("--timeout must be between 1 and 3600 seconds")
        brief = _read_brief(parser, args.brief)
        work_req = {
            "agent": args.agent,
            "repo": str(args.repo),
            "worktree": str(args.worktree),
            "brief": brief,
            "allow": list(args.allow),
            "source_changes_independent": bool(args.source_changes_independent),
            "worktree_root": str(args.worktree_root) if args.worktree_root else None,
            "codex_acp_cmd": args.codex_acp_cmd,
            "acp_model": args.acp_model,
            "thread_id": args.thread,
            "verify": args.verify,
            "timeout": args.timeout,
        }
        if args.background:
            meta = bridge_ext.create_and_launch_job(
                Path(__file__),
                kind="work",
                request_payload=work_req,
                summary={"agent": args.agent, "worktree": str(args.worktree), "allow": list(args.allow)},
            )
            print(json.dumps(meta, ensure_ascii=False, indent=2))
            return 0
        result, ok = execute_work_request(work_req)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    cli_map, acp_map, _, _ = _all_registries()
    valid_agents = set(cli_map) | set(acp_map) | {"deepseek", "acp"}
    names = [name.strip() for name in args.agents.split(",")]
    if not names or any(name not in valid_agents for name in names) or len(set(names)) != len(names):
        parser.error("--agents must list distinct supported names; use list")

    acp_command = None
    if args.acp_command_json:
        try:
            acp_command = json.loads(args.acp_command_json)
        except ValueError:
            parser.error("--acp-command-json must be a JSON array of command arguments")
        if not isinstance(acp_command, list) or not acp_command or any(not isinstance(x, str) or not x for x in acp_command):
            parser.error("--acp-command-json must be a non-empty JSON array of non-empty strings")
    if ("acp" in names) != (acp_command is not None):
        parser.error("--acp-command-json is required exactly when using the custom acp member")

    if args.cwd is not None and args.acp_cwd is not None:
        if Path(args.cwd).expanduser().resolve() != Path(args.acp_cwd).expanduser().resolve():
            parser.error("--cwd and --acp-cwd conflict; specify only one")
    effective_cwd = args.cwd or args.acp_cwd
    if effective_cwd is not None and not Path(effective_cwd).expanduser().is_dir():
        parser.error(f"working directory does not exist: {effective_cwd}")

    if not 1 <= args.timeout <= 3600:
        parser.error("--timeout must be between 1 and 3600 seconds")

    brief = _read_brief(parser, args.brief)
    if args.thread:
        try:
            bridge_ext.validate_thread_id(args.thread)
        except ValueError as exc:
            parser.error(str(exc))
    try:
        attached_section, _ = bridge_ext.load_attached_files(args.files, base_dir=effective_cwd)
        bridge_ext.compose_prompt(
            brief,
            role=args.role,
            attached_section=attached_section,
            thread_context=bridge_ext.render_thread_context(args.thread) if args.thread else "",
            max_bytes=LIMIT,
        )
    except ValueError as exc:
        parser.error(str(exc))

    scrub_list = [k.strip() for k in (args.scrub_env or "").split(",") if k.strip()] or None
    consult_req = {
        "agents": names,
        "brief": brief,
        "role": args.role,
        "files": args.files,
        "thread_id": args.thread,
        "cwd": effective_cwd,
        "timeout": args.timeout,
        "acp_command": acp_command,
        "codex_transport": args.codex_transport,
        "codex_acp_cmd": args.codex_acp_cmd,
        "codex_model": args.codex_model,
        "acp_model": args.acp_model,
        "deepseek_model": args.deepseek_model,
        "deepseek_thinking": args.deepseek_thinking,
        "scrub_env": scrub_list,
    }
    if args.background:
        meta = bridge_ext.create_and_launch_job(
            Path(__file__),
            kind="consult",
            request_payload=consult_req,
            summary={"agents": names, "role": args.role, "thread_id": args.thread},
        )
        print(json.dumps(meta, ensure_ascii=False, indent=2))
        return 0
    payload, ok = execute_consult_request(consult_req)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) in (4, 5) and sys.argv[1] == "_deepseek":
        ds_timeout = int(sys.argv[4]) if len(sys.argv) == 5 else 180
        deepseek_worker(sys.argv[2], sys.argv[3], ds_timeout)
    elif len(sys.argv) == 3 and sys.argv[1] == "_job":
        sys.exit(_run_background_job_worker(sys.argv[2]))
    else:
        sys.exit(main())
