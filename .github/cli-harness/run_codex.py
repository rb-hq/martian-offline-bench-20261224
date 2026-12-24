#!/usr/bin/env python3
"""Raw Codex CLI reviewer. No provider credentials in this process."""
from enum import Enum
import json
import os
import pathlib
import re
import selectors
import signal
import subprocess
import tempfile
import time

VERSION = "0.180.0"
MODEL = "deepseek-flash"
EFFORT = "max"
MAX_SECONDS = 2400
MAX_EVENTS = 4000
MAX_LINE = 4 * 1024 * 1024
MAX_OUTPUT = 256 * 1024
SHA = re.compile(r"[0-9a-f]{40}")

class FailureReason(Enum):
    ELAPSED = "elapsed_time"
    OUTPUT_TIMEOUT = "output_timeout"
    INCOMPLETE_EVENT = "incomplete_event"
    EVENT_SIZE = "event_size_limit"
    EVENT_COUNT = "event_count_limit"
    EVENT_JSON = "invalid_event_json"
    FAILED_TURN = "failed_turn"
    SECOND_TURN = "unexpected_second_turn"
    UNSAFE_TOOL = "unsafe_tool"
    EXIT = "unsuccessful_exit"
    MISSING_FINAL = "missing_final"
    FINAL_FILE = "missing_or_oversize_final_file"
    RECEIPT_MISMATCH = "receipt_mismatch"

class ReviewFailure(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason.value)

def required(name):
    value = os.environ.get(name)
    if not value:
        raise ValueError("missing " + name)
    return value

def config(home, url, token, catalog, server, case, diff):
    # Values are serialized, never interpolated as raw TOML, never printed.
    path = home / "config.toml"
    path.write_text(
        'model = ' + json.dumps(MODEL) + '\n'
        'model_provider = "benchmark"\n'
        'model_reasoning_effort = "max"\n'
        'approval_policy = "never"\n'
        'sandbox_mode = "read-only"\n'
        'project_doc_max_bytes = 0\n'
        'model_catalog_json = ' + json.dumps(str(catalog)) + '\n'
        '[model_providers.benchmark]\n'
        'name = "benchmark"\n'
        'base_url = ' + json.dumps(url) + '\n'
        'wire_api = "responses"\n'
        'experimental_bearer_token = ' + json.dumps(token) + '\n'
        '[mcp_servers.benchmark_source]\n'
        'command = "python3"\n'
        'args = [' + json.dumps(str(server)) + ']\n'
         'required = true\n'
        'enabled_tools = ["get_diff", "list_files", "read_file", "search"]\n'
        'default_tools_approval_mode = "prompt"\n'
        'tools = { get_diff = { approval_mode = "approve" }, list_files = { approval_mode = "approve" }, read_file = { approval_mode = "approve" }, search = { approval_mode = "approve" } }\n'
        'env = { CASE_DIR = '  + json.dumps(str(case)) + ', CASE_DIFF_FILE = ' + json.dumps(str(diff)) + ' }\n'
    )
    path.chmod(0o600)
    return path

def monitor(command, env, cwd, prompt, log, last):
    done = None
    final = None
    n = 0
    with log.open("wb") as err, subprocess.Popen(
        command, cwd=cwd, env=env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=err, start_new_session=True,
        bufsize=0,
    ) as proc:
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
            deadline = time.monotonic() + MAX_SECONDS
            selector = selectors.DefaultSelector()
            selector.register(proc.stdout, selectors.EVENT_READ)
            pending = b""
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ReviewFailure(FailureReason.ELAPSED)
                if not selector.select(remaining):
                    raise ReviewFailure(FailureReason.OUTPUT_TIMEOUT)
                block = os.read(proc.stdout.fileno(), 65536)
                if not block:
                    if pending:
                        raise ReviewFailure(FailureReason.INCOMPLETE_EVENT)
                    break
                pending += block
                if len(pending) > MAX_LINE and b"\n" not in pending:
                    raise ReviewFailure(FailureReason.EVENT_SIZE)
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    if len(line) > MAX_LINE:
                        raise ReviewFailure(FailureReason.EVENT_SIZE)
                    n += 1
                    if n > MAX_EVENTS:
                        raise ReviewFailure(FailureReason.EVENT_COUNT)
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeError):
                        raise ReviewFailure(FailureReason.EVENT_JSON) from None
                    if not isinstance(event, dict):
                        raise ReviewFailure(FailureReason.EVENT_JSON)
                    kind = event.get("type")
                    if kind in ("turn.failed", "error"):
                        raise ReviewFailure(FailureReason.FAILED_TURN)
                    if kind == "turn.completed":
                        if done is not None:
                            raise ReviewFailure(FailureReason.SECOND_TURN)
                        done = event.get("usage", {})
                        if not isinstance(done, dict):
                            raise ReviewFailure(FailureReason.EVENT_JSON)
                    if kind == "item.completed":
                        item = event.get("item", {})
                        if not isinstance(item, dict):
                            raise ReviewFailure(FailureReason.EVENT_JSON)
                        if item.get("type") in ("command_execution", "file_change", "web_search"):
                            raise ReviewFailure(FailureReason.UNSAFE_TOOL)
                        if item.get("type") == "agent_message":
                            final = item.get("text")
            try:
                exit_code = proc.wait(timeout=max(1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise ReviewFailure(FailureReason.OUTPUT_TIMEOUT) from None
            if exit_code != 0:
                raise ReviewFailure(FailureReason.EXIT)
            if done is None or not isinstance(final, str) or not final.strip():
                raise ReviewFailure(FailureReason.MISSING_FINAL)
            if not last.is_file() or last.stat().st_size > MAX_OUTPUT:
                raise ReviewFailure(FailureReason.FINAL_FILE)
            if last.read_text().strip() != final.strip():
                raise ReviewFailure(FailureReason.RECEIPT_MISMATCH)
            keys = ("input_tokens", "cached_input_tokens", "output_tokens")
            usage = {k: done[k] for k in keys if type(done.get(k)) is int and done[k] >= 0}
            return final, usage
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()

def main():
    case = pathlib.Path(required("CASE_DIR")).resolve(strict=True)
    base, head = required("BASE_SHA"), required("HEAD_SHA")
    if not SHA.fullmatch(base) or not SHA.fullmatch(head):
        raise ValueError("invalid case commit")
    if os.environ.get("MODEL", MODEL) != MODEL:
        raise ValueError("wrong requested model")
    prompt = pathlib.Path(required("PROMPT_FILE")).read_bytes()
    if not prompt or len(prompt) > MAX_OUTPUT:
        raise ValueError("invalid trusted prompt")
    output = pathlib.Path(required("OUTPUT_FILE"))
    if output.exists():
        raise ValueError("refusing existing review result")
    proxy = required("BENCHMARK_BASE_URL")
    fake = required("BENCHMARK_FAKE_TOKEN")
    if not re.fullmatch(r"benchmark-[0-9a-f]{32,64}", fake):
        raise ValueError("expected scoped fake proxy token")
    if not re.fullmatch(r"http://[a-zA-Z0-9.-]+:[0-9]+/v1", proxy):
        raise ValueError("expected isolated HTTP proxy URL")
    source_catalog = pathlib.Path(required("BENCHMARK_MODEL_CATALOG"))
    with tempfile.TemporaryDirectory(prefix="raw-codex-review-") as td:
        tmp = pathlib.Path(td)
        home = tmp / "home"; home.mkdir(mode=0o700)
        codexhome = home / ".codex"; codexhome.mkdir(mode=0o700)
        catalog = codexhome / "models.json"
        # Trusted, credential-free catalog provided by orchestration.
        models = json.loads(source_catalog.read_text())
        entries = [m for m in models["models"] if m.get("slug") == MODEL]
        if len(entries) != 1:
            raise ValueError("model catalog lacks unique target")
        entry = dict(entries[0])
        # Constrain the same model to the common direct, read-only MCP surface.
        entry.update(tool_mode="direct", experimental_supported_tools=[],
                     node_repl_disabled=True, use_responses_lite=False,
                     supports_search_tool=False, include_skills_usage_instructions=False,
                     include_plugin_usage_instructions=False, include_apps_usage_instructions=False,
                     default_reasoning_level=EFFORT, apply_patch_tool_type=None,
                     input_modalities=["text"])
        catalog.write_text(json.dumps({"models": [entry]}))
        server=pathlib.Path(__file__).with_name("source_mcp.py").resolve(strict=True)
        diff=pathlib.Path(required("CASE_DIFF_FILE")).resolve(strict=True)
        config(codexhome, proxy, fake, catalog, server, case, diff)
        env = {
            "PATH": os.environ["PATH"], "HOME": str(home),
            "CODEX_HOME": str(codexhome), "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(home / ".cache"), "LANG": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        version = subprocess.check_output(["codex", "--version"], env=env, cwd=tmp, stderr=subprocess.DEVNULL).decode().strip()
        if version != "codex-cli " + VERSION:
            raise ValueError("unexpected codex version")
        last = tmp / "final.txt"
        cmd = [
            "codex", "exec", "--ephemeral", "--strict-config", "--ignore-rules",
            "--skip-git-repo-check", "--no-read-memories", "--no-subagents", "--web-search", "disabled",
            "--disable", "hooks", "--disable", "shell_tool", "--disable", "code_mode", "--sandbox", "read-only", "--effort", EFFORT,
            "-c", 'model_reasoning_effort="max"', "--color", "never", "--json",
            "--output-last-message", str(last), "-"
        ]
        text, usage = monitor(cmd, env, tmp, prompt, tmp / "stderr", last)
        if fake in text:
            raise ValueError("proxy token in result")
        receipt = {"tool": "raw-codex", "head": head, "base": base,
                   "review_text": text, "model": MODEL, "requested_effort": "ultra", "cli_effort": EFFORT,
                   "cli_version": VERSION, "usage": usage}
        # Actual effective upstream model and effort must be verified by trusted proxy receipts.
        with output.open("x") as f:
            json.dump(receipt, f, ensure_ascii=False)
            f.write("\n")
    print("completed raw codex review")

if __name__ == "__main__":
    try:
        main()
    except ReviewFailure as exc:
        raise SystemExit("raw codex review incomplete: " + exc.reason.value) from None
    except (ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError):
        # No raw model output or gateway error bodies in public logs.
        raise SystemExit("raw codex review incomplete")
