#!/usr/bin/env python3
"""Schedule native Antigravity checkpoints without modifying its catalog."""
from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote, urlparse
import uuid


STORES = ("antigravity", "antigravity-cli")
TRANSCRIPT = (".system_generated", "logs", "transcript.jsonl")
INTERNAL = "AGY_AUTO_COMPACT_INTERNAL"
SIDECAR_DATA = "ANTIGRAVITY_EXECUTABLE_DATA_DIR"
APP_TRANSPORT_REQUIRED = ("antigravity store requires the App sidecar (agentapi --as-user) "
                          "or agy acp --app-data-dir antigravity --login")
TRANSPORTS = ("auto", "agentapi", "acp")
AGENTAPI_IDLE_GRACE_SEC = 3
DEFAULTS = {
    "enabled": True,
    "minTokens": 150000,
    "immediateTokens": 400000,
    "immediateGraceSec": 30,
    "minIdleSec": 900,
    "maxIdleSec": 3600,
    "immediateDelaySec": 3,
    "sweepIntervalSec": 120,
    "compactTimeoutSec": 240,
    "maxCompactionsPerRun": 3,
    "retryCooldownSec": 900,
    "maxRetriesPerGeneration": 2,
    "claimTtlSec": 360,
    "appDataDirs": ["auto"],
    "agyBin": "",
    "transport": "auto",
    "agentapiBin": "",
}
ENV = {
    key: "AGY_AUTO_COMPACT_" + re.sub(r"(?<!^)(?=[A-Z])", "_", key).upper()
    for key in DEFAULTS
}
ENV["agyBin"] = "AGY_BIN"
ENV["agentapiBin"] = "AGY_AGENTAPI_BIN"
CLI_SETTINGS = {
    "min_tokens": "minTokens", "immediate_tokens": "immediateTokens",
    "min_idle": "minIdleSec", "max_idle": "maxIdleSec", "agy_bin": "agyBin",
    "transport": "transport", "agentapi_bin": "agentapiBin",
}
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
USER_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
ARCHIVED = re.compile(r'"(?:\\.|[^"\\])*"|#[^\n]*|(\barchived\s*:\s*true\b)')
SCAN_SIZES = (256 * 1024, 1024**2, 4 * 1024**2)
TOP_LEVEL = "parent_conversation_id = '' AND nesting_depth = 0 AND killed = 0"
SQL = """
SELECT conversation_id, step_count, last_modified_time, workspace_uris,
       status, parent_conversation_id, nesting_depth, not_fully_idle, killed,
       app_data_dir
  FROM conversation_summaries
"""
NORMAL_STOP = {"NO_TOOL_CALL", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS"}


def shared_path(path, setting_name):
    path = Path(path).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{setting_name} must be an absolute path: {path}")
    return path.resolve()


def config_path():
    path = os.environ.get("AGY_AUTO_COMPACT_CONFIG") or Path.home() / ".gemini/config/agy-auto-compact.json"
    return shared_path(path, "AGY_AUTO_COMPACT_CONFIG")


def state_dir():
    explicit = os.environ.get("AGY_AUTO_COMPACT_STATE_DIR")
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return shared_path(explicit or root / "agy-auto-compact", "AGY_AUTO_COMPACT_STATE_DIR or XDG_STATE_HOME")


def read_object(path, default):
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream)
    except FileNotFoundError:
        return default
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"Invalid JSON in {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return data


def write_object(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=f".{path.name}.", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, indent=2)
            stream.write("\n")
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def setting(key, value):
    default = DEFAULTS[key]
    valid = type(value) is type(default)
    if isinstance(default, int) and not isinstance(default, bool):
        minimum = int(key in {"compactTimeoutSec", "maxCompactionsPerRun", "claimTtlSec"})
        valid = valid and value >= minimum
    if key == "appDataDirs" and valid:
        valid = bool(value) and all(isinstance(item, str) and ID.fullmatch(item) for item in value)
    if key in ("agyBin", "agentapiBin") and valid:
        valid = "\0" not in value
    if key == "transport":
        valid = valid and value in TRANSPORTS
    if not valid:
        raise ValueError(f"Invalid value for {key}: {value!r}")
    return value


def parse_setting(key, raw):
    if key not in DEFAULTS:
        raise ValueError(f"Unknown setting: {key}")
    if isinstance(DEFAULTS[key], str):
        return setting(key, raw)
    try:
        return setting(key, json.loads(raw))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{key} requires a JSON value") from exc


def file_settings(path):
    data = read_object(path, {})
    for key in data:
        if key not in DEFAULTS:
            raise ValueError(f"Unknown setting in {path}: {key}")
    return data


def load_config(args):
    return effective_config(file_settings(config_path()), args)


def effective_config(stored, args):
    config = {**DEFAULTS, **stored}
    config.update({key: parse_setting(key, os.environ[name])
                   for key, name in ENV.items() if name in os.environ
                   and not (key in ("agyBin", "agentapiBin") and not os.environ[name])})
    config.update({key: args[flag] for flag, key in CLI_SETTINGS.items()
                   if args.get(flag) is not None})
    validate_config(config)
    return config


def validate_config(config):
    for key, value in config.items():
        setting(key, value)
    if 0 < config["maxIdleSec"] < config["minIdleSec"]:
        raise ValueError("maxIdleSec must be zero or at least minIdleSec")


def config_command(args):
    path = config_path()
    stored = {} if args["reset"] else file_settings(path)
    for assignment in args["set"] or ():
        key, separator, raw = assignment.partition("=")
        if not separator:
            raise ValueError("Use --set KEY=VALUE")
        stored[key] = parse_setting(key, raw)
    if args["reset"] or args["set"]:
        validate_config({**DEFAULTS, **stored})
    config = effective_config(stored, {})
    if args["reset"] or args["set"]:
        write_object(path, stored)
    print(json.dumps({"path": str(path), "config": config}, indent=2))


def is_compact_input(text):
    return isinstance(text, str) and bool(re.match(r"/compact(?:\s|$)", text.strip(), re.I))


@dataclass
class Transcript:
    lastCheckpointStep: int = -1
    lastStepIndex: int = -1
    lastMeaningfulType: str = ""
    lastUserInput: str = ""
    usedTokens: int = 0
    alreadyCompacted: bool = False
    usageEstablished: bool = False
    snapshot: tuple[int, int] = (0, 0)


def scan_tail(lines):
    info = Transcript()
    meaningful = user = planner = checkpoint = (-1, -1)
    last_user_text, tokens = "", 0
    last_unindexed_boundary = -1
    for position, line in enumerate(lines):
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(row, dict):
            continue
        index = row.get("step_index")
        step = index if type(index) is int and index >= 0 else -1
        order = (step, position)
        info.lastStepIndex = max(info.lastStepIndex, step)
        kind = row.get("type")
        if kind in ("CHECKPOINT", "PLANNER_RESPONSE", "USER_INPUT") and order > meaningful:
            meaningful, info.lastMeaningfulType = order, kind
        if step < 0 and kind in ("CHECKPOINT", "USER_INPUT"):
            last_unindexed_boundary = position
        if kind == "CHECKPOINT":
            checkpoint = max(checkpoint, order)
            status = row.get("status")
            if isinstance(status, str) and status.upper() == "DONE":
                info.lastCheckpointStep = max(info.lastCheckpointStep, step)
        elif kind == "USER_INPUT" and order > user:
            user = order
            content = row.get("content")
            last_user_text = ""
            if isinstance(content, str):
                match = USER_REQUEST.search(content)
                last_user_text = (match[1] if match else content).strip()
        elif kind == "PLANNER_RESPONSE" and step >= 0 and order > planner:
            counts = (row.get("input_tokens", 0), row.get("cache_read_tokens", 0))
            if all(type(n) is int and n >= 0 for n in counts) and sum(counts) > 0:
                planner, tokens = order, sum(counts)

    completed = info.lastCheckpointStep
    if completed >= 0 and meaningful[0] <= completed:
        info.lastMeaningfulType, info.alreadyCompacted = "CHECKPOINT", True
    if completed < 0 or user[0] > completed:
        info.lastUserInput = last_user_text
    if (planner[0] > completed and planner > max(user, checkpoint)
            and (completed >= 0 or planner[1] > last_unindexed_boundary)):
        info.usedTokens, info.usageEstablished = tokens, True
    return info


def inspect_transcript(path):
    with path.open("rb") as stream:
        snapshot = os.fstat(stream.fileno())
        end = start = snapshot.st_size
        chunks = []
        for span in SCAN_SIZES:
            previous = max(0, end - span)
            stream.seek(previous)
            chunks.append(stream.read(start - previous))
            start = previous
            if not start:
                break
        tail = b"".join(reversed(chunks))
        if start:
            stream.seek(start - 1)
            if stream.read(1) != b"\n":
                tail = tail.partition(b"\n")[2]
        # Parse a complete final JSON record even when the newline has not been flushed.
        info = scan_tail(tail.split(b"\n"))
        info.snapshot = (snapshot.st_size, snapshot.st_mtime_ns)
        return info


def transcript_path(store, cid):
    return store.joinpath("brain", cid, *TRANSCRIPT)


def catalog_roots(gemini, names, overrides=None):
    known = {root for name in STORES if (root := (gemini / name).resolve()).parent == gemini}

    def expand(entries):
        result = set()
        for name in entries:
            if name == "auto":
                result.update(root for root in known if (root / "conversation_summaries.db").is_file())
                continue
            root = (gemini / Path(name).expanduser()).resolve()
            if root.parent != gemini or not ID.fullmatch(root.name):
                raise ValueError(f"App data dir must be an immediate child of {gemini}: {name}")
            result.add(root)
        return result

    configured = expand(names)
    selected = expand(overrides) if overrides else configured
    # Even a targeted lookup must detect a second transcript in a known store.
    return sorted(selected), sorted(known | configured | selected)


def catalog_rows(store, cid, *, timeout=0.2):
    db = store / "conversation_summaries.db"
    if not db.is_file():
        return [], 0
    with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=timeout)) as connection:
        connection.row_factory = sqlite3.Row
        if cid:
            return connection.execute(SQL + " WHERE conversation_id = ?", (cid,)).fetchall(), 0
        # Count excluded rows from the same snapshot as the candidate query.
        connection.execute("BEGIN")
        omitted, = connection.execute(
            f"SELECT COUNT(*) FROM conversation_summaries WHERE ({TOP_LEVEL}) IS NOT 1"
        ).fetchone()
        rows = connection.execute(f"{SQL} WHERE {TOP_LEVEL} ORDER BY last_modified_time DESC").fetchall()
        return rows, omitted


def workspace_path(raw):
    try:
        uris = json.loads(raw)
        if not isinstance(uris, list) or not uris:
            return None
        uri = urlparse(uris[0])
        if uri.scheme != "file" or uri.netloc not in ("", "localhost") or uri.query or uri.fragment:
            return None
        path = Path(unquote(uri.path, errors="strict"))
        return path.resolve() if path.is_absolute() and path.is_dir() else None
    except (ValueError, TypeError, AttributeError, OSError):
        return None


def modification_time(value):
    try:
        value = value.strip().replace(" ", "T", 1)
        value = re.sub(r"\.(\d+)", lambda match: "." + match[1][:6].ljust(6, "0"), value, count=1)
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


@dataclass
class Candidate:
    store: Path
    cid: str
    cwd: Path
    transcript: Path
    step_count: int
    idle: float
    info: Transcript

    @property
    def key(self):
        return f"{self.store}/{self.cid}"

    @property
    def generation(self):
        return [self.step_count, self.info.lastStepIndex]


def high_context(tokens, config):
    return 0 < config["immediateTokens"] <= tokens


def evaluate(row, store, roots, config, args, now):
    cid = row["conversation_id"]
    if not isinstance(cid, str) or not ID.fullmatch(cid):
        return None, "invalid conversation ID"
    if row["status"] != "CASCADE_RUN_STATUS_IDLE" or row["not_fully_idle"] != 0:
        return None, "not fully idle"
    if row["parent_conversation_id"] != "" or row["nesting_depth"] != 0 or row["killed"] != 0:
        return None, "nested or killed"
    modified = modification_time(row["last_modified_time"])
    if modified is None or modified > now or type(row["step_count"]) is not int:
        return None, "invalid catalog generation or modification time"

    path = transcript_path(store, cid)
    bypass_idle = args.get("bypass_idle")
    check_age = not (bypass_idle or args.get("ignore_idle_window"))
    min_idle = config["minIdleSec"]
    immediate_idle = min(min_idle, config["immediateGraceSec"])
    try:
        owners = [root for root in roots if transcript_path(root, cid).is_file()]
        if len(owners) != 1:
            return None, "ambiguous transcript ownership" if owners else "missing transcript"
        if owners[0] != store or path.resolve() != path or row["app_data_dir"] not in ("", store.name, str(store)):
            return None, "foreign catalog row or conflicting store metadata"
        cwd = workspace_path(row["workspace_uris"])
        if cwd is None:
            return None, "no accessible local workspace"
        annotation = store / "annotations" / f"{cid}.pbtxt"
        try:
            archived = any(match[1] for match in ARCHIVED.finditer(annotation.read_text(encoding="utf-8")))
        except FileNotFoundError:
            archived = False
        if archived:
            return None, "archived"
        idle = now - modified
        if check_age and args.get("command") == "sweep" and not args.get("conversation"):
            if idle < (immediate_idle if config["immediateTokens"] else min_idle):
                return None, "below minimum idle time"
            if 0 < config["maxIdleSec"] < idle:
                return None, "past maximum idle time"
        info = inspect_transcript(path)
    except (OSError, RuntimeError, UnicodeError):
        return None, "transcript or archive data unavailable"

    candidate = Candidate(store, cid, cwd, path, row["step_count"], idle, info)
    expected = args.get("expected_last_step")
    expected_transcript = args.get("expected_transcript")
    immediate = expected is not None or expected_transcript is not None
    if ((expected is not None and info.lastStepIndex != expected)
            or (expected_transcript is not None and info.snapshot != tuple(expected_transcript))):
        return candidate, "triggering generation changed"
    if info.alreadyCompacted:
        return candidate, "already compacted"
    if info.lastMeaningfulType == "CHECKPOINT" or not info.usageEstablished:
        return candidate, "no fresh token measurement"
    if is_compact_input(info.lastUserInput):
        return candidate, "last input was /compact"
    high = high_context(info.usedTokens, config)
    enough_tokens = high if immediate else info.usedTokens >= config["minTokens"] or (high and not bypass_idle)
    if not enough_tokens:
        return candidate, "below token threshold"
    if check_age:
        if candidate.idle < (immediate_idle if high else min_idle):
            return candidate, "below minimum idle time"
        if 0 < config["maxIdleSec"] < candidate.idle:
            return candidate, "past maximum idle time"
    return candidate, ""


def collect(gemini, config, args):
    stores, roots = catalog_roots(gemini, config["appDataDirs"], args.get("app_data_dir"))
    results, reports = [], []
    now = time.time()
    for store in stores:
        db = store / "conversation_summaries.db"
        if not db.is_file():
            reports.append({"store": str(store), "status": "catalog missing"})
            continue
        try:
            rows, omitted = catalog_rows(store, args.get("conversation"))
        except (sqlite3.Error, OSError) as exc:
            reports.append({"store": str(store), "status": f"catalog skipped: {exc}"})
            continue
        skipped = {"nested or killed": omitted} if omitted else {}
        for row in rows:
            candidate, reason = evaluate(row, store, roots, config, args, now)
            if reason:
                skipped[reason] = skipped.get(reason, 0) + 1
            if candidate:
                results.append((candidate, reason))
        reports.append({"store": str(store), "status": "read", "rows": len(rows) + omitted, "skipped": skipped})
    return results, reports


def read_state(directory):
    state = read_object(directory / "state.json", {})
    state.setdefault("conversations", {})
    records = state["conversations"]
    if not isinstance(records, dict) or any(not isinstance(record, dict) for record in records.values()):
        raise ValueError(f"Invalid conversation state in {directory / 'state.json'}")
    return state


@contextlib.contextmanager
def locked_state(directory, *, nonblocking=False, deadline=None):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "lock").open("a") as lock:
        operation = fcntl.LOCK_EX
        if nonblocking or deadline is not None:
            operation |= fcntl.LOCK_NB
        while deadline is None or time.monotonic() < deadline:
            try:
                fcntl.flock(lock, operation)
                break
            except BlockingIOError:
                if nonblocking or deadline is None:
                    yield None
                    return
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(0.02, remaining))
        else:
            yield None
            return
        yield read_state(directory)


def claim_reason(previous, generation, config, now):
    if previous.get("expiresAt", 0) > now:
        return "in flight"
    if previous.get("generation") != generation:
        return ""
    if previous.get("status") == "success":
        return "already verified for this generation"
    if previous.get("attempts", 0) >= config["maxRetriesPerGeneration"] + 1:
        return "retry budget exhausted"
    if previous.get("retryAt", 0) > now:
        return "retry cooldown"
    return ""


def claim(directory, candidate, config):
    with locked_state(directory) as state:
        records = state["conversations"]
        previous = records.get(candidate.key, {})
        now = time.time()
        reason = claim_reason(previous, candidate.generation, config, now)
        if reason:
            return None, reason
        ticket = uuid.uuid4().hex
        attempts = previous["attempts"] if previous.get("generation") == candidate.generation else 0
        lease = max(config["claimTtlSec"], config["compactTimeoutSec"] + 12)
        records[candidate.key] = {
            "generation": candidate.generation, "ticket": ticket, "status": "started",
            "attempts": attempts + 1, "attemptedAt": now, "expiresAt": now + lease,
            "retryAt": now + config["retryCooldownSec"], "tokensBefore": candidate.info.usedTokens,
        }
        write_object(directory / "state.json", state)
    return ticket, ""


def finish(directory, candidate, ticket, outcome, config, detail=""):
    with locked_state(directory) as state:
        records = state["conversations"]
        record = records.get(candidate.key, {})
        if record.get("ticket") != ticket:
            return
        now = time.time()
        record.pop("ticket")
        record.pop("expiresAt")
        if outcome == "changed":
            # No prompt was submitted; refund the claim without charging a retry.
            record["attempts"] -= 1
            record["retryAt"] = 0
        else:
            record["retryAt"] = now + config["retryCooldownSec"]
        if outcome in ("error", "unverified") and detail:
            record["lastError"] = detail.strip()[:500]
        record.update(status=outcome, finishedAt=now)
        write_object(directory / "state.json", state)


def resolve_agy(override):
    if override:
        expanded = Path(override).expanduser()
        found = shutil.which(str(expanded) if expanded.is_absolute() else override)
        if not found:
            raise ValueError(f"Configured agy executable not found: {override}")
        return str(Path(found).resolve())
    for name in ("agy", Path.home() / ".local/bin/agy", "/usr/local/bin/agy", "/opt/homebrew/bin/agy"):
        found = shutil.which(str(name))
        if found:
            return str(Path(found).resolve())
    raise ValueError("agy was not found; set AGY_BIN or config agyBin")


def select_transport(store, config):
    """Return (transport, agentapi path), or (None, reason) before claiming."""
    mode = config["transport"]
    if mode == "acp":
        return "acp", None
    if store.name != "antigravity":
        if mode == "agentapi":
            return None, "agentapi targets the antigravity App store; use ACP for this store"
        return "acp", None
    in_sidecar = bool(os.environ.get(SIDECAR_DATA))
    missing_agentapi = "agentapi executable not found; check AGY_AGENTAPI_BIN or the App sidecar PATH"
    if mode == "agentapi" or in_sidecar:
        override = config["agentapiBin"]
        if override:
            binary = shutil.which(os.path.expanduser(override))
        else:
            binary = shutil.which("agentapi") or shutil.which(str(store / "bin/agentapi"))
        if binary:
            return "agentapi", binary
        if mode == "agentapi":
            return None, missing_agentapi
    if (store / "antigravity-oauth-token").is_file():
        return "acp", None
    return None, missing_agentapi if in_sidecar else APP_TRANSPORT_REQUIRED


class CompactionError(Exception):
    pass


class AcpError(CompactionError):
    pass


class Acp:
    """Bounded newline-delimited JSON-RPC over one ACP process."""

    def __init__(self, proc, selector, timeout):
        self.proc = proc
        self.selector = selector
        self.timeout = timeout
        self.deadline = time.monotonic() + timeout
        self.stdout = bytearray()
        self.stderr = bytearray()
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            os.set_blocking(pipe.fileno(), False)
        selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
        selector.register(proc.stderr, selectors.EVENT_READ, "stderr")

    def request(self, req_id, method, params):
        message = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        pending = memoryview(json.dumps(message).encode() + b"\n")
        stdin = self.proc.stdin
        self.selector.register(stdin, selectors.EVENT_WRITE, "stdin")
        try:
            while True:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise AcpError(f"ACP timed out after {self.timeout:g}s during {method}")
                events = self.selector.select(remaining)
                # Drain available stderr before interpreting a matching RPC error.
                for key, _ in sorted(events, key=lambda event: event[0].data != "stderr"):
                    if key.data == "stdin":
                        try:
                            pending = pending[os.write(key.fd, pending):]
                        except BlockingIOError:
                            continue
                        if not pending:
                            self.selector.unregister(stdin)
                        continue
                    try:
                        chunk = os.read(key.fd, 65536)
                    except BlockingIOError:
                        continue
                    if key.data == "stderr":
                        if chunk:
                            self.stderr.extend(chunk)
                            del self.stderr[:-4096]
                        else:
                            self.selector.unregister(key.fileobj)
                        continue
                    if not chunk:
                        raise AcpError(f"ACP closed stdout during {method}")
                    self.stdout.extend(chunk)
                    line_end = self.stdout.rfind(b"\n")
                    if line_end < 0 and len(self.stdout) <= 8 * 1024**2:
                        continue
                    if len(self.stdout) > 8 * 1024**2:
                        raise AcpError("ACP response exceeds the line limit")
                    lines = self.stdout[:line_end].split(b"\n")
                    del self.stdout[:line_end + 1]
                    matched, result = False, None
                    for line in lines:
                        try:
                            event = json.loads(line)
                        except (ValueError, UnicodeError) as exc:
                            raise AcpError(f"Invalid ACP JSON during {method}") from exc
                        if not isinstance(event, dict) or event.get("jsonrpc") != "2.0":
                            raise AcpError(f"Invalid ACP message during {method}")
                        if "method" in event:
                            if "id" in event:
                                # Never authorize tool requests from unattended compaction.
                                raise AcpError(f"ACP sent an unsupported server request during {method}")
                            continue
                        if type(event.get("id")) is not int or event["id"] != req_id:
                            continue
                        if pending:
                            raise AcpError(f"ACP responded before {method} was sent")
                        if "error" in event:
                            error = event["error"]
                            description = (f"{error.get('code')}: {error.get('message')}"
                                           if isinstance(error, dict) else repr(error))
                            tail = self.stderr.decode(errors="replace").strip()[-240:]
                            context = f" (stderr: {tail})" if tail else ""
                            raise AcpError(f"ACP {method} error {description}{context}")
                        result = event.get("result")
                        if "result" not in event or (result is not None and not isinstance(result, dict)):
                            raise AcpError(f"ACP rejected or sent an invalid result for {method}")
                        matched = True
                    if matched:
                        return result
        finally:
            if pending:
                self.selector.unregister(stdin)


def stop_process(proc):
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    finally:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            pipe.close()


def run_acp_compact(agy, candidate, timeout, ready):
    env = dict(os.environ, **{INTERNAL: "1"})
    command = [agy, "acp", "--stdio", "--gemini-dir", str(candidate.store.parent),
               "--app-data-dir", candidate.store.name]
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, bufsize=0, close_fds=True, env=env)
    try:
        with selectors.DefaultSelector() as selector:
            client = Acp(proc, selector, timeout)
            init = client.request(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
            if (init or {}).get("protocolVersion") != 1:
                raise AcpError("Unsupported ACP protocol version")
            client.request(2, "session/load", {"sessionId": candidate.cid, "cwd": str(candidate.cwd),
                                               "mcpServers": []})
            if not ready(client.deadline):
                return False
            result = client.request(3, "session/prompt", {"sessionId": candidate.cid,
                                    "prompt": [{"type": "text", "text": "/compact"}]}) or {}
            if result.get("stopReason") not in (None, "end_turn"):
                raise AcpError(f"ACP did not finish /compact ({result['stopReason']!r})")
            return True
    finally:
        stop_process(proc)


def has_new_checkpoint(candidate):
    before = max(candidate.info.lastCheckpointStep, candidate.info.lastStepIndex)
    try:
        return inspect_transcript(candidate.transcript).lastCheckpointStep > before
    except OSError:
        return False


def verify_checkpoint(candidate, timeout=5):
    deadline = time.monotonic() + timeout
    while True:
        if has_new_checkpoint(candidate):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.25, remaining))


def run_agentapi_compact(agentapi_bin, candidate, timeout, ready):
    deadline = time.monotonic() + timeout
    if not ready(deadline):
        return False
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CompactionError("agentapi timed out before sending /compact")
    try:
        result = subprocess.run([agentapi_bin, "send-message", "--as-user", candidate.cid, "/compact"],
                                timeout=min(30, remaining), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True,
                                encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired as exc:
        raise CompactionError("agentapi send-message timed out") from exc

    try:
        payload = json.loads(result.stdout) if result.stdout.strip() else None
    except ValueError:
        payload = None
    if isinstance(payload, dict) and payload.get("error"):
        raise CompactionError(str(payload["error"]))
    if result.returncode:
        detail = (result.stderr.strip() or result.stdout.strip())[-240:]
        raise CompactionError(f"agentapi send-message exited with code {result.returncode}"
                              + (f": {detail}" if detail else ""))

    idle_since = None
    while time.monotonic() < deadline:
        if has_new_checkpoint(candidate):
            return True
        try:
            rows, _ = catalog_rows(candidate.store, candidate.cid,
                                   timeout=max(0, min(0.2, deadline - time.monotonic())))
        except (OSError, sqlite3.Error):
            rows = []
        now = time.monotonic()
        if len(rows) == 1 and rows[0]["status"] == "CASCADE_RUN_STATUS_IDLE" and rows[0]["not_fully_idle"] == 0:
            if idle_since is None:
                idle_since = now
            elif now - idle_since >= AGENTAPI_IDLE_GRACE_SEC:
                # The transcript may have been flushed during the catalog read.
                if has_new_checkpoint(candidate):
                    return True
                raise CompactionError("agentapi session returned to idle without a new completed checkpoint")
        else:
            idle_since = None
        if now < deadline:
            time.sleep(min(0.25, deadline - now))
    raise CompactionError("agentapi timed out waiting for a new completed checkpoint")


def still_eligible(candidate, config, args):
    # Reopen both ownership checks and the targeted catalog query. The last
    # check, after session/load, ignores idle *age*: load itself can touch it.
    _, roots = catalog_roots(candidate.store.parent, config["appDataDirs"], args.get("app_data_dir"))
    try:
        rows, _ = catalog_rows(candidate.store, candidate.cid)
    except (OSError, sqlite3.Error):
        return False
    if len(rows) != 1:
        return False
    current, reason = evaluate(rows[0], candidate.store, roots, config, args, time.time())
    return (not reason and current.generation == candidate.generation
            and current.info.snapshot == candidate.info.snapshot
            and current.cwd == candidate.cwd)


def compact_one(directory, candidate, args, config, transport, binary):
    if not still_eligible(candidate, config, args):
        return "changed", "catalog or transcript changed before claim"
    ticket, reason = claim(directory, candidate, config)
    if not ticket:
        return "skipped", reason

    outcome = "changed"
    detail = "catalog or transcript changed before /compact dispatch"
    try:
        def ready(deadline):
            with locked_state(directory, deadline=deadline) as state:
                if state is None:
                    label = "ACP" if transport == "acp" else "agentapi"
                    raise CompactionError(f"{label} timed out waiting for the state lock")
                record = state["conversations"].get(candidate.key, {})
                now = time.time()
                if record.get("ticket") != ticket or record["expiresAt"] <= now:
                    return False
                required = now + config["compactTimeoutSec"] + 8
                if record["expiresAt"] < required:
                    record["expiresAt"] = required
                    write_object(directory / "state.json", state)
            return still_eligible(candidate, config, {**args, "ignore_idle_window": True})

        if still_eligible(candidate, config, args):
            timeout = config["compactTimeoutSec"]
            send = run_agentapi_compact if transport == "agentapi" else run_acp_compact
            if send(binary, candidate, timeout, ready):
                if transport == "agentapi" or verify_checkpoint(candidate):
                    outcome, detail = "success", "new native checkpoint verified"
                else:
                    outcome, detail = "unverified", "ACP finished without a new completed checkpoint"
    except (CompactionError, OSError) as exc:
        outcome, detail = "error", str(exc)
    finally:
        finish(directory, candidate, ticket, outcome, config, detail)
    return outcome, detail


def spawn_worker(args):
    return subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "sweep", *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )


def maybe_schedule_sweep(config, gemini, stores):
    interval = config["sweepIntervalSec"]
    if not interval:
        return
    if stores and not any(select_transport(store, config)[0] for store in stores):
        return
    directory = state_dir()
    with locked_state(directory, nonblocking=True) as state:
        if state is None:
            return
        now = time.time()
        if now - state.get("lastHookSweepAt", 0) < interval:
            return
        state["lastHookSweepAt"] = now
        write_object(directory / "state.json", state)
    try:
        spawn_worker(["--gemini-dir", str(gemini)])
    except OSError:
        with locked_state(directory, nonblocking=True) as state:
            if state is not None and state.get("lastHookSweepAt") == now:
                del state["lastHookSweepAt"]
                write_object(directory / "state.json", state)


def hook_transcript(payload):
    cid = payload.get("conversationId")
    raw = payload.get("transcriptPath")
    if not isinstance(cid, str) or not ID.fullmatch(cid) or not isinstance(raw, str):
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute() or path.parts[-5:] != ("brain", cid, *TRANSCRIPT) or len(path.parts) < 8:
        return None
    store = path.parents[4].resolve()
    if path.resolve() != transcript_path(store, cid) or not ID.fullmatch(store.name):
        return None
    return store, cid


def hook_command(event):
    try:
        if os.environ.get(INTERNAL) == "1":
            return 0
        payload = json.loads(sys.stdin.read(1024 * 1024 + 1))
        if not isinstance(payload, dict):
            return 0
        config = load_config({})
        if not config["enabled"]:
            return 0
        address = hook_transcript(payload)
        gemini = address[0].parent if address else (Path.home() / ".gemini").resolve()
        if event == "session-start-hook":
            selected, _ = catalog_roots(gemini, config["appDataDirs"])
            maybe_schedule_sweep(config, gemini, selected)
            return 0
        if (not address or payload.get("fullyIdle") is not True
                or payload.get("terminationReason") not in NORMAL_STOP
                or not isinstance(payload.get("lastUserInput", ""), str)
                or is_compact_input(payload.get("lastUserInput"))):
            return 0
        store, cid = address
        selected, _ = catalog_roots(gemini, config["appDataDirs"])
        if store not in selected:
            return 0
        maybe_schedule_sweep(config, gemini, selected)
        if not config["immediateTokens"] or not select_transport(store, config)[0]:
            return 0
        info = inspect_transcript(transcript_path(store, cid))
        if (info.usageEstablished and not info.alreadyCompacted
                and info.lastMeaningfulType != "CHECKPOINT" and not is_compact_input(info.lastUserInput)
                and high_context(info.usedTokens, config)):
            spawn_worker(["--gemini-dir", str(gemini), "--app-data-dir", store.name,
                          "--conversation", cid, "--expected-last-step", str(info.lastStepIndex),
                          "--expected-transcript", str(info.snapshot[0]), str(info.snapshot[1]),
                          "--delay", str(config["immediateDelaySec"]), "--bypass-idle"])
    except Exception:
        # Hook failures must never change the host conversation's execution.
        pass
    finally:
        print("{}", flush=True)
    return 0


def candidate_reason(candidate, reason, state, config):
    if not config["enabled"]:
        return "disabled"
    return reason or claim_reason(state["conversations"].get(candidate.key, {}),
                                  candidate.generation, config, time.time())


def status_command(directory, config, candidates, stores, args):
    state = read_state(directory)
    recent = []
    for candidate, reason in candidates:
        high = high_context(candidate.info.usedTokens, config)
        if not candidate.info.usageEstablished or (not high and candidate.info.usedTokens < config["minTokens"]):
            continue
        transport, routing_detail = select_transport(candidate.store, config)
        eligibility = candidate_reason(candidate, reason or (routing_detail if not transport else ""),
                                       state, config)
        recent.append({"conversationId": candidate.cid, "store": candidate.store.name,
                       "usedTokens": candidate.info.usedTokens, "idleSec": int(candidate.idle),
                       "transport": transport,
                       "eligibility": eligibility or ("eligible (immediate)" if high else "eligible")})
    history = sorted(state["conversations"].items(),
                     key=lambda item: item[1]["attemptedAt"], reverse=True)[:15]
    if args["json"]:
        config = {**config, "appDataDirs": args["app_data_dir"] or config["appDataDirs"]}
        print(json.dumps({"config": config, "configPath": str(config_path()),
                          "stateDir": str(directory), "stores": stores, "candidates": recent,
                          "lastSweepAt": state.get("lastSweepAt"),
                          "lastHookSweepAt": state.get("lastHookSweepAt"),
                          "history": dict(history)}, indent=2))
        return
    print(f"Auto Compact {'enabled' if config['enabled'] else 'disabled'}")
    print(f"Idle: {config['minTokens']:,} tokens; immediate: {config['immediateTokens']:,} tokens")
    for store in stores:
        print(f"{store['store']}: {store['status']}")
    if state.get("lastSweepAt"):
        print("Last sweep: " + datetime.fromtimestamp(state["lastSweepAt"], timezone.utc).isoformat())
    if not recent:
        print("No recent high-token conversations found.")
    for item in recent:
        print(f"{item['store']}/{item['conversationId']}: {item['usedTokens']:,} tokens, "
              f"idle {item['idleSec']}s — {item['eligibility']}")
    for key, item in history:
        error = f" — {item['lastError']}" if item.get("lastError") else ""
        print(f"Recent attempt {key}: {item['status']}{error}")


def sweep(directory, config, candidates, stores, args):
    if args["verbose"]:
        for store in stores:
            print(f"{store['store']}: {store['status']}")
            for reason, count in sorted(store.get("skipped", {}).items()):
                print(f"  {count:3} skipped: {reason}")
    if not config["enabled"]:
        print("Auto Compact is disabled.")
        return 0
    state = read_state(directory)
    acted = failed = 0
    if not args["dry_run"] and not args["conversation"]:
        with locked_state(directory) as current:
            current["lastSweepAt"] = time.time()
            write_object(directory / "state.json", current)
    routes = {}
    # Use the most recent eligible sessions first, regardless of catalog order.
    for candidate, reason in sorted(candidates, key=lambda item: item[0].idle):
        reason = candidate_reason(candidate, reason, state, config)
        if reason:
            if args["verbose"] and (args["conversation"] or reason in
                                    {"in flight", "retry cooldown", "retry budget exhausted"}):
                print(f"{candidate.store.name}/{candidate.cid}: {reason}")
            continue
        if acted >= config["maxCompactionsPerRun"]:
            break
        label = f"{candidate.store.name}/{candidate.cid} ({candidate.info.usedTokens:,} tokens)"
        if candidate.store not in routes:
            routes[candidate.store] = select_transport(candidate.store, config)
        transport, routing_detail = routes[candidate.store]
        if not transport:
            print(f"{label}: {routing_detail}")
            continue
        if args["dry_run"]:
            print(f"[dry-run] would compact {label}")
            acted += 1
            continue
        binary = resolve_agy(config["agyBin"]) if transport == "acp" else routing_detail
        outcome, detail = compact_one(directory, candidate, args, config, transport, binary)
        if outcome not in {"skipped", "changed"}:
            acted += 1
        if outcome in {"error", "unverified"}:
            failed += 1
        print(f"{label}: {detail}", flush=True)
    if not acted:
        print("No eligible conversations to compact.")
    return int(bool(failed))


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    for name in ("stop-hook", "session-start-hook"):
        commands.add_parser(name)
    status = commands.add_parser("status", help="show stores, candidates and compaction history")
    status.add_argument("--json", action="store_true")
    run = commands.add_parser("sweep", help="check conversations and compact eligible ones")
    for subcommand in (status, run):
        subcommand.add_argument("--gemini-dir", type=Path, default=Path.home() / ".gemini")
        subcommand.add_argument("--app-data-dir", action="append", metavar="DIR")
        subcommand.add_argument("--transport", choices=TRANSPORTS)
        subcommand.add_argument("--agentapi-bin", metavar="PATH")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--verbose", action="store_true")
    run.add_argument("--conversation", metavar="CID")
    run.add_argument("--min-tokens", type=int, metavar="N")
    run.add_argument("--immediate-tokens", type=int, metavar="N")
    run.add_argument("--min-idle", type=int, metavar="SECONDS")
    run.add_argument("--max-idle", type=int, metavar="SECONDS")
    run.add_argument("--delay", type=int, default=0, metavar="SECONDS")
    run.add_argument("--bypass-idle", action="store_true")
    run.add_argument("--expected-last-step", type=int, metavar="N")
    run.add_argument("--expected-transcript", type=int, nargs=2, metavar=("BYTES", "MTIME_NS"))
    run.add_argument("--agy-bin", metavar="PATH")

    config = commands.add_parser("config", help="show or change the shared config")
    action = config.add_mutually_exclusive_group()
    action.add_argument("--show", action="store_true")
    action.add_argument("--set", action="extend", nargs="+", metavar="KEY=VALUE")
    action.add_argument("--reset", action="store_true")
    return cli


def main(argv=None):
    cli = parser()
    args = vars(cli.parse_args(argv))
    name = args["command"]
    if name in ("stop-hook", "session-start-hook"):
        return hook_command(name)
    if name == "sweep":
        cid = args["conversation"]
        expected = args["expected_last_step"]
        expected_transcript = args["expected_transcript"]
        if cid is not None and not ID.fullmatch(cid):
            cli.error("invalid conversation ID")
        if not cid and (args["bypass_idle"] or expected is not None or expected_transcript is not None):
            cli.error("--bypass-idle, --expected-last-step and --expected-transcript require --conversation")
        if args["delay"] < 0 or (expected is not None and expected < 0) or (
                expected_transcript is not None and min(expected_transcript) < 0):
            cli.error("--delay, --expected-last-step and --expected-transcript must be non-negative")
        if args["delay"]:
            time.sleep(args["delay"])
    try:
        if name == "config":
            config_command(args)
            return 0
        config = load_config(args)
        directory = state_dir()
        candidates, stores = collect(args["gemini_dir"].expanduser().resolve(), config, args)
        if name == "status":
            status_command(directory, config, candidates, stores, args)
            return 0
        return sweep(directory, config, candidates, stores, args)
    except (OSError, ValueError) as exc:
        print(f"Auto Compact: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
