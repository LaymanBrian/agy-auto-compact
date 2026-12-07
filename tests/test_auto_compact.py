import contextlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "auto_compact.py"
sys.path.insert(0, str(SCRIPT.parent))
import auto_compact as compact


SCHEMA = """CREATE TABLE conversation_summaries (
    conversation_id TEXT PRIMARY KEY, step_count INTEGER, last_modified_time TEXT,
    workspace_uris TEXT, status TEXT, parent_conversation_id TEXT, nesting_depth INTEGER,
    not_fully_idle INTEGER, killed INTEGER, app_data_dir TEXT
)"""
PLANNER = {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 10000,
           "cache_read_tokens": 410000}
USER = {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>hello</USER_REQUEST>"}
CHECKPOINT = {"step_index": 3, "type": "CHECKPOINT", "status": "DONE"}


def append_lines(path, *rows):
    with path.open("ab") as output:
        for row in rows:
            output.write(row if isinstance(row, bytes) else (json.dumps(row) + "\n").encode())


class Fixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.gemini = self.root / ".gemini"
        self.state = self.root / "state"
        self.workspace = self.root / "Résumé workspace"
        self.workspace.mkdir()
        self.config_path = self.root / "config.json"
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("AGY_AUTO_COMPACT_")
                    and k not in ("AGY_BIN", "AGY_AGENTAPI_BIN", compact.SIDECAR_DATA)}
        self.env.update(HOME=str(self.root), AGY_AUTO_COMPACT_STATE_DIR=str(self.state),
                        AGY_AUTO_COMPACT_CONFIG=str(self.config_path))
        env = mock.patch.dict(os.environ, self.env, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.config = {**compact.DEFAULTS}
        self.app, self.cli = [self.gemini / name for name in compact.STORES]

    def save_settings(self, **values):
        self.config_path.write_text(json.dumps(values), encoding="utf-8")

    def insert(self, cid="test-cid", *, store=None, age=1200, step_count=2, workspace=None,
               acp_login=True, **fields):
        store = store or self.app
        store.mkdir(parents=True, exist_ok=True)
        if store.name == "antigravity" and acp_login:
            (store / "antigravity-oauth-token").touch()
        db = store / "conversation_summaries.db"
        new = not db.exists()
        defaults = ("CASCADE_RUN_STATUS_IDLE", "", 0, 0, 0, store.name)
        columns = ("status", "parent_conversation_id", "nesting_depth", "not_fully_idle", "killed", "app_data_dir")
        row = (
            cid, step_count, datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat(),
            json.dumps([self.workspace.as_uri()] if workspace is None else workspace),
            *(fields.get(key, default) for key, default in zip(columns, defaults)),
        )
        with contextlib.closing(sqlite3.connect(db)) as con, con:
            if new:
                con.execute(SCHEMA)
            con.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)

    def transcript(self, cid="test-cid", *, store=None, rows=(USER, PLANNER)):
        path = compact.transcript_path(store or self.app, cid)
        path.parent.mkdir(parents=True, exist_ok=True)
        append_lines(path, *rows)
        return path

    def collect(self, **args):
        return compact.collect(self.gemini, self.config, args)

    def candidate(self, *, acp_login=True):
        self.insert(acp_login=acp_login)
        self.transcript()
        return self.collect()[0][0][0]

    def command(self, *args, payload=None, env=None):
        return subprocess.run([sys.executable, "-B", str(SCRIPT), *args], text=True,
                              input=payload, capture_output=True, timeout=8, env=env)


class TranscriptTests(Fixture):
    def test_expanding_tail_and_malformed_rows(self):
        path = self.transcript(rows=(USER, PLANNER))
        append_lines(path, b"null\n", b"{invalid}\n", b"123\n",
                     {"type": "COMMAND", "step_index": 2, "content": "x" * (1200 * 1024)},
                     {"type": "PLANNER_RESPONSE", "step_index": 3, "input_tokens": "bogus"},
                     b'{"step_index":90,"type":"USER_INPUT"')
        info = compact.inspect_transcript(path)
        self.assertTrue(info.usageEstablished)
        self.assertEqual(info.usedTokens, 420000)
        self.assertEqual(info.lastStepIndex, 3)
        self.assertEqual(info.lastMeaningfulType, "PLANNER_RESPONSE")
        self.assertEqual(info.lastUserInput, "hello")

    def test_checkpoint_blocks_old_usage_and_accepts_fresh_usage(self):
        path = self.transcript(rows=(USER, PLANNER, CHECKPOINT))
        info = compact.inspect_transcript(path)
        self.assertTrue(info.alreadyCompacted)
        self.assertFalse(info.usageEstablished)
        self.assertEqual(info.lastCheckpointStep, 3)
        append_lines(path, {**USER, "step_index": 4}, {**PLANNER, "step_index": 5})
        info = compact.inspect_transcript(path)
        self.assertFalse(info.alreadyCompacted)
        self.assertTrue(info.usageEstablished)
        self.assertEqual(info.lastCheckpointStep, 3)

    def test_checkpoint_and_usage_follow_step_index_not_flush_order(self):
        path = self.transcript(rows=(
            {**CHECKPOINT, "step_index": 100},
            {"type": "COMMAND", "step_index": 50, "content": "x" * (300 * 1024)},
            {**CHECKPOINT, "step_index": 80},
            {**PLANNER, "step_index": 99},
            {**USER, "step_index": 100},
        ))
        info = compact.inspect_transcript(path)
        self.assertEqual((info.lastCheckpointStep, info.lastMeaningfulType), (100, "CHECKPOINT"))
        self.assertTrue(info.alreadyCompacted)
        self.assertFalse(info.usageEstablished)
        self.assertEqual(info.usedTokens, 0)

        append_lines(path, {**PLANNER, "step_index": 102, "cache_read_tokens": 200000},
                     {**USER, "step_index": 101}, {**PLANNER, "step_index": 98})
        info = compact.inspect_transcript(path)
        self.assertEqual((info.lastStepIndex, info.lastMeaningfulType), (102, "PLANNER_RESPONSE"))
        self.assertEqual(info.usedTokens, 210000)
        self.assertFalse(info.alreadyCompacted)

    def test_unindexed_meaningful_rows_fall_back_to_file_order(self):
        path = self.transcript(rows=({"type": "PLANNER_RESPONSE"}, {"type": "USER_INPUT", "content": "latest"}))
        info = compact.inspect_transcript(path)
        self.assertEqual((info.lastMeaningfulType, info.lastUserInput), ("USER_INPUT", "latest"))
        self.assertFalse(info.usageEstablished)

    def test_partial_or_unfinished_checkpoint_is_never_a_success(self):
        candidate = self.candidate()
        append_lines(candidate.transcript, {**USER, "step_index": 2, "content": "/compact"},
                     {**CHECKPOINT, "status": "IN_PROGRESS"})
        self.assertFalse(compact.verify_checkpoint(candidate, timeout=0))
        info = compact.inspect_transcript(candidate.transcript)
        self.assertFalse(info.usageEstablished)
        self.assertFalse(info.alreadyCompacted)
        append_lines(candidate.transcript, b'{"type":"CHECKPOINT","step_index":4')
        self.assertFalse(compact.verify_checkpoint(candidate, timeout=0))

    def test_checkpoint_completion_requires_explicit_done(self):
        candidate = self.candidate()
        append_lines(candidate.transcript, {"type": "CHECKPOINT", "step_index": 2},
                     {**CHECKPOINT, "status": ""})
        self.assertEqual(compact.inspect_transcript(candidate.transcript).lastCheckpointStep, -1)
        self.assertFalse(compact.verify_checkpoint(candidate, timeout=0))
        append_lines(candidate.transcript, {**CHECKPOINT, "status": "Done"})
        self.assertTrue(compact.verify_checkpoint(candidate, timeout=0))

    def test_complete_final_record_without_newline_is_parsed(self):
        path = self.transcript(rows=(USER, json.dumps(PLANNER).encode()))
        self.assertEqual(compact.inspect_transcript(path).usedTokens, 420000)
        append_lines(path, b"\n", json.dumps(CHECKPOINT).encode())
        info = compact.inspect_transcript(path)
        self.assertEqual(info.lastCheckpointStep, 3)
        self.assertFalse(info.usageEstablished)

    def test_append_after_size_snapshot_is_seen_on_next_read(self):
        path = self.transcript()

        def fstat(fd):
            snapshot = real_fstat(fd)
            append_lines(path, CHECKPOINT)
            return snapshot

        real_fstat = os.fstat
        with mock.patch.object(compact.os, "fstat", side_effect=fstat):
            self.assertEqual(compact.inspect_transcript(path).lastCheckpointStep, -1)
        self.assertEqual(compact.inspect_transcript(path).lastCheckpointStep, 3)

    def test_bound_and_user_turn_without_usage_fail_closed(self):
        path = self.transcript()
        append_lines(path, {**USER, "step_index": 2})
        self.assertFalse(compact.inspect_transcript(path).usageEstablished)
        append_lines(path, b"x" * (compact.SCAN_SIZES[-1] + 1) + b"\n")
        self.assertFalse(compact.inspect_transcript(path).usageEstablished)


class CatalogTests(Fixture):
    def test_cross_catalog_ownership_and_ambiguity_with_explicit_store(self):
        self.insert(store=self.app, app_data_dir=self.app.name)
        self.insert(store=self.cli)
        self.transcript(store=self.cli)
        results, reports = self.collect()
        self.assertEqual([(c.store, reason) for c, reason in results], [(self.cli, "")])
        self.assertEqual(reports[0]["skipped"], {"foreign catalog row or conflicting store metadata": 1})
        self.transcript(store=self.app)
        self.config["appDataDirs"] = [self.cli.name]
        results, reports = self.collect(conversation="test-cid")
        self.assertEqual(results, [])
        self.assertEqual(reports[0]["skipped"], {"ambiguous transcript ownership": 1})

    def test_conflicting_metadata_or_missing_owner_row(self):
        self.insert(store=self.app)
        self.transcript(store=self.cli)
        self.assertEqual(self.collect()[0], [])
        self.insert(store=self.cli, app_data_dir=self.app.name)
        self.assertEqual(self.collect()[0], [])

    def test_target_override_still_checks_other_configured_store_transcripts(self):
        self.insert()
        self.transcript()
        custom = self.gemini / "custom-store"
        self.transcript(store=custom)
        self.config["appDataDirs"] = [self.app.name, custom.name]
        results, reports = self.collect(conversation="test-cid", app_data_dir=[self.app.name])
        self.assertEqual(results, [])
        self.assertEqual(reports[0]["skipped"], {"ambiguous transcript ownership": 1})

    def test_threshold_idle_archive_subagent_and_workspace_filters(self):
        for cid, fields, rows in [
            ("idle", {}, (USER, PLANNER)),
            ("young", {"age": 5}, (USER, PLANNER)),
            ("lower", {"age": 10}, (USER, {**PLANNER, "cache_read_tokens": 180000})),
            ("old", {"age": 4000}, (USER, PLANNER)),
            ("archived", {}, (USER, PLANNER)),
            ("subagent", {"parent_conversation_id": "idle", "nesting_depth": 1}, (USER, PLANNER)),
            ("active", {"not_fully_idle": 1}, (USER, PLANNER)),
            ("running", {"status": "CASCADE_RUN_STATUS_RUNNING"}, (USER, PLANNER)),
            ("killed", {"killed": 1}, (USER, PLANNER)),
            ("remote", {"workspace": ["file://elsewhere/tmp"]}, (USER, PLANNER)),
            ("missing", {"workspace": ["file:///nonexistent/agy-test"]}, (USER, PLANNER)),
            ("wsless", {"workspace": []}, (USER, PLANNER)),
        ]:
            self.insert(cid, **fields)
            self.transcript(cid, rows=rows)
        archive = self.app / "annotations" / "archived.pbtxt"
        archive.parent.mkdir()
        archive.write_text('title: "keep" archived: true\n', encoding="utf-8")
        (archive.parent / "idle.pbtxt").write_text('title: "archived: true"\n', encoding="utf-8")

        results, reports = self.collect()
        self.assertEqual({c.cid for c, reason in results if not reason}, {"idle"})
        self.assertEqual(next(c.cwd for c, _ in results if c.cid == "idle"), self.workspace)
        self.assertEqual(reports[0]["skipped"]["no accessible local workspace"], 3)
        self.assertEqual(self.collect(conversation="young", expected_last_step=1, bypass_idle=True)[0][0][1], "")
        self.assertEqual(self.collect(conversation="lower", expected_last_step=1, bypass_idle=True)[0][0][1],
                         "below token threshold")
        self.assertEqual(self.collect(conversation="lower", bypass_idle=True)[0][0][1], "")

    def test_sweep_grace_for_high_context_keeps_normal_idle_window_and_age_cap(self):
        cases = {
            "too-soon": (10, 400000),
            "high": (45, 400000),
            "normal-young": (45, 399999),
            "normal": (1000, 150000),
            "too-old": (4000, 500000),
        }
        for cid, (age, tokens) in cases.items():
            self.insert(cid, age=age)
            self.transcript(cid, rows=(USER, {**PLANNER, "input_tokens": tokens, "cache_read_tokens": 0}))
        preview = self.command("sweep", "--dry-run", "--verbose")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        selected = [line.split("/")[1].split()[0] for line in preview.stdout.splitlines()
                    if line.startswith("[dry-run] would compact")]
        self.assertEqual(selected, ["high", "normal"])
        status = self.command("status", "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        candidates = {item["conversationId"]: item["eligibility"]
                      for item in json.loads(status.stdout)["candidates"]}
        self.assertEqual(candidates, {
            "high": "eligible (immediate)", "normal": "eligible", "too-old": "past maximum idle time",
            "too-soon": "below minimum idle time", "normal-young": "below minimum idle time",
        })
        with mock.patch.dict(os.environ, {"AGY_AUTO_COMPACT_IMMEDIATE_GRACE_SEC": "60"}):
            preview = self.command("sweep", "--dry-run")
            self.assertNotIn("would compact antigravity/high", preview.stdout)

    def test_target_and_sweep_both_find_older_session_and_report_filtered_rows(self):
        self.insert("target", age=1500)
        self.transcript("target")
        for index in range(110):
            self.insert(f"nested-{index}", age=10, parent_conversation_id="target", nesting_depth=1)
            self.insert(f"killed-{index}", age=10, killed=1)
            self.insert(f"busy-{index}", age=10, not_fully_idle=1)
        self.insert("foreign", age=10, app_data_dir=self.cli.name)
        self.transcript("foreign")
        self.cli.mkdir()
        with contextlib.closing(sqlite3.connect(self.cli / "conversation_summaries.db")) as connection:
            connection.execute("CREATE TABLE conversation_summaries (old_column TEXT)")
        rows, reports = self.collect()
        self.assertEqual([(c.cid, reason) for c, reason in rows], [("target", "")])
        self.assertEqual(reports[0]["rows"], 332)
        self.assertEqual(reports[0]["skipped"], {
            "nested or killed": 220,
            "not fully idle": 110,
            "foreign catalog row or conflicting store metadata": 1,
        })
        rows, reports = self.collect(conversation="target")
        self.assertEqual(rows[0][0].cid, "target")
        self.assertEqual((reports[0]["rows"], reports[0]["skipped"]), (1, {}))
        self.assertIn("catalog skipped", reports[1]["status"])
        status = self.command("status", "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["stores"][0]["skipped"]["nested or killed"], 220)
        sweep = self.command("sweep", "--dry-run", "--verbose")
        self.assertEqual(sweep.returncode, 0, sweep.stderr)
        self.assertIn("220 skipped: nested or killed", sweep.stdout)
        self.assertIn("[dry-run] would compact antigravity/target", sweep.stdout)

    def test_live_wal_and_uri_escaped_store_path(self):
        gemini = self.root / "custom #? data"
        store = gemini / "antigravity"
        self.insert(store=store)
        self.transcript(store=store)
        with contextlib.closing(sqlite3.connect(store / "conversation_summaries.db")) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=wal").fetchone()[0], "wal")
            writer.execute("UPDATE conversation_summaries SET not_fully_idle = 1")
            writer.commit()
            self.assertEqual(compact.collect(gemini, self.config, {})[1][0]["skipped"], {"not fully idle": 1})


class HooksAndConfigTests(Fixture):
    def call_hook(self, event, payload):
        with mock.patch.object(sys, "stdin", io.StringIO(payload)), contextlib.redirect_stdout(io.StringIO()) as out:
            result = compact.hook_command(event)
        self.assertEqual((result, out.getvalue()), (0, "{}\n"))

    def test_stop_rejects_non_idle_cancel_error_compact_and_invalid_payload(self):
        candidate = self.candidate()
        payload = dict(conversationId=candidate.cid, fullyIdle=True, lastUserInput="hello",
                       terminationReason="NO_TOOL_CALL", transcriptPath=str(candidate.transcript))
        overrides = [
            {"fullyIdle": False}, {"fullyIdle": 1}, {"terminationReason": "USER_CANCELED"},
            {"terminationReason": "ERROR"}, {"terminationReason": "MAX_TOKEN_BUDGET_EXCEEDED"},
            {"terminationReason": "TERMINAL_CUSTOM_HOOK"}, {"lastUserInput": " /compact\tcontext"},
            {"lastUserInput": {}}, {"conversationId": "other"}, {"conversationId": "../test-cid"},
            {"transcriptPath": str(candidate.transcript) + ".bak"}, {"transcriptPath": "relative/file"},
        ]
        with mock.patch.object(compact, "spawn_worker") as spawn:
            for override in overrides:
                with self.subTest(override=override):
                    self.call_hook("stop-hook", json.dumps({**payload, **override}))
            for malformed in ("[]", "not json", "", "null"):
                self.call_hook("stop-hook", malformed)
            with mock.patch.dict(os.environ, {compact.INTERNAL: "1"}):
                self.call_hook("stop-hook", json.dumps(payload))
                self.call_hook("session-start-hook", "{}")
            spawn.assert_not_called()
            self.assertFalse(self.state.exists())

    def test_stop_dispatches_generation_and_child_stdio_is_closed(self):
        gemini = self.root / "brain" / "custom-gemini"
        store = gemini / self.app.name
        self.insert(store=store)
        path = self.transcript(store=store)
        with mock.patch.object(subprocess, "Popen") as spawn:
            self.call_hook("stop-hook", json.dumps(dict(
                conversationId="test-cid", fullyIdle=True, terminationReason="NO_TOOL_CALL",
                transcriptPath=str(path))))
        self.assertEqual(spawn.call_count, 2)
        self.assertEqual(spawn.call_args_list[0].args[0][-2:], ["--gemini-dir", str(gemini)])
        worker = spawn.call_args_list[1]
        snapshot = path.stat()
        self.assertEqual(worker.args[0][-14:], [
            "--gemini-dir", str(gemini), "--app-data-dir", store.name, "--conversation", "test-cid",
            "--expected-last-step", "1", "--expected-transcript", str(snapshot.st_size),
            str(snapshot.st_mtime_ns), "--delay", "3", "--bypass-idle",
        ])
        for call in spawn.call_args_list:
            for stream in ("stdin", "stdout", "stderr"):
                self.assertEqual(call.kwargs[stream], subprocess.DEVNULL)
            self.assertTrue(call.kwargs["start_new_session"])
            self.assertTrue(call.kwargs["close_fds"])

    def test_worker_aborts_drift_even_if_latest_turn_has_high_tokens(self):
        candidate = self.candidate()
        append_lines(candidate.transcript, {**USER, "step_index": 2}, {**PLANNER, "step_index": 3})
        result = self.command("sweep", "--conversation", candidate.cid, "--expected-last-step", "1",
                              "--bypass-idle", "--verbose", "--agy-bin", "/does-not-exist")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("triggering generation changed", result.stdout)
        self.assertFalse(self.state.exists())

    def test_stop_worker_rejects_new_turn_reusing_max_step_index(self):
        candidate = self.candidate()
        self.save_settings(sweepIntervalSec=0, immediateDelaySec=0)
        with mock.patch.object(compact, "spawn_worker") as spawn:
            self.call_hook("stop-hook", json.dumps(dict(
                conversationId=candidate.cid, fullyIdle=True, terminationReason="NO_TOOL_CALL",
                transcriptPath=str(candidate.transcript))))
        spawn.assert_called_once()
        append_lines(candidate.transcript, {**USER, "step_index": 1, "content": "Next turn"}, PLANNER)
        current = compact.inspect_transcript(candidate.transcript)
        self.assertEqual(current.lastStepIndex, candidate.info.lastStepIndex)
        self.assertTrue(current.usageEstablished)

        result = self.command("sweep", *spawn.call_args.args[0], "--verbose", "--agy-bin", "/does-not-exist")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("triggering generation changed", result.stdout)
        self.assertFalse(self.state.exists())

    def test_app_hooks_defer_when_only_store_has_no_acp_login(self):
        candidate = self.candidate(acp_login=False)
        payload = json.dumps(dict(conversationId=candidate.cid, fullyIdle=True, terminationReason="NO_TOOL_CALL",
                                  transcriptPath=str(candidate.transcript)))
        with mock.patch.object(compact, "spawn_worker") as spawn:
            self.call_hook("stop-hook", payload)
            self.call_hook("session-start-hook", payload)
        spawn.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_session_start_throttle_fail_open_and_disable(self):
        with mock.patch.object(compact, "spawn_worker") as spawn:
            self.call_hook("session-start-hook", "[]")
            self.call_hook("session-start-hook", "{}")
            self.call_hook("session-start-hook", "{}")
            self.assertEqual(spawn.call_count, 1)
            state = compact.read_state(self.state)
            self.assertGreater(state["lastHookSweepAt"], 0)
            self.assertEqual(state["conversations"], {})
            spawn.reset_mock()
            self.save_settings(enabled=False)
            self.call_hook("session-start-hook", "{}")
            self.config_path.write_text("bad json")
            self.call_hook("session-start-hook", "{}")
            spawn.assert_not_called()
        self.save_settings(sweepIntervalSec=1)
        with mock.patch.object(compact.time, "time", return_value=state["lastHookSweepAt"] + 60):
            with mock.patch.object(compact, "spawn_worker", side_effect=OSError):
                self.call_hook("session-start-hook", "{}")
        self.assertNotIn("lastHookSweepAt", compact.read_state(self.state))

    def test_precedence_set_reset_and_argv_binary(self):
        self.assertEqual(compact.load_config({})["minTokens"], 150000)
        set_result = self.command("config", "--set", "minTokens=111", "appDataDirs=[\"antigravity-cli\"]")
        self.assertEqual(set_result.returncode, 0, set_result.stderr)
        self.assertEqual(compact.load_config({})["minTokens"], 111)
        with mock.patch.dict(os.environ, {"AGY_AUTO_COMPACT_MIN_TOKENS": "222", "AGY_BIN": "env-agy"}):
            self.assertEqual(compact.load_config({})["minTokens"], 222)
            args = vars(compact.parser().parse_args(["sweep", "--min-tokens", "333", "--agy-bin", "flag-agy"]))
            settings = compact.load_config(args)
            self.assertEqual((settings["minTokens"], settings["agyBin"]), (333, "flag-agy"))
        invalid = self.command("config", "--set", "minTokens=true")
        self.assertNotEqual(invalid.returncode, 0)
        self.assertEqual(compact.load_config({})["minTokens"], 111)
        reset = self.command("config", "--reset")
        self.assertEqual(reset.returncode, 0, reset.stderr)
        self.assertEqual(compact.load_config({}), compact.DEFAULTS)

    def test_config_set_rejects_invalid_store_names_without_persisting_other_updates(self):
        self.save_settings(minTokens=123)
        before = self.config_path.read_bytes()
        for invalid in ("../outside", "", "parent/child", r"parent\child", "/tmp"):
            with self.subTest(store=invalid):
                result = self.command("config", "--set", "minTokens=222",
                                      "appDataDirs=" + json.dumps([invalid]))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Invalid value for appDataDirs", result.stderr)
                self.assertEqual(self.config_path.read_bytes(), before)

    def test_config_set_checks_file_and_effective_idle_ranges_before_commit(self):
        self.save_settings(minTokens=123)
        before = self.config_path.read_bytes()
        for override, setting in (("1000", "minIdleSec=1500"), ("3600", "maxIdleSec=500")):
            with self.subTest(override=override, setting=setting):
                result = self.command("config", "--set", setting,
                                      env={**self.env, "AGY_AUTO_COMPACT_MAX_IDLE_SEC": override})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("maxIdleSec must be zero or at least minIdleSec", result.stderr)
                self.assertEqual(self.config_path.read_bytes(), before)

    def test_shared_path_overrides_are_independent_of_entry_point_cwd(self):
        with mock.patch.dict(os.environ, {"AGY_AUTO_COMPACT_STATE_DIR": "~/private-state"}):
            self.assertEqual(compact.state_dir(), self.root / "private-state")
        with mock.patch.dict(os.environ, {"AGY_AUTO_COMPACT_STATE_DIR": "relative-state"}):
            with self.assertRaisesRegex(ValueError, "absolute path"):
                compact.state_dir()

    def test_read_only_commands_leaves_missing_and_existing_state_untouched(self):
        candidate = self.candidate()
        with self.subTest("missing state"):
            self.assertEqual(self.command("status", "--json").returncode, 0)
            result = self.command("sweep", "--dry-run", "--verbose")
            self.assertIn("[dry-run] would compact", result.stdout)
            self.assertFalse(self.state.exists())
        compact.claim(self.state, candidate, self.config)
        before = (self.state / "state.json").read_bytes()
        report = json.loads(self.command("status", "--json").stdout)
        self.assertEqual(report["candidates"][0]["eligibility"], "in flight")
        self.assertIn("in flight", self.command("sweep", "--dry-run", "--verbose").stdout)
        self.assertEqual((self.state / "state.json").read_bytes(), before)


class ClaimsTests(Fixture):
    def test_atomic_claims_across_threads_and_expired_claims_ignore_stale_outcomes(self):
        candidate = self.candidate()
        with ThreadPoolExecutor(max_workers=8) as pool:
            attempts = list(pool.map(lambda _: compact.claim(self.state, candidate, self.config), range(8)))
        tickets = [ticket for ticket, reason in attempts if ticket]
        self.assertEqual(len(tickets), 1)
        record = compact.read_state(self.state)["conversations"][candidate.key]
        when = max(record["expiresAt"], record["retryAt"]) + 1
        with mock.patch.object(compact.time, "time", return_value=when):
            replacement, _ = compact.claim(self.state, candidate, self.config)
            self.assertNotEqual(replacement, tickets[0])
            compact.finish(self.state, candidate, tickets[0], "success", self.config)
        record = compact.read_state(self.state)["conversations"][candidate.key]
        self.assertEqual((record["ticket"], record["attempts"]), (replacement, 2))

    def test_retry_cooldown_limit_and_reset_on_generation_advance(self):
        candidate = self.candidate()
        config = {**self.config, "maxRetriesPerGeneration": 2, "retryCooldownSec": 10}
        for now in (1000, 1011, 1022):
            with mock.patch.object(compact.time, "time", return_value=now):
                ticket, _ = compact.claim(self.state, candidate, config)
                self.assertIsNotNone(ticket)
                compact.finish(self.state, candidate, ticket, "error", config)
                if now < 1022:
                    self.assertEqual(compact.claim(self.state, candidate, config), (None, "retry cooldown"))
        with mock.patch.object(compact.time, "time", return_value=2000):
            self.assertEqual(compact.claim(self.state, candidate, config), (None, "retry budget exhausted"))
            candidate.info.lastStepIndex += 1
            self.assertIsNotNone(compact.claim(self.state, candidate, config)[0])

    def test_global_claim_does_not_hold_lock_during_acp_and_recheck_refunds(self):
        candidate = self.candidate()

        def run(_, observed, timeout, ready):
            with compact.locked_state(self.state, nonblocking=True) as state:
                self.assertIsNotNone(state)
                self.assertEqual(state["conversations"][candidate.key]["status"], "started")
            append_lines(observed.transcript, USER | {"step_index": 4})
            self.assertFalse(ready(time.monotonic() + timeout))
            return False

        with mock.patch.object(compact, "run_acp_compact", side_effect=run):
            outcome, _ = compact.compact_one(self.state, candidate, {}, self.config, "acp", "agy")
        self.assertEqual(outcome, "changed")
        record = compact.read_state(self.state)["conversations"][candidate.key]
        self.assertEqual(record["attempts"], 0)
        self.assertNotIn("ticket", record)


FAKE_ACP = r"""
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import time

root = Path(os.environ["FAKE_ACP_ROOT"])
mode = os.environ["FAKE_ACP_MODE"]
(root / "pid").write_text(str(os.getpid()))
assert sys.argv[1:3] == ["acp", "--stdio"], sys.argv
assert os.environ["AGY_AUTO_COMPACT_INTERNAL"] == "1"
if mode == "timeout":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

def send(event, split=False):
    encoded = json.dumps({"jsonrpc": "2.0", **event}).encode() + b"\n"
    if split:
        marker = len(encoded) // 2
        os.write(1, encoded[:marker])
        time.sleep(0.02)
        os.write(1, encoded[marker:])
    else:
        os.write(1, encoded)

for line in sys.stdin:
    request = json.loads(line)
    method, ident = request["method"], request["id"]
    if method == "initialize":
        if mode == "timeout":
            os.write(1, b'{"jsonrpc":"2.0","id":1')
            time.sleep(30)
        if mode == "flood":
            sys.stderr.buffer.write(b"x" * (512 * 1024))
            sys.stderr.buffer.flush()
        send({"method": "session/update", "params": {}}, split=True)
        send({"id": ident, "result": {"protocolVersion": 1}}, split=True)
    elif method == "session/load":
        assert request["params"]["sessionId"] == "test-cid"
        if mode == "request":
            send({"id": ident, "method": "session/request_permission", "params": {}})
            continue
        if mode == "authentication":
            os.write(2, b"local auth is unavailable\n")
            send({"id": ident, "error": {"code": -32000, "message": "Authentication required"}})
            continue
        if mode == "new-turn":
            with Path(os.environ["FAKE_ACP_TRANSCRIPT"]).open("a") as stream:
                stream.write(json.dumps({"type": "USER_INPUT", "step_index": 1, "content": "New turn"}) + "\n")
                stream.write(json.dumps({"type": "PLANNER_RESPONSE", "step_index": 1, "input_tokens": 420000}) + "\n")
        if mode == "lock":
            lock = (Path(os.environ["AGY_AUTO_COMPACT_STATE_DIR"]) / "lock").open("a")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            signal.alarm(4)
        send({"id": ident, "result": None if mode == "null" else {}})
    elif method == "session/prompt":
        assert request["params"]["prompt"] == [{"type": "text", "text": "/compact"}]
        (root / "prompted").write_text("true")
        with Path(os.environ["FAKE_ACP_TRANSCRIPT"]).open("a") as stream:
            stream.write(json.dumps({"type": "USER_INPUT", "step_index": 2, "content": "/compact"}) + "\n")
            if mode in ("normal", "flood", "null"):
                stream.write(json.dumps({"type": "CHECKPOINT", "step_index": 3, "status": "DONE"}) + "\n")
        send({"id": ident, "result": None if mode == "null" else {"stopReason": "end_turn"}})
    else:
        raise RuntimeError(method)
"""


class AcpTests(Fixture):
    def fake(self, mode):
        candidate = self.candidate()
        fake = self.root / "fake-agy"
        fake.write_text(f"#!{sys.executable}\n" + FAKE_ACP, encoding="utf-8")
        fake.chmod(0o755)
        patches = mock.patch.dict(os.environ, {
            "FAKE_ACP_ROOT": str(self.root), "FAKE_ACP_MODE": mode,
            "FAKE_ACP_TRANSCRIPT": str(candidate.transcript),
        })
        patches.start()
        self.addCleanup(patches.stop)
        return fake, candidate

    def assert_reaped(self):
        pid = int((self.root / "pid").read_text())
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_acp_normal_flow_split_lines_and_verified_checkpoint(self):
        fake, candidate = self.fake("normal")
        result = self.command("sweep", "--conversation", candidate.cid, "--bypass-idle", "--agy-bin", str(fake))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("new native checkpoint verified", result.stdout)
        self.assertTrue((self.root / "prompted").exists())
        self.assertEqual(compact.read_state(self.state)["conversations"][candidate.key]["status"], "success")

    def test_drains_stderr_larger_than_a_pipe(self):
        fake, candidate = self.fake("flood")
        self.assertTrue(compact.run_acp_compact(str(fake), candidate, 2, lambda deadline: True))
        self.assertTrue(compact.verify_checkpoint(candidate, timeout=0))
        self.assert_reaped()

    def test_server_permission_request_with_matching_id_fails_closed(self):
        fake, candidate = self.fake("request")
        with self.assertRaisesRegex(compact.AcpError, "unsupported server request"):
            compact.run_acp_compact(str(fake), candidate, 2, lambda deadline: True)
        self.assertFalse((self.root / "prompted").exists())
        self.assert_reaped()

    def test_hung_partial_line_ignoring_term_times_out_kills_and_reaps(self):
        fake, candidate = self.fake("timeout")
        start = time.monotonic()
        with self.assertRaisesRegex(compact.AcpError, "timed out"):
            compact.run_acp_compact(str(fake), candidate, 0.25, lambda deadline: True)
        self.assertLess(time.monotonic() - start, 4)
        self.assert_reaped()

    def test_generation_changes_during_session_load(self):
        fake, candidate = self.fake("new-turn")
        outcome, _ = compact.compact_one(self.state, candidate, {}, self.config, "acp", str(fake))
        self.assertEqual(outcome, "changed")
        self.assertFalse((self.root / "prompted").exists())
        self.assert_reaped()

    def test_lock_held_during_dispatch_does_not_extend_acp_deadline(self):
        fake, candidate = self.fake("lock")
        config = {**self.config, "compactTimeoutSec": 0.75}
        start = time.monotonic()
        outcome, detail = compact.compact_one(self.state, candidate, {}, config, "acp", str(fake))
        self.assertEqual((outcome, detail), ("error", "ACP timed out waiting for the state lock"))
        self.assertLess(time.monotonic() - start, 2)
        self.assertFalse((self.root / "prompted").exists())
        self.assert_reaped()

    def test_success_without_checkpoint_does_not_verify(self):
        fake, candidate = self.fake("no-checkpoint")
        self.assertTrue(compact.run_acp_compact(str(fake), candidate, 2, lambda deadline: True))
        self.assertFalse(compact.verify_checkpoint(candidate, timeout=0))
        self.assert_reaped()

    def test_json_rpc_error_details_are_preserved_in_state_and_status(self):
        fake, candidate = self.fake("authentication")
        result = self.command("sweep", "--conversation", candidate.cid, "--transport", "acp", "--agy-bin", str(fake))
        self.assertEqual(result.returncode, 1, result.stderr)
        detail = "ACP session/load error -32000: Authentication required (stderr: local auth is unavailable)"
        self.assertIn(detail, result.stdout)
        self.assertEqual(compact.read_state(self.state)["conversations"][candidate.key]["lastError"], detail)
        status = self.command("status", "--json")
        self.assertEqual(json.loads(status.stdout)["history"][candidate.key]["lastError"], detail)

    def test_null_load_and_prompt_results_are_valid(self):
        fake, candidate = self.fake("null")
        self.assertTrue(compact.run_acp_compact(str(fake), candidate, 2, lambda deadline: True))
        self.assertTrue(compact.verify_checkpoint(candidate, timeout=0))
        self.assert_reaped()


FAKE_AGENTAPI = r"""
import json
import os
from pathlib import Path
import subprocess
import sys

assert sys.argv[1:] == ["send-message", "--as-user", "test-cid", "/compact"]
mode = os.environ["FAKE_AGENTAPI_MODE"]
path = Path(os.environ["FAKE_AGENTAPI_TRANSCRIPT"])
if mode == "json-error":
    print(json.dumps({"error": "App rejected /compact"}))
elif mode == "exit-json-error":
    print(json.dumps({"error": "--as-user can only be used by a sidecar"}))
    sys.exit(3)
elif mode == "exit":
    print("could not reach the App", file=sys.stderr)
    sys.exit(7)
elif mode == "success":
    # Return immediately as the real agentapi does; the App flushes later.
    writer = "import sys, time; time.sleep(0.15); open(sys.argv[1], 'ab').write(sys.argv[2].encode())"
    with path.open("a") as transcript:
        transcript.write(json.dumps({"type": "CHECKPOINT", "step_index": 2, "status": "PENDING"}) + "\n")
    checkpoint = json.dumps({"type": "CHECKPOINT", "step_index": 2, "status": "DONE"}) + "\n"
    subprocess.Popen([sys.executable, "-c", writer, str(path), checkpoint],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(json.dumps({"ok": True}))
"""


class AgentapiTests(Fixture):
    def fake(self, mode):
        candidate = self.candidate(acp_login=False)
        fake = self.app / "bin/agentapi"
        fake.parent.mkdir()
        fake.write_text(f"#!{sys.executable}\n" + FAKE_AGENTAPI, encoding="utf-8")
        fake.chmod(0o755)
        patch = mock.patch.dict(os.environ, {
            "FAKE_AGENTAPI_MODE": mode, "FAKE_AGENTAPI_TRANSCRIPT": str(candidate.transcript),
        })
        patch.start()
        self.addCleanup(patch.stop)
        return fake, candidate

    def test_auto_routing_defers_unauthenticated_app_and_prefers_native_sidecar(self):
        fake, _ = self.fake("idle")
        auto = self.config
        self.assertEqual(compact.select_transport(self.app, auto), (None, compact.APP_TRANSPORT_REQUIRED))
        self.assertEqual(compact.select_transport(self.cli, auto), ("acp", None))
        with mock.patch.dict(os.environ, {compact.SIDECAR_DATA: str(self.root), "PATH": str(self.root)}):
            self.assertEqual(compact.select_transport(self.app, auto), ("agentapi", str(fake)))
            self.assertEqual(compact.select_transport(self.cli, auto), ("acp", None))
            mode, reason = compact.select_transport(self.app, {**auto, "agentapiBin": "/not-installed-agentapi"})
            self.assertIsNone(mode)
            self.assertIn("agentapi executable not found", reason)
        (self.app / "antigravity-oauth-token").touch()
        self.assertEqual(compact.select_transport(self.app, auto), ("acp", None))
        with mock.patch.dict(os.environ, {compact.SIDECAR_DATA: str(self.root), "PATH": str(fake.parent)}):
            self.assertEqual(compact.select_transport(self.app, auto), ("agentapi", str(fake)))
            self.assertEqual(compact.select_transport(self.app, {**auto, "transport": "acp"}), ("acp", None))

    def test_transport_and_agentapi_bin_precedence(self):
        self.save_settings(transport="acp", agentapiBin="file-agentapi")
        with mock.patch.dict(os.environ, {"AGY_AUTO_COMPACT_TRANSPORT": "agentapi", "AGY_AGENTAPI_BIN": "env-bin"}):
            self.assertEqual(compact.load_config({})["agentapiBin"], "env-bin")
            args = vars(compact.parser().parse_args(["sweep", "--transport", "auto", "--agentapi-bin", "cli-bin"]))
            config = compact.load_config(args)
        self.assertEqual((config["transport"], config["agentapiBin"]), ("auto", "cli-bin"))

    def test_outside_sweep_defers_without_claim_then_sidecar_verifies_async_checkpoint(self):
        fake, candidate = self.fake("success")
        result = self.command("sweep", "--conversation", candidate.cid, "--agy-bin", "/must-not-run-ACP")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(compact.APP_TRANSPORT_REQUIRED, result.stdout)
        self.assertFalse(self.state.exists())
        with mock.patch.dict(os.environ, {compact.SIDECAR_DATA: str(self.root)}):
            result = self.command("sweep", "--conversation", candidate.cid, "--agentapi-bin", str(fake),
                                  "--agy-bin", "/must-not-run-ACP")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("new native checkpoint verified", result.stdout)
        record = compact.read_state(self.state)["conversations"][candidate.key]
        self.assertEqual((record["status"], record["attempts"]), ("success", 1))
        self.assertTrue(compact.has_new_checkpoint(candidate))

    def test_agentapi_preserves_json_error_and_reports_nonzero_exit(self):
        fake, candidate = self.fake("json-error")
        expectations = {
            "json-error": "App rejected /compact",
            "exit-json-error": "--as-user can only be used by a sidecar",
            "exit": "agentapi send-message exited with code 7: could not reach the App",
        }
        for mode, detail in expectations.items():
            with self.subTest(mode=mode), mock.patch.dict(os.environ, {"FAKE_AGENTAPI_MODE": mode}):
                with self.assertRaises(compact.CompactionError) as failure:
                    compact.run_agentapi_compact(str(fake), candidate, 2, lambda deadline: True)
                self.assertEqual(str(failure.exception), detail)

    def test_agentapi_reports_idle_without_checkpoint_before_deadline(self):
        fake, candidate = self.fake("idle")
        start = time.monotonic()
        with self.assertRaisesRegex(compact.CompactionError, "returned to idle without a new completed checkpoint"):
            compact.run_agentapi_compact(str(fake), candidate, 8, lambda deadline: True)
        self.assertLess(time.monotonic() - start, 6)

    def test_agentapi_does_not_dispatch_when_ready_rejects_generation(self):
        fake, candidate = self.fake("success")
        with mock.patch.object(subprocess, "run") as dispatch:
            self.assertFalse(compact.run_agentapi_compact(str(fake), candidate, 2, lambda deadline: False))
        dispatch.assert_not_called()


class PackageTests(unittest.TestCase):
    def test_manifest_hook_and_sidecar_structure(self):
        def load(relative):
            return json.loads((ROOT / relative).read_text(encoding="utf-8"))

        manifest = load("plugin.json")
        self.assertEqual(manifest["$schema"], "https://antigravity.google/schemas/v1/plugin.json")
        self.assertEqual(manifest["name"], "agy-auto-compact")
        self.assertEqual(manifest["displayName"], "Auto Compact")
        self.assertEqual(manifest["version"], "0.1.0")
        self.assertEqual(manifest["license"], "MIT")
        self.assertEqual(len(manifest["suggestedPrompts"]), 3)
        self.assertTrue(all(prompt.strip() for prompt in manifest["suggestedPrompts"]))
        self.assertEqual(ElementTree.parse(ROOT / manifest["logo"]).getroot().get("viewBox"), "0 0 128 128")
        self.assertEqual(stat.S_IMODE(SCRIPT.stat().st_mode), 0o755)

        hooks = load("hooks.json")
        self.assertEqual(set(hooks), {"agy-auto-compact"})
        self.assertEqual(hooks["agy-auto-compact"], {
            "Stop": [{"type": "command", "command": "python3 ./scripts/auto_compact.py stop-hook", "timeout": 5}],
            "SessionStart": [{"type": "command", "command": "python3 ./scripts/auto_compact.py session-start-hook", "timeout": 5}],
        })
        sidecar = load("sidecars/idle-compact/sidecar.json")
        self.assertEqual(sidecar["builtin"], "schedule")
        self.assertEqual(len(sidecar["args"]), 4)
        self.assertEqual(sidecar["args"][:3], ["*/2 * * * *", "/bin/sh", "-c"])
        self.assertNotIn("command", sidecar)
        self.assertNotIn("restart_policy", sidecar)
        self.assertIn("\nname: auto-compact\n", (ROOT / "skills/auto-compact/SKILL.md").read_text())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "test home"
            original = root / "original"
            cwd = original / "sidecars" / "idle-compact"
            cwd.mkdir(parents=True)
            installed = home / ".gemini/config/plugins/agy-auto-compact"
            for path, label in ((original, "relative"), (installed, "installed")):
                script = path / "scripts" / "auto_compact.py"
                script.parent.mkdir(parents=True)
                script.write_text(f"import sys\nprint({label!r}, sys.argv[1])\n", encoding="utf-8")

            command = sidecar["args"][1:]
            env = {**os.environ, "HOME": str(home)}
            relative = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True,
                                      timeout=5, check=True)
            self.assertEqual(relative.stdout, "relative sweep\n")

            # Reproduce the installer's removal of the old plugin tree while its CWD is in use.
            (original / "scripts" / "auto_compact.py").unlink()
            (original / "scripts").rmdir()
            fallback = subprocess.run(
                ["/bin/sh", "-c", 'rmdir "$1" "$2" "$3" && shift 3 && exec "$@"',
                 "test", str(cwd), str(cwd.parent), str(original), *command],
                cwd=cwd, env=env, capture_output=True, text=True, timeout=5, check=True,
            )
            self.assertEqual(fallback.stdout, "installed sweep\n")


if __name__ == "__main__":
    unittest.main()
