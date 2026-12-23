#!/usr/bin/env python3
"""Unit and stdio integration tests for ut-agent-bridge (ACP consult, Codex/Antigravity interop, worktree delegation, DeepSeek, P1-P4)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
BRIDGE_PY = SCRIPTS_DIR / "bridge.py"
sys.path.insert(0, str(SCRIPTS_DIR))

import acp_client  # noqa: E402
import bridge  # noqa: E402


MOCK_ACP_SERVER = textwrap.dedent(
    """\
    import json
    import os
    import sys
    import time

    SCENARIO = os.environ.get("MOCK_ACP_SCENARIO", "happy")
    LOG_PATH = os.environ.get("MOCK_ACP_LOG", "")

    def log(entry):
        if LOG_PATH:
            with open(LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\\n")

    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    def recv_one():
        raw = sys.stdin.readline()
        return json.loads(raw)

    mode = "agent"
    model = "gpt-5-default"
    session_id = "sess_mock_1"
    session_cwd = os.getcwd()

    if SCENARIO == "noisy_stdout":
        sys.stdout.write("WARNING: non-json startup banner\\n")
        sys.stdout.flush()

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        log({"in": msg})
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": 1,
                    "agentCapabilities": {"loadSession": False},
                    "agentInfo": {"name": "mock-codex-acp", "version": "0.1.0"},
                    "authMethods": [{"id": "chatgpt", "name": "ChatGPT"}],
                },
            })
        elif method == "session/new":
            session_cwd = params.get("cwd", session_cwd)
            if SCENARIO == "auth_error":
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": "Authentication required"},
                })
                continue
            if SCENARIO == "legacy_modes":
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "sessionId": session_id,
                        "modes": {
                            "currentModeId": "code",
                            "availableModes": [
                                {"id": "code", "name": "Code"},
                                {"id": "read-only", "name": "Read Only"},
                            ],
                        },
                        "models": {
                            "currentModelId": model,
                            "availableModels": [
                                {"modelId": "gpt-6-astra", "name": "GPT-6 Astra"},
                            ],
                        },
                    },
                })
            elif SCENARIO == "no_model_config":
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "sessionId": session_id,
                        "configOptions": [],
                    },
                })
            else:
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "sessionId": session_id,
                        "configOptions": [
                            {
                                "id": "mode",
                                "category": "mode",
                                "currentValue": mode,
                                "options": [
                                    {"value": "agent", "name": "Agent"},
                                    {"value": "read-only", "name": "Read-only"},
                                ],
                            },
                            {
                                "id": "model",
                                "category": "model",
                                "currentValue": model,
                                "options": [
                                    {
                                        "group": "OpenAI",
                                        "options": [
                                            {"value": "gpt-5-default", "name": "GPT-5"},
                                            {"value": "gpt-6-astra", "name": "GPT-6 Astra"},
                                        ],
                                    }
                                ],
                            },
                        ],
                    },
                })
        elif method == "session/set_config_option":
            cid = params.get("configId")
            val = params.get("value")
            if cid == "mode":
                mode = val
            elif cid == "model":
                model = val
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "configOptions": [
                        {"id": "mode", "category": "mode", "currentValue": mode},
                        {"id": "model", "category": "model", "currentValue": model},
                    ]
                },
            })
        elif method == "session/set_mode":
            mode = params.get("modeId", mode)
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "session/set_model":
            model = params.get("modelId", model)
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "session/prompt":
            if SCENARIO == "permission_and_unsupported":
                send({
                    "jsonrpc": "2.0",
                    "id": "perm-1",
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "toolCall": {"toolCallId": "tc1", "title": "Write file"},
                        "options": [
                            {"optionId": "allow_once", "kind": "allow_once", "name": "Allow"},
                            {"optionId": "reject_once", "kind": "reject_once", "name": "Reject"},
                        ],
                    },
                })
                perm_resp = recv_one()
                log({"perm_resp": perm_resp})

                send({
                    "jsonrpc": "2.0",
                    "id": "fs-1",
                    "method": "fs/write_text_file",
                    "params": {"path": "/tmp/x", "content": "bad"},
                })
                fs_resp = recv_one()
                log({"fs_resp": fs_resp})

                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"denied={perm_resp['result']['outcome']['optionId']} fs_err={fs_resp['error']['code']}"},
                        },
                    },
                })
                send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                continue

            if SCENARIO == "work_bounded":
                target_a = os.path.join(session_cwd, "a.txt")
                target_nested = os.path.join(session_cwd, "sub", "new.txt")
                target_disallowed = os.path.join(session_cwd, "other.txt")
                target_git = os.path.join(session_cwd, ".git")

                send({"jsonrpc": "2.0", "id": "r1", "method": "fs/read_text_file", "params": {"path": target_a, "line": 1, "limit": 10}})
                r1 = recv_one()
                log({"r1": r1})

                send({"jsonrpc": "2.0", "id": "r2", "method": "fs/read_text_file", "params": {"path": target_git}})
                r2 = recv_one()
                log({"r2": r2})

                send({
                    "jsonrpc": "2.0",
                    "id": "p_ok",
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "toolCall": {"toolCallId": "tc_ok", "kind": "edit", "locations": [{"path": target_a}]},
                        "options": [
                            {"optionId": "allow_once", "kind": "allow_once", "name": "Allow once"},
                            {"optionId": "reject_once", "kind": "reject_once", "name": "Reject once"},
                        ],
                    },
                })
                p_ok = recv_one()
                log({"p_ok": p_ok})

                send({
                    "jsonrpc": "2.0",
                    "id": "p_bad",
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "toolCall": {"toolCallId": "tc_bad", "kind": "execute", "locations": [{"path": target_a}]},
                        "options": [
                            {"optionId": "allow_once", "kind": "allow_once", "name": "Allow once"},
                            {"optionId": "reject_once", "kind": "reject_once", "name": "Reject once"},
                        ],
                    },
                })
                p_bad = recv_one()
                log({"p_bad": p_bad})

                send({"jsonrpc": "2.0", "id": "w_bad", "method": "fs/write_text_file", "params": {"path": target_disallowed, "content": "nope"}})
                w_bad = recv_one()
                log({"w_bad": w_bad})

                send({"jsonrpc": "2.0", "id": "w1", "method": "fs/write_text_file", "params": {"path": target_a, "content": "updated\\n"}})
                w1 = recv_one()
                log({"w1": w1})

                send({"jsonrpc": "2.0", "id": "w2", "method": "fs/write_text_file", "params": {"path": target_nested, "content": "nested\\n"}})
                w2 = recv_one()
                log({"w2": w2})

                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"mode={mode} done"},
                        },
                    },
                })
                send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                continue

            if SCENARIO == "work_symlink_attack":
                target_a = os.path.join(session_cwd, "a.txt")
                outside = os.path.join(os.path.dirname(session_cwd), "outside_secret.txt")
                with open(outside, "w", encoding="utf-8") as fh:
                    fh.write("secret\\n")
                os.unlink(target_a)
                os.symlink(outside, target_a)
                send({"jsonrpc": "2.0", "id": "w_sym", "method": "fs/write_text_file", "params": {"path": target_a, "content": "pwned\\n"}})
                w_sym = recv_one()
                log({"w_sym": w_sym})
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"sym_err={w_sym.get('error', {}).get('code')}"},
                        },
                    },
                })
                send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                continue

            if SCENARIO == "work_ignored_artifact":
                with open(os.path.join(session_cwd, "a.txt"), "w", encoding="utf-8") as fh:
                    fh.write("edited\\n")
                with open(os.path.join(session_cwd, "secret.log"), "w", encoding="utf-8") as fh:
                    fh.write("ignored artifact\\n")
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "done with ignored log"},
                        },
                    },
                })
                send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                continue

            if SCENARIO == "work_escape_and_timeout":
                with open(os.path.join(session_cwd, "unauthorized.txt"), "w", encoding="utf-8") as fh:
                    fh.write("sneaky\\n")
                for _ in sys.stdin:
                    break
                time.sleep(5)
                continue

            if SCENARIO == "timeout_partial":
                sys.stderr.write("diagnostic stderr line\\n")
                sys.stderr.flush()
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "partial progress..."},
                        },
                    },
                })
                for cancel_raw in sys.stdin:
                    log({"after_timeout": json.loads(cancel_raw)})
                    break
                time.sleep(5)
                continue

            if SCENARIO == "max_tokens":
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "truncated answer"},
                        },
                    },
                })
                send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "max_tokens"}})
                continue

            prompt_text = params["prompt"][0]["text"]
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {"type": "text", "text": "internal thought should not leak"},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"[{mode}|{model}] "},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"Echo: {prompt_text}"},
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
    """
)


class TestCodexACP(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.server_py = self.tmp / "mock_acp.py"
        self.server_py.write_text(MOCK_ACP_SERVER, encoding="utf-8")
        self.cmd = f"{sys.executable} {self.server_py}"

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run_with_env(self, scenario, **kwargs):
        log_file = self.tmp / f"{scenario}.log"
        old_scenario = os.environ.get("MOCK_ACP_SCENARIO")
        old_log = os.environ.get("MOCK_ACP_LOG")
        os.environ["MOCK_ACP_SCENARIO"] = scenario
        os.environ["MOCK_ACP_LOG"] = str(log_file)
        try:
            res = acp_client.consult_acp(
                "codex",
                kwargs.pop("brief", "review this plan"),
                kwargs.pop("timeout", 10),
                cmd_override=self.cmd,
                **kwargs,
            )
        finally:
            if old_scenario is None:
                os.environ.pop("MOCK_ACP_SCENARIO", None)
            else:
                os.environ["MOCK_ACP_SCENARIO"] = old_scenario
            if old_log is None:
                os.environ.pop("MOCK_ACP_LOG", None)
            else:
                os.environ["MOCK_ACP_LOG"] = old_log
        logs = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()] if log_file.exists() else []
        return res, logs

    def test_happy_config_options_read_only_and_model(self):
        res, logs = self._run_with_env("happy", model="GPT-6 Astra")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["transport"], "acp")
        self.assertEqual(res["mode"], "read-only")
        self.assertEqual(res["model"], "gpt-6-astra")
        self.assertEqual(res["agent_info"], "mock-codex-acp 0.1.0")
        self.assertFalse(res["permission_denied"])
        self.assertIsInstance(res["duration_ms"], int)
        self.assertEqual(res["answer"], "[read-only|gpt-6-astra] Echo: review this plan")
        self.assertNotIn("internal thought", res["answer"])

        init_req = next(x["in"] for x in logs if x.get("in", {}).get("method") == "initialize")
        self.assertEqual(init_req["params"]["clientCapabilities"], {
            "fs": {"readTextFile": False, "writeTextFile": False},
            "terminal": False,
        })
        new_req = next(x["in"] for x in logs if x.get("in", {}).get("method") == "session/new")
        self.assertEqual(new_req["params"]["mcpServers"], [])
        self.assertTrue(os.path.isabs(new_req["params"]["cwd"]))

    def test_noisy_stdout_ignored(self):
        res, _ = self._run_with_env("noisy_stdout")
        self.assertEqual(res["status"], "ok")
        self.assertIn("Echo: review this plan", res["answer"])

    def test_legacy_modes_and_models(self):
        res, _ = self._run_with_env("legacy_modes", model="gpt-6-astra")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["mode"], "read-only")
        self.assertEqual(res["model"], "gpt-6-astra")
        self.assertIn("[read-only|gpt-6-astra]", res["answer"])

    def test_permission_denial_and_unsupported_method(self):
        res, logs = self._run_with_env("permission_and_unsupported")
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["permission_denied"])
        self.assertEqual(res["denied_permissions"], 1)
        self.assertEqual(res["answer"], "denied=reject_once fs_err=-32601")
        self.assertTrue(any("perm_resp" in x for x in logs))
        self.assertTrue(any("fs_resp" in x for x in logs))

    def test_timeout_sends_cancel_and_keeps_partial(self):
        res, logs = self._run_with_env("timeout_partial", timeout=1)
        self.assertEqual(res["status"], "timeout")
        self.assertEqual(res["transport"], "acp")
        self.assertEqual(res["stage"], "session/prompt")
        self.assertEqual(res["partial_answer"], "partial progress...")
        self.assertIn("diagnostic stderr line", res.get("stderr", ""))
        self.assertTrue(any(x.get("after_timeout", {}).get("method") == "session/cancel" for x in logs))

    def test_max_tokens_marks_incomplete(self):
        res, _ = self._run_with_env("max_tokens")
        self.assertEqual(res["status"], "incomplete")
        self.assertEqual(res["stop_reason"], "max_tokens")
        self.assertEqual(res["answer"], "truncated answer")

    def test_auth_error_surfaces_auth_methods(self):
        res, _ = self._run_with_env("auth_error")
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["stage"], "session/new")
        self.assertIn("Authentication required", res["error"])
        self.assertIn("chatgpt", res["error"])

    def test_explicit_model_rejected_when_unsupported(self):
        res, _ = self._run_with_env("no_model_config", model="gpt-6-astra")
        self.assertEqual(res["status"], "error")
        self.assertIn("cannot honor --codex-model", res["error"])

    def test_explicit_acp_unavailable_does_not_fallback(self):
        res = bridge.consult(
            "codex",
            "hello",
            5,
            codex_transport="acp",
            codex_acp_cmd="/nonexistent/codex-acp-binary",
        )
        self.assertEqual(res["status"], "unavailable")
        self.assertEqual(res["transport"], "acp")
        self.assertIn("not found", res["error"])

    def test_desktop_minimal_path_fallback_and_doctor(self):
        minimal_env = {"PATH": "/usr/bin:/bin"}
        augmented = acp_client.build_runtime_env(minimal_env)
        for d in acp_client.desktop_fallback_bin_dirs():
            self.assertIn(d, augmented["PATH"].split(os.pathsep))

        proc = subprocess.run(
            [sys.executable, str(BRIDGE_PY), "doctor", "--codex-acp-cmd", self.cmd],
            capture_output=True, text=True, check=True,
            env={**os.environ, "PATH": "/usr/bin:/bin"},
        )
        doc = json.loads(proc.stdout)
        self.assertIn("codex-acp", doc["agents"])
        self.assertIn("antigravity", doc["agents"])
        self.assertIn("antigravity-acp", doc["agents"])
        self.assertEqual(len(doc["permitted_worktree_roots"]), 2)
        self.assertTrue(any(".codex/worktrees" in p for p in doc["permitted_worktree_roots"]))
        self.assertTrue(any(".gemini/antigravity/worktrees" in p for p in doc["permitted_worktree_roots"]))

    def test_cli_timeout_preserves_partial_and_stderr(self):
        hang_py = self.tmp / "hang_cli.py"
        hang_py.write_text(
            "import sys, time\n"
            "sys.stdout.write('partial cli out\\n'); sys.stdout.flush()\n"
            "sys.stderr.write('cli err detail\\n'); sys.stderr.flush()\n"
            "time.sleep(5)\n",
            encoding="utf-8",
        )
        res = bridge._run_cli("test-cli", [sys.executable, str(hang_py)], "hi", timeout=1)
        self.assertEqual(res["status"], "timeout")
        self.assertIn("partial cli out", res.get("partial_answer", ""))
        self.assertIn("cli err detail", res.get("stderr", ""))
        self.assertIsInstance(res["duration_ms"], int)

    def test_bridge_cli_list_and_consult_acp(self):
        brief = self.tmp / "brief.md"
        brief.write_text("check architecture", encoding="utf-8")
        env = os.environ.copy()
        env["MOCK_ACP_SCENARIO"] = "happy"

        list_proc = subprocess.run(
            [sys.executable, str(BRIDGE_PY), "list", "--codex-acp-cmd", self.cmd],
            capture_output=True, text=True, check=True, env=env,
        )
        listed = json.loads(list_proc.stdout)
        self.assertEqual(listed["codex_default_transport"], "acp")
        self.assertIn("mock_acp.py", listed["codex_acp"])
        for preset in ("codex-acp", "antigravity", "antigravity-acp", "gemini-acp", "opencode-acp", "hermes-acp", "dsh-acp", "acp", "deepseek"):
            self.assertIn(preset, listed)

        consult_proc = subprocess.run(
            [
                sys.executable, str(BRIDGE_PY), "consult",
                "--agents", "codex",
                "--codex-transport", "acp",
                "--codex-acp-cmd", self.cmd,
                "--codex-model", "gpt-6-astra",
                "--brief", str(brief),
                "--timeout", "10",
            ],
            capture_output=True, text=True, check=True, env=env,
        )
        out = json.loads(consult_proc.stdout)
        self.assertEqual(len(out["results"]), 1)
        item = out["results"][0]
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["transport"], "acp")
        self.assertEqual(item["model"], "gpt-6-astra")
        self.assertEqual(item["mode"], "read-only")
        self.assertIn("Echo: check architecture", item["answer"])

    def test_custom_acp_member_cli(self):
        brief = self.tmp / "brief.md"
        brief.write_text("custom acp test", encoding="utf-8")
        env = os.environ.copy()
        env["MOCK_ACP_SCENARIO"] = "happy"

        proc = subprocess.run(
            [
                sys.executable, str(BRIDGE_PY), "consult",
                "--agents", "acp",
                "--acp-command-json", json.dumps([sys.executable, str(self.server_py)]),
                "--acp-model", "gpt-6-astra",
                "--acp-cwd", str(self.tmp),
                "--brief", str(brief),
                "--timeout", "10",
            ],
            capture_output=True, text=True, check=True, env=env,
        )
        item = json.loads(proc.stdout)["results"][0]
        self.assertEqual(item["agent"], "acp")
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["model"], "gpt-6-astra")
        self.assertEqual(item["mode"], "read-only")
        self.assertIn("Echo: custom acp test", item["answer"])

    def test_deepseek_timeout_forwarded(self):
        captured = {}

        def fake_run_cli(name, command, brief, timeout, *, cwd=None):
            captured["command"] = command
            captured["timeout"] = timeout
            return {"agent": name, "status": "ok", "answer": "ok"}

        with mock.patch.object(bridge, "_run_cli", side_effect=fake_run_cli):
            res = bridge.consult("deepseek", "hello", 420, model="deepseek-v4-pro", thinking="disabled")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(captured["timeout"], 420)
        self.assertEqual(captured["command"][-4:], ["_deepseek", "deepseek-v4-pro", "disabled", "420"])


class TestWorktreeDelegation(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name).resolve()
        self.server_py = self.tmp / "mock_acp.py"
        self.server_py.write_text(MOCK_ACP_SERVER, encoding="utf-8")

        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self._git(self.repo, "init")
        self._git(self.repo, "config", "user.email", "test@example.com")
        self._git(self.repo, "config", "user.name", "Test User")
        (self.repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
        (self.repo / "a.txt").write_text("initial\n", encoding="utf-8")
        (self.repo / "other.txt").write_text("keep\n", encoding="utf-8")
        self._git(self.repo, "add", ".")
        self._git(self.repo, "commit", "-m", "init")

        self.wt_root = self.tmp / "worktrees"
        self.wt = self.wt_root / "task1" / "repo"
        self.wt.parent.mkdir(parents=True)
        self._git(self.repo, "worktree", "add", "--detach", str(self.wt), "HEAD")

        self.brief = self.tmp / "work_brief.md"
        self.brief.write_text("update a.txt and create sub/new.txt", encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=True, capture_output=True, text=True, encoding="utf-8",
        ).stdout

    def _make_args(self, **overrides):
        ns = mock.MagicMock()
        ns.agent = overrides.get("agent", "codex-acp")
        ns.repo = self.repo
        ns.worktree = self.wt
        ns.worktree_root = self.wt_root
        ns.brief = self.brief
        ns.allow = overrides.get("allow", ["a.txt", "sub/new.txt"])
        ns.source_changes_independent = overrides.get("source_changes_independent", False)
        ns.codex_acp_cmd = overrides.get("codex_acp_cmd", f"{sys.executable} {self.server_py}")
        ns.acp_model = overrides.get("acp_model", None)
        ns.thread = overrides.get("thread", None)
        ns.verify = overrides.get("verify", None)
        ns.timeout = overrides.get("timeout", 10)
        return ns

    def test_work_bounded_fs_and_permissions_with_codex_acp(self):
        log_file = self.tmp / "work.log"
        env_patch = {"MOCK_ACP_SCENARIO": "work_bounded", "MOCK_ACP_LOG": str(log_file)}
        with mock.patch.dict(os.environ, env_patch):
            res = bridge.run_work(self._make_args(agent="codex-acp"), "please edit")

        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["agent"], "codex-acp")
        self.assertTrue(res["review_required"])
        self.assertFalse(res["head_changed"])
        self.assertEqual(res["outside_allowed"], [])
        self.assertEqual(res["ignored_created"], [])
        self.assertEqual(res["changed_files"], ["a.txt", "sub/new.txt"])
        self.assertIn("mode=agent", res["answer"])
        self.assertTrue(res["permission_denied"])
        self.assertEqual(res["denied_permissions"], 3)

        self.assertEqual((self.wt / "a.txt").read_text(encoding="utf-8"), "updated\n")
        self.assertEqual((self.wt / "sub" / "new.txt").read_text(encoding="utf-8"), "nested\n")
        self.assertEqual((self.wt / "other.txt").read_text(encoding="utf-8"), "keep\n")

        logs = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(next(x["r1"] for x in logs if "r1" in x)["result"]["content"], "initial\n")
        self.assertEqual(next(x["r2"] for x in logs if "r2" in x)["error"]["code"], -32600)
        self.assertEqual(next(x["p_ok"] for x in logs if "p_ok" in x)["result"]["outcome"]["optionId"], "allow_once")
        self.assertEqual(next(x["p_bad"] for x in logs if "p_bad" in x)["result"]["outcome"]["optionId"], "reject_once")
        self.assertEqual(next(x["w_bad"] for x in logs if "w_bad" in x)["error"]["code"], -32600)

    def test_work_blocks_symlink_write_escape(self):
        log_file = self.tmp / "sym.log"
        env_patch = {"MOCK_ACP_SCENARIO": "work_symlink_attack", "MOCK_ACP_LOG": str(log_file)}
        with mock.patch.dict(os.environ, env_patch):
            res = bridge.run_work(self._make_args(agent="codex-acp", allow=["a.txt"]), "try write")
        self.assertTrue(res["permission_denied"])
        outside = self.wt.parent / "outside_secret.txt"
        self.assertEqual(outside.read_text(encoding="utf-8"), "secret\n")
        self.assertIn("sym_err=-32600", res["answer"])

    def test_work_detects_newly_created_ignored_files(self):
        with mock.patch.dict(os.environ, {"MOCK_ACP_SCENARIO": "work_ignored_artifact"}):
            with mock.patch.dict(bridge.ACP_COMMANDS, {"antigravity-acp": [sys.executable, str(self.server_py)]}):
                res = bridge.run_work(self._make_args(agent="antigravity-acp", allow=["a.txt"]), "edit a")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["agent"], "antigravity-acp")
        self.assertEqual(res["ignored_created"], ["secret.log"])

    def test_work_blocks_dirty_source_unless_explicit(self):
        (self.repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
        res = bridge.run_work(self._make_args(), "please edit")
        self.assertEqual(res["status"], "error")
        self.assertIn("source workspace is dirty", res["error"])

        with mock.patch.dict(os.environ, {"MOCK_ACP_SCENARIO": "work_bounded"}):
            res_ok = bridge.run_work(self._make_args(source_changes_independent=True), "please edit")
        self.assertEqual(res_ok["status"], "ok")
        self.assertTrue(res_ok["source_dirty"])

    def test_work_scope_violation_preserves_original_timeout_status(self):
        with mock.patch.dict(os.environ, {"MOCK_ACP_SCENARIO": "work_escape_and_timeout"}):
            res = bridge.run_work(self._make_args(timeout=1), "please edit")

        self.assertEqual(res["status"], "scope_violation")
        self.assertEqual(res["original_status"], "timeout")
        self.assertEqual(res["outside_allowed"], ["unauthorized.txt"])
        self.assertTrue(res["review_required"])


class TestP1RolesFilesAndAgentsConfig(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name).resolve()
        self.server_py = self.tmp / "mock_acp.py"
        self.server_py.write_text(MOCK_ACP_SERVER, encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_role_preset_and_explicit_files_attach(self):
        ref = self.tmp / "spec.txt"
        ref.write_text("SPEC_LINE_1\n", encoding="utf-8")
        brief = self.tmp / "brief.md"
        brief.write_text("review design", encoding="utf-8")

        env = os.environ.copy()
        env["MOCK_ACP_SCENARIO"] = "happy"
        proc = subprocess.run(
            [
                sys.executable, str(BRIDGE_PY), "consult",
                "--agents", "acp",
                "--acp-command-json", json.dumps([sys.executable, str(self.server_py)]),
                "--role", "adversarial",
                "--files", "spec.txt",
                "--cwd", str(self.tmp),
                "--brief", str(brief),
                "--timeout", "10",
            ],
            capture_output=True, text=True, check=True, env=env,
        )
        out = json.loads(proc.stdout)
        self.assertEqual(out["role"], "adversarial")
        self.assertEqual(out["attached_files"], ["spec.txt"])
        answer = out["results"][0]["answer"]
        self.assertIn("对抗式挑战审查者", answer)
        self.assertIn("SPEC_LINE_1", answer)

    def test_attach_rejects_git_path_and_directory(self):
        git_dir = self.tmp / ".git"
        git_dir.mkdir()
        (git_dir / "config").write_text("[core]\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            bridge.bridge_ext.load_attached_files([".git/config"], base_dir=str(self.tmp))
        with self.assertRaises(ValueError):
            bridge.bridge_ext.load_attached_files([str(self.tmp)], base_dir=str(self.tmp))

    def test_declarative_agents_json_custom_acp_and_scrub_env(self):
        echo_cli = self.tmp / "echo_env.py"
        echo_cli.write_text(
            "import os, sys\n"
            "data = sys.stdin.read().strip()\n"
            "print(f'SECRET={os.environ.get(\"MY_SECRET\", \"NONE\")} CUSTOM={os.environ.get(\"CUSTOM_TAG\", \"\")} MSG={data}')\n",
            encoding="utf-8",
        )
        agents_cfg = self.tmp / "agents.json"
        agents_cfg.write_text(
            json.dumps({
                "my-acp": {
                    "type": "acp",
                    "command": [sys.executable, str(self.server_py)],
                    "work_enabled": True,
                    "default_model": "gpt-6-astra",
                },
                "my-cli": {
                    "type": "cli",
                    "command": [sys.executable, str(echo_cli)],
                    "env": {"CUSTOM_TAG": "ok"},
                    "scrub_env": ["MY_SECRET"],
                },
            }),
            encoding="utf-8",
        )
        brief = self.tmp / "brief.md"
        brief.write_text("hello declarative", encoding="utf-8")
        env = os.environ.copy()
        env["UT_AGENT_BRIDGE_AGENTS_CONFIG"] = str(agents_cfg)
        env["MOCK_ACP_SCENARIO"] = "happy"
        env["MY_SECRET"] = "top-secret-value"

        doc_proc = subprocess.run(
            [sys.executable, str(BRIDGE_PY), "doctor"],
            capture_output=True, text=True, check=True, env=env,
        )
        doc = json.loads(doc_proc.stdout)
        self.assertIn("my-acp", doc["custom_agents"])
        self.assertIn("my-acp", doc["work_agents_ready"])

        proc = subprocess.run(
            [
                sys.executable, str(BRIDGE_PY), "consult",
                "--agents", "my-acp,my-cli",
                "--brief", str(brief),
                "--timeout", "10",
            ],
            capture_output=True, text=True, check=True, env=env,
        )
        results = {r["agent"]: r for r in json.loads(proc.stdout)["results"]}
        self.assertEqual(results["my-acp"]["status"], "ok")
        self.assertEqual(results["my-acp"]["model"], "gpt-6-astra")
        self.assertEqual(results["my-cli"]["status"], "ok")
        self.assertIn("SECRET=NONE", results["my-cli"]["answer"])
        self.assertIn("CUSTOM=ok", results["my-cli"]["answer"])


class TestP2ThreadContinuity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name).resolve()
        self.server_py = self.tmp / "mock_acp.py"
        self.server_py.write_text(MOCK_ACP_SERVER, encoding="utf-8")
        self.data_dir = self.tmp / "data"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_consult_thread_continuity_and_cli_management(self):
        b1 = self.tmp / "b1.md"
        b1.write_text("decide caching strategy: redis vs sqlite", encoding="utf-8")
        b2 = self.tmp / "b2.md"
        b2.write_text("now refine ttl and invalidation", encoding="utf-8")

        env = os.environ.copy()
        env["MOCK_ACP_SCENARIO"] = "happy"
        env["UT_AGENT_BRIDGE_DATA_DIR"] = str(self.data_dir)
        acp_json = json.dumps([sys.executable, str(self.server_py)])

        p1 = subprocess.run(
            [sys.executable, str(BRIDGE_PY), "consult", "--agents", "acp", "--acp-command-json", acp_json,
             "--role", "planner", "--thread", "cache-design", "--brief", str(b1), "--timeout", "10"],
            capture_output=True, text=True, check=True, env=env,
        )
        out1 = json.loads(p1.stdout)
        self.assertEqual(out1["thread_id"], "cache-design")

        p2 = subprocess.run(
            [sys.executable, str(BRIDGE_PY), "consult", "--agents", "acp", "--acp-command-json", acp_json,
             "--thread", "cache-design", "--brief", str(b2), "--timeout", "10"],
            capture_output=True, text=True, check=True, env=env,
        )
        out2 = json.loads(p2.stdout)
        ans2 = out2["results"][0]["answer"]
        self.assertIn("cache-design", ans2)
        self.assertIn("redis vs sqlite", ans2)
        self.assertIn("refine ttl", ans2)

        # CLI threads list / show / delete
        listed = json.loads(subprocess.run(
            [sys.executable, str(BRIDGE_PY), "threads", "list"],
            capture_output=True, text=True, check=True, env=env,
        ).stdout)["threads"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["turn_count"], 2)

        shown = json.loads(subprocess.run(
            [sys.executable, str(BRIDGE_PY), "threads", "show", "--thread", "cache-design"],
            capture_output=True, text=True, check=True, env=env,
        ).stdout)
        self.assertEqual(len(shown["turns"]), 2)

        deleted = json.loads(subprocess.run(
            [sys.executable, str(BRIDGE_PY), "threads", "delete", "--thread", "cache-design"],
            capture_output=True, text=True, check=True, env=env,
        ).stdout)
        self.assertTrue(deleted["deleted"])

    def test_invalid_thread_id_rejected(self):
        with self.assertRaises(ValueError):
            bridge.bridge_ext.validate_thread_id("../escape")
        with self.assertRaises(ValueError):
            bridge.bridge_ext.validate_thread_id("bad/slash")


class TestP3BackgroundJobsAndVerify(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name).resolve()
        self.server_py = self.tmp / "mock_acp.py"
        self.server_py.write_text(MOCK_ACP_SERVER, encoding="utf-8")
        self.data_dir = self.tmp / "data"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_background_consult_lifecycle_and_cancel(self):
        brief = self.tmp / "bg_brief.md"
        brief.write_text("background hello", encoding="utf-8")
        env = os.environ.copy()
        env["UT_AGENT_BRIDGE_DATA_DIR"] = str(self.data_dir)
        env["MOCK_ACP_SCENARIO"] = "happy"
        acp_json = json.dumps([sys.executable, str(self.server_py)])

        start_proc = subprocess.run(
            [sys.executable, str(BRIDGE_PY), "consult", "--agents", "acp",
             "--acp-command-json", acp_json, "--brief", str(brief), "--background", "--timeout", "15"],
            capture_output=True, text=True, check=True, env=env,
        )
        meta = json.loads(start_proc.stdout)
        job_id = meta["job_id"]
        self.assertEqual(meta["kind"], "consult")

        # Poll until completed (should finish well under 3s)
        final = None
        for _ in range(40):
            res_proc = subprocess.run(
                [sys.executable, str(BRIDGE_PY), "jobs", "result", "--job", job_id],
                capture_output=True, text=True, check=True, env=env,
            )
            doc = json.loads(res_proc.stdout)
            if doc.get("ready"):
                final = doc
                break
            import time as _t
            _t.sleep(0.1)
        self.assertIsNotNone(final)
        self.assertEqual(final["status"], "completed")
        self.assertIn("Echo: background hello", final["result"]["results"][0]["answer"])

        # Now start a hanging job and cancel it
        env_hang = dict(env, MOCK_ACP_SCENARIO="timeout_partial")
        hang_meta = json.loads(subprocess.run(
            [sys.executable, str(BRIDGE_PY), "consult", "--agents", "acp",
             "--acp-command-json", acp_json, "--brief", str(brief), "--background", "--timeout", "30"],
            capture_output=True, text=True, check=True, env=env_hang,
        ).stdout)
        cancel_out = json.loads(subprocess.run(
            [sys.executable, str(BRIDGE_PY), "jobs", "cancel", "--job", hang_meta["job_id"]],
            capture_output=True, text=True, check=True, env=env_hang,
        ).stdout)
        self.assertTrue(cancel_out["cancelled"])
        self.assertEqual(cancel_out["status"], "cancelled")

    def test_work_verify_hook_pass_and_fail_and_diff_stat(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        def _g(cwd, *a):
            subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True)
        _g(repo, "init")
        _g(repo, "config", "user.email", "t@example.com")
        _g(repo, "config", "user.name", "T")
        (repo / "a.txt").write_text("initial\n", encoding="utf-8")
        _g(repo, "add", ".")
        _g(repo, "commit", "-m", "init")

        wt_root = self.tmp / "wt_root"
        wt1 = wt_root / "t1" / "repo"
        wt1.parent.mkdir(parents=True)
        _g(repo, "worktree", "add", "--detach", str(wt1), "HEAD")

        with mock.patch.dict(os.environ, {"MOCK_ACP_SCENARIO": "work_bounded"}):
            res_ok, ok = bridge.execute_work_request({
                "agent": "codex-acp",
                "repo": str(repo),
                "worktree": str(wt1),
                "worktree_root": str(wt_root),
                "brief": "update a.txt",
                "allow": ["a.txt", "sub/new.txt"],
                "codex_acp_cmd": f"{sys.executable} {self.server_py}",
                "verify": f"{sys.executable} -c \"assert open('a.txt').read().strip() == 'updated'; print('VERIFY_OK')\"",
                "timeout": 15,
            })
        self.assertTrue(ok)
        self.assertEqual(res_ok["status"], "ok")
        self.assertTrue(res_ok["verification"]["passed"])
        self.assertIn("VERIFY_OK", res_ok["verification"]["stdout"])
        self.assertIn("a.txt", res_ok["diff_stat"])

        wt2 = wt_root / "t2" / "repo"
        wt2.parent.mkdir(parents=True)
        _g(repo, "worktree", "add", "--detach", str(wt2), "HEAD")
        with mock.patch.dict(os.environ, {"MOCK_ACP_SCENARIO": "work_bounded"}):
            res_fail, ok_fail = bridge.execute_work_request({
                "agent": "codex-acp",
                "repo": str(repo),
                "worktree": str(wt2),
                "worktree_root": str(wt_root),
                "brief": "update a.txt",
                "allow": ["a.txt", "sub/new.txt"],
                "codex_acp_cmd": f"{sys.executable} {self.server_py}",
                "verify": f"{sys.executable} -c \"import sys; sys.stderr.write('ASSERT_FAIL'); sys.exit(2)\"",
                "timeout": 15,
            })
        self.assertFalse(ok_fail)
        self.assertEqual(res_fail["status"], "verification_failed")
        self.assertFalse(res_fail["verification"]["passed"])
        self.assertEqual(res_fail["verification"]["exit_code"], 2)


class TestP4MCPServer(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name).resolve()
        self.server_py = self.tmp / "mock_acp.py"
        self.server_py.write_text(MOCK_ACP_SERVER, encoding="utf-8")
        self.data_dir = self.tmp / "data"
        self.mcp_py = SCRIPTS_DIR / "mcp_server.py"

    def tearDown(self):
        self.tmpdir.cleanup()

    def _rpc_session(self, requests: list[dict], extra_env: dict[str, str] | None = None) -> list[dict]:
        env = os.environ.copy()
        env["UT_AGENT_BRIDGE_DATA_DIR"] = str(self.data_dir)
        env["MOCK_ACP_SCENARIO"] = "happy"
        if extra_env:
            env.update(extra_env)
        proc = subprocess.Popen(
            [sys.executable, str(self.mcp_py)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
        wire = "".join(json.dumps(r) + "\n" for r in requests)
        out, err = proc.communicate(wire, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"mcp_server stderr: {err}")
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    def test_mcp_initialize_list_doctor_consult_and_thread(self):
        responses = self._rpc_session([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "bridge_doctor", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                "name": "bridge_consult",
                "arguments": {
                    "agents": ["acp"],
                    "acp_command": [sys.executable, str(self.server_py)],
                    "brief": "evaluate mcp architecture",
                    "role": "reviewer",
                    "thread_id": "mcp-thread-1",
                    "timeout": 10,
                },
            }},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {
                "name": "bridge_thread_show",
                "arguments": {"thread_id": "mcp-thread-1"},
            }},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
                "name": "bridge_consult",
                "arguments": {"agents": ["nonexistent-agent"], "brief": "bad"},
            }},
        ])

        by_id = {r["id"]: r for r in responses}
        # Notification produced no response
        self.assertEqual(len(responses), 7)
        self.assertEqual(by_id[1]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(by_id[2]["result"], {})

        tool_names = {t["name"] for t in by_id[3]["result"]["tools"]}
        self.assertTrue({"bridge_doctor", "bridge_list", "bridge_consult", "bridge_work", "bridge_job_status", "bridge_thread_show"}.issubset(tool_names))

        doc_payload = json.loads(by_id[4]["result"]["content"][0]["text"])
        self.assertFalse(by_id[4]["result"]["isError"])
        self.assertIn("work_agents_ready", doc_payload)

        consult_payload = json.loads(by_id[5]["result"]["content"][0]["text"])
        self.assertFalse(by_id[5]["result"]["isError"])
        self.assertEqual(consult_payload["thread_id"], "mcp-thread-1")
        self.assertIn("代码与方案审查专家", consult_payload["results"][0]["answer"])

        thread_payload = json.loads(by_id[6]["result"]["content"][0]["text"])
        self.assertFalse(by_id[6]["result"]["isError"])
        self.assertEqual(len(thread_payload["turns"]), 1)

        # Validation error returns isError=True cleanly
        self.assertTrue(by_id[7]["result"]["isError"])

    def test_mcp_config_subcommand(self):
        out = json.loads(subprocess.run(
            [sys.executable, str(BRIDGE_PY), "mcp-config"],
            capture_output=True, text=True, check=True,
        ).stdout)
        self.assertIn("ut-agent-bridge", out["antigravity_mcp_json"]["mcpServers"])
        self.assertIn("[mcp_servers.ut_agent_bridge]", out["codex_config_toml"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
