# Copyright (c) 2026 Huitzo Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Huitzo-Source-Available
"""Behavioural tests for claude/hooks/huitzo_hooks.py (issue #27, shell-free
hooks) — a port of every case in the retired scripts/test_hooks.sh, run the
way Claude Code runs the module (exec form: argv event, JSON on stdin, exit
code + stdout/stderr as the contract), plus the new #27 guarantees: unknown/
empty/malformed stdin, missing git, the exit-2 discipline, and non-ASCII
content. The validate_env.py fixtures that test_hooks.sh carried (onFailure
and the wrong-teaching checks) live here too. No network; skips git/bash
cases where the platform lacks them."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "claude" / "hooks" / "huitzo_hooks.py"
VALIDATE = ROOT / "scripts" / "validate_env.py"
DOCS_MCP = ROOT / "claude" / "hooks" / "docs-mcp.sh"

HAS_GIT = shutil.which("git") is not None
needs_git = pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
needs_bash = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="docs-mcp.sh is a shell launcher (still bash; the hooks module is not)",
)

UNICODE = "Árbol Índice ñandú"
HUITZO_KEY = "sk-huitzo-" + "0123456789abcdef" * 4
JWT_EXAMPLE = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0.sig"

EVENTS = ["session-start", "secrets-scan", "post-edit", "pre-stop"]


def run_hook(event, stdin=b"", cwd=None, env_extra=None):
    """Run the hook module the way the launcher does: argv only, no shell."""
    env = os.environ.copy()
    env.pop("CLAUDE_PROJECT_DIR", None)
    if env_extra:
        env.update({k: v for k, v in env_extra.items() if v is not None})
        for k, v in env_extra.items():
            if v is None:
                env.pop(k, None)
    # "-X" and "utf8" as SEPARATE argv elements — CPython silently ignores a
    # single "-X utf8" element with an embedded space (the trap the launcher
    # documents in launcher_python.rs), which would leave Windows stderr on
    # the ANSI code page.
    cmd = [sys.executable, "-I", "-X", "utf8", str(MODULE)]
    if event is not None:
        cmd.append(event)
    cp = subprocess.run(cmd, input=stdin, cwd=str(cwd), env=env,
                        capture_output=True, timeout=60)
    return cp.returncode, \
        cp.stdout.decode("utf-8", "replace"), \
        cp.stderr.decode("utf-8", "replace")


@pytest.fixture()
def project(tmp_path):
    """A minimal Huitzo pack fixture (same shape as test_hooks.sh used)."""
    proj = tmp_path / "project"
    (proj / "src" / "demo" / "commands").mkdir(parents=True)
    (proj / "tests").mkdir()
    (proj / "docs" / "commands").mkdir(parents=True)
    (proj / "huitzo.yaml").write_text(
        "schema_version: 2\npack:\n  name: demo\n  namespace: demo\n"
        "  version: 0.0.0\n  description: \"demo\"\n", encoding="utf-8")
    header = '"""\nModule: hello\n\nImplements:\n    - docs/commands/hello.md\n"""\n'
    (proj / "src" / "demo" / "commands" / "hello.py").write_text(header, encoding="utf-8")
    (proj / "src" / "demo" / "commands" / "noheader.py").write_text(
        "def x():\n    return 1\n", encoding="utf-8")
    (proj / ".env.example").write_text("HUITZO_API_KEY=\n", encoding="utf-8")
    if HAS_GIT:
        subprocess.run(["git", "init", "-q", "."], cwd=str(proj), check=True, timeout=30)
        subprocess.run(["git", "add", "-A"], cwd=str(proj), check=True, timeout=30)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-qm", "init"], cwd=str(proj), check=True, timeout=30)
    return proj


def write_cmd(project, name, *body_lines):
    """A command file under src/demo/commands with a traceability header."""
    path = project / "src" / "demo" / "commands" / name
    path.write_text(
        '"""\nModule: m\n\nImplements:\n    - docs/commands/hello.md\n"""\n',
        encoding="utf-8")
    with path.open("a", encoding="utf-8") as fh:
        for line in body_lines:
            fh.write(line + "\n")
    return path


def secrets_json(project, file_path, content, tool="Write"):
    key = "content" if tool == "Write" else "new_string"
    payload = {"tool_name": tool, "tool_input": {"file_path": str(file_path), key: content}}
    return json.dumps(payload).encode("utf-8")


# ---------------------------------------------------------------------------
# secrets-scan (port of the secrets-scan.sh cases)
# ---------------------------------------------------------------------------

def test_secrets_blocks_huitzo_api_key(project):
    rc, _, err = run_hook("secrets-scan",
                          secrets_json(project, "src/demo/commands/hello.py", f'KEY = "{HUITZO_KEY}"'),
                          cwd=project)
    assert rc == 2
    assert "secrets-scan: blocked write to src/demo/commands/hello.py" in err
    assert "matched pattern: Huitzo API key (sk-huitzo-...)" in err
    assert 'await ctx.secrets.require("SOME_KEY")' in err


def test_secrets_blocks_pem_private_key(project):
    rc, _, err = run_hook("secrets-scan",
                          secrets_json(project, "x.py", "-----BEGIN RSA PRIVATE KEY-----\nabc"),
                          cwd=project)
    assert rc == 2
    assert "matched pattern: PEM private key block" in err


def test_secrets_allows_ordinary_code(project):
    rc, _, err = run_hook("secrets-scan",
                          secrets_json(project, "src/demo/commands/hello.py",
                                       'api_key = await ctx.secrets.require("OPENAI_API_KEY")', tool="Edit"),
                          cwd=project)
    assert rc == 0
    assert err == ""


def test_secrets_allows_env_example(project):
    rc, _, _ = run_hook("secrets-scan",
                        secrets_json(project, ".env.example", "AWS_KEY=AKIAIOSFODNN7EXAMPLE"),
                        cwd=project)
    assert rc == 0


def test_secrets_allows_jwt_example_in_markdown(project):
    rc, _, _ = run_hook("secrets-scan",
                        secrets_json(project, project / "docs" / "commands" / "x.md",
                                     f"Authorization: Bearer {JWT_EXAMPLE}"),
                        cwd=project)
    assert rc == 0


def test_secrets_still_blocks_real_key_in_markdown(project):
    rc, _, err = run_hook("secrets-scan",
                          secrets_json(project, project / "README.md", HUITZO_KEY),
                          cwd=project)
    assert rc == 2
    assert "Huitzo API key" in err


def test_secrets_allows_absolute_docs_secret_path(project):
    rc, _, _ = run_hook("secrets-scan",
                        secrets_json(project, project / "docs" / "secrets.md", HUITZO_KEY),
                        cwd=project)
    assert rc == 0


def test_secrets_warn_mode_reports_without_blocking(project):
    rc, _, err = run_hook("secrets-scan",
                          secrets_json(project, "x.py", "AKIAIOSFODNN7EXAMPLE1"),
                          cwd=project, env_extra={"HUITZO_SECRETS_SCAN": "warn"})
    assert rc == 0
    assert "AWS" in err
    assert "WARNING (not blocked, HUITZO_SECRETS_SCAN=warn)" in err


def test_secrets_off_mode_silent(project):
    rc, _, err = run_hook("secrets-scan",
                          secrets_json(project, "x.py", "AKIAIOSFODNN7EXAMPLE1"),
                          cwd=project, env_extra={"HUITZO_SECRETS_SCAN": "off"})
    assert rc == 0
    assert err == ""


# ---------------------------------------------------------------------------
# post-edit (port of the post-edit.sh cases)
# ---------------------------------------------------------------------------

def test_post_edit_warns_on_missing_traceability(project):
    rc, _, err = run_hook("post-edit",
                          secrets_json(project, project / "src" / "demo" / "commands" / "noheader.py", ""),
                          cwd=project)
    assert rc == 0
    assert "Implements" in err


def test_post_edit_silent_on_file_with_header(project):
    rc, _, err = run_hook("post-edit",
                          secrets_json(project, project / "src" / "demo" / "commands" / "hello.py", ""),
                          cwd=project)
    assert rc == 0
    assert "Implements" not in err


def test_post_edit_ignores_missing_file(project):
    rc, _, err = run_hook("post-edit",
                          secrets_json(project, project / "does-not-exist.py", ""),
                          cwd=project)
    assert rc == 0
    assert err == ""


def test_post_edit_model_host_with_ctx_http(project):
    path = write_cmd(project, "model_http.py",
                     "async def run(args, ctx):",
                     '    return await ctx.http.post("https://api.openai.com/v1/chat/completions", json={})')
    rc, _, err = run_hook("post-edit", secrets_json(project, path, ""), cwd=project)
    assert rc == 0
    assert "model-provider host" in err


def test_post_edit_ordinary_ctx_http_host(project):
    path = write_cmd(project, "data_http.py",
                     "async def run(args, ctx):",
                     '    return await ctx.http.get("https://api.example.com/v1/weather/today")')
    rc, _, err = run_hook("post-edit", secrets_json(project, path, ""), cwd=project)
    assert rc == 0
    assert "model-provider host" not in err


def test_post_edit_model_host_without_ctx_http(project):
    path = write_cmd(project, "model_llm.py",
                     "# api.openai.com is the provider; this pack reaches it through ctx.llm",
                     "async def run(args, ctx):",
                     '    return await ctx.llm.complete("hi", profile="default")')
    rc, _, err = run_hook("post-edit", secrets_json(project, path, ""), cwd=project)
    assert rc == 0
    assert "model-provider host" not in err


def test_post_edit_chained_execute_suggests_pipeline(project):
    path = write_cmd(project, "chain.py",
                     "async def run(args, ctx):",
                     '    a = await ctx.commands.execute("extract", {})',
                     '    return await ctx.commands.execute("assess", a)')
    rc, _, err = run_hook("post-edit", secrets_json(project, path, ""), cwd=project)
    assert rc == 0
    assert "belongs in a pipeline" in err


def test_post_edit_single_execute_no_nudge(project):
    path = write_cmd(project, "single.py",
                     "async def run(args, ctx):",
                     '    # ctx.commands.execute("old", {}) used to be here',
                     '    return await ctx.commands.execute("lookup", {})')
    rc, _, err = run_hook("post-edit", secrets_json(project, path, ""), cwd=project)
    assert rc == 0
    assert "belongs in a pipeline" not in err


def test_post_edit_two_commands_one_execute_each(project):
    path = write_cmd(project, "two_commands.py",
                     "async def first(args, ctx):",
                     '    return await ctx.commands.execute("lookup-a", {})',
                     "",
                     "async def second(args, ctx):",
                     '    return await ctx.commands.execute("lookup-b", {})')
    rc, _, err = run_hook("post-edit", secrets_json(project, path, ""), cwd=project)
    assert rc == 0
    assert "belongs in a pipeline" not in err


def test_post_edit_docstring_and_comment_mentions(project):
    path = write_cmd(project, "documented.py",
                     "async def run(args, ctx):",
                     '    """Look up the rate.',
                     "",
                     '    Replaces the old ctx.commands.execute("extract") then ctx.commands.execute("assess") flow.',
                     '    """',
                     '    rate = await ctx.commands.execute("lookup", {})  # not a second ctx.commands.execute call',
                     "    return rate")
    rc, _, err = run_hook("post-edit", secrets_json(project, path, ""), cwd=project)
    assert rc == 0
    assert "belongs in a pipeline" not in err


def test_post_edit_counts_per_function(project):
    path = write_cmd(project, "second_chain.py",
                     "async def lookup(args, ctx):",
                     '    return await ctx.commands.execute("lookup", {})',
                     "",
                     "async def run(args, ctx):",
                     '    a = await ctx.commands.execute("extract", {})',
                     '    return await ctx.commands.execute("assess", a)')
    rc, _, err = run_hook("post-edit", secrets_json(project, path, ""), cwd=project)
    assert rc == 0
    assert "has 2 ctx.commands.execute calls in one function" in err


# ---------------------------------------------------------------------------
# pre-stop (port of the pre-stop.sh cases)
# ---------------------------------------------------------------------------

@needs_git
def test_pre_stop_never_blocks_and_lists_unheadered_file(project):
    (project / "src" / "demo" / "commands" / "changed.py").write_text(
        "def y():\n    return 2\n", encoding="utf-8")
    rc, out, err = run_hook("pre-stop", b'{"hook_event_name":"Stop"}', cwd=project)
    assert rc == 0
    assert "changed.py" in err
    assert "pre-stop: before opening a PR, run: huitzo pack validate --strict" in err


def test_pre_stop_silent_outside_git(tmp_path):
    outside = tmp_path / "nogit"
    outside.mkdir()
    (outside / "huitzo.yaml").write_text("pack:\n  namespace: x\n", encoding="utf-8")
    rc, out, err = run_hook("pre-stop", b'{"hook_event_name":"Stop"}', cwd=outside)
    assert rc == 0
    assert (out + err) == ""


# ---------------------------------------------------------------------------
# session-start (port of the session-start.sh cases)
# ---------------------------------------------------------------------------

def test_session_start_prints_context(project):
    rc, out, _ = run_hook("session-start", b'{"hook_event_name":"SessionStart"}', cwd=project)
    assert rc == 0
    assert "Huitzo project detected — kind: pack" in out
    assert "Namespace(s): demo" in out


def test_session_start_silent_outside_project(tmp_path):
    bare = tmp_path / "bare"
    bare.mkdir()
    rc, out, err = run_hook("session-start", b"{}", cwd=bare)
    assert rc == 0
    assert (out + err) == ""


def test_session_start_output_is_short(project):
    rc, out, _ = run_hook("session-start", b"{}", cwd=project)
    assert rc == 0
    assert len(out.splitlines()) <= 15


# ---------------------------------------------------------------------------
# docs-mcp.sh (kept launcher; port of its cases)
# ---------------------------------------------------------------------------

@needs_bash
def test_docs_mcp_exits_1_outside_project(tmp_path):
    outside = tmp_path / "notproject"
    outside.mkdir()
    cp = subprocess.run(["bash", str(DOCS_MCP)], cwd=str(outside),
                        capture_output=True, text=True, timeout=10)
    assert cp.returncode == 1
    assert "project marker" in cp.stderr


@needs_bash
def test_docs_mcp_print_config_resolves_from_cwd(project):
    cp = subprocess.run(["bash", str(DOCS_MCP), "--print-config"], cwd=str(project),
                        env={**os.environ, "DOCS_ROOT": "${CLAUDE_PROJECT_DIR}/docs"},
                        capture_output=True, text=True, timeout=10)
    assert cp.returncode == 0
    assert f"{project}/docs" in cp.stdout


@needs_bash
def test_docs_mcp_exits_1_when_docs_missing(project):
    shutil.rmtree(project / "docs")
    cp = subprocess.run(["bash", str(DOCS_MCP)], cwd=str(project),
                        capture_output=True, text=True, timeout=10)
    assert cp.returncode == 1
    assert "docs/ not found" in cp.stderr


# ---------------------------------------------------------------------------
# #27 robustness: every event tolerates bad input and a missing git
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("event", EVENTS)
def test_malformed_stdin_is_a_silent_allow(event, project):
    rc, _, _ = run_hook(event, b'{"tool_input": {"file_path": ', cwd=project)
    assert rc == 0


@pytest.mark.parametrize("event", EVENTS)
def test_empty_stdin_is_a_silent_allow(event, project):
    rc, _, _ = run_hook(event, b"", cwd=project)
    assert rc == 0


@pytest.mark.parametrize("event", ["bogus", "secretsscan", "SESSION-START", ""])
def test_unknown_event_exits_0(event, project):
    rc, _, _ = run_hook(event, secrets_json(project, "x.py", "AKIAIOSFODNN7EXAMPLE1"), cwd=project)
    assert rc == 0


def test_missing_event_arg_exits_0(project):
    rc, _, _ = run_hook(None, b"{}", cwd=project)
    assert rc == 0


@pytest.mark.parametrize("event", EVENTS)
def test_missing_git_is_a_silent_skip(event, project, tmp_path):
    no_git = tmp_path / "emptybin"
    no_git.mkdir()
    rc, _, _ = run_hook(event, b"{}", cwd=project, env_extra={"PATH": str(no_git)})
    assert rc == 0


# ---------------------------------------------------------------------------
# #27 exit discipline: only a secrets-scan match may exit 2
# ---------------------------------------------------------------------------

def _load_module():
    """Load the hook module in-process for fault injection without writing
    any bytecode (a __pycache__ under claude/hooks/ would break the profiles
    coverage check)."""
    code = compile(MODULE.read_text(encoding="utf-8"), str(MODULE), "exec")
    mod = types.ModuleType("huitzo_hooks_under_test")
    exec(code, mod.__dict__)
    return mod


@pytest.mark.parametrize("event", EVENTS)
def test_fault_injection_exits_1_not_2(event, monkeypatch):
    """Any unexpected internal error must exit 1 (never 2, never block)."""
    mod = _load_module()

    def boom(*_args, **_kwargs):
        raise RuntimeError("injected fault")

    monkeypatch.setattr(mod, "_project_root", boom)
    monkeypatch.setattr(mod, "_read_hook_json", boom)
    assert mod.main(["huitzo_hooks.py", event]) == 1


def test_only_one_return_two_in_the_module():
    src = MODULE.read_text(encoding="utf-8")
    assert len(re.findall(r"\breturn 2\b", src)) == 1
    assert re.search(r"def _secrets_scan.*\breturn 2\b", src, re.S), \
        "the single `return 2` must live inside _secrets_scan"
    assert "sys.exit(2)" not in src
    assert "shell=True" not in src


def test_secrets_match_path_actually_returns_2(monkeypatch, capsys):
    """In-process counterpart: the exit-2 path is reached, not just present."""
    mod = _load_module()
    monkeypatch.setattr(mod, "_project_root", lambda: Path("."))
    monkeypatch.setattr(mod, "_read_hook_json", lambda: {
        "tool_input": {"file_path": "x.py", "content": "AKIAIOSFODNN7EXAMPLE1"}})
    monkeypatch.delenv("HUITZO_SECRETS_SCAN", raising=False)
    assert mod.main(["huitzo_hooks.py", "secrets-scan"]) == 2


# ---------------------------------------------------------------------------
# non-ASCII content (Spanish text must survive stdin, files and messages)
# ---------------------------------------------------------------------------

def test_secrets_non_ascii_clean_content(project):
    rc, _, err = run_hook("secrets-scan",
                          secrets_json(project, "src/demo/commands/hello.py", f"# {UNICODE}"),
                          cwd=project)
    assert rc == 0
    assert err == ""


def test_secrets_block_message_keeps_non_ascii_path(project):
    rc, _, err = run_hook("secrets-scan",
                          secrets_json(project, "docs/árbol-ñandú.py", HUITZO_KEY),
                          cwd=project)
    assert rc == 2
    assert "árbol-ñandú" in err


def test_post_edit_non_ascii_file_and_body(project):
    path = project / "src" / "demo" / "commands" / "árbol.py"
    path.write_text(f"def x():\n    return '{UNICODE}'\n", encoding="utf-8")
    rc, _, err = run_hook("post-edit", secrets_json(project, path, ""), cwd=project)
    assert rc == 0
    assert "árbol.py" in err and "Implements" in err


def test_session_start_non_ascii_stdin(project):
    rc, out, _ = run_hook("session-start",
                          f'{{"hook_event_name":"SessionStart","note":"{UNICODE}"}}'.encode("utf-8"),
                          cwd=project)
    assert rc == 0
    assert "Namespace(s): demo" in out


# ---------------------------------------------------------------------------
# validate_env.py fixtures (moved from test_hooks.sh, adapted to exec form)
# ---------------------------------------------------------------------------

def make_env(tmp_path, *, settings_hooks=None, profiles=None, plugin=None,
             rule_text=None, module_text=None):
    env = tmp_path / "env"
    (env / "claude" / "rules").mkdir(parents=True)
    (env / "profiles").mkdir(parents=True)
    if settings_hooks is not None:
        (env / "claude" / "settings.json").write_text(
            json.dumps({"hooks": settings_hooks}), encoding="utf-8")
    if profiles is not None:
        for name, data in profiles.items():
            (env / "profiles" / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
    else:
        (env / "profiles" / "pack-only.json").write_text(
            json.dumps({"name": "pack-only", "files": {"include": ["*"], "exclude": []}}),
            encoding="utf-8")
    # check_plugin bails out early without plugin.json, so always provide one
    # (the bash fixture did the same).
    (env / ".claude-plugin").mkdir(exist_ok=True)
    (env / ".claude-plugin" / "plugin.json").write_text(
        json.dumps(plugin if plugin is not None else {"name": "huitzo", "agents": []}), encoding="utf-8")
    if rule_text is not None:
        (env / "claude" / "rules" / "x.md").write_text(rule_text + "\n", encoding="utf-8")
    if module_text is not None:
        (env / "claude" / "hooks").mkdir(parents=True, exist_ok=True)
        (env / "claude" / "hooks" / "huitzo_hooks.py").write_text(module_text, encoding="utf-8")
    return env


def run_validate(env):
    cp = subprocess.run([sys.executable, str(VALIDATE), "--root", str(env)],
                        cwd=str(ROOT), capture_output=True, text=True, timeout=120)
    return cp.returncode, cp.stdout + cp.stderr


VALID_EXEC = [
    {
        "hooks": [{
            "type": "command",
            "command": "huitzo",
            "args": ["--launcher-version", "--launcher-python",
                     "${CLAUDE_PROJECT_DIR}/.claude/hooks/huitzo_hooks.py", "secrets-scan"],
            "onFailure": "continue",
        }]
    }
]


def test_validate_flags_model_provider_host(tmp_path):
    env = make_env(tmp_path, rule_text='await ctx.http.post("https://api.openai.com/v1/chat/completions")')
    _, out = run_validate(env)
    assert "model-provider host" in out


def test_validate_exempts_wrong_example_model_host(tmp_path):
    env = make_env(tmp_path, rule_text='await ctx.http.post("https://api.openai.com/v1/chat/completions")  # ❌')
    _, out = run_validate(env)
    assert "model-provider host" not in out


def test_validate_flags_untyped_dict_return(tmp_path):
    env = make_env(tmp_path, rule_text="async def run(args: Args, ctx: Context) -> dict:")
    _, out = run_validate(env)
    assert "untyped dict" in out


def test_validate_accepts_typed_return(tmp_path):
    env = make_env(tmp_path, rule_text="async def run(args: Args, ctx: Context) -> Result:")
    _, out = run_validate(env)
    assert "untyped dict" not in out


def test_validate_flags_hook_without_onFailure(tmp_path):
    env = make_env(tmp_path, settings_hooks={
        "PreToolUse": [{"hooks": [{"type": "command", "command": "x.sh"}]}]})
    _, out = run_validate(env)
    assert "onFailure" in out


def test_validate_accepts_exec_form_with_onFailure(tmp_path):
    env = make_env(tmp_path, settings_hooks={"PreToolUse": VALID_EXEC})
    _, out = run_validate(env)
    assert "onFailure" not in out


def test_validate_flags_non_exec_form_hook(tmp_path):
    bad = [{"hooks": [{
        "type": "command",
        "command": "bash",
        "args": ["-c", "echo"],
        "onFailure": "continue",
    }]}]
    env = make_env(tmp_path, settings_hooks={"PreToolUse": bad})
    _, out = run_validate(env)
    assert "exec-form" in out
    assert "zero-shell" in out


def test_validate_zero_shell_gate_flags_shell_hook_in_profiles(tmp_path):
    profiles = {"pack-only": {"name": "pack-only",
                              "files": {"include": ["claude/hooks/session-start.sh"], "exclude": []}}}
    env = make_env(tmp_path, profiles=profiles)
    (env / "claude" / "hooks").mkdir(parents=True, exist_ok=True)
    (env / "claude" / "hooks" / "session-start.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    _, out = run_validate(env)
    assert "zero-shell" in out


def test_validate_zero_shell_gate_flags_shell_true_in_module(tmp_path):
    env = make_env(tmp_path, module_text="subprocess.run(cmd, shell=True)\n")
    _, out = run_validate(env)
    assert "zero-shell" in out
    assert "shell=True" in out


def test_repo_itself_passes_validate_env():
    cp = subprocess.run([sys.executable, str(VALIDATE)], cwd=str(ROOT),
                        capture_output=True, text=True, timeout=120)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert "clean" in cp.stdout
