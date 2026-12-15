#!/usr/bin/env python3
# Copyright (c) 2026 Huitzo Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Huitzo-Source-Available

"""
Module: scripts.validate_env
Description: Structural, accuracy and information-boundary validator for the
    pack-claude-env repository. Stdlib only. Run from the repo root (or pass
    --root). Exit 0 when clean, 1 when findings remain, 2 on usage error.

    Checks (see README.md "Validation"):
      1. No symlinks anywhere (the Huitzo CLI rejects the whole clone otherwise).
      2. Profiles: every listed path exists; for partial profiles every file under
         claude/ is either included or covered by an exclude prefix.
      3. Plugin manifest: agents list == claude/agents/*.md; every hook object is
         exec form (command `huitzo` with args starting `--launcher-version
         --launcher-python`, script ending `claude/hooks/huitzo_hooks.py`, event
         one of the four — see #27), sets `onFailure: "continue"`, and that module
         exists; settings.json carries no `mcpServers` (Claude Code ignores it).
      3b. Zero-shell gate: no hook definition (hooks.json, settings.json, the
         claude/hooks/ entries of the profiles) references `.sh`, `bash`, `sh -c`
         or `jq`, and the hook module never uses `shell=True` (issue #27).
         Exception: `_lib.sh` and `docs-mcp.sh` are not hook definitions —
         docs-mcp.sh is the MCP launcher (see #28) and sources _lib.sh.
      4. Frontmatter: skills have name == folder + description; agents have
         name + description.
      5. Information boundary: no private-repo links, retired vocabulary, internal
         process terms or monorepo-internal doc paths.
      6. docs.huitzo.ai links only point at pages in the public inventory.
      7. Stale versions and known-wrong API tokens are absent, and no example
         teaches a model-provider host or an untyped dict return as correct.
      8. Every "Verified against huitzo-sdk X" stamp in the reference docs
         equals VERSIONS["huitzo-sdk"] in scripts/check_api_surface.py.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

TEXT_SUFFIXES = {".md", ".json", ".sh", ".py", ".yaml", ".yml", ".tmpl", ".txt", ".toml", ".css"}

# --- 6. Public docs inventory (docs.huitzo.ai/docs/<slug>) -------------------
PUBLIC_DOC_SLUGS = {
    "",
    "api/", "api/rest",
    "architecture/", "architecture/security",
    "cli/", "cli/overview", "cli/reference", "cli/dashboards",
    "concepts/", "concepts/why-huitzo", "concepts/building-methodology",
    "concepts/from-model-to-production",
    "dashboards/", "dashboards/overview", "dashboards/sdk", "dashboards/manifest",
    "dashboards/publishing",
    "guides/", "guides/accounts", "guides/billing", "guides/connect-claude-mcp",
    "guides/external-integrations", "guides/mcp-pack-integration",
    "guides/quickstart/", "guides/quickstart/installation", "guides/quickstart/first-pack",
    "guides/self-hosting/", "guides/self-hosting/QUICK_START", "guides/self-hosting/deployment",
    "guides/self-hosting/requirements", "guides/self-hosting/operations",
    "guides/self-hosting/azure-deployment", "guides/self-hosting/azure-monitoring-scaling",
    "guides/self-hosting/observability",
    "packs/", "packs/manifest",
    "reference/", "reference/configuration", "reference/secrets", "reference/rate-limiting",
    "reference/ssh-targets",
    "sdk/", "sdk/overview", "sdk/commands", "sdk/namespaces", "sdk/context", "sdk/integrations",
    "sdk/storage", "sdk/storage-backends", "sdk/error-handling", "sdk/file-storage", "sdk/mcp",
    "sdk/ssh",
    "search", "tags/",
}
DOCS_LINK_RE = re.compile(r"https?://docs\.huitzo\.ai/docs/([A-Za-z0-9_./-]*)")

# --- 5. Information boundary --------------------------------------------------
BOUNDARY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private repo link", re.compile(r"github\.com/Huitzo-Inc/(huitzo|sdk|cli|frontend-sdk)(?![\w-])", re.I)),
    ("retired slogan", re.compile(r"operating system for intelligence", re.I)),
    ("internal metaphor", re.compile(r"\b(railroad|the body, not the brain|huitzo is the body)\b", re.I)),
    ("internal process term", re.compile(r"(review-and-submit|implementation_plan|HUITZO_HEADLESS|headless-worker|\./gate\b|gate-spec)", re.I)),
    ("internal host", re.compile(r"staging\.huitzo\.ai", re.I)),
    ("monorepo-internal doc path", re.compile(r"docs/(architecture/(?!security\b)|governance|plans|ideas|roadmaps|release-notes|studio|hub|onprem)/", re.I)),
    ("monorepo-internal guide", re.compile(r"docs/guides/(developer-environment|how-to-release|testing|application-structure)\.md", re.I)),
    ("monorepo-internal dashboard doc", re.compile(r"docs/dashboards/(loading|backlog|deployment|team-management|ai-tooling|v6|template-release)", re.I)),
    ("monorepo-internal cli doc", re.compile(r"docs/cli/agent-integration\.md", re.I)),
]

# --- 7. Stale versions / known-wrong API tokens --------------------------------
STALE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("stale dashboard-sdk-react version", re.compile(r"dashboard-sdk-react[`'\"]?\s*(4\.\d|\^4)")),
    ("stale '4.1.x' claim", re.compile(r"\b4\.1\.x\b")),
    ("ctx.storage.set (should be .save)", re.compile(r"ctx\.storage\.set\(")),
    ("ctx.telegram.send_message (should be .send)", re.compile(r"ctx\.telegram\.send_message\(")),
    ("model= passed to ctx.llm (use profile=)", re.compile(r"ctx\.llm(\.(complete|chat|stream))?\([^)]*?\bmodel\s*=", re.S)),
    ("queue default/auto (real values: fast|medium|long)", re.compile(r"queue\s*[:=]\s*[\"']?(default|auto)\b")),
    ("enabled: field in huitzo.yaml (does not exist)", re.compile(r"^\s*enabled:\s*(true|false)\s*$", re.M)),
    ("hz-arch primitive (never shipped)", re.compile(r"hz-arch\b")),
    ("builtin-shadowing error name (real: CommandTimeoutError / PackPermissionError)", re.compile(r"(?<![A-Za-z.])(?<!asyncio\.)(TimeoutError|PermissionError)\b")),
    ("mcpServers in settings.json", re.compile(r'"mcpServers"')),
    # Run-view authoring: the environment must not teach either shape as correct.
    (
        "model-provider host (model calls go through ctx.llm, never ctx.http)",
        re.compile(
            r"(api\.openai\.com|[a-z0-9-]+\.openai\.azure\.com|api\.anthropic\.com"
            r"|generativelanguage\.googleapis\.com|aiplatform\.googleapis\.com"
            r"|bedrock-runtime\.[a-z0-9-]+\.amazonaws\.com|api\.mistral\.ai|api\.cohere\.(com|ai)"
            r"|api\.groq\.com|api\.together\.(xyz|ai)|api\.fireworks\.ai|api\.deepseek\.com"
            r"|api\.perplexity\.ai|api\.x\.ai|openrouter\.ai)",
            re.I,
        ),
    ),
    (
        "command example returning an untyped dict (default is a typed return model)",
        re.compile(r"ctx:\s*Context\)\s*->\s*dict\b"),
    ),
]

# --- 8. "Verified against huitzo-sdk X" stamps vs the pinned version -----------
# CONTRIBUTING.md: the stamp and scripts/check_api_surface.py's VERSIONS move in
# the same commit. These are the docs whose content is re-verified per SDK
# release; other skills' stamps move with their own package checks.
DOC_STAMP_FILES = [
    "claude/skills/huitzo-sdk/SKILL.md",
    "claude/skills/huitzo-manifest/SKILL.md",
    "claude/rules/00-huitzo-core.md",
    "claude/rules/sdk-patterns.md",
    "claude/rules/pack-manifest.md",
]
SDK_STAMP_RE = re.compile(r"Verified against[^\n]*?huitzo-sdk[`']?\s+(\d+\.\d+\.\d+)")
PINNED_SDK_RE = re.compile(r'"huitzo-sdk":\s*"(\d+\.\d+\.\d+)"')


def check_stamps(root: Path, rep: Report) -> None:
    script = root / "scripts" / "check_api_surface.py"
    if not script.is_file():
        rep.add("stamps", "scripts/check_api_surface.py missing")
        return
    m = PINNED_SDK_RE.search(script.read_text(encoding="utf-8", errors="replace"))
    if not m:
        rep.add("stamps", 'no "huitzo-sdk" entry in VERSIONS of scripts/check_api_surface.py')
        return
    pinned = m.group(1)
    for rel in DOC_STAMP_FILES:
        path = root / rel
        if not path.is_file():
            rep.add("stamps", f"reference doc missing: {rel}")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        matches = list(SDK_STAMP_RE.finditer(text))
        if not matches:
            rep.add("stamps", f"{rel}: no 'Verified against huitzo-sdk X' stamp")
            continue
        for m in matches:
            if m.group(1) != pinned:
                line = text.count("\n", 0, m.start()) + 1
                rep.add("stamps", f"{rel}:{line}: stamp says huitzo-sdk {m.group(1)}, "
                                  f"pinned version is {pinned}")


FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)


def frontmatter(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}
    out: dict[str, str] = {}
    key: str | None = None
    for line in m.group(1).splitlines():
        km = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if km:
            key = km.group(1)
            out[key] = km.group(2).strip().strip("\"'")
        elif key and line.startswith((" ", "\t", "-")):
            out[key] = (out[key] + " " + line.strip().lstrip("-").strip()).strip()
    return out


class Report:
    def __init__(self) -> None:
        self.findings: list[str] = []

    def add(self, check: str, msg: str) -> None:
        self.findings.append(f"[{check}] {msg}")


def iter_text_files(root: Path, skip_dirs: set[str]) -> list[Path]:
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fn in filenames:
            p = Path(dirpath) / fn
            if p.suffix in TEXT_SUFFIXES or fn in {"AGENTS.md", "CLAUDE.md"}:
                files.append(p)
    return sorted(files)


def check_symlinks(root: Path, rep: Report) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            if p.is_symlink():
                rep.add("symlink", f"{p.relative_to(root)} is a symlink (the CLI rejects the whole clone)")


def check_profiles(root: Path, rep: Report) -> None:
    claude_dir = root / "claude"
    all_files = sorted(
        str(p.relative_to(root)).replace(os.sep, "/")
        for p in claude_dir.rglob("*")
        if p.is_file()
    )
    for prof in sorted((root / "profiles").glob("*.json")):
        data = json.loads(prof.read_text(encoding="utf-8"))
        files = data.get("files", {})
        include = files.get("include", [])
        exclude = files.get("exclude", [])
        if include == ["*"]:
            continue
        for entry in include + exclude:
            target = root / entry
            if not target.exists():
                rep.add("profiles", f"{prof.name}: listed path does not exist: {entry}")
        excl_prefixes = [e.rstrip("/") for e in exclude]
        for f in all_files:
            covered = f in include or any(f == e or f.startswith(e + "/") for e in excl_prefixes)
            if not covered:
                rep.add("profiles", f"{prof.name}: {f} is neither included nor excluded")
        for entry in include:
            if not entry.startswith("claude/") and entry != "CONSTITUTION.md":
                rep.add("profiles", f"{prof.name}: include entry outside claude/: {entry}")


# Exec-form hook contract (Huitzo-Inc/pack-claude-env#27): Claude Code runs
# `huitzo --launcher-version --launcher-python <script> <event>` directly, no
# shell on any OS. The launcher >= 0.5.0 runs the managed venv's Python as
# `python -I -X utf8 <script> <event>`; older launchers answer
# --launcher-version and exit 0, so the hooks are skipped, never blocking.
HOOK_LAUNCHER_ARGS = ["--launcher-version", "--launcher-python"]
HOOK_SCRIPT_SUFFIX = "claude/hooks/huitzo_hooks.py"
HOOK_EVENTS = {"session-start", "secrets-scan", "post-edit", "pre-stop"}
# Tokens no hook definition may reference — hooks must launch without a shell.
SHELL_TOKENS = (".sh", "bash", "sh -c", "jq")
# Not hook definitions: _lib.sh is a library, docs-mcp.sh the docs MCP launcher
# (tracked separately in #28); both stay seeded, docs-mcp.sh sources _lib.sh.
NOT_HOOK_SCRIPTS = {"_lib.sh", "docs-mcp.sh"}


def check_hook_objects(hooks: dict, where: str, rep: Report) -> None:
    """Every hook object must be exec form (see HOOK_LAUNCHER_ARGS) and set
    onFailure (Huitzo-Inc/pack-claude-env#27): a hook that cannot launch must
    never block the tool call; per the Claude Code hooks docs a launch failure
    with onFailure unset blocks the tool call. The field needs Claude Code
    2.1.295 or later. "block" is a valid value but every hook we ship must
    "continue" so a missing launcher (or one older than 0.5.0) never blocks
    edits. The zero-shell gate also rejects any shell token in the command or
    args of a hook definition."""
    for group in hooks.values():
        for entry in group:
            for hook in entry.get("hooks", []):
                cmd = hook.get("command", "?")
                value = hook.get("onFailure")
                if value is None:
                    rep.add("onFailure", f'{where}: hook {cmd!r} has no onFailure; it must be "continue"')
                elif value not in {"continue", "block"}:
                    rep.add("onFailure", f'{where}: hook {cmd!r} has onFailure {value!r}; expected "continue" or "block"')
                elif value != "continue":
                    rep.add("onFailure", f'{where}: hook {cmd!r} sets onFailure "block"; shipped hooks must "continue"')
                args = hook.get("args")
                strings: list[str] = [cmd] if isinstance(cmd, str) else []
                if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                    rep.add("exec-form", f'{where}: hook {cmd!r} has no string args list; '
                                         'expected command "huitzo" with args (issue #27: no shell on any OS)')
                else:
                    strings += list(args)
                    if len(args) != 4 or args[:2] != HOOK_LAUNCHER_ARGS:
                        rep.add("exec-form", f"{where}: hook args must start with "
                                             f'{" ".join(HOOK_LAUNCHER_ARGS)} and carry exactly '
                                             f"[<script>, <event>], got {args!r}")
                    else:
                        if not args[2].replace("\\", "/").endswith(HOOK_SCRIPT_SUFFIX):
                            rep.add("exec-form", f"{where}: hook script arg {args[2]!r} must end with {HOOK_SCRIPT_SUFFIX}")
                        if args[3] not in HOOK_EVENTS:
                            rep.add("exec-form", f"{where}: hook event arg {args[3]!r} must be one of {sorted(HOOK_EVENTS)}")
                if cmd != "huitzo":
                    rep.add("exec-form", f'{where}: hook command {cmd!r} is not the "huitzo" launcher')
                for s in strings:
                    for token in SHELL_TOKENS:
                        if token in s:
                            rep.add("zero-shell", f"{where}: hook definition references {token!r}: {s!r}")


def check_zero_shell(root: Path, rep: Report) -> None:
    """The zero-shell gate for the parts of the environment that wire hooks up:
    profile entries under claude/hooks/ may name only the hook module and the
    non-hook helpers (_lib.sh, docs-mcp.sh — see NOT_HOOK_SCRIPTS), and the hook
    module itself must never spawn a shell."""
    for prof in sorted((root / "profiles").glob("*.json")):
        data = json.loads(prof.read_text(encoding="utf-8"))
        files = data.get("files", {})
        for entry in files.get("include", []) + files.get("exclude", []):
            if entry.startswith("claude/hooks/") and entry.endswith(".sh") \
                    and entry.rsplit("/", 1)[-1] not in NOT_HOOK_SCRIPTS:
                rep.add("zero-shell", f"{prof.name}: hook definition references a shell script: {entry}")
    module = root / "claude" / "hooks" / "huitzo_hooks.py"
    if module.is_file() and "shell=True" in module.read_text(encoding="utf-8", errors="replace"):
        rep.add("zero-shell", "claude/hooks/huitzo_hooks.py contains shell=True")


def check_plugin(root: Path, rep: Report) -> None:
    manifest_path = root / ".claude-plugin" / "plugin.json"
    if not manifest_path.exists():
        rep.add("plugin", "missing .claude-plugin/plugin.json")
        return
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    agents_listed = manifest.get("agents", [])
    if isinstance(agents_listed, str):
        agents_listed = [agents_listed]
    listed = {Path(a).name for a in agents_listed}
    on_disk = {p.name for p in (root / "claude" / "agents").glob("*.md")}
    for missing in sorted(on_disk - listed):
        rep.add("plugin", f"agent not listed in plugin.json: claude/agents/{missing}")
    for extra in sorted(listed - on_disk):
        rep.add("plugin", f"plugin.json lists a non-existent agent: {extra}")
    if not (root / "claude" / "hooks" / "huitzo_hooks.py").is_file():
        rep.add("plugin", "hook module missing: claude/hooks/huitzo_hooks.py")
    hooks_rel = manifest.get("hooks")
    if hooks_rel:
        hooks_path = root / hooks_rel
        if not hooks_path.exists():
            rep.add("plugin", f"hooks manifest missing: {hooks_rel}")
        else:
            text = hooks_path.read_text(encoding="utf-8")
            for m in re.finditer(r"\$\{CLAUDE_PLUGIN_ROOT\}/([A-Za-z0-9_./-]+)", text):
                # The hook module is run by the launcher's Python (`-I -X utf8`),
                # so it must exist but needs no executable bit (unlike 2.2.x .sh).
                if not (root / m.group(1)).exists():
                    rep.add("plugin", f"hook script missing: {m.group(1)}")
            check_hook_objects(json.loads(text).get("hooks", {}), hooks_rel, rep)
    mcp_rel = manifest.get("mcpServers")
    if isinstance(mcp_rel, str):
        mcp_path = root / mcp_rel
        if not mcp_path.exists():
            rep.add("plugin", f"mcp config missing: {mcp_rel}")
        else:
            for m in re.finditer(r"\$\{CLAUDE_PLUGIN_ROOT\}/([A-Za-z0-9_./-]+)", mcp_path.read_text(encoding="utf-8")):
                if not (root / m.group(1)).exists():
                    rep.add("plugin", f"mcp launcher missing: {m.group(1)}")
    settings = root / "claude" / "settings.json"
    if settings.exists():
        data = json.loads(settings.read_text(encoding="utf-8"))
        if "mcpServers" in data:
            rep.add("plugin", "claude/settings.json has mcpServers (ignored by Claude Code; use .mcp.json)")
        # Exec form in the seed channel too: the script arg points at
        # $CLAUDE_PROJECT_DIR/.claude/hooks/huitzo_hooks.py, whose existence is
        # the module check above (that path is this repo's claude/hooks/ file
        # once seeded).
        check_hook_objects(data.get("hooks", {}), "claude/settings.json", rep)
    marketplace = root / ".claude-plugin" / "marketplace.json"
    if marketplace.exists():
        mk = json.loads(marketplace.read_text(encoding="utf-8"))
        for plugin in mk.get("plugins", []):
            if plugin.get("name") == manifest.get("name") and plugin.get("version") != manifest.get("version"):
                rep.add("plugin", "marketplace.json version differs from plugin.json version")


def check_frontmatter(root: Path, rep: Report) -> None:
    reserved = {"init", "review", "commit", "help", "clear", "compact", "config", "status"}
    reference = {"huitzo-sdk", "huitzo-manifest", "huitzo-dashboard-sdk", "cli-non-interactive",
                 "huitzo-platform", "huitzo-methodology"}
    for skill in sorted((root / "claude" / "skills").glob("*/SKILL.md")):
        fm = frontmatter(skill)
        rel = skill.relative_to(root)
        if skill.parent.name in reserved:
            rep.add("frontmatter", f"{rel}: skill name '{skill.parent.name}' shadows a Claude Code built-in")
        if skill.parent.name not in reference and fm.get("disable-model-invocation", "").lower() != "true":
            rep.add("frontmatter", f"{rel}: workflow skills must set disable-model-invocation: true")
        if skill.parent.name in reference and fm.get("disable-model-invocation", "").lower() == "true":
            rep.add("frontmatter", f"{rel}: reference skills must stay model-invocable")
        if fm.get("name") != skill.parent.name:
            rep.add("frontmatter", f"{rel}: name '{fm.get('name')}' != folder '{skill.parent.name}'")
        desc = fm.get("description", "")
        if not desc:
            rep.add("frontmatter", f"{rel}: missing description")
        elif len(desc) > 1024:
            rep.add("frontmatter", f"{rel}: description longer than 1024 chars")
    for rule in sorted((root / "claude" / "rules").glob("*.md")):
        if rule.name == "00-huitzo-core.md":
            continue
        fm = frontmatter(rule)
        paths_value = fm.get("paths", "").strip()
        rel = rule.relative_to(root)
        if not paths_value or paths_value in {"**", "- **", '"**"'}:
            rep.add("frontmatter", f"{rel}: rule needs a non-empty, non-'**' paths: frontmatter (only 00-huitzo-core.md is always-on)")
    for agent in sorted((root / "claude" / "agents").glob("*.md")):
        fm = frontmatter(agent)
        rel = agent.relative_to(root)
        if not fm.get("name"):
            rep.add("frontmatter", f"{rel}: missing name")
        elif fm["name"] != agent.stem:
            rep.add("frontmatter", f"{rel}: name '{fm['name']}' != file stem '{agent.stem}'")
        if not fm.get("description"):
            rep.add("frontmatter", f"{rel}: missing description")


def check_text(root: Path, rep: Report) -> None:
    skip = {".git", "node_modules", "__pycache__", ".venv", "venv"}
    self_path = Path(__file__).resolve()
    for path in iter_text_files(root, skip):
        if path.resolve() == self_path:
            continue
        rel = str(path.relative_to(root)).replace(os.sep, "/")
        text = path.read_text(encoding="utf-8", errors="replace")
        for label, pat in BOUNDARY_PATTERNS:
            for m in pat.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                rep.add("boundary", f"{rel}:{line}: {label}: {m.group(0)!r}")
        for m in DOCS_LINK_RE.finditer(text):
            slug = m.group(1).split("#", 1)[0]
            if slug not in PUBLIC_DOC_SLUGS:
                line = text.count("\n", 0, m.start()) + 1
                rep.add("docs-link", f"{rel}:{line}: not a public docs page: {m.group(0)}")
        for label, pat in STALE_PATTERNS:
            if label == "mcpServers in settings.json" and not rel.endswith("settings.json"):
                continue
            if label.startswith("builtin-shadowing") and "dashboard" in rel:
                continue  # the dashboard SDK ships its own TimeoutError class (TypeScript)
            if rel == "CHANGELOG.md" or rel.startswith("scripts/") or rel.startswith("tests/"):
                continue  # validators and tests name the wrong tokens on purpose
            for m in pat.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                line_start = text.rfind("\n", 0, m.start()) + 1
                line_end = text.find("\n", m.start())
                line_text = text[line_start: line_end if line_end != -1 else len(text)]
                # Convention (README "Anti-patterns"): a line carrying ❌ is a deliberate
                # "do not write this" example and is exempt from the stale-token check.
                if "\u274c" in line_text:
                    continue
                rep.add("stale", f"{rel}:{line}: {label}: {m.group(0)!r}")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default=".", help="repo root (default: cwd)")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    if not (root / "claude").is_dir() or not (root / "profiles").is_dir():
        print(f"error: {root} does not look like pack-claude-env (need claude/ and profiles/)", file=sys.stderr)
        return 2
    rep = Report()
    check_symlinks(root, rep)
    check_profiles(root, rep)
    check_plugin(root, rep)
    check_zero_shell(root, rep)
    check_frontmatter(root, rep)
    check_text(root, rep)
    check_stamps(root, rep)
    if rep.findings:
        print(f"validate_env: {len(rep.findings)} finding(s)")
        for f in rep.findings:
            print("  " + f)
        return 1
    print("validate_env: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
