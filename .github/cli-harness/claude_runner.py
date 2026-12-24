#!/usr/bin/env python3
"""Run the pinned Claude Code harness against a trusted, fake-token benchmark proxy."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit, urlunsplit

VERSION = "2.1.358"
MODEL = "deepseek-flash"
EFFORT = "max"  # Platform canonical tier for the public `ultra` alias.
MAX_TURNS = 128
MAX_OUTPUT_TOKENS = 65536
WALL_SECONDS = 40 * 60
MCP_NAME = "benchmark_source"
TOOLS = ("get_diff", "read_file", "list_files", "search")


def required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise ValueError(f"missing required variable: {name}")
    return value


def parse_proxy_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme != "http" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("benchmark proxy must be a trusted internal HTTP endpoint")
    if parsed.path.rstrip("/") != "/v1":
        raise ValueError("benchmark proxy URL must end in /v1")
    # Claude Code's Anthropic SDK appends /v1/messages itself.
    return urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))


def token_count(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("invalid usage count")
    return value


def review_result(data: dict, base: str, head: str) -> dict:
    if data.get("type") != "result" or data.get("subtype") != "success" or data.get("is_error") is not False:
        raise ValueError("Claude Code did not complete the review")
    if data.get("terminal_reason") not in (None, "completed") or data.get("stop_reason") not in (None, "end_turn", "stop_sequence"):
        raise ValueError("Claude Code review ended without a completed response")
    review = data.get("result")
    if not isinstance(review, str) or not review.strip() or len(review) > 200_000:
        raise ValueError("missing or oversized review text")
    if data.get("api_error_status") is not None:
        raise ValueError("Claude Code reported an API error")
    usage_by_model = data.get("modelUsage")
    if not isinstance(usage_by_model, dict) or set(usage_by_model) != {MODEL}:
        raise ValueError("Claude Code model usage does not identify only the requested reviewer model")
    actual = usage_by_model[MODEL]
    if not isinstance(actual, dict) or actual.get("canonicalModel", MODEL) != MODEL:
        raise ValueError("Claude Code reported an unexpected canonical model")
    usage = data.get("usage")
    if not isinstance(usage, dict):
        raise ValueError("Claude Code did not report usage")
    # Exclude CLI-estimated USD, session/user IDs, tool arguments, and raw traces.
    counts = {field: token_count(usage.get(field, 0)) for field in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")}
    counts["input_tokens"] += counts["cache_creation_input_tokens"] + counts["cache_read_input_tokens"]
    return {
        "tool": "claude-code", "cli_version": VERSION, "status": "completed",
        "base": base, "head": head, "review_text": review,
        "model": MODEL, "response_facing_model": MODEL, "requested_effort": "ultra", "cli_effort": EFFORT,
        "effort_evidence": "client requested max; verify provider receipt in trusted proxy audit",
        "usage": {"input_tokens": counts["input_tokens"], "cached_input_tokens": counts["cache_read_input_tokens"], "output_tokens": counts["output_tokens"]},
    }


def run() -> None:
    case = Path(required("CASE_DIR")).resolve(strict=True)
    diff = Path(required("CASE_DIFF_FILE")).resolve(strict=True)
    prompt = Path(required("PROMPT_FILE")).resolve(strict=True).read_text(encoding="utf-8")
    out = Path(required("OUTPUT_FILE"))
    if out.exists():
        raise ValueError("refusing existing review result")
    base, head = required("BASE_SHA"), required("HEAD_SHA")
    if not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base, head)):
        raise ValueError("base and head must be immutable full git object IDs")
    if os.environ.get("MODEL", MODEL) != MODEL or not case.is_dir() or not diff.is_file() or not prompt.strip() or len(prompt.encode("utf-8")) > 256 * 1024:
        raise ValueError("invalid benchmark inputs")
    fake = required("BENCHMARK_FAKE_TOKEN")
    if not re.fullmatch(r"benchmark-[0-9a-f]{32,64}", fake):
        raise ValueError("benchmark proxy requires a synthetic benchmark token, never a provider key")
    endpoint = parse_proxy_url(required("BENCHMARK_BASE_URL"))
    cli = shutil.which("claude")
    if not cli:
        raise ValueError("pinned Claude Code binary is missing")
    mcp = Path(__file__).resolve().with_name("source_mcp.py")
    if not mcp.is_file():
        raise ValueError("trusted MCP reader is missing")
    with tempfile.TemporaryDirectory(prefix="benchmark-claude-") as directory:
        home = Path(directory) / "home"
        home.mkdir(mode=0o700)
        # No inherited auth, GitHub, proxy, plugin, or vendor configuration.
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(home), "TMPDIR": directory, "LANG": "C.UTF-8",
            "ANTHROPIC_API_KEY": fake, "ANTHROPIC_BASE_URL": endpoint,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(MAX_OUTPUT_TOKENS),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        version = subprocess.run([cli, "--version"], env=env, capture_output=True, text=True, check=True, timeout=10).stdout.strip()
        if not re.fullmatch(re.escape(VERSION) + r"(?: \(Claude Code\))?", version):
            raise ValueError("unexpected Claude Code version")
        # Verify exact case head if a checkout with Git metadata is provided. A trusted
        # orchestrator may instead mount a materialized checkout without .git.
        if (case / ".git").exists():
            actual_head = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(case), "rev-parse", "--verify", "HEAD"], env=env, capture_output=True, text=True, check=True, timeout=10).stdout.strip()
            if actual_head != head:
                raise ValueError("case checkout head differs from benchmark HEAD")
        config = {"mcpServers": {MCP_NAME: {"command": sys.executable, "args": [str(mcp)], "env": {"CASE_DIR": str(case), "CASE_DIFF_FILE": str(diff)}}}}
        allowed = ",".join(f"mcp__{MCP_NAME}__{tool}" for tool in TOOLS)
        command = [cli, "--bare", "--restricted", "--strict-mcp-config", "--mcp-config", json.dumps(config),
                   "--setting-sources", "", "--disable-slash-commands", "--no-session-persistence",
                   "--permission-mode", "dontAsk", "--tools", "", "--allowedTools", allowed,
                   "--model", MODEL, "--effort", EFFORT, "--max-turns", str(MAX_TURNS),
                   "--output-format", "json", "--print"]
        # Do not run from an untrusted project, where project config might auto-load.
        proc = subprocess.Popen(command, cwd=directory, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True)
        try:
            stdout, _ = proc.communicate(prompt, timeout=WALL_SECONDS)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        if proc.returncode != 0 or len(stdout) > 2_000_000:
            raise ValueError(f"Claude Code failed to complete (exit={proc.returncode})")
        result = review_result(json.loads(stdout), base, head)
        if fake in result["review_text"]:
            raise ValueError("proxy token in review result")
        with out.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(result, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    try:
        run()
    except (ValueError, OSError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        # Do not print untrusted tool output, API errors, or raw CLI traces.
        print(f"Claude benchmark failed: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)
