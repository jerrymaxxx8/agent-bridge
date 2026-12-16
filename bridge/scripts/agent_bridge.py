#!/usr/bin/env python3
"""agent-bridge: drive native coding-agent CLIs (codex, agy) as sub-agents.

Every run goes through the agent's own non-interactive entry point
(`codex exec`, `agy --print`), so it creates a real native session that can be
continued later from a normal terminal (`codex resume <id>`,
`agy --conversation <id>`) or from any host with `run --resume <id>`.

Subcommands:
  run      dispatch a task (prompt from stdin, --prompt or --prompt-file)
  show     show a run's result, or live progress while it is still running
  list     list recent runs
  cancel   stop a running run
  check    verify the agent CLIs are installed

Arguments after a bare `--` on the `run` command line are passed through to
the agent CLI unchanged.

Only the Python standard library is used (works with macOS /usr/bin/python3).
"""

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

BRIDGE_HOME = Path(
    os.environ.get("AGENT_BRIDGE_HOME") or (Path.home() / ".agents" / "bridge")
).expanduser()
RUNS_DIR = BRIDGE_HOME / "runs"
CONFIG_PATH = BRIDGE_HOME / "config.json"
# One JSON line per dispatched session, naming the parent CLI session (or null) that dispatched it. Read by the
# Agent platform (JustSessions) app to list the session under its parent. Append-only.
LINKS_PATH = BRIDGE_HOME / "links.jsonl"
AGENTS = ("codex", "agy")

DEFAULT_CONFIG = {
    "agents": {
        "codex": {"bin": "codex", "env": {}, "extra_args": []},
        "agy": {"bin": "agy", "env": {}, "extra_args": []},
    },
    "default_timeout": 3600,
    # UTF-8 byte ceiling for inline response printing, auto-selected by caller.
    # Exceeding it prints a short preview (~preview_bytes) plus the response.md path.
    "max_print_bytes": {
        "claude": 15000,
        "codex": 15000,
        "default": 7500,
    },
    "preview_bytes": 1500,
    # --cwd outside the caller's session/workspace dir is refused unless this is true (or --cwd-approved).
    "allow_cwd_override": False,
    # agy: after this many seconds without a stream event, check agy's own conversation store for a
    # stalled stream (see agy_probe). 0 disables the check.
    "stall_seconds": 600,
    # agy's data dir; conversations live in <agy_home>/conversations/<session_id>.db
    "agy_home": "~/.gemini/antigravity-cli",
}

PARENT_ENV_KEYS = (
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_PID",
    "CLAUDE_PROJECT_DIR",
    "CODEX_THREAD_ID",
)
PARENT_ENV_PREFIXES = ("ANTIGRAVITY_",)
FALLBACK_BIN_DIRS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin")

READ_ONLY_PREAMBLE = (
    "[READ-ONLY TASK] Do not create, modify or delete any files during this task, "
    "neither with edit tools nor through shell commands (no redirects into files, "
    "`sed -i`, formatters, package installs, git commit/checkout/stash, etc.). "
    "Investigate and report only.\n\n"
)

# agy has no read-only sandbox in headless mode. This session-only settings
# overlay hard-blocks its file-editing tools; shell writes are discouraged by
# READ_ONLY_PREAMBLE and detected afterwards by the git working-tree check.
AGY_READ_ONLY_SETTINGS = {"permissions": {"deny": ["write_file(/)"]}}
AGY_WRITE_TOOLS = {
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "sed_file",
    "notebook_edit",
}

ACTIVITY_KEEP = 400  # max activity entries kept in result.json

# agy conversation store (see agy_probe). Step types/fields are agy's own protobuf layout.
AGY_STEP_USER = 14  # user message: text at payload field 19.2
AGY_STEP_REPLY = 15  # agent reply: text at 20.1, tool calls at 20.7
AGY_STEP_DONE = 3
STALL_POLL_SECONDS = 30
STALL_SETTLE_SECONDS = 120  # a final reply found in the store must have been stable this long


# --------------------------------------------------------------------------- utils


def die(msg, code=2):
    print(f"agent-bridge: {msg}", file=sys.stderr)
    sys.exit(code)


def now_iso():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def write_json(path, data):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(path))


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def shorten(text, n):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def fmt_duration(sec):
    sec = int(sec or 0)
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_PATH.exists():
        user = read_json(CONFIG_PATH)
        if not isinstance(user, dict):
            die(f"cannot parse {CONFIG_PATH}")
        for key, val in user.items():
            if key == "agents" and isinstance(val, dict):
                for name, acfg in val.items():
                    cfg["agents"].setdefault(name, {}).update(acfg or {})
            elif key == "max_print_bytes" and isinstance(val, dict) and isinstance(cfg.get("max_print_bytes"), dict):
                cfg["max_print_bytes"].update(val)
            else:
                cfg[key] = val
    return cfg


def detect_caller():
    """Identify the host CLI/app invoking agent_bridge.py."""
    if (
        os.environ.get("CLAUDE_CODE_SESSION_ID")
        or os.environ.get("CLAUDE_PID")
        or os.environ.get("CLAUDE_PROJECT_DIR")
    ):
        return "claude"
    if os.environ.get("CODEX_THREAD_ID"):
        return "codex"
    return "default"


def caller_parent_session():
    """Return (parent_cli, parent_session_id) for CLI hosts tracked by AgentHub (claude/codex/agy).

    Antigravity desktop app (`antigravity`) is intentionally not matched as a CLI parent so its
    dispatched sessions are recorded with `parent: null` and hidden from AgentHub's sidebar.
    """
    if os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return "claude", os.environ["CLAUDE_CODE_SESSION_ID"]
    if os.environ.get("CODEX_THREAD_ID"):
        return "codex", os.environ["CODEX_THREAD_ID"]
    ag_sid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    ag_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or ""
    if ag_sid and Path(os.path.expanduser(ag_dir)).name == "antigravity-cli":
        return "agy", ag_sid
    return None, None


def resolve_print_limits(cfg, max_override=None):
    """Return (caller, max_bytes, preview_bytes) for inline response printing."""
    caller = detect_caller()
    if max_override is not None:
        max_bytes = int(max_override)
    else:
        mpb = cfg.get("max_print_bytes")
        if isinstance(mpb, dict):
            raw = mpb.get(caller, mpb.get("default", 7500))
            max_bytes = int(raw or 0)
        else:
            max_bytes = int(mpb or 0)
    preview_bytes = int(cfg.get("preview_bytes") or 0)
    if max_bytes > 0 and preview_bytes > 0:
        preview_bytes = min(preview_bytes, max_bytes)
    return caller, max_bytes, preview_bytes


def utf8_preview(text, max_bytes):
    """Slice text to at most max_bytes UTF-8 bytes without splitting characters; prefer newline cut."""
    raw = text.encode("utf-8")
    if max_bytes <= 0 or len(raw) <= max_bytes:
        return text
    cut = raw[:max_bytes]
    while cut:
        try:
            chunk = cut.decode("utf-8")
            break
        except UnicodeDecodeError:
            cut = cut[:-1]
    else:
        chunk = ""
    nl = chunk.rfind("\n")
    if nl > 0 and len(chunk[:nl].encode("utf-8")) >= max_bytes // 2:
        chunk = chunk[:nl]
    return chunk.rstrip()


def format_response(text, max_bytes, preview_bytes, full_path=None):
    """Inline full response if within max_bytes; otherwise print a clean short preview + file path."""
    text = text or "(empty)"
    raw_len = len(text.encode("utf-8"))
    if not max_bytes or raw_len <= max_bytes:
        return text
    eff_preview = min(preview_bytes, max_bytes) if preview_bytes > 0 else max_bytes
    preview = utf8_preview(text, eff_preview)
    shown_bytes = len(preview.encode("utf-8"))
    omitted_bytes = max(0, raw_len - shown_bytes)
    total_lines = text.count("\n") + 1
    shown_lines = (preview.count("\n") + 1) if preview else 0
    omitted_lines = max(0, total_lines - shown_lines)
    loc = f"; FULL text in {full_path}" if full_path else ""
    note = (
        f"… [preview only: shown {shown_bytes} / {raw_len} bytes, "
        f"omitted {omitted_bytes} bytes ({omitted_lines} lines){loc}]"
    )
    return f"{preview}\n{note}" if preview else note


def build_env(acfg):
    env = dict(os.environ)
    # Prevent host session identifiers from leaking into child agent subprocesses.
    for key in PARENT_ENV_KEYS:
        env.pop(key, None)
    for key in [k for k in env if k.startswith(PARENT_ENV_PREFIXES)]:
        env.pop(key, None)
    for key, val in (acfg.get("env") or {}).items():
        val = os.path.expanduser(os.path.expandvars(str(val)))
        env[key] = val
        if key in ("TMPDIR", "TEMP", "TMP"):
            Path(val).mkdir(parents=True, exist_ok=True)
    return env


def resolve_bin(name, env):
    if os.sep in name:
        path = os.path.expanduser(name)
        return path if os.access(path, os.X_OK) else None
    found = shutil.which(name, path=env.get("PATH"))
    if found:
        return found
    for d in FALLBACK_BIN_DIRS:
        candidate = os.path.join(os.path.expanduser(d), name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _unescape_lsof_name(name):
    """Undo lsof's `\\xNN` escapes, which it uses for bytes it can't print in the current locale."""
    raw = re.sub(
        rb"\\x([0-9a-fA-F]{2})",
        lambda m: bytes([int(m.group(1), 16)]),
        name.encode("utf-8", "surrogateescape"),
    )
    return raw.decode("utf-8", "replace")


def _lsof_cwd(pid):
    """cwd of `pid` from lsof's field output, accepting only the `n` line of that pid's `cwd` entry."""
    lsof = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else shutil.which("lsof")
    if not lsof:
        return None
    # A C/POSIX locale makes lsof print non-ASCII paths (such as Chinese folder names) as \xNN.
    env = dict(os.environ, LC_ALL="en_US.UTF-8", LANG="en_US.UTF-8")
    try:
        out = subprocess.run(
            [lsof, "-a", "-p", pid, "-d", "cwd", "-Fn"], capture_output=True, timeout=10, env=env
        )
    except (OSError, subprocess.SubprocessError):
        return None
    current_pid = current_fd = None
    for line in out.stdout.decode("utf-8", "surrogateescape").split("\n"):
        tag, value = line[:1], line[1:]
        if tag == "p":
            current_pid, current_fd = value, None
        elif tag == "f":
            current_fd = value
        elif tag == "n" and current_pid == pid and current_fd == "cwd":
            for candidate in (value, _unescape_lsof_name(value)):
                if os.path.isdir(candidate):
                    return candidate
    return None


def claude_session_dir():
    """Directory the current Claude Code session was started in.

    The Bash tool's cwd drifts with every `cd`, but the Claude Code main process
    (CLAUDE_PID) keeps the session's launch directory as its own cwd.
    """
    env_dir = os.environ.get("CLAUDE_PROJECT_DIR")
    if env_dir and os.path.isdir(os.path.expanduser(env_dir)):  # isdir never raises (e.g. on TCC denial)
        return os.path.expanduser(env_dir)
    pid = (os.environ.get("CLAUDE_PID") or "").strip()
    # Exactly one positive PID: lsof reads "^1" as "every process but 1", and "1,2" as two.
    if not re.fullmatch(r"[1-9][0-9]*", pid):
        return None
    try:
        link = os.readlink(f"/proc/{pid}/cwd")  # Linux
        if os.path.isdir(link):
            return link
    except OSError:
        pass
    return _lsof_cwd(pid)


def append_link(parent_cli, parent_session_id, agent, child_session_id, cwd, run_id):
    """Record a newly dispatched native session (one line, one write).

    Uses `parent: {"cli": ..., "session_id": ...}` for CLI hosts (claude/codex/agy), or
    `parent: null` for non-CLI hosts (e.g. Antigravity desktop app) so AgentHub can hide them.
    Never raises: failing to record a link must not stop the task that is running.
    """
    try:
        parent_obj = (
            {"cli": parent_cli, "session_id": parent_session_id}
            if (parent_cli and parent_session_id)
            else None
        )
        data = (
            json.dumps(
                {
                    "v": 1,
                    "parent": parent_obj,
                    "child": {"cli": agent, "session_id": child_session_id},
                    "cwd": str(cwd),
                    "run_id": run_id,
                    "created_at": now_iso(),
                },
                ensure_ascii=True,  # pure ASCII: no encoding errors, no Unicode line separators
            )
            + "\n"
        ).encode("ascii")
        fd = os.open(str(LINKS_PATH), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            written = os.write(fd, data)
            if written != len(data):
                # End the partial line, so the next dispatch's line stays readable on its own.
                os.write(fd, b"\n")
                raise OSError(f"partial write ({written} of {len(data)} bytes)")
        finally:
            os.close(fd)
    except Exception as e:  # noqa: BLE001
        print(f"agent-bridge: could not record the session link: {e}", file=sys.stderr)


def native_resume_cmd(agent, session_id, cwd):
    if not session_id:
        return None
    q = shlex.quote(str(cwd))
    if agent == "codex":
        return f"cd {q} && codex resume {session_id}"
    return f"cd {q} && agy --conversation {session_id}"


# --------------------------------------------------------------------- git check


def _git(args, cwd, timeout=60):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, timeout=timeout)


def git_snapshot(cwd):
    """Fingerprint of the working tree, or None when cwd is not inside a repo."""
    try:
        top = _git(["rev-parse", "--show-toplevel"], cwd, timeout=15)
        if top.returncode != 0:
            return None
        root = top.stdout.decode("utf-8", "replace").strip()
        st = _git(["status", "--porcelain=v1", "--untracked-files=all", "-z"], root)
        if st.returncode != 0:
            return None
        digest = hashlib.sha256(st.stdout)
        for args in (
            ["diff", "--no-ext-diff", "--binary"],
            ["diff", "--cached", "--no-ext-diff", "--binary"],
        ):
            digest.update(_git(args, root).stdout)
        entries = []
        for item in st.stdout.decode("utf-8", "replace").split("\0"):
            if len(item) > 3 and item[2] == " ":
                entries.append(item)
                if item.startswith("?? "):
                    try:
                        s = (Path(root) / item[3:]).stat()
                        digest.update(f"{item}:{s.st_size}:{s.st_mtime_ns}".encode())
                    except OSError:
                        pass
        return {"root": root, "entries": entries, "fingerprint": digest.hexdigest()}
    except (OSError, subprocess.SubprocessError):
        return None


def git_delta(before, after):
    if not before or not after:
        return None
    changed = before["fingerprint"] != after["fingerprint"]
    old = set(before["entries"])
    new_entries = [e for e in after["entries"] if e not in old]
    return {
        "root": after["root"],
        "changed": changed,
        "new_entries": new_entries,
        "dirty_before": len(before["entries"]),
    }


# ----------------------------------------------------------------------- parsers


def _normalize_codex_usage(u):
    if not isinstance(u, dict):
        return None
    return {
        "input_tokens": int(u.get("input_tokens") or 0),
        "cached_input_tokens": int(u.get("cached_input_tokens") or 0),
        "output_tokens": int(u.get("output_tokens") or 0),
        "reasoning_output_tokens": int(u.get("reasoning_output_tokens") or 0),
    }


def _parse_codex_usage_raw(rec):
    raw = (rec or {}).get("usage_raw")
    if isinstance(raw, dict) and "input_tokens" in raw and "output_tokens" in raw:
        return _normalize_codex_usage(raw)
    m = re.match(
        r"in (\d+) \(cached (\d+)\) / out (\d+) \(reasoning (\d+)\)",
        str((rec or {}).get("usage") or ""),
    )
    if m:
        return {
            "input_tokens": int(m.group(1)),
            "cached_input_tokens": int(m.group(2)),
            "output_tokens": int(m.group(3)),
            "reasoning_output_tokens": int(m.group(4)),
        }
    return None


def format_codex_usage(cur, prev=None):
    if not cur:
        return None
    total = (
        f"in {cur['input_tokens']} (cached {cur['cached_input_tokens']})"
        f" / out {cur['output_tokens']} (reasoning {cur['reasoning_output_tokens']})"
    )
    if prev:
        delta = {k: cur[k] - prev[k] for k in cur}
        if all(v >= 0 for v in delta.values()):
            return (
                f"in {delta['input_tokens']} (cached {delta['cached_input_tokens']})"
                f" / out {delta['output_tokens']} (reasoning {delta['reasoning_output_tokens']})"
                f"  [session total: in {cur['input_tokens']} / out {cur['output_tokens']}]"
            )
    return total


def find_prev_codex_usage(session_id):
    for d in iter_run_dirs():
        rec = read_json(d / "result.json")
        if rec and rec.get("agent") == "codex" and rec.get("session_id") == session_id:
            raw = _parse_codex_usage_raw(rec)
            if raw:
                return raw
    return None


class CodexParser:
    """Parses `codex exec --json` JSONL events."""

    def __init__(self):
        self.session_id = None
        self.messages = []
        self.commands = []
        self.files = []
        self.errors = []
        self.activity = []
        self.usage = None
        self.turn_completed = False
        self.turn_failed = None
        self.tool_calls = 0

    def feed(self, line):
        try:
            ev = json.loads(line)
        except ValueError:
            return
        kind = ev.get("type")
        if kind == "thread.started":
            self.session_id = ev.get("thread_id") or self.session_id
        elif kind == "item.completed":
            item = ev.get("item") or {}
            itype = item.get("type")
            if itype == "agent_message":
                text = item.get("text") or ""
                self.messages.append(text)
                self.activity.append("say: " + shorten(text, 120))
            elif itype == "command_execution":
                cmd = {"cmd": item.get("command"), "exit": item.get("exit_code")}
                self.commands.append(cmd)
                self.activity.append(f"$ {shorten(cmd['cmd'], 160)}  (exit {cmd['exit']})")
            elif itype == "file_change":
                for ch in item.get("changes") or []:
                    entry = f"{ch.get('kind', '?')} {ch.get('path', '?')}"
                    self.files.append(entry)
                    self.activity.append("edit: " + entry)
            elif itype == "error":
                msg = item.get("message") or json.dumps(item, ensure_ascii=False)
                self.errors.append(msg)
                self.activity.append("error: " + shorten(msg, 160))
            elif itype in ("mcp_tool_call", "web_search", "collab_tool_call"):
                self.tool_calls += 1
                self.activity.append(f"tool: {itype}")
        elif kind == "turn.completed":
            self.turn_completed = True
            self.usage = ev.get("usage")
        elif kind == "turn.failed":
            self.turn_failed = (ev.get("error") or {}).get("message") or "turn failed"
            self.activity.append("turn failed: " + shorten(self.turn_failed, 160))
        elif kind == "error":
            msg = ev.get("message") or json.dumps(ev, ensure_ascii=False)
            self.errors.append(msg)
            self.activity.append("error: " + shorten(msg, 160))

    def summary(self, exit_code, run_dir):
        response = ""
        last = run_dir / "last_message.md"
        if last.exists():
            response = last.read_text(encoding="utf-8", errors="replace").strip()
        if not response and self.messages:
            response = self.messages[-1].strip()
        ok = self.turn_completed and not self.turn_failed and exit_code == 0
        error = self.turn_failed or ("; ".join(self.errors[-3:]) if self.errors else None)
        usage_raw = _normalize_codex_usage(self.usage)
        usage = format_codex_usage(usage_raw)
        return {
            "status": "success" if ok else "error",
            "session_id": self.session_id,
            "response": response,
            "error": None if ok else (error or f"codex exited with code {exit_code}"),
            "commands": self.commands,
            "files": self.files,
            "denied": [],
            "tool_calls": self.tool_calls,
            "usage": usage,
            "usage_raw": usage_raw,
            "activity": self.activity[-ACTIVITY_KEEP:],
        }


class AgyParser:
    """Parses `agy --output-format stream-json` NDJSON events."""

    def __init__(self):
        self.session_id = None
        self.result = None
        self.commands = []
        self.files = []
        self.tool_errors = []
        self.activity = []
        self.tool_calls = 0
        self.texts = {}
        self.done_texts = set()
        self.max_step = None  # highest step_index seen in the stream (= step idx in agy's store)

    @staticmethod
    def _target(params):
        for key in ("TargetFile", "AbsolutePath", "Path", "FilePath", "File"):
            if params.get(key):
                return str(params[key])
        for val in params.values():
            if isinstance(val, str):
                return shorten(val, 120)
        return "?"

    def feed(self, line):
        try:
            ev = json.loads(line)
        except ValueError:
            return
        event = ev.get("event")
        if event == "init":
            init = ev.get("init") or {}
            self.session_id = ev.get("conversation_id") or init.get("conversation_id") or self.session_id
        elif event == "step_update":
            step = ev.get("step_update") or {}
            self.session_id = self.session_id or step.get("conversation_id")
            sidx = step.get("step_index")
            if isinstance(sidx, int) and (self.max_step is None or sidx > self.max_step):
                self.max_step = sidx
            stype, state = step.get("step_type"), step.get("state")
            if stype == "agent_response":
                idx = step.get("step_index", 0)
                if step.get("text_delta"):
                    self.texts[idx] = self.texts.get(idx, "") + step["text_delta"]
                if state == "DONE" and idx not in self.done_texts and self.texts.get(idx, "").strip():
                    self.done_texts.add(idx)
                    self.activity.append("say: " + shorten(self.texts[idx], 120))
            elif stype in ("tool", "subagent") and state in ("DONE", "ERROR"):
                name = step.get("tool_name") or stype
                info = step.get("tool_info") or {}
                params = info.get("parameters") or {}
                self.tool_calls += 1
                failed = state == "ERROR"
                if name == "run_command":
                    cmd = params.get("CommandLine")
                    self.commands.append({"cmd": cmd, "exit": "error" if failed else None})
                    self.activity.append(f"$ {shorten(cmd, 160)}" + ("  (failed)" if failed else ""))
                elif name in AGY_WRITE_TOOLS:
                    entry = ("edit(failed) " if failed else "edit ") + self._target(params)
                    self.files.append(entry)
                    self.activity.append(entry)
                else:
                    self.activity.append(f"tool: {name} {self._target(params) if params else ''}".rstrip()
                                         + ("  (failed)" if failed else ""))
                if failed:
                    err = (info.get("error") or {}).get("message") or "tool error"
                    self.tool_errors.append(f"{name}: {err}")
        elif event == "result":
            self.result = ev.get("result") or {}
            self.session_id = self.result.get("conversation_id") or self.session_id

    def summary(self, exit_code, run_dir):
        res = self.result or {}
        response = (res.get("response") or "").strip()
        if not response and self.texts:
            response = self.texts[max(self.texts)].strip()
        denied = [d.get("display_name") or d.get("action") or "?" for d in res.get("denied_actions") or []]
        status = "error"
        if res.get("status") == "SUCCESS":
            status = "success"
        elif res.get("finished_reason") == "print_timeout":
            status = "timeout"
        if status == "success" and denied and not response:
            status = "denied"
        error = res.get("error")
        if status != "success" and not error:
            error = "no result event from agy" if not res else f"agy status {res.get('status')}"
            if exit_code:
                error += f" (exit code {exit_code})"
        usage = None
        u = res.get("usage")
        if u:
            usage = (
                f"in {u.get('input_tokens', 0)} (cached {u.get('cache_read_tokens', 0)})"
                f" / out {u.get('output_tokens', 0)} (thinking {u.get('thinking_tokens', 0)})"
            )
        return {
            "status": status,
            "session_id": self.session_id,
            "response": response,
            "error": None if status == "success" else error,
            "commands": self.commands,
            "files": self.files,
            "denied": denied,
            "tool_calls": self.tool_calls,
            "usage": usage,
            "activity": self.activity[-ACTIVITY_KEEP:],
            "tool_errors": self.tool_errors[-10:],
        }


PARSERS = {"codex": CodexParser, "agy": AgyParser}


# ------------------------------------------------------ agy conversation store
#
# agy keeps each conversation in <agy_home>/conversations/<session_id>.db (SQLite, WAL), one protobuf
# payload per step in table `steps`. The runner reads it (read-only) when the headless event stream
# goes silent: if someone opens the same conversation elsewhere (`agy --conversation <id>`), the
# headless process stops streaming and never exits, while the work carries on in the other client.


def _pb_fields(buf):
    """Top-level fields of a protobuf message as (field, wire_type, value). ValueError if malformed."""
    out, i, n = [], 0, len(buf)

    def varint():
        nonlocal i
        val = shift = 0
        while True:
            if i >= n:
                raise ValueError("truncated varint")
            b = buf[i]
            i += 1
            val |= (b & 0x7F) << shift
            shift += 7
            if b < 0x80:
                return val

    while i < n:
        key = varint()
        field, wire = key >> 3, key & 7
        if wire == 0:
            val = varint()
        elif wire == 1:
            val, i = buf[i:i + 8], i + 8
        elif wire == 5:
            val, i = buf[i:i + 4], i + 4
        elif wire == 2:
            size = varint()
            val, i = buf[i:i + size], i + size
        else:
            raise ValueError(f"wire type {wire}")
        if i > n:
            raise ValueError("truncated field")
        out.append((field, wire, val))
    return out


def _pb_values(buf, *path):
    """Length-delimited values at a nested field path."""
    vals = [bytes(buf or b"")]
    for field in path:
        nxt = []
        for v in vals:
            try:
                nxt += [val for f, wire, val in _pb_fields(v) if f == field and wire == 2]
            except ValueError:
                pass
        vals = nxt
    return vals


def _pb_text(buf, *path):
    for v in _pb_values(buf, *path):
        try:
            text = v.decode("utf-8").strip()
        except UnicodeDecodeError:
            continue
        if text:
            return text
    return ""


def _iso_ts(ts):
    return dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds") if ts else None


def agy_conversation_db(cfg, session_id):
    home = Path(os.path.expanduser(cfg.get("agy_home") or DEFAULT_CONFIG["agy_home"]))
    return home / "conversations" / f"{session_id}.db"


def _sqlite_read_only(db):
    # mode=ro needs agy's -shm file, which exists while agy has the db open; immutable=1 covers a db
    # nobody has open. Neither writes anything into agy's directory.
    err = None
    for query in ("mode=ro", "mode=ro&immutable=1"):
        con = None
        try:
            con = sqlite3.connect(db.as_uri() + "?" + query, uri=True, timeout=5)
            con.execute("select 1 from steps limit 1")
            return con
        except sqlite3.Error as e:
            err = e
            if con is not None:
                con.close()
    raise err


def agy_other_clients(session_id, exclude=()):
    """Other agy processes that have this conversation open: [{'pid', 'kind', 'cmd'}]."""
    try:
        out = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in out.decode("utf-8", "replace").splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if not pid.isdigit() or int(pid) in exclude or session_id not in cmd:
            continue
        words = cmd.split()
        if not words or os.path.basename(words[0]) != "agy":
            continue  # skips agent-bridge runners, tmux wrappers, shells quoting the id
        kind = "headless" if "--print" in cmd else "interactive"
        found.append({"pid": int(pid), "kind": kind, "cmd": shorten(cmd, 140)})
    return found


def agy_probe(cfg, session_id, after_step=None, exclude_pids=(), clients=True):
    """Read-only snapshot of an agy conversation from agy's own store; None when there is none.

    final_response is set only when the conversation's last step is a finished agent reply without
    tool calls, i.e. the agent's turn is over. user_messages lists user steps after `after_step`.
    """
    if not session_id:
        return None
    db = agy_conversation_db(cfg, session_id)
    if not db.exists():
        return None
    try:
        con = _sqlite_read_only(db)
        try:
            last = con.execute(
                "select idx, step_type, status, step_payload from steps order by idx desc limit 1"
            ).fetchone()
            users = []
            if after_step is not None:
                users = con.execute(
                    "select idx, step_payload from steps where step_type = ? and idx > ? order by idx",
                    (AGY_STEP_USER, after_step),
                ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        return {"db": str(db), "error": f"cannot read {db}: {e}"}
    if not last:
        return None
    mtimes = [p.stat().st_mtime for p in (db, Path(str(db) + "-wal")) if p.exists()]
    updated = max(mtimes) if mtimes else 0
    idx, stype, status, payload = last
    final = ""
    if stype == AGY_STEP_REPLY and status == AGY_STEP_DONE and not _pb_values(payload, 20, 7):
        final = _pb_text(payload, 20, 1)
    return {
        "db": str(db),
        "last_step": idx,
        "last_step_type": stype,
        "last_step_status": status,
        "updated_at": _iso_ts(updated),
        "quiet_seconds": int(time.time() - updated) if updated else None,
        "final_response": final,
        "user_messages": [{"step": i, "text": shorten(_pb_text(p, 19, 2), 200)} for i, p in users],
        "other_clients": agy_other_clients(session_id, exclude_pids) if clients else [],
    }


def stall_lines(stall, probe):
    """Human-readable description of a stalled agy stream (for warnings and `show`)."""
    lines = [
        f"agy's event stream went silent at {stall.get('last_event_at')} "
        f"(last streamed step {stall.get('stream_last_step')})"
    ]
    if probe and not probe.get("error"):
        state = "a finished reply" if probe.get("final_response") else (
            f"step type {probe.get('last_step_type')}, status {probe.get('last_step_status')}")
        lines.append(
            f"agy's own store has {probe['last_step'] + 1} steps; the last one (step {probe['last_step']}) "
            f"is {state}; store last modified {probe.get('updated_at')} ({probe['db']})"
        )
        others = probe.get("other_clients") or []
        if others:
            lines.append(
                "other agy process(es) have this conversation open: "
                + "; ".join(f"pid {c['pid']} ({c['kind']})" for c in others)
                + " — most likely someone continued it with `agy --conversation`"
            )
        msgs = probe.get("user_messages") or []
        if msgs:
            lines.append(
                f"{len(msgs)} user message(s) were added after the stream stopped (another client): "
                + " | ".join(f"[step {m['step']}] {m['text']}" for m in msgs[:6])
                + (" | …" if len(msgs) > 6 else "")
            )
    elif probe:
        lines.append(probe["error"])
    return lines


# ----------------------------------------------------------------- run lookup


def iter_run_dirs():
    if not RUNS_DIR.is_dir():
        return []
    return sorted((d for d in RUNS_DIR.iterdir() if d.is_dir()), reverse=True)


def run_record(d):
    return read_json(d / "result.json") or read_json(d / "meta.json")


def find_run(key):
    if (RUNS_DIR / key).is_dir():
        return RUNS_DIR / key
    for d in iter_run_dirs():
        rec = run_record(d) or {}
        if rec.get("session_id") == key or d.name.startswith(key):
            return d
    return None


# ------------------------------------------------------------- command build


def codex_config_writable_roots(env):
    """`[sandbox_workspace_write] writable_roots` from the user's codex config.

    Needed because `codex exec resume` has no --add-dir, and a `-c` override
    replaces the configured list instead of extending it. (No tomllib on 3.9,
    so this is a small purpose-built reader.)
    """
    home = Path(env.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()
    try:
        text = (home / "config.toml").read_text(encoding="utf-8")
    except OSError:
        return []
    section, buf = None, None
    for line in text.splitlines():
        s = line.split("#", 1)[0].strip() if buf is None else line.strip()
        if buf is not None:
            buf += " " + s
            if "]" in s:
                break
            continue
        if s.startswith("[") and not s.startswith("[["):
            section = s.strip("[]").strip()
        elif section == "sandbox_workspace_write" and re.match(r"writable_roots\s*=", s):
            buf = s.split("=", 1)[1]
            if "]" in buf:
                break
    if not buf:
        return []
    buf = buf.split("]", 1)[0]
    return re.findall(r'"((?:[^"\\]|\\.)*)"', buf) + re.findall(r"'([^']*)'", buf)


def build_codex_cmd(binary, acfg, args, run_dir, env):
    sandbox = "workspace-write" if args.write else "read-only"
    opts = [
        "--json",
        "--skip-git-repo-check",
        "-c", f'sandbox_mode="{sandbox}"',
        "-o", str(run_dir / "last_message.md"),
    ]
    if args.model:
        opts += ["-m", args.model]
    if args.effort:
        opts += ["-c", f'model_reasoning_effort="{args.effort}"']
    if args.write and args.add_dir:
        roots = [str(Path(p).expanduser().resolve()) for p in args.add_dir]
        if args.resume:
            merged = codex_config_writable_roots(env)
            merged += [r for r in roots if r not in merged]
            opts += ["-c", "sandbox_workspace_write.writable_roots=" + json.dumps(merged, ensure_ascii=False)]
        else:
            for r in roots:  # native flag: extends the configured writable_roots
                opts += ["--add-dir", r]
    if args.write and args.network:
        opts += ["-c", "sandbox_workspace_write.network_access=true"]
    opts += list(acfg.get("extra_args") or []) + list(args.passthrough)
    if args.resume:
        return [binary, "exec", "resume", *opts, args.resume, "-"]
    return [binary, "exec", *opts, "-"]


def build_agy_cmd(binary, acfg, args, prompt, timeout):
    cmd = [binary, "--output-format", "stream-json", "--disable-slash-commands"]
    if args.resume:
        cmd += ["--conversation", args.resume]
    if args.model:
        cmd += ["--model", args.model]
    if args.effort:
        cmd += ["--effort", args.effort]
    for p in args.add_dir:
        cmd += ["--add-dir", str(Path(p).expanduser().resolve())]
    if not args.write:
        cmd += ["--settings", json.dumps(AGY_READ_ONLY_SETTINGS)]
    if timeout > 0:
        cmd += ["--print-timeout", f"{timeout}s"]
    cmd += list(acfg.get("extra_args") or []) + list(args.passthrough)
    # agy does not read the prompt from stdin; `--print=<prompt>` keeps a prompt
    # that starts with "-" from being parsed as a flag.
    cmd.append("--print=" + prompt)
    return cmd


# --------------------------------------------------------------------- render


def render(rec, max_bytes, preview_bytes=1500):
    agent = rec.get("agent", "?")
    status = (rec.get("status") or "?").upper()
    dur = fmt_duration(rec.get("duration_seconds"))
    lines = [f"=== agent-bridge · {agent} · {rec.get('mode')} · {status} · {dur} ==="]
    lines.append(f"run_id:      {rec.get('run_id')}")
    lines.append(f"session_id:  {rec.get('session_id') or '(none)'}")
    src = f"  ({rec['cwd_source']})" if rec.get("cwd_source") else ""
    lines.append(f"cwd:         {rec.get('cwd')}{src}")
    if rec.get("resumed_from"):
        lines.append(f"resumed:     yes (continued session {rec['resumed_from']})")
    take_over = native_resume_cmd(agent, rec.get("session_id"), rec.get("cwd"))
    if take_over:
        lines.append(f"take over:   {take_over}")
    cmds = rec.get("commands") or []
    files = rec.get("files") or []
    failed_cmds = [c for c in cmds if c.get("exit") not in (0, None)]
    bad = len(failed_cmds)
    act = f"{len(cmds)} commands" + (f" ({bad} failed)" if bad else "")
    act += f", {len(files)} file edits, {rec.get('tool_calls', 0)} tool calls"
    lines.append(f"activity:    {act}")
    if failed_cmds:
        shown_bad = failed_cmds[-10:]
        more_bad = f" (showing last 10 of {bad})" if bad > 10 else ""
        lines.append(f"failed:{more_bad}")
        for c in shown_bad:
            tag = f"exit {c.get('exit')}" if isinstance(c.get("exit"), int) else "failed"
            lines.append(f"  [{tag}] {shorten(c.get('cmd'), 180)}")
    if files:
        shown = files[:15]
        more = f" … (+{len(files) - 15})" if len(files) > 15 else ""
        lines.append("edits:       " + "; ".join(shown) + more)
    g = rec.get("git")
    if g:
        if g.get("changed"):
            entries = g.get("new_entries") or []
            detail = ", ".join(entries[:20]) if entries else "content changed in already-dirty files"
            lines.append(f"git:         working tree CHANGED in {g['root']} → {detail}")
        else:
            lines.append(f"git:         working tree unchanged ({g['root']})")
    if rec.get("denied"):
        lines.append("denied:      " + ", ".join(rec["denied"]))
    if rec.get("error"):
        lines.append("error:       " + shorten(rec["error"], 600))
    for w in rec.get("warnings") or []:
        lines.append("WARNING:     " + w)
    if rec.get("usage"):
        lines.append(f"tokens:      {rec['usage']}")
    if rec.get("stderr_tail"):
        lines.append("stderr tail:")
        lines.extend("  " + l for l in rec["stderr_tail"])
    lines.append("--- response ---")
    full_path = f"{rec.get('run_dir')}/response.md" if rec.get("run_dir") else None
    lines.append(format_response(rec.get("response"), max_bytes, preview_bytes, full_path))
    lines.append(f"--- end · logs: {rec.get('run_dir')} ---")
    return "\n".join(lines)


# ------------------------------------------------------------------- commands


def read_prompt(args):
    if args.prompt is not None:
        text = args.prompt
    elif args.prompt_file:
        text = Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        die("no prompt: pipe it on stdin, or use --prompt / --prompt-file")
    text = text.strip()
    if not text:
        die("prompt is empty")
    return text


def guard_cwd_override(args, cfg):
    """Sessions must start in the host's session/workspace dir, where the user looks for them.

    A --cwd pointing anywhere else is refused unless the user explicitly asked for that start
    directory (--cwd-approved) or the config sets allow_cwd_override.
    """
    if getattr(args, "cwd_approved", False) or cfg.get("allow_cwd_override"):
        return
    caller = detect_caller()
    if caller == "claude":
        expected_dir = claude_session_dir()
        label = "Claude Code session dir"
    else:
        expected_dir = os.getcwd()
        label = "current workspace dir"
    target = Path(args.cwd).expanduser().resolve()
    if expected_dir and target == Path(expected_dir).expanduser().resolve():
        return
    die(
        f"--cwd {target} refused: codex/agy sessions must start in the {label} "
        f"({expected_dir or 'not detected'}). Drop --cwd and reach other directories with absolute "
        "paths in the task plus --add-dir. Add --cwd-approved only when the user explicitly named "
        "this start directory (or approved a separate worktree for a parallel --write run)."
    )


def cmd_run(args):
    cfg = load_config()
    prev = None
    if args.resume:
        d = find_run(args.resume)
        prev = run_record(d) if d else None
    agent = args.agent or (prev or {}).get("agent")
    if agent not in AGENTS:
        die("--agent codex|agy is required (could not infer it from --resume)")
    acfg = cfg["agents"][agent]
    # Continuing a session goes through --resume, so such a run is never recorded as a new dispatch.
    resume_flags = {
        "codex": ("resume", "fork", "--last"),
        "agy": ("--conversation", "-c", "--continue", "-r", "--resume"),
    }[agent]
    resume_prefixes = ("--conversation=", "--resume=", "-r=") if agent == "agy" else ()
    for arg in list(acfg.get("extra_args") or []) + list(args.passthrough):
        if arg in resume_flags or arg.startswith(resume_prefixes):
            die(f"`{arg}` would continue a session behind agent-bridge's back; use --resume <session_id> instead")
    if args.cwd:
        guard_cwd_override(args, cfg)
        cwd_arg, cwd_source = args.cwd, "--cwd"
    elif (prev or {}).get("cwd"):
        cwd_arg, cwd_source = prev["cwd"], "resumed session"
    else:
        if detect_caller() == "claude":
            session_dir = claude_session_dir()
            if session_dir:
                cwd_arg, cwd_source = session_dir, "Claude Code session dir"
            else:
                cwd_arg, cwd_source = os.getcwd(), "shell cwd (Claude Code session dir not found)"
        else:
            cwd_arg, cwd_source = os.getcwd(), "workspace cwd"
    cwd = Path(cwd_arg).expanduser().resolve()
    if not cwd.is_dir():
        die(f"cwd does not exist: {cwd}")
    timeout = args.timeout if args.timeout is not None else int(cfg.get("default_timeout") or 0)
    _, max_bytes, preview_bytes = resolve_print_limits(cfg, args.max_print)
    parent_cli, parent_session_id = caller_parent_session()
    prev_codex_usage = find_prev_codex_usage(args.resume) if (agent == "codex" and args.resume) else None

    task = read_prompt(args)
    prompt = task if args.write else READ_ONLY_PREAMBLE + task

    env = build_env(acfg)
    binary = resolve_bin(acfg.get("bin") or agent, env)
    if not binary:
        die(f"{agent} CLI not found (configured bin: {acfg.get('bin')!r}); see `check`")

    run_id = f"{dt.datetime.now():%Y%m%d-%H%M%S}-{agent}-{uuid.uuid4().hex[:4]}"
    run_dir = RUNS_DIR / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "prompt.md").write_text(prompt, encoding="utf-8")

    if agent == "codex":
        cmd = build_codex_cmd(binary, acfg, args, run_dir, env)
        stdin_data = prompt
    else:
        cmd = build_agy_cmd(binary, acfg, args, prompt, timeout)
        stdin_data = None

    meta = {
        "run_id": run_id,
        "agent": agent,
        "mode": "write" if args.write else "read-only",
        "status": "running",
        "cwd": str(cwd),
        "cwd_source": cwd_source,
        "title": shorten(task.splitlines()[0], 80),
        "session_id": args.resume,
        "resumed_from": args.resume,
        "parent_cli": parent_cli,
        "parent_session_id": parent_session_id,
        "parent_claude_session_id": parent_session_id if parent_cli == "claude" else None,
        "started_at": now_iso(),
        "timeout": timeout,
        "run_dir": str(run_dir),
        "runner_pid": os.getpid(),
        "argv": cmd[:-1] + ["<prompt>"] if agent == "agy" else cmd,
    }
    write_json(run_dir / "meta.json", meta)
    meta_lock = threading.Lock()  # meta.json is also updated by the stall watchdog thread

    def save_meta():
        with meta_lock:
            write_json(run_dir / "meta.json", meta)

    stall_seconds = int(cfg.get("stall_seconds") or 0) if agent == "agy" else 0
    # Last step already in agy's store before this run, so a resumed conversation's old steps are not
    # mistaken for progress the stream missed.
    start_step = None
    if stall_seconds and args.resume:
        p0 = agy_probe(cfg, args.resume, clients=False)
        if p0 and not p0.get("error"):
            start_step = p0["last_step"]

    before = git_snapshot(cwd)
    parser = PARSERS[agent]()
    started = time.time()
    stop_state = {"reason": None}
    last_event = {"t": time.time()}
    recovered = {}

    with open(run_dir / "events.jsonl", "w", encoding="utf-8") as ev_f, open(
        run_dir / "stderr.log", "wb"
    ) as err_f:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=err_f,
            start_new_session=True,
        )
        meta["child_pid"] = proc.pid
        save_meta()

        def escalate():
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                return
            for _ in range(100):
                if proc.poll() is not None:
                    return
                time.sleep(0.1)
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass

        def stop(reason):
            if stop_state["reason"] is None:
                stop_state["reason"] = reason
            threading.Thread(target=escalate, daemon=True).start()

        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, lambda *_: stop("cancelled"))

        timer = None
        if timeout > 0:
            # agy gets --print-timeout and normally stops itself with a partial
            # result; the watchdog is only a backstop for it.
            grace = 60 if agent == "agy" else 0
            timer = threading.Timer(timeout + grace, stop, args=("timeout",))
            timer.daemon = True
            timer.start()

        def stall_watch():
            # Stream silent for stall_seconds → look at agy's own store. If the conversation went
            # further than the stream showed and now ends with a finished reply that has been stable
            # for STALL_SETTLE_SECONDS, take that reply as the result and stop the stuck process.
            first_seen = {}
            while proc.poll() is None and stop_state["reason"] is None:
                time.sleep(STALL_POLL_SECONDS)
                silent = time.time() - last_event["t"]
                if silent < stall_seconds or proc.poll() is not None:
                    continue
                sid = parser.session_id or meta.get("session_id")
                probe = agy_probe(cfg, sid, parser.max_step, exclude_pids=(proc.pid,))
                if not probe:
                    continue
                stall = meta.get("stall") or {"detected_at": now_iso()}
                stall.update(
                    {
                        "last_event_at": _iso_ts(last_event["t"]),
                        "stream_last_step": parser.max_step,
                        "checked_at": now_iso(),
                        "probe": {k: v for k, v in probe.items() if k != "final_response"},
                    }
                )
                first = "stall" not in meta
                meta["stall"] = stall
                save_meta()
                if first:
                    print(
                        f"[agent-bridge] {now_iso()} no events from agy for {fmt_duration(silent)}; "
                        + " / ".join(stall_lines(stall, probe)),
                        flush=True,
                    )
                if probe.get("error"):
                    continue
                seen_since = first_seen.setdefault(probe["last_step"], time.time())
                baseline = parser.max_step if parser.max_step is not None else start_step
                ahead = baseline is None or probe["last_step"] > baseline
                settled = (probe.get("quiet_seconds") or 0) >= STALL_SETTLE_SECONDS or (
                    time.time() - seen_since >= STALL_SETTLE_SECONDS
                )
                if ahead and probe["final_response"] and settled:
                    recovered.update(probe)
                    stop("recovered")
                    return

        if stall_seconds > 0:
            threading.Thread(target=stall_watch, daemon=True).start()

        if stdin_data is not None:
            try:
                proc.stdin.write(stdin_data.encode("utf-8"))
                proc.stdin.close()
            except BrokenPipeError:
                pass

        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip("\n")
            ev_f.write(line + "\n")
            ev_f.flush()
            last_event["t"] = time.time()
            if not line.strip():
                continue
            parser.feed(line)
            if parser.session_id and meta.get("session_id") != parser.session_id:
                meta["session_id"] = parser.session_id
                save_meta()
                # Only a session this run started is linked; a resumed one keeps the parent that started it.
                if not args.resume:
                    append_link(
                        meta.get("parent_cli"),
                        meta.get("parent_session_id"),
                        agent,
                        parser.session_id,
                        cwd,
                        run_id,
                    )
        exit_code = proc.wait()
        if timer:
            timer.cancel()

    summary = parser.summary(exit_code, run_dir)
    if agent == "codex" and prev_codex_usage and summary.get("usage_raw"):
        summary["usage"] = format_codex_usage(summary["usage_raw"], prev_codex_usage)
    if stop_state["reason"] == "recovered":
        summary["status"] = "recovered"
        summary["response"] = recovered["final_response"]
        summary["error"] = None
    elif stop_state["reason"]:
        reason = stop_state["reason"]
        summary["status"] = reason
        summary["error"] = (
            f"stopped by agent-bridge after {timeout}s timeout" if reason == "timeout"
            else "cancelled (runner received a stop signal)"
        )

    warnings = []
    delta = git_delta(before, git_snapshot(cwd))
    if not args.write and delta and delta["changed"]:
        warnings.append(
            "the working tree changed during a READ-ONLY run (by the agent or something else) — "
            "inspect with `git status` / `git diff`"
        )
    if summary.get("denied"):
        warnings.append(
            "headless mode auto-denied actions that needed a permission prompt: "
            + ", ".join(summary["denied"])
            + " (common outside agy's trusted workspaces, or when a read-only run tries to write)"
        )
    if summary["status"] == "timeout" and summary.get("session_id"):
        warnings.append("timed out; the session is intact and can be continued with --resume")
    if summary["status"] == "recovered":
        warnings.extend(stall_lines(meta["stall"], recovered))
        warnings.append(
            "RECOVERED: the response below is agy's final reply read from its conversation store, and the "
            "stuck headless process was stopped. activity/edits above cover only the streamed part, and "
            "the user may have redirected the work in the other client — check the results yourself"
        )
    elif meta.get("stall"):
        warnings.extend(stall_lines(meta["stall"], meta["stall"].get("probe")))
    if summary["status"] in ("error", "denied") and (
        os.environ.get("CODEX_SANDBOX") or os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED") == "1"
    ):
        warnings.append(
            "outer Codex sandbox / disabled network detected (CODEX_SANDBOX / CODEX_SANDBOX_NETWORK_DISABLED); "
            "nested sub-agent sandbox or network access may be blocked — grant sandbox/network permission for this bridge command"
        )

    stderr_tail = []
    if summary["status"] != "success":
        try:
            tail = (run_dir / "stderr.log").read_text(encoding="utf-8", errors="replace").splitlines()
            stderr_tail = [shorten(l, 300) for l in tail if l.strip()][-12:]
        except OSError:
            pass

    rec = dict(meta)
    rec.update(summary)
    rec.update(
        {
            "session_id": summary.get("session_id") or meta.get("session_id"),
            "finished_at": now_iso(),
            "duration_seconds": round(time.time() - started, 1),
            "exit_code": exit_code,
            "git": delta,
            "warnings": warnings,
            "stderr_tail": stderr_tail,
        }
    )
    rec.pop("runner_pid", None)
    (run_dir / "response.md").write_text(rec.get("response") or "", encoding="utf-8")
    write_json(run_dir / "result.json", rec)
    print(render(rec, max_bytes, preview_bytes))
    return 0 if rec["status"] in ("success", "recovered") else 1


def cmd_show(args):
    d = find_run(args.key)
    if not d:
        die(f"no run matches {args.key!r}")
    result = read_json(d / "result.json")
    if result:
        result["run_dir"] = str(d)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            _, max_bytes, preview_bytes = resolve_print_limits(load_config(), args.max_print)
            print(render(result, max_bytes, preview_bytes))
        return 0
    meta = read_json(d / "meta.json") or {}
    alive = pid_alive(meta.get("runner_pid")) or pid_alive(meta.get("child_pid"))
    parser = PARSERS.get(meta.get("agent"), CodexParser)()
    try:
        with open(d / "events.jsonl", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.strip():
                    parser.feed(line)
    except OSError:
        pass
    try:
        elapsed = time.time() - dt.datetime.fromisoformat(meta["started_at"]).timestamp()
    except (KeyError, ValueError):
        elapsed = 0
    state = "RUNNING" if alive else "DEAD (process gone without writing a result)"
    print(f"=== agent-bridge · {meta.get('agent')} · {meta.get('mode')} · {state} · {fmt_duration(elapsed)} ===")
    print(f"run_id:      {meta.get('run_id')}")
    print(f"session_id:  {parser.session_id or meta.get('session_id') or '(not yet known)'}")
    print(f"cwd:         {meta.get('cwd')}")
    print(f"task:        {meta.get('title')}")
    recent = parser.activity[-args.tail:]
    print(f"recent activity ({len(recent)} of {len(parser.activity)}):")
    for a in recent:
        print("  " + a)
    if meta.get("agent") == "agy":
        show_agy_stall(d, meta, parser, args)
    return 0


def show_agy_stall(d, meta, parser, args):
    """For a run without a result: if the stream has been silent, report what agy's own store holds."""
    cfg = load_config()
    stall_seconds = int(cfg.get("stall_seconds") or 0)
    if stall_seconds <= 0:  # 0 disables the check, as in `run`
        return
    try:
        last_t = (d / "events.jsonl").stat().st_mtime
    except OSError:
        last_t = dt.datetime.fromisoformat(meta["started_at"]).timestamp() if meta.get("started_at") else 0
    silent = time.time() - last_t
    if silent < stall_seconds:
        return
    sid = parser.session_id or meta.get("session_id")
    probe = agy_probe(cfg, sid, parser.max_step, exclude_pids=(meta.get("child_pid"),))
    stall = {"last_event_at": _iso_ts(last_t), "stream_last_step": parser.max_step}
    print(f"STALLED:     no events for {fmt_duration(silent)}")
    for line in stall_lines(stall, probe):
        print("  " + line)
    if probe and probe.get("final_response"):
        _, max_bytes, preview_bytes = resolve_print_limits(cfg, args.max_print)
        text = probe["final_response"]
        full_path = None
        if max_bytes and len(text.encode("utf-8")) > max_bytes:
            snap = d / "stalled_reply.md"
            try:
                snap.write_text(text, encoding="utf-8")
                full_path = str(snap)
            except OSError:
                pass
        print("--- final reply in agy's store (agy's turn is over) ---")
        print(format_response(text, max_bytes, preview_bytes, full_path))
        print("--- end ---")
        print("The runner stops a stuck process and returns this reply as RECOVERED by itself once it has "
              f"been stable for {STALL_SETTLE_SECONDS}s; a runner started before this check existed "
              "can be stopped with `cancel` — the reply above is the result.")


def cmd_list(args):
    rows = []
    for d in iter_run_dirs()[: args.limit]:
        rec = run_record(d) or {}
        status = rec.get("status", "?")
        if status == "running" and not (pid_alive(rec.get("runner_pid")) or pid_alive(rec.get("child_pid"))):
            status = "dead"
        elif status == "running" and rec.get("stall"):
            status = "stalled"
        rows.append(
            f"{d.name:<30} {rec.get('agent', '?'):<5} {rec.get('mode', '?'):<9} {status:<9} "
            f"{(rec.get('session_id') or '-'):<36}  {rec.get('title', '')}"
        )
    if not rows:
        print(f"no runs yet ({RUNS_DIR})")
        return 0
    print(f"{'run_id':<30} {'agent':<5} {'mode':<9} {'status':<9} {'session_id':<36}  task")
    print("\n".join(rows))
    return 0


def cmd_cancel(args):
    d = find_run(args.key)
    if not d:
        die(f"no run matches {args.key!r}")
    if (d / "result.json").exists():
        print(f"{d.name} already finished")
        return 0
    meta = read_json(d / "meta.json") or {}
    runner, child = meta.get("runner_pid"), meta.get("child_pid")
    if pid_alive(runner):
        os.kill(int(runner), signal.SIGTERM)  # runner kills the agent and records "cancelled"
        print(f"sent SIGTERM to runner {runner}; the run will finish as 'cancelled'")
    elif pid_alive(child):
        os.killpg(int(child), signal.SIGTERM)
        print(f"runner is gone; sent SIGTERM to agent process group {child}")
    else:
        print("no live process found for this run")
    return 0


def cmd_check(args):
    cfg = load_config()
    ok = True
    for name in AGENTS:
        acfg = cfg["agents"][name]
        env = build_env(acfg)
        binary = resolve_bin(acfg.get("bin") or name, env)
        if not binary:
            ok = False
            print(f"{name:<6} MISSING  (bin {acfg.get('bin')!r} not found on PATH)")
            continue
        try:
            out = subprocess.run([binary, "--version"], capture_output=True, timeout=30, env=env)
            ver = (out.stdout or out.stderr).decode("utf-8", "replace").strip().splitlines()
            ver = ver[0] if ver else "?"
        except (OSError, subprocess.SubprocessError) as e:
            ver = f"error: {e}"
        extra = f"  env={acfg.get('env')}" if acfg.get("env") else ""
        print(f"{name:<6} ok       {binary}  ({ver}){extra}")
    caller, max_bytes, preview_bytes = resolve_print_limits(cfg)
    print(f"caller: {caller}  (auto max_print_bytes={max_bytes}, preview_bytes={preview_bytes})")
    if caller == "claude":
        print(f"default cwd (Claude Code session dir): {claude_session_dir() or '(not detected; falls back to shell cwd)'}")
    else:
        print(f"default cwd: {os.getcwd()} (workspace cwd)")
    print(f"config: {CONFIG_PATH} ({'present' if CONFIG_PATH.exists() else 'not present, using defaults'})")
    print(f"runs:   {RUNS_DIR}")
    return 0 if ok else 1


# ------------------------------------------------------------------------ main


def main(argv):
    passthrough = []
    if "--" in argv:
        i = argv.index("--")
        argv, passthrough = argv[:i], argv[i + 1:]

    p = argparse.ArgumentParser(prog="agent_bridge.py", description="Drive codex / agy CLIs as sub-agents.")
    sub = p.add_subparsers(dest="command")

    r = sub.add_parser("run", help="dispatch a task to an agent")
    r.add_argument("--agent", "-a", choices=AGENTS, help="codex or agy (inferred from --resume if omitted)")
    r.add_argument("--write", action="store_true", help="allow file modifications (default: read-only)")
    r.add_argument("--resume", metavar="SESSION_ID", help="continue an existing native session")
    r.add_argument(
        "--cwd",
        help="working directory (default: the Claude Code session dir; with --resume, the session's original dir). "
        "Refused outside the session dir unless --cwd-approved",
    )
    r.add_argument(
        "--cwd-approved",
        action="store_true",
        help="the user explicitly named the --cwd start directory (or approved a worktree for a parallel --write run)",
    )
    r.add_argument("--model", help="model override (only when the user asks for one)")
    r.add_argument("--effort", help="reasoning effort (codex: low..max/ultra, agy: none..max)")
    r.add_argument("--add-dir", action="append", default=[], help="extra directory the agent may use (repeatable)")
    r.add_argument("--network", action="store_true", help="codex --write only: allow network in the sandbox")
    r.add_argument("--timeout", type=int, help="seconds; 0 = no limit (default: config default_timeout)")
    r.add_argument(
        "--max-print",
        type=int,
        help="UTF-8 byte ceiling for inline response before switching to short preview + response.md path (0 = no limit)",
    )
    g = r.add_mutually_exclusive_group()
    g.add_argument("--prompt", "-p", help="task text (default: read from stdin)")
    g.add_argument("--prompt-file", "-f", help="read task text from a file")

    s = sub.add_parser("show", help="show a run's result or live progress")
    s.add_argument("key", help="run_id (or prefix) or session_id")
    s.add_argument("--json", action="store_true", help="print raw result.json")
    s.add_argument("--tail", type=int, default=15, help="activity lines to show for a running run")
    s.add_argument(
        "--max-print",
        type=int,
        help="UTF-8 byte ceiling for inline response before switching to short preview + response.md path (0 = no limit)",
    )

    l = sub.add_parser("list", help="list recent runs")
    l.add_argument("--limit", "-n", type=int, default=20)

    c = sub.add_parser("cancel", help="stop a running run")
    c.add_argument("key", help="run_id (or prefix) or session_id")

    sub.add_parser("check", help="verify agent CLIs are installed")

    args = p.parse_args(argv)
    if args.command is None:
        p.print_help()
        return 2
    if args.command != "run" and passthrough:
        die("`--` passthrough arguments are only valid with `run`")
    args.passthrough = passthrough
    handler = {"run": cmd_run, "show": cmd_show, "list": cmd_list, "cancel": cmd_cancel, "check": cmd_check}
    return handler[args.command](args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
