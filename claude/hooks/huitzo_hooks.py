#!/usr/bin/env python3
# Copyright (c) 2026 Huitzo Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Huitzo-Source-Available
"""
Module: claude.hooks.huitzo_hooks
Description: One stdlib-only Python module implementing all four Claude Code
    hooks of the Huitzo developer environment (issue #27: shell-free hooks).
    Claude Code runs it in exec form through the Huitzo launcher:

        huitzo --launcher-version --launcher-python <this file> <event>

    which runs `python -I -X utf8 <this file> <event>` on the managed venv,
    so no shell is involved on any OS. Events: session-start, secrets-scan,
    post-edit, pre-stop — a direct port of the 2.2.x claude/hooks/*.sh
    scripts: same patterns, same messages, same exit codes, same "silent
    exit 0 outside a Huitzo project / outside git" rules, same env switches
    (HUITZO_SECRETS_SCAN=off|warn).

    Exit discipline (the hook contract with Claude Code):
      2  only for a secrets-scan match (the single blocking verdict);
      1  only for an unexpected internal error (never blocks with
         onFailure: continue, and never 2 by accident);
      0  everything else, including unknown/missing event, empty or
         malformed stdin, missing executables and subprocess timeouts.

    Requires Python 3.11 or later. Stdlib only. Windows-safe paths.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# --- time budgets for external commands (never hang a tool call) ------------
CLI_VERSION_TIMEOUT = 3.0     # huitzo --version / claude --version (as 2.2.x)
GIT_TIMEOUT = 10.0            # git rev-parse / diff / ls-files
RUFF_TIMEOUT = 10.0           # ruff check -q

# The Claude Code version floor below which claude/rules/*.md path-scoped
# rules are not honored (see README "Verified against").
CLAUDE_CODE_RULES_FLOOR = "2.1.84"


# ---------------------------------------------------------------------------
# Project-marker gate (port of _lib.sh hz_has_markers / hz_project_root /
# hz_detect_kind / hz_extract_namespace)
# ---------------------------------------------------------------------------

def _has_markers(dir_: Path) -> bool:
    """True if dir_ looks like the root of a Huitzo pack, dashboard,
    project (pack+dashboard) or application (packs/+dashboards/)."""
    for f in ("huitzo.yaml", "huitzo-dashboard.yaml",
              "pack/huitzo.yaml", "dashboard/huitzo-dashboard.yaml"):
        if (dir_ / f).is_file():
            return True
    return (dir_ / "packs").is_dir() or (dir_ / "dashboards").is_dir()


def _project_root() -> Path | None:
    """The Huitzo project root, or None. Checks $CLAUDE_PROJECT_DIR (if
    set) then the CWD — both are candidates for the directory the hook was
    invoked with (port of hz_project_root)."""
    env_dir = os.environ.get("CLAUDE_PROJECT_DIR", "")
    if env_dir:
        cand = Path(env_dir)
        if _has_markers(cand):
            return cand
    cwd = Path.cwd()
    if _has_markers(cwd):
        return cwd
    return None


def _detect_kind(root: Path) -> str:
    """One of: pack | dashboard | project (pack+dashboard) |
    application (packs/+dashboards/) | unknown (port of hz_detect_kind)."""
    pack = (root / "huitzo.yaml").is_file() or (root / "pack" / "huitzo.yaml").is_file()
    dash = ((root / "huitzo-dashboard.yaml").is_file()
            or (root / "dashboard" / "huitzo-dashboard.yaml").is_file())
    if (root / "packs").is_dir() or (root / "dashboards").is_dir():
        return "application (packs/+dashboards/)"
    if pack and dash:
        return "project (pack+dashboard)"
    if pack:
        return "pack"
    if dash:
        return "dashboard"
    return "unknown"


_NAMESPACE_LINE_RE = re.compile(r"^[ \t]*namespace:[ \t]*(.*)$")


def _extract_namespace(manifest: Path) -> str:
    """Grep-based (no YAML parser) pull of the `namespace:` scalar from a
    huitzo.yaml / huitzo-dashboard.yaml (port of hz_extract_namespace)."""
    try:
        text = manifest.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for line in text.split("\n"):
        m = _NAMESPACE_LINE_RE.match(line)
        if not m:
            continue
        value = m.group(1)
        value = re.sub(r"[ \t]+#.*$", "", value)  # strip a trailing comment
        quote = re.match(r'^"(.*)"$', value) or re.match(r"^'(.*)'$", value)
        if quote:
            value = quote.group(1)
        return value.strip()
    return ""


# ---------------------------------------------------------------------------
# Traceability path rules (port of _lib.sh hz_is_traceable_source /
# hz_traceability_marker). Patterns use "/" like the 2.2.x scripts; callers
# pass a "/"-normalized path relative to the project root.
# ---------------------------------------------------------------------------

_TRACEABLE_PREFIXES = ("src/", "pack/src/", "dashboard/src/")
_TRACEABLE_EXCLUDE = ("__init__.py", "conftest.py", ".d.ts", "dev.tsx")


def _is_traceable_source(rel: str) -> bool:
    """True for src/**/*.py|ts|tsx, optionally nested under pack/, packs/*/,
    dashboard/, dashboards/*/ — after excluding tests/__init__/conftest/
    *.d.ts/dev.tsx (port of hz_is_traceable_source)."""
    name = rel.rsplit("/", 1)[-1]
    if not (name.endswith(".py") or name.endswith(".ts") or name.endswith(".tsx")):
        return False
    inside_src = (rel.startswith(_TRACEABLE_PREFIXES)
                  or re.match(r"^packs/[^/]+/src/", rel) is not None
                  or re.match(r"^dashboards/[^/]+/src/", rel) is not None)
    if not inside_src:
        return False
    if "/tests/" in rel:
        return False
    if name.startswith("test_"):
        return False
    return name not in _TRACEABLE_EXCLUDE


def _traceability_marker(rel: str) -> str:
    """The header token expected for this file's extension: "Implements:"
    for .py, "@implements" for .ts/.tsx (port of hz_traceability_marker)."""
    if rel.endswith(".py"):
        return "Implements:"
    return "@implements"


def _relative_to_project(root: Path, file_path: str) -> str:
    """file_path relative to root when it is under root, else unchanged;
    backslashes normalized to "/" so the case patterns above work on
    Windows too (2.2.x ran under Git Bash, where paths already used "/")."""
    p = Path(file_path)
    try:
        rel = str(p.relative_to(root))
    except ValueError:
        if str(p).startswith(str(root) + os.sep):
            rel = str(p)[len(str(root)) + 1:]
        else:
            rel = file_path
    return rel.replace("\\", "/")


# ---------------------------------------------------------------------------
# Hook stdin JSON (port of _lib.sh hz_json_get / hz_get_file_path /
# hz_get_write_content, on the jq-free python3-fallback semantics)
# ---------------------------------------------------------------------------

def _read_hook_json() -> dict:
    """Parse the hook JSON from stdin. Empty or malformed input yields {}
    — never an error, never a block (the 2.2.x fallback behaviour)."""
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    try:
        data = json.loads(raw) if raw.strip() else {}
    except Exception:
        data = {}
    return data if isinstance(data, dict) else {}


def _scalar(value) -> str:
    """String rendering matching the 2.2.x jq tostring / python fallback:
    strings verbatim, dict/list as compact JSON, anything else str()."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def _get_file_path(data: dict) -> str:
    """tool_input.file_path, falling back to the camelCase spelling some
    tool schemas use (port of hz_get_file_path)."""
    ti = data.get("tool_input")
    if not isinstance(ti, dict):
        return ""
    v = _scalar(ti.get("file_path"))
    if not v:
        v = _scalar(ti.get("filePath"))
    return v


def _get_write_content(data: dict) -> str:
    """The text a Write/Edit/MultiEdit/NotebookEdit call is about to put on
    disk — Write's .content, Edit's .new_string, MultiEdit's .edits[]
    .new_string joined, or NotebookEdit's .new_source (port of
    hz_get_write_content)."""
    ti = data.get("tool_input")
    if not isinstance(ti, dict):
        return ""
    for key in ("content", "new_string", "new_source"):
        if ti.get(key) is not None:
            return _scalar(ti[key])
    edits = ti.get("edits")
    if isinstance(edits, list):
        return "\n".join(
            e.get("new_string", "") for e in edits if isinstance(e, dict) and isinstance(e.get("new_string", ""), str)
        )
    return ""


# ---------------------------------------------------------------------------
# External commands (argv lists, never a shell; missing executable or timeout
# is a silent skip, matching the 2.2.x `timeout`/`command -v` guards)
# ---------------------------------------------------------------------------

def _run(cmd: list, timeout: float, combine: bool = False):
    """Run argv with a timeout. Returns the CompletedProcess, or None when
    the executable is missing or the run timed out (silent skip)."""
    try:
        return subprocess.run(
            cmd, text=True, encoding="utf-8", errors="replace", timeout=timeout,
            stdout=subprocess.PIPE, stderr=(subprocess.STDOUT if combine else subprocess.PIPE),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _run_guarded(exe: str, args: list, timeout: float) -> str:
    """stdout of `exe args…` with stderr discarded (port of hz_run_guarded);
    empty string when the binary is missing or the run timed out."""
    cp = _run([exe] + args, timeout)
    if cp is None:
        return ""
    return (cp.stdout or "").strip()


def _version_lt(a: str, b: str) -> bool:
    """True if version a sorts before b (port of the hz_version_lt python
    fallback: leading-integer tuple per dot-separated segment)."""
    if a == b:
        return False

    def key(v: str):
        out = []
        for x in v.split("."):
            digits = ""
            for ch in x:
                if ch.isdigit():
                    digits += ch
                else:
                    break
            out.append(int(digits) if digits else 0)
        return tuple(out)

    return key(a) < key(b)


# ---------------------------------------------------------------------------
# session-start (port of claude/hooks/session-start.sh — never blocks)
# ---------------------------------------------------------------------------

def _session_start() -> int:
    root = _project_root()
    if root is None:
        return 0  # outside a Huitzo project: silent no-op

    _read_hook_json()  # read stdin so the writer is never left blocked; fields unused

    kind = _detect_kind(root)

    # --- namespace(s) ---
    namespaces: list[str] = []
    manifest_paths = [
        root / "huitzo.yaml",
        root / "pack" / "huitzo.yaml",
        root / "huitzo-dashboard.yaml",
        root / "dashboard" / "huitzo-dashboard.yaml",
    ]
    if (root / "packs").is_dir():
        manifest_paths += sorted(root.glob("packs/*/huitzo.yaml"))
    if (root / "dashboards").is_dir():
        manifest_paths += sorted(root.glob("dashboards/*/huitzo-dashboard.yaml"))
    for manifest in manifest_paths:
        if not manifest.is_file():
            continue
        ns = _extract_namespace(manifest)
        if ns and ns not in namespaces:
            namespaces.append(ns)
    namespaces_line = ", ".join(ns.strip() for ns in namespaces) or "none found"

    # --- SDK pins ---
    sdk_pin = "not found (no pyproject.toml)"
    for f in (root / "pyproject.toml", root / "pack" / "pyproject.toml"):
        if not f.is_file():
            continue
        hit = ""
        for line in f.read_text(encoding="utf-8", errors="replace").split("\n"):
            if "huitzo-sdk" in line.lower():
                hit = line.strip()
                break
        sdk_pin = hit or "pyproject.toml present, no huitzo-sdk pin found"
        break

    react_pin = "not found (no package.json)"
    for f in (root / "package.json", root / "dashboard" / "package.json"):
        if not f.is_file():
            continue
        hit = ""
        for line in f.read_text(encoding="utf-8", errors="replace").split("\n"):
            if "@huitzo/dashboard-sdk-react" in line:
                hit = re.sub(r",[ \t]*$", "", line.lstrip())
                break
        react_pin = hit or "package.json present, no @huitzo/dashboard-sdk-react pin found"
        break

    # --- local tooling presence ---
    py_env = "none found"
    for d in ("venv", ".venv", "pack/venv", "pack/.venv"):
        if (root / d).is_dir():
            py_env = d
            break
    node_env = "none found"
    for d in ("node_modules", "dashboard/node_modules"):
        if (root / d).is_dir():
            node_env = d
            break

    cli_line = "not on PATH"
    cli_exe = shutil.which("huitzo")
    if cli_exe:
        cli_version = _run_guarded(cli_exe, ["--version"], CLI_VERSION_TIMEOUT)
        cli_line = f"on PATH ({cli_version})" if cli_version else "on PATH"

    mcp_docs = "not configured"
    mcp_json = root / ".mcp.json"
    has_docs_dir = (root / "docs").is_dir()
    if mcp_json.is_file() and '"pack-docs"' in mcp_json.read_text(encoding="utf-8", errors="replace"):
        mcp_docs = "configured (pack-docs)"

    # --- next-step hints (2-3) ---
    hint1 = ""
    if has_docs_dir and mcp_docs == "not configured":
        hint1 = ("run /huitzo-init to wire the project docs MCP server "
                 "(docs/ exists, .mcp.json has no pack-docs entry)")

    hint2 = ""
    claude_exe = shutil.which("claude")
    if claude_exe:
        raw = _run_guarded(claude_exe, ["--version"], CLI_VERSION_TIMEOUT)
        m = re.search(r"[0-9]+\.[0-9]+\.[0-9]+", raw)
        if m and _version_lt(m.group(0), CLAUDE_CODE_RULES_FLOOR):
            hint2 = (f"Claude Code {m.group(0)} is below {CLAUDE_CODE_RULES_FLOOR}: "
                     "YAML-list paths: in .claude/rules/*.md may load unscoped "
                     "(always on) — upgrade Claude Code")

    if not hint2 and kind in ("pack", "project (pack+dashboard)", "application (packs/+dashboards/)"):
        if py_env == "none found":
            hint2 = "no Python venv found — create one before running pytest/ruff/mypy"

    hint3 = ""
    if kind in ("dashboard", "project (pack+dashboard)", "application (packs/+dashboards/)"):
        if node_env == "none found":
            hint3 = "no node_modules found — run npm install before dev/build/test"
    if not hint3 and cli_line == "not on PATH":
        hint3 = ("huitzo CLI not on PATH — install it to run validate/test locally "
                 "(see https://docs.huitzo.ai/docs/guides/quickstart/installation)")

    # --- print (<=15 lines) ---
    out = sys.stdout
    out.write(f"Huitzo project detected — kind: {kind}\n")
    out.write(f"Namespace(s): {namespaces_line}\n")
    out.write(f"huitzo-sdk pin: {sdk_pin}\n")
    out.write(f"dashboard-sdk-react pin: {react_pin}\n")
    out.write(f"Python venv: {py_env} | node_modules: {node_env}\n")
    out.write(f"huitzo CLI: {cli_line}\n")
    out.write(f".mcp.json pack-docs: {mcp_docs}\n")
    if hint1 or hint2 or hint3:
        out.write("Next steps:\n")
        for hint in (hint1, hint2, hint3):
            if hint:
                out.write(f"  - {hint}\n")
    return 0


# ---------------------------------------------------------------------------
# secrets-scan (port of claude/hooks/secrets-scan.sh — the ONLY exit-2 path)
# ---------------------------------------------------------------------------

# allowlist: paths where secret-shaped strings are expected (port of the
# 2.2.x case list; patterns use "*" globs matched against file_path).
_SECRETS_ALLOWLIST = (
    "*.env.example", "*.env.sample", "*secrets-scan.sh",
    "*/docs/*secret*.md", "docs/*secret*.md",
)

# label|regex — high-confidence formats only (meant to catch an accidental
# paste, not to be a general-purpose secret detector). Same order as 2.2.x.
_SECRETS_PATTERNS = (
    ("Huitzo API key (sk-huitzo-...)", re.compile(r"sk-huitzo-[0-9a-f]{64}")),
    ("AWS access key (AKIA...)", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("GitHub token (ghp_/gho_/ghu_/ghs_/ghr_...)", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}")),
    ("Anthropic API key (sk-ant-...)", re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}")),
    ("Slack token (xox[abprs]-...)", re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}")),
    ("Stripe live key (sk_live_...)", re.compile(r"sk_live_[0-9A-Za-z]{20,}")),
    ("Google API key (AIza...)", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("PEM private key block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)
# Prose files legitimately show token *shapes*; these two patterns also match
# ordinary examples, so they are skipped for .md/.mdx/.rst/.txt (as in 2.2.x).
_SECRETS_PROSE_SKIPPED = (
    ("JWT (eyJ...eyJ...)", re.compile(r"eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+")),
    ("OpenAI-shaped key (sk-...)", re.compile(r"\bsk-[A-Za-z0-9]{32,}")),
)
_PROSE_SUFFIXES = (".md", ".mdx", ".rst", ".txt")


def _secrets_scan() -> int:
    if _project_root() is None:
        return 0

    data = _read_hook_json()
    file_path = _get_file_path(data)
    content = _get_write_content(data)
    if not content:
        return 0

    # allowlist: a documented placeholder or the docs that talk about secrets.
    # Match against "/"-normalized separators (2.2.x only ever saw "/" paths
    # under Git Bash; native Windows tool calls spell file_path with "\").
    fp_norm = file_path.replace("\\", "/")
    for pattern in _SECRETS_ALLOWLIST:
        if fnmatch.fnmatchcase(fp_norm, pattern):
            return 0

    # kill switch: HUITZO_SECRETS_SCAN=off disables, =warn reports but never
    # blocks. Documented in README ("Hooks"). Default: block (exit 2).
    scan_mode = os.environ.get("HUITZO_SECRETS_SCAN", "block")
    if scan_mode in ("off", "OFF", "0"):
        return 0

    prose = file_path.endswith(_PROSE_SUFFIXES)
    patterns = list(_SECRETS_PATTERNS)
    if not prose:
        patterns += list(_SECRETS_PROSE_SKIPPED)

    matched = ""
    for label, pat in patterns:
        if pat.search(content):
            matched = label
            break
    if matched:
        err = sys.stderr
        warn = scan_mode in ("warn", "WARN")
        shown = file_path or "<unknown file>"
        if warn:
            err.write(f"secrets-scan: WARNING (not blocked, HUITZO_SECRETS_SCAN=warn): possible secret in {shown}\n")
        else:
            err.write(f"secrets-scan: blocked write to {shown}\n")
        err.write(f"  matched pattern: {matched}\n")
        err.write("  do not write secrets into source. Instead:\n")
        err.write('    - Python:  await ctx.secrets.require("SOME_KEY")\n')
        err.write("    - shell/CI: read it from an environment variable\n")
        err.write("    - docs/tests needing a placeholder: put it in .env.example\n")
        if warn:
            return 0
        return 2  # the ONLY exit-2 path in this module
    return 0


# ---------------------------------------------------------------------------
# post-edit (port of claude/hooks/post-edit.sh — non-blocking, always 0)
# ---------------------------------------------------------------------------

_MODEL_HOST_RE = re.compile(
    r"(api\.openai\.com|[a-z0-9-]+\.openai\.azure\.com|api\.anthropic\.com"
    r"|generativelanguage\.googleapis\.com|aiplatform\.googleapis\.com"
    r"|bedrock-runtime\.[a-z0-9-]+\.amazonaws\.com|api\.mistral\.ai|api\.cohere\.(com|ai)"
    r"|api\.groq\.com|api\.together\.(xyz|ai)|api\.fireworks\.ai|api\.deepseek\.com"
    r"|api\.perplexity\.ai|api\.x\.ai|openrouter\.ai)",
    re.I,
)
_COLOR_RE = re.compile(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b|rgb\(|hsl\(")
_MODEL_EQ_RE = re.compile(r"\bmodel[ \t]*=")


def _count_executes_in_one_function(text: str) -> int:
    """Max ctx.commands.execute calls inside one function body — the count
    restarts at each def, skipping comment lines, trailing comments and
    docstrings (port of the 2.2.x awk program)."""
    in_doc = False
    n = 0
    max_n = 0
    for line in text.split("\n"):
        quotes = line.count('"""') + line.count("'''")
        if in_doc:
            if quotes % 2 == 1:
                in_doc = False
            continue
        if quotes % 2 == 1:
            in_doc = True
            continue
        if quotes > 0:
            continue
        if re.match(r"[ \t]*#", line):
            continue
        comment = re.search(r"[ \t]#.*$", line)
        if comment:
            line = line[:comment.start()]
        if re.match(r"[ \t]*(async[ \t]+)?def[ \t]", line):
            n = 0
        if "ctx.commands.execute" in line:
            n += 1
            max_n = max(max_n, n)
    return max_n


def _first_lines_text(path: Path, count: int) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.split("\n")[:count])


def _post_edit() -> int:
    root = _project_root()
    if root is None:
        return 0

    data = _read_hook_json()
    file_path = _get_file_path(data)
    if not file_path:
        return 0
    target = Path(file_path)
    if not target.is_file():
        return 0

    rel = _relative_to_project(root, file_path)

    # Never anything useful to say about build/dependency output.
    for skip in ("/node_modules/", "/.venv/", "/venv/", "/dist/", "/build/", "/__pycache__/"):
        if skip in rel:
            return 0

    err = sys.stderr
    is_py = rel.endswith(".py")
    text = target.read_text(encoding="utf-8", errors="replace")

    # (a) source file missing its traceability header
    if _is_traceable_source(rel):
        marker = _traceability_marker(rel)
        if marker not in "\n".join(text.split("\n")[:25]):
            err.write(f"post-edit: {rel} is missing a traceability header ({marker}) in the first 25 lines\n")

    # (b) ctx.llm(...) with model= instead of profile=
    if is_py and "ctx.llm." in text and _MODEL_EQ_RE.search(text):
        err.write(f"post-edit: {rel} calls ctx.llm.* with model= — use profile= instead (there is no model= kwarg)\n")

    # (f) model-provider host in a file that uses ctx.http
    if is_py and "ctx.http." in text and _MODEL_HOST_RE.search(text):
        err.write(f"post-edit: {rel} names a model-provider host and uses ctx.http — call models through "
                  f"ctx.llm (profile=) only; a model call through ctx.http is invisible on the run page\n")

    # (g) more than one ctx.commands.execute call in one function
    if is_py:
        exec_calls = _count_executes_in_one_function(text)
        if exec_calls > 1:
            err.write(f"post-edit: {rel} has {exec_calls} ctx.commands.execute calls in one function — check "
                      f"whether they are chained (one result feeds the next call): a chained multi-step flow "
                      f"belongs in a pipeline (pipelines: in huitzo.yaml, one stage per step), because nested "
                      f"calls are not recorded as steps on the run page; separate helper lookups are fine\n")

    # (c) hardcoded color literal in dashboard .tsx/.css (index.css defines tokens)
    if rel.endswith((".tsx", ".css")) and rel.rsplit("/", 1)[-1] != "index.css":
        if _COLOR_RE.search(text):
            err.write(f"post-edit: {rel} has a hardcoded color literal — use var(--color-*) tokens instead\n")

    # (d) dangerouslySetInnerHTML
    if "dangerouslySetInnerHTML" in text:
        err.write(f"post-edit: {rel} uses dangerouslySetInnerHTML — sanitize input or avoid it (XSS)\n")

    # (e) ruff, best-effort, non-blocking
    if is_py:
        ruff = shutil.which("ruff")
        if ruff:
            cp = _run([ruff, "check", "-q", file_path], RUFF_TIMEOUT, combine=True)
            if cp is not None and cp.returncode != 0 and (cp.stdout or "").strip():
                err.write(f"post-edit: ruff check {rel} (non-blocking):\n{(cp.stdout or '').rstrip()}\n")

    return 0


# ---------------------------------------------------------------------------
# pre-stop (port of claude/hooks/pre-stop.sh — never blocks, always 0)
# ---------------------------------------------------------------------------

def _git_lines(args: list) -> list:
    """Non-empty stdout lines of a git command; [] when git is missing, the
    command fails or it times out."""
    cp = _run(["git"] + args, GIT_TIMEOUT)
    if cp is None or cp.returncode != 0:
        return []
    return [line for line in (cp.stdout or "").split("\n") if line]


def _pre_stop() -> int:
    root = _project_root()
    if root is None:
        return 0

    probe = _run(["git", "rev-parse", "--is-inside-work-tree"], GIT_TIMEOUT)
    if probe is None or probe.returncode != 0:
        return 0  # outside a git repo (or git missing): silent no-op

    changed = sorted(set(_git_lines(["diff", "--name-only", "HEAD"])
                         + _git_lines(["ls-files", "--others", "--exclude-standard"])))
    if not changed:
        return 0

    err = sys.stderr
    missing_lines = []
    for rel in changed:
        file_ = root / rel
        if not file_.is_file():
            continue
        rel_norm = rel.replace("\\", "/")
        if not _is_traceable_source(rel_norm):
            continue
        marker = _traceability_marker(rel_norm)
        if marker not in _first_lines_text(file_, 25):
            missing_lines.append(f"  - {rel} (missing {marker})")

    if missing_lines:
        err.write("pre-stop: modified/added source files missing a traceability header:\n")
        for line in missing_lines:
            err.write(line + "\n")

    kind = _detect_kind(root)
    if kind == "pack":
        err.write("pre-stop: before opening a PR, run: huitzo pack validate --strict\n")
    elif kind == "dashboard":
        err.write("pre-stop: before opening a PR, run: huitzo dashboard validate\n")
    elif kind in ("project (pack+dashboard)", "application (packs/+dashboards/)"):
        err.write("pre-stop: before opening a PR, run: huitzo pack validate --strict / huitzo dashboard validate\n")

    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

EVENTS = {
    "session-start": _session_start,
    "secrets-scan": _secrets_scan,
    "post-edit": _post_edit,
    "pre-stop": _pre_stop,
}


def main(argv: list) -> int:
    """Dispatch one event. Unknown or missing event -> 0. Any unexpected
    exception -> 1. The only handler that may return the blocking verdict
    (exit code 2) is the secrets scan, in _secrets_scan."""
    try:
        event = argv[1] if len(argv) > 1 else ""
        handler = EVENTS.get(event)
        if handler is None:
            return 0
        return handler()
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
