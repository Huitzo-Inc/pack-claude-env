#!/usr/bin/env python3
# Copyright (c) 2026 Huitzo Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Huitzo-Source-Available

"""
Module: scripts.check_api_surface
Description: Executable accuracy check. Installs the exact public package
    versions this environment documents and asserts that every API fact the
    reference skills teach is true against the real packages — signatures,
    keyword arguments, defaults, exception names, exports and the shipped
    `hz-*` CSS primitives. Grep-based validation cannot catch a wrong kwarg or
    a renamed class; this can.

    Needs network (PyPI + npm), `python3 -m venv`, and `npm`. Exit 0 when every
    assertion holds, 1 otherwise, 2 when a prerequisite is missing.

    Pinned versions live in VERSIONS below and must match the "Verified
    against" lines in claude/skills/*/SKILL.md (validate_env.py cross-checks).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
from pathlib import Path

VERSIONS = {
    "huitzo-sdk": "1.17.0",
    "@huitzo/dashboard-sdk-react": "7.0.0",
    "@huitzo/dashboard-sdk": "0.7.0",
}

# Exact hz-* class set the dashboard reference teaches. Anything the stylesheet
# ships that is missing here is reported as a warning; anything here that the
# stylesheet does not ship is an error (that is how `hz-arch` slipped through).
EXPECTED_HZ_CLASSES = {
    "hz-card", "hz-card--lg", "hz-card--md", "hz-card--accent", "hz-card--success", "hz-card--warning",
    "hz-stat__number", "hz-stat__number--success", "hz-stat__number--warning",
    "hz-rail", "hz-step", "hz-step__badge",
    "hz-terminal", "hz-terminal__header", "hz-terminal__dots", "hz-terminal__dot", "hz-terminal__label",
    "hz-terminal__body", "hz-terminal__prompt", "hz-terminal__output", "hz-terminal__copy",
    "hz-terminal__copy--ok",
    "hz-btn", "hz-btn--primary", "hz-btn--secondary", "hz-btn--ghost",
    "hz-eyebrow", "hz-eyebrow--accent",
    "hz-kbd", "hz-code", "hz-form",
}
EXPECTED_HZ_FAMILIES = ("hz-tf", "hz-dashboard", "hz-form")
NEVER_SHIPPED = {"hz-arch"}

EXPECTED_REACT_EXPORTS = {
    "HuitzoProvider", "useHuitzo", "useCommand", "useStreamingCommand", "useHubContext", "useLocale",
    "useHubNavigation", "useRealtime", "useHubActions", "useHubBreadcrumbs", "usePacks",
    "useConnectionStatus", "DashboardTile", "DashboardInfoBlock", "TileGlyphIcon", "resolveTileIdentity",
    "Dashboard", "Form", "TemplateFrame", "useTemplateCommand", "CommandPollOptions",
}

# Core (@huitzo/dashboard-sdk) names the dashboard reference teaches for
# non-React use and error handling.
EXPECTED_CORE_EXPORTS = {
    "HuitzoClient", "HuitzoError", "ErrorCode", "isCommandReceipt", "isTerminalTaskStatus",
    "TasksApi", "TaskExpiredError", "CommandError", "AuthenticationError",
    "HuitzoClientOptions", "TokenAccessor", "PollTaskOptions",
}

PY_ASSERTIONS = r'''
import asyncio, inspect, re, sys, typing
from pathlib import Path
import huitzo_sdk
from huitzo_sdk import command, Context
from huitzo_sdk import errors as E
from huitzo_sdk.command import command as _cmd

failures = []
def check(cond, msg):
    if not cond:
        failures.append(msg)

sig = inspect.signature(_cmd)
params = sig.parameters
check("name" in params and "namespace" in params, "@command must take name and namespace")
check(params["queue"].default == "medium", f"queue default should be 'medium', got {params['queue'].default!r}")
check(params["timeout"].default == 60, "timeout default should be 60")
check(params["retries"].default == 3, "retries default should be 3")
check("streaming" in params, "@command should accept streaming=")
check("description" in params, "@command should accept description=")
try:
    from huitzo_sdk.types import QueueName
    args = typing.get_args(QueueName)
    check(set(args) == {"fast", "medium", "long"}, f"QueueName should be fast|medium|long, got {args}")
except ImportError as exc:
    failures.append(f"QueueName import failed: {exc}")

for name in ["CommandTimeoutError", "PackPermissionError", "ValidationError", "CommandError",
             "StorageError", "SecretsError", "ExternalAPIError", "IntegrationError",
             "HTTPSecurityError", "ConfigurationError"]:
    check(hasattr(E, name), f"huitzo_sdk.errors.{name} missing")
check(not hasattr(E, "TimeoutError") or E.TimeoutError is not getattr(E, "CommandTimeoutError", None),
      "errors should not alias builtin TimeoutError")

from huitzo_sdk.integrations.llm import LLMClient
for meth in ("complete", "chat", "stream"):
    p = inspect.signature(getattr(LLMClient, meth)).parameters
    check("profile" in p, f"LLMClient.{meth} should accept profile=")
    check("model" not in p, f"LLMClient.{meth} must not accept model=")
check(asyncio.iscoroutinefunction(LLMClient.complete), "LLMClient.complete should be async")

from huitzo_sdk.integrations.telegram import TelegramClient
p = inspect.signature(TelegramClient.send).parameters
check("chat_id" in p and "message" in p, "TelegramClient.send(chat_id=, message=)")
check(not hasattr(TelegramClient, "send_message"), "TelegramClient.send_message should not exist")

from huitzo_sdk.integrations.secrets import SecretsClient
for meth in ("require", "get", "exists"):
    check(asyncio.iscoroutinefunction(getattr(SecretsClient, meth)), f"SecretsClient.{meth} should be async")

from huitzo_sdk.storage.client import StorageClient
for meth in ("save", "get", "delete", "exists", "list", "save_many", "get_many", "delete_many", "query"):
    check(hasattr(StorageClient, meth), f"StorageClient.{meth} missing")
check(not hasattr(StorageClient, "set"), "StorageClient.set should not exist (use save)")
p = inspect.signature(StorageClient.save).parameters
check(p["scope"].default == "user", "StorageClient.save scope default should be 'user'")

from huitzo_sdk.integrations.log import LogClient
check(not asyncio.iscoroutinefunction(LogClient.info), "LogClient.info should be sync")

from huitzo_sdk.integrations.ssh import SSHClient
p = inspect.signature(SSHClient.run).parameters
check("target" in p and "command" in p and p["timeout"].default == 30, "SSHClient.run(target, command, *, timeout=30)")

from huitzo_sdk.integrations.files import FileClient
for meth in ("read", "write", "delete", "move", "copy", "info", "list", "exists", "get_url"):
    check(hasattr(FileClient, meth), f"FileClient.{meth} missing")

from huitzo_sdk.manifest import permissions as P
tokens = {t.value for t in P.PermissionToken}
expected_tokens = {"storage:read", "storage:write", "files:read", "files:write", "files:delete",
                   "llm:complete", "llm:stream", "http:request", "email:send", "telegram:send",
                   "mcp:call", "ssh:execute", "exec:local", "tts:synthesize", "db:access"}
check(tokens == expected_tokens, f"permission tokens differ: missing={expected_tokens - tokens} extra={tokens - expected_tokens}")
check(callable(getattr(P, "parse_permission", None)), "parse_permission should be importable")

from huitzo_sdk.manifest.models import CommandSpec, PackManifest
check("enabled" not in CommandSpec.model_fields, "CommandSpec has no 'enabled' field")
check(CommandSpec.model_fields["queue"].default == "medium", "CommandSpec.queue default medium")
check("policy" in PackManifest.model_fields and PackManifest.model_fields["policy"].is_required(), "policy card is required")
check(PackManifest.model_config.get("extra") == "forbid", "PackManifest uses extra=forbid")

for c in ("llm", "http", "email", "telegram", "tts", "files", "ssh", "db", "storage", "commands",
          "secrets", "log", "cron", "pipeline", "mcp", "integrations"):
    check(hasattr(Context, c), f"Context.{c} property missing")

# --- facts added or corrected for the 1.17.0 refresh (each block is a doc claim;
# a renamed or removed symbol fails its own block instead of hiding the others) ---

def _section(label, fn):
    try:
        fn()
    except Exception as exc:
        failures.append(f"{label}: could not check against huitzo-sdk: {type(exc).__name__}: {exc}")


def _check_storage_collection():
    # ctx.storage.collection(name, Model, *, scope=, key_prefix=): both keyword
    # args required, returns the typed accessor; scope matches the manifest.
    p = inspect.signature(StorageClient.collection).parameters
    check(list(p) == ["self", "name", "model", "scope", "key_prefix"],
          f"StorageClient.collection params should be (self, name, model, *, scope, key_prefix), got {list(p)}")
    for kw in ("scope", "key_prefix"):
        check(p[kw].kind is inspect.Parameter.KEYWORD_ONLY and p[kw].default is inspect.Parameter.empty,
              f"StorageClient.collection {kw}= must be a required keyword argument")
    from huitzo_sdk.storage.collection import Collection, CollectionScope
    check(set(typing.get_args(CollectionScope)) == {"user", "tenant", "pack"},
          f"CollectionScope should be user|tenant|pack, got {typing.get_args(CollectionScope)}")
    for meth in ("get", "save", "delete", "exists", "ids", "all", "key"):
        check(hasattr(Collection, meth), f"Collection.{meth} missing (docs teach it)")
    # ctx.storage.transaction(): an async context manager.
    check("AsyncContextManager" in str(inspect.signature(StorageClient.transaction).return_annotation),
          "StorageClient.transaction() should return an async context manager")
    # tenant scope is partitioned per pack — docs teach "no pack ever sees
    # another pack's tenant keys".
    from huitzo_sdk.storage.namespace import StorageNamespace
    check("partitioned per pack" in (StorageNamespace.__doc__ or ""),
          "docs teach tenant scope is partitioned per pack; StorageNamespace no longer says so — re-verify")


def _check_llm_generate():
    # ctx.llm.generate(..., schema=Model, schema_retries=) -> LLMResult with .parsed.
    p = inspect.signature(LLMClient.generate).parameters
    check("schema" in p and "schema_retries" in p, "LLMClient.generate should accept schema= and schema_retries=")
    check(p["schema_retries"].default == 2, f"schema_retries default should be 2, got {p['schema_retries'].default!r}")
    from huitzo_sdk.integrations import llm as _llm
    check(_llm.MAX_SCHEMA_RETRIES == 3, f"MAX_SCHEMA_RETRIES should be 3 (docs say 0-3), got {_llm.MAX_SCHEMA_RETRIES}")
    from huitzo_sdk.integrations.llm import LLMResult
    check("parsed" in getattr(LLMResult, "__dataclass_fields__", {}) or getattr(LLMResult, "parsed", None) is not None,
          "LLMResult.parsed missing (docs teach result.parsed)")


def _check_tts_batch():
    # ctx.tts.synthesize_batch is real: the client method and the fixture
    # backend's implementation.
    from huitzo_sdk.integrations.tts import (
        TTSClient, TTSBackend, SUPPORTED_OUTPUT_FORMATS, MAX_BATCH_SEGMENTS, MAX_BATCH_CHARACTERS)
    check(set(SUPPORTED_OUTPUT_FORMATS) == {"mp3_44100_64", "mp3_44100_128"},
          f"SUPPORTED_OUTPUT_FORMATS changed: {SUPPORTED_OUTPUT_FORMATS}")
    check(MAX_BATCH_SEGMENTS == 500 and MAX_BATCH_CHARACTERS == 200000,
          f"batch ceilings changed: docs teach 500 segments / 200000 characters, got {MAX_BATCH_SEGMENTS}/{MAX_BATCH_CHARACTERS}")
    p = inspect.signature(TTSClient.synthesize_batch).parameters
    check("segments" in p and p["voice_id"].kind is inspect.Parameter.KEYWORD_ONLY,
          "TTSClient.synthesize_batch(segments, *, voice_id, ...) signature changed")
    from huitzo_sdk.integrations._fixture_backends import FixtureTTSBackend
    check(FixtureTTSBackend.synthesize_batch is not TTSBackend.synthesize_batch,
          "docs teach synthesize_batch is implemented by platform backends, not a type contract")


def _check_mcp_family():
    # The MCP error family is exported from top-level huitzo_sdk (no public
    # MCP client class).
    for n in ("MCPError", "MCPConnectionError", "MCPToolError", "MCPTimeoutError", "MCPSchemaError"):
        check(hasattr(huitzo_sdk, n) and n in huitzo_sdk.__all__,
              f"{n} should be exported from top-level huitzo_sdk (docs teach that)")
    check(issubclass(E.MCPError, E.IntegrationError), "MCPError should derive from IntegrationError")
    # Error-tree details: LLMError kwargs are all optional; ExtensionNotAvailable
    # is not retryable.
    p = inspect.signature(E.LLMError.__init__).parameters
    required = [n for n, q in p.items() if n != "self" and q.default is inspect.Parameter.empty]
    check(not required, f"LLMError kwargs should all be optional; required: {required}")
    check(E.ExtensionNotAvailable.retryable is False, "ExtensionNotAvailable should default retryable=False (docs say so)")
    check(E.MCPError.retryable is True, "MCPError should default retryable=True")


def _check_testing_module():
    # huitzo_sdk.testing exists (docs teach the harness and scenario replay).
    import huitzo_sdk.testing as T
    want = {"Harness", "Stubs", "run_scenarios", "record_scenario", "load_pack", "freeze"}
    check(want <= set(T.__all__), f"huitzo_sdk.testing exports changed: missing={sorted(want - set(T.__all__))}")


def _check_manifest_state():
    # state + declarations are top-level keys; data_types is gone; commands
    # carry reads/writes/returns/calls.
    from huitzo_sdk.manifest.models import StateSection, StateCollection
    check("data_types" not in PackManifest.model_fields, "data_types should no longer be a top-level manifest key")
    check("state" in PackManifest.model_fields, "state should be a top-level manifest key")
    check("declarations" in PackManifest.model_fields, "declarations should be a top-level manifest key")
    check(PackManifest.model_fields["declarations"].default == "advisory",
          "declarations default should be 'advisory'")
    check(set(typing.get_args(PackManifest.model_fields["declarations"].annotation)) == {"strict", "advisory"},
          "declarations should be Literal strict|advisory")
    check(set(StateSection.model_fields) == {"collections"},
          f"StateSection fields changed: {sorted(StateSection.model_fields)}")
    check(set(StateCollection.model_fields) == {"name", "scope", "key_prefix", "model", "description"},
          f"StateCollection fields changed: {sorted(StateCollection.model_fields)}")
    check(set(typing.get_args(StateCollection.model_fields["scope"].annotation)) == {"user", "tenant", "pack"},
          "state collection scope should be user|tenant|pack")
    check(not StateCollection.model_fields["description"].is_required(),
          "state collection description should be optional")
    for fld in ("reads", "writes", "calls"):
        check(fld in CommandSpec.model_fields and CommandSpec.model_fields[fld].default_factory is list,
              f"CommandSpec.{fld} should default to an empty list")
    check("returns" in CommandSpec.model_fields and not CommandSpec.model_fields["returns"].is_required(),
          "CommandSpec.returns should be an optional class ref")


def _check_manifest_key_table():
    # The skill's top-level key table must equal PackManifest.model_fields exactly.
    skill_text = (Path(sys.argv[1]) / "claude" / "skills" / "huitzo-manifest" / "SKILL.md").read_text(encoding="utf-8")
    section = skill_text.split("## Top-level sections", 1)[1].split("\n## ", 1)[0]
    table = set(re.findall(r"^\|\s*`([a-z_]+)`\s*\|", section, re.M))
    model_keys = set(PackManifest.model_fields)
    check(table == model_keys,
          f"manifest key table != PackManifest.model_fields: missing={sorted(model_keys - table)} extra={sorted(table - model_keys)}")


for _label, _fn in (
    ("storage.collection/transaction", _check_storage_collection),
    ("llm.generate(schema=, schema_retries=)", _check_llm_generate),
    ("tts.synthesize_batch", _check_tts_batch),
    ("MCP error family", _check_mcp_family),
    ("huitzo_sdk.testing", _check_testing_module),
    ("manifest state/declarations", _check_manifest_state),
    ("manifest key table", _check_manifest_key_table),
):
    _section(_label, _fn)

print("\n".join(failures))
'''


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def check_python(tmp: Path) -> list[str]:
    venv = tmp / "venv"
    r = run([sys.executable, "-m", "venv", str(venv)])
    if r.returncode != 0:
        return [f"venv creation failed: {r.stderr.strip()}"]
    pip = venv / "bin" / "pip"
    py = venv / "bin" / "python"
    r = run([str(pip), "install", "-q", f"huitzo-sdk=={VERSIONS['huitzo-sdk']}"])
    if r.returncode != 0:
        return [f"pip install huitzo-sdk failed: {r.stderr.strip()[-400:]}"]
    script = tmp / "assert_sdk.py"
    script.write_text(textwrap.dedent(PY_ASSERTIONS))
    repo_root = str(Path(__file__).resolve().parents[1])
    r = run([str(py), str(script), repo_root])
    if r.returncode != 0:
        return [f"assertion script crashed: {r.stderr.strip()[-600:]}"]
    return [line for line in r.stdout.splitlines() if line.strip()]


# Tokens the stylesheet must declare on `:root` inside the cascade layer. This
# is the white-label mechanism, not a wording check: `@layer huitzo-tokens`
# loses to the Hub's unlayered declarations of the same properties, and `:root`
# is what makes them resolve document-wide. The `.huitzo-dashboard` wrapper is
# the CSS scope selector for a dashboard's own styles — it declares no tokens, and
# several docs used to claim it did.
TOKEN_LAYER = "huitzo-tokens"
LAYER_ROOT_TOKENS = {"--color-bg-primary", "--color-text-primary", "--color-accent", "--color-border"}


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _css_block(css: str, at: int) -> str | None:
    """Body of the brace-balanced block opening at the first `{` at/after `at`."""
    start = css.find("{", at)
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(css)):
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
            if depth == 0:
                return css[start + 1 : i]
    return None


def check_token_mechanism(css_text: str) -> list[str]:
    """Assert WHERE tokens are declared, so the docs that explain it stay true.

    Goes red if the SDK ever moves tokens under `.huitzo-dashboard` (which
    would make the wrapper load-bearing for `var(--color-*)`) or drops the
    cascade layer (which would break Hub white-labeling).
    """
    problems: list[str] = []
    css = _strip_css_comments(css_text)

    layer = re.search(rf"@layer\s+{TOKEN_LAYER}\b", css)
    if not layer:
        return [f"tokens.css: no `@layer {TOKEN_LAYER}` block — white-label inheritance "
                f"no longer works by layering; every doc explaining it is now wrong"]
    layer_body = _css_block(css, layer.end())
    if layer_body is None:
        return [f"tokens.css: `@layer {TOKEN_LAYER}` block is unbalanced"]

    root = re.search(r"(?:\A|[{};])\s*:root\s*\{", layer_body)
    root_body = _css_block(layer_body, root.end() - 1) if root else None
    if root_body is None:
        problems.append(f"tokens.css: no `:root` rule inside `@layer {TOKEN_LAYER}` — tokens no "
                        f"longer resolve document-wide")
    else:
        declared = set(re.findall(r"(--[a-zA-Z0-9-]+)\s*:", root_body))
        missing = sorted(LAYER_ROOT_TOKENS - declared)
        if missing:
            problems.append(f"tokens.css: `:root` inside `@layer {TOKEN_LAYER}` no longer declares "
                            f"{missing} — find where they moved before trusting the token docs")

    for rule in re.finditer(r"(?:\A|[{};])\s*([^{}@;]*\.huitzo-dashboard[^{}@;]*)\{", css):
        body = _css_block(css, rule.end() - 1) or ""
        if re.search(r"--[a-zA-Z0-9-]+\s*:", body):
            problems.append(f"tokens.css: rule `{rule.group(1).strip()}` declares custom properties "
                            f"— the wrapper class is now load-bearing for tokens; docs that call it "
                            f"a pure CSS scope selector must be rewritten")
    return problems


def check_npm(tmp: Path) -> list[str]:
    problems: list[str] = []
    if not shutil.which("npm"):
        return ["npm not available"]
    for pkg in ("@huitzo/dashboard-sdk-react", "@huitzo/dashboard-sdk"):
        spec = f"{pkg}@{VERSIONS[pkg]}"
        r = run(["npm", "pack", spec, "--pack-destination", str(tmp)], cwd=tmp)
        if r.returncode != 0:
            problems.append(f"npm pack {spec} failed: {r.stderr.strip()[-300:]}")
            continue
        tgz = tmp / r.stdout.strip().splitlines()[-1]
        with tarfile.open(tgz) as tf:
            names = tf.getnames()
            label = "react package" if pkg.endswith("react") else "core package"
            expected = EXPECTED_REACT_EXPORTS if pkg.endswith("react") else EXPECTED_CORE_EXPORTS
            dts = [n for n in names if n.endswith("index.d.ts") or n.endswith("index.d.mts")]
            if not dts:
                problems.append(f"{label}: no index.d.ts in tarball")
            else:
                text = tf.extractfile(dts[0]).read().decode("utf-8", "replace")
                exported = set(re.findall(r"\b(?:export\s+(?:declare\s+)?(?:function|const|class|type|interface)\s+|\bexport\s*\{[^}]*\b)([A-Za-z_][A-Za-z0-9_]*)", text))
                # export { a, b as c } lists — collect every identifier inside export braces
                for block in re.findall(r"export\s*\{([^}]*)\}", text):
                    for ident in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:,|$|as)", block):
                        exported.add(ident)
                missing = sorted(expected - exported)
                if missing:
                    problems.append(f"{label}: documented exports not found in d.ts: {missing}")
            if pkg.endswith("react"):
                css = [n for n in names if n.endswith("tokens.css")]
                if not css:
                    problems.append("react package: no tokens.css in tarball")
                else:
                    css_text = tf.extractfile(css[0]).read().decode("utf-8", "replace")
                    shipped = set(re.findall(r"\.(hz-[a-z0-9_-]+)", css_text))
                    missing = sorted(EXPECTED_HZ_CLASSES - shipped)
                    if missing:
                        problems.append(f"documented hz-* classes not shipped: {missing}")
                    for fam in EXPECTED_HZ_FAMILIES:
                        if not any(c == fam or c.startswith(fam + "__") for c in shipped):
                            problems.append(f"expected primitive family not shipped: {fam}")
                    leaked = sorted(NEVER_SHIPPED & shipped)
                    if leaked:
                        problems.append(f"classes assumed never-shipped now exist, update docs: {leaked}")
                    problems.extend(check_token_mechanism(css_text))
                    extra = sorted(c for c in shipped - EXPECTED_HZ_CLASSES
                                   if not any(c == f or c.startswith(f + "__") for f in EXPECTED_HZ_FAMILIES))
                    if extra:
                        print(f"warning: stylesheet ships undocumented hz-* classes: {extra}")
    return problems


def main() -> int:
    if not shutil.which("npm"):
        print("check_api_surface: npm missing", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="huitzo-surface-") as tmp:
        problems = check_python(Path(tmp)) + check_npm(Path(tmp))
    if problems:
        print(f"check_api_surface: {len(problems)} problem(s)")
        for p in problems:
            print("  " + p)
        return 1
    print("check_api_surface: every documented API fact holds against the published packages")
    return 0


if __name__ == "__main__":
    sys.exit(main())
