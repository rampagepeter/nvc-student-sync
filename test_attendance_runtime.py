import datetime as dt
import json
import os
import stat
import subprocess
import tempfile
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from attendance.auth import check
from attendance.runtime import (
    ProtectedTMeetProfile, SyncError, command_error, configured_binary,
    prepare_environment, proxy_opener, validate_tmeet_status,
)
from attendance.sync import AttendanceSync, LarkBaseClient, RosterRow, Session, SessionPlan, TMeetClient, _run_json_command


VALID = "Logged in\n  OpenId: test_account\n  AccessToken: valid (expires later)\n  RefreshToken: valid (expires later)\n"


class AuthStatusTests(unittest.TestCase):
    def test_authorization_wait_expiry_is_not_a_network_error(self):
        error = command_error("polling authorization failed: authorization timeout sensitive-example")
        self.assertIn("授权等待已到期", str(error))
        self.assertNotIn("网络", str(error))
        self.assertNotIn("sensitive-example", str(error))

    def test_generic_timeout_does_not_claim_network_root_cause(self):
        self.assertIn("原因尚未确认", str(command_error("command timed out")))
        self.assertIn("网络连接失败", str(command_error("dial tcp: i/o timeout")))

    def test_zero_exit_is_not_authentication(self):
        for text in ("Not logged in.", "Session has expired.", "", '{"ok":true}',
                     VALID.replace("RefreshToken: valid", "RefreshToken: expired")):
            with self.subTest(text=text), self.assertRaises(SyncError):
                validate_tmeet_status(subprocess.CompletedProcess([], 0, text, ""))

    def test_explicit_valid_identity_and_tokens_required(self):
        validate_tmeet_status(subprocess.CompletedProcess([], 0, VALID, ""))
        with self.assertRaises(SyncError):
            validate_tmeet_status(subprocess.CompletedProcess([], 0, VALID, "[ERROR] network error"))

    def test_feishu_bot_does_not_substitute_for_user(self):
        client = object.__new__(LarkBaseClient)
        with patch.object(client, "_run", return_value={"identity": "bot", "verified": True, "identities": {"user": {"status": "missing"}}}):
            with self.assertRaises(SyncError):
                client.auth_status()

    def test_feishu_verified_user(self):
        client = object.__new__(LarkBaseClient)
        result = {"identity": "user", "identities": {"user": {"status": "ready", "verified": True}}}
        with patch.object(client, "_run", return_value=result) as run:
            client.auth_status()
        run.assert_called_once_with("auth", "status", "--json", "--verify")

    def test_feishu_refresh_rechecked_once_with_both_envelopes(self):
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped):
                client = object.__new__(LarkBaseClient)
                results = [
                    {"identity": "user", "identities": {"user": {"status": status, "verified": True}}}
                    for status in ("needs_refresh", "ready")
                ]
                if wrapped:
                    results = [{"data": result} for result in results]
                with patch.object(client, "_run", side_effect=results) as run:
                    client.auth_status()
                self.assertEqual(run.call_count, 2)
                for call in run.call_args_list:
                    self.assertEqual(call.args, ("auth", "status", "--json", "--verify"))

    def test_feishu_invalid_auth_does_not_trigger_refresh_recheck(self):
        for identity, status, verified in (
            ("bot", "needs_refresh", True),
            ("user", "needs_refresh", False),
            ("user", "needs_refresh", None),
            ("user", "ready", False),
            ("user", "missing", True),
        ):
            with self.subTest(identity=identity, status=status, verified=verified):
                client = object.__new__(LarkBaseClient)
                result = {"identity": identity, "identities": {"user": {"status": status, "verified": verified}}}
                with patch.object(client, "_run", return_value=result) as run:
                    with self.assertRaises(SyncError):
                        client.auth_status()
                self.assertEqual(run.call_count, 1)

    def test_feishu_refresh_recheck_must_be_ready_verified_user(self):
        first = {"identity": "user", "identities": {"user": {"status": "needs_refresh", "verified": True}}}
        for second in (
            first,
            {"identity": "bot", "identities": {"user": {"status": "ready", "verified": True}}},
            {"identity": "user", "identities": {"user": {"status": "ready", "verified": False}}},
            {},
            SyncError("网络连接失败"),
        ):
            with self.subTest(second=second):
                client = object.__new__(LarkBaseClient)
                with patch.object(client, "_run", side_effect=[first, second]) as run:
                    with self.assertRaises(SyncError):
                        client.auth_status()
                self.assertEqual(run.call_count, 2)


class NetworkTests(unittest.TestCase):
    def test_system_proxy_replaces_stale_environment_consistently(self):
        original = {"HTTP_PROXY": "http://127.0.0.1:1", "https_proxy": "http://127.0.0.1:2", "ALL_PROXY": "http://127.0.0.1:3", "PATH": "/example"}
        with patch("attendance.runtime.system_proxies", return_value={"http": "http://127.0.0.1:1088", "https": "http://127.0.0.1:1088"}):
            env = prepare_environment(environ=original, probe=False)
        self.assertEqual(env["HTTPS_PROXY"], env["https_proxy"])
        self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:1088")
        self.assertNotIn("ALL_PROXY", env)
        self.assertEqual(original["HTTP_PROXY"], "http://127.0.0.1:1")

    def test_closed_proxy_stops_before_http_or_cli(self):
        with patch("attendance.runtime.system_proxies", return_value={"https": "http://127.0.0.1:1"}), \
             patch("attendance.runtime.socket.create_connection", side_effect=ConnectionRefusedError), \
             patch("attendance.runtime.proxy_opener") as opener:
            with self.assertRaises(SyncError):
                prepare_environment(environ={})
            opener.assert_not_called()

    def test_system_direct_mode_clears_stale_proxy_without_fallback(self):
        with patch("attendance.runtime.system_proxies", return_value={}):
            env = prepare_environment(environ={"HTTP_PROXY": "http://old:1"}, probe=False)
        self.assertNotIn("HTTP_PROXY", env)

    def test_failure_prevents_all_auth_calls(self):
        sync = object.__new__(AttendanceSync)
        with patch.object(sync, "preflight", side_effect=SyncError("network failed")):
            with self.assertRaises(SyncError):
                sync.run(None, None)

    def test_cli_never_falls_back_to_path(self):
        with self.assertRaises(SyncError):
            configured_binary("lark-cli", "飞书")

    def test_python_downloads_ignore_parent_no_proxy(self):
        with patch.dict(os.environ, {"NO_PROXY": "*"}):
            opener = proxy_opener({"HTTPS_PROXY": "http://127.0.0.1:1088"})
            handler = next(h for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler))
            request = urllib.request.Request("https://example.invalid/")
            handler.proxy_open(request, "http://127.0.0.1:1088", "https")
            self.assertEqual(request.host, "127.0.0.1:1088")
            self.assertEqual(request._tunnel_host, "example.invalid")


class CredentialProtectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.config = root / "original-config"
        self.data = root / "original-data"
        self.config.mkdir()
        self.data.mkdir()
        (self.config / "config.json").write_text(json.dumps({"active_open_id": "test_account"}))
        (self.config / ".machine_id").write_text("test-machine")
        (self.data / "test_account.enc").write_bytes(b"encrypted-before")
        self.profile = ProtectedTMeetProfile({"config_dir": str(self.config), "data_dir": str(self.data)}, root / "private-state")

    def test_cli_deleting_credentials_cannot_delete_original(self):
        with self.assertRaises(SyncError):
            with self.profile.protect({}) as env:
                stage_config = Path(env["TMEET_CLI_CONFIG_DIR"])
                stage_data = Path(env["TMEET_CLI_DATA_DIR"])
                (stage_config / "config.json").unlink()
                (stage_data / "test_account.enc").unlink()
                validate_tmeet_status(subprocess.CompletedProcess([], 0, "Session has expired.", ""))
        self.assertTrue((self.config / "config.json").exists())
        self.assertEqual((self.data / "test_account.enc").read_bytes(), b"encrypted-before")
        with self.assertRaisesRegex(SyncError, "未完成"):
            with self.profile.protect({}):
                self.fail("must not replay after uncertainty")

    def test_success_persists_refreshed_ciphertext(self):
        with self.profile.protect({}) as env:
            cipher = Path(env["TMEET_CLI_DATA_DIR"]) / "test_account.enc"
            self.assertEqual(stat.S_IMODE(cipher.stat().st_mode), 0o600)
            cipher.write_bytes(b"encrypted-after")
        self.assertEqual((self.data / "test_account.enc").read_bytes(), b"encrypted-after")
        self.assertEqual(list(self.profile.root.glob("attempt-*")), [])

    def test_timeout_retains_rotated_copy_without_overwriting_original(self):
        with self.assertRaises(TimeoutError):
            with self.profile.protect({}) as env:
                (Path(env["TMEET_CLI_DATA_DIR"]) / "test_account.enc").write_bytes(b"rotated")
                raise TimeoutError()
        self.assertEqual((self.data / "test_account.enc").read_bytes(), b"encrypted-before")
        stage = next(self.profile.root.glob("attempt-*"))
        self.assertEqual((stage / "data/test_account.enc").read_bytes(), b"rotated")
        self.assertEqual(stat.S_IMODE(stage.stat().st_mode), 0o700)

    def test_identity_switch_is_rejected(self):
        with self.assertRaisesRegex(SyncError, "身份发生变化"):
            with self.profile.protect({}) as env:
                (Path(env["TMEET_CLI_CONFIG_DIR"]) / "config.json").write_text('{"active_open_id":"other_account"}')
                (Path(env["TMEET_CLI_DATA_DIR"]) / "other_account.enc").write_bytes(b"other")
        self.assertEqual(json.loads((self.config / "config.json").read_text())["active_open_id"], "test_account")

    def test_concurrent_original_change_is_not_overwritten(self):
        with self.assertRaisesRegex(SyncError, "其他进程"):
            with self.profile.protect({}):
                (self.data / "test_account.enc").write_bytes(b"another-process")
        self.assertEqual((self.data / "test_account.enc").read_bytes(), b"another-process")

    def test_missing_profile_does_not_invoke_cli_or_create_attempt(self):
        (self.config / "config.json").unlink()
        with self.assertRaises(SyncError):
            with self.profile.protect({}):
                self.fail("must not call CLI")
        self.assertEqual(list(self.profile.root.glob("attempt-*")), [])

    def test_diagnostic_does_not_hide_an_unreviewed_attempt_as_missing_login(self):
        self.profile.root.mkdir(parents=True)
        (self.profile.root / "attempt-unfinished").mkdir()
        (self.config / "config.json").unlink()
        sync = SimpleNamespace(tmeet=SimpleNamespace(profile=self.profile))
        with self.assertRaisesRegex(SyncError, "需要人工复核"):
            check(sync)

    def test_actual_client_wires_cli_to_copy_and_checks_zero_exit(self):
        client = object.__new__(TMeetClient)
        client.binary, client.env, client.profile = "/configured-cli", {}, self.profile
        def failing_cli(argv, *, env, **kwargs):
            self.assertNotEqual(env["TMEET_CLI_CONFIG_DIR"], str(self.config))
            (Path(env["TMEET_CLI_CONFIG_DIR"]) / "config.json").unlink()
            (Path(env["TMEET_CLI_DATA_DIR"]) / "test_account.enc").unlink()
            return subprocess.CompletedProcess(argv, 0, "Session has expired.", "")
        with patch("attendance.sync.subprocess.run", side_effect=failing_cli):
            with self.assertRaises(SyncError):
                client.auth_status()
        self.assertEqual((self.data / "test_account.enc").read_bytes(), b"encrypted-before")

    def test_pinned_wrong_account_stops_before_command(self):
        self.profile.expected_hash = "invalid-fingerprint"
        with self.assertRaisesRegex(SyncError, "尚未调用"):
            with self.profile.protect({}):
                self.fail("wrong account cannot reach the CLI")

    def test_new_login_uses_copy_and_commits_only_after_validation(self):
        (self.config / "config.json").unlink()
        (self.data / "test_account.enc").unlink()
        with self.profile.protect({}, login=True) as env:
            self.assertFalse((self.config / "config.json").exists())
            (Path(env["TMEET_CLI_CONFIG_DIR"]) / "config.json").write_text('{"active_open_id":"test_account"}')
            (Path(env["TMEET_CLI_DATA_DIR"]) / "test_account.enc").write_bytes(b"encrypted-login")
        self.assertEqual((self.data / "test_account.enc").read_bytes(), b"encrypted-login")


class PrivacyAndWriteTests(unittest.TestCase):
    def test_raw_upstream_error_never_leaks(self):
        secret = "sensitive-example-value"
        raw = json.dumps({"error": {"message": "need_user_authorization " + secret}})
        with patch("attendance.sync.subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", raw)):
            with self.assertRaises(SyncError) as raised:
                _run_json_command(["/configured-cli"])
        self.assertNotIn(secret, str(raised.exception))

    def test_write_network_failure_is_never_retried(self):
        client = object.__new__(LarkBaseClient)
        client.binary, client.env = "/configured-cli", {}
        with patch("attendance.sync.subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "proxyconnect sensitive-example")) as runner:
            with self.assertRaises(SyncError):
                client._run("base", "+record-batch-create")
        self.assertEqual(runner.call_count, 1)

    def test_public_plan_contains_counts_not_identities(self):
        plan = SessionPlan("2026-10-11", "needs_review", "stop", unmatched_names=["sensitive-name"])
        output = plan.public_dict({})
        self.assertEqual(output["unmatched_member_count"], 1)
        self.assertNotIn("sensitive-name", json.dumps(output))


class PostWriteVerifyTests(unittest.TestCase):
    def setUp(self):
        self.roster = [
            RosterRow("rec-1", "u1", "sensitive-name-1", "13800000001", "2026-11-22", False),
            RosterRow("rec-2", "u2", "sensitive-name-2", "13800000002", "2026-11-22", False),
        ]
        self.plan = SessionPlan(
            "2026-11-22",
            "ready",
            "create",
            desired_attendance={"u1": True, "u2": False},
        )
        self.sync = object.__new__(AttendanceSync)
        self.sync.activity_type = "主课"
        self.sync.lark = Mock(spec=LarkBaseClient)

    def _row(self, user_id, attended, record_id="rec"):
        return RosterRow(record_id, user_id, f"name-{user_id}", "13800000000", "2026-11-22", attended)

    def test_verify_succeeds_after_eventual_visibility_of_missing_rows(self):
        complete = [self._row("u1", True, "rec-1"), self._row("u2", False, "rec-2")]
        self.sync.lark.records_for_date.side_effect = [[], [self._row("u1", True, "rec-1")], complete]
        with patch("attendance.sync.time.sleep") as sleep_mock:
            self.sync._verify(self.plan, self.roster)
        self.assertEqual(self.sync.lark.records_for_date.call_count, 3)
        self.assertEqual([c.args for c in sleep_mock.call_args_list], [(2,), (4,)])

    def test_verify_succeeds_after_eventual_visibility_of_attendance_value(self):
        stale = [self._row("u1", False, "rec-1"), self._row("u2", False, "rec-2")]
        fresh = [self._row("u1", True, "rec-1"), self._row("u2", False, "rec-2")]
        self.sync.lark.records_for_date.side_effect = [stale, fresh]
        with patch("attendance.sync.time.sleep") as sleep_mock:
            self.sync._verify(self.plan, self.roster)
        self.assertEqual(self.sync.lark.records_for_date.call_count, 2)
        self.assertEqual([c.args for c in sleep_mock.call_args_list], [(2,)])

    def test_verify_fails_with_redacted_counts_when_rows_remain_missing(self):
        partial = [self._row("u1", True, "rec-1")]
        self.sync.lark.records_for_date.side_effect = [partial, partial, partial, partial]
        with patch("attendance.sync.time.sleep") as sleep_mock:
            with self.assertRaises(SyncError) as raised:
                self.sync._verify(self.plan, self.roster)
        message = str(raised.exception)
        self.assertIn("回读 1 条", message)
        self.assertIn("缺失 1", message)
        for secret in ("u1", "u2", "sensitive-name", "1380000000", "rec-1", "rec-2"):
            self.assertNotIn(secret, message)
        self.assertEqual(self.sync.lark.records_for_date.call_count, 4)
        self.assertEqual([c.args for c in sleep_mock.call_args_list], [(2,), (4,), (8,)])

    def test_verify_fails_immediately_on_duplicate_or_extra_rows(self):
        duplicate = [self._row("u1", True, "rec-1"), self._row("u1", True, "rec-1b")]
        extra = [self._row("u1", True, "rec-1"), self._row("u3", False, "rec-3")]
        for bad_rows in (duplicate, extra):
            with self.subTest(bad_rows=bad_rows):
                self.sync.lark.records_for_date.reset_mock()
                self.sync.lark.records_for_date.side_effect = None
                self.sync.lark.records_for_date.return_value = bad_rows
                with patch("attendance.sync.time.sleep") as sleep_mock:
                    with self.assertRaises(SyncError):
                        self.sync._verify(self.plan, self.roster)
                self.assertEqual(self.sync.lark.records_for_date.call_count, 1)
                sleep_mock.assert_not_called()

    def test_verify_fails_after_retries_when_attendance_value_still_mismatches(self):
        stale = [self._row("u1", False, "rec-1"), self._row("u2", False, "rec-2")]
        self.sync.lark.records_for_date.side_effect = [stale, stale, stale, stale]
        with patch("attendance.sync.time.sleep") as sleep_mock:
            with self.assertRaisesRegex(SyncError, "1 条考勤值不一致"):
                self.sync._verify(self.plan, self.roster)
        self.assertEqual(self.sync.lark.records_for_date.call_count, 4)
        self.assertEqual([c.args for c in sleep_mock.call_args_list], [(2,), (4,), (8,)])

    def test_verify_propagates_read_error_without_sleeping(self):
        self.sync.lark.records_for_date.side_effect = SyncError("网络连接失败")
        with patch("attendance.sync.time.sleep") as sleep_mock:
            with self.assertRaisesRegex(SyncError, "网络连接失败"):
                self.sync._verify(self.plan, self.roster)
        self.assertEqual(self.sync.lark.records_for_date.call_count, 1)
        sleep_mock.assert_not_called()


class ReusedSubMeetingTests(unittest.TestCase):
    def _client(self) -> TMeetClient:
        client = object.__new__(TMeetClient)
        client.meeting_code = "39340952035"
        client.subject_contains = "调和人生"
        return client

    def _meeting(self, sub_id: str, start_time: str) -> dict:
        return {
            "meeting_code": "39340952035",
            "subject": "第三届调和人生",
            "sub_meeting_id": sub_id,
            "start_time": start_time,
        }

    def _ts(self, iso_time: str) -> str:
        return str(int(dt.datetime.fromisoformat(iso_time).timestamp()))

    def test_single_day_picks_up_reused_past_sub_meeting(self):
        client = self._client()
        reused = self._meeting("sub-1206", "2026-12-06T09:30:00+08:00")
        with patch.object(client, "_run", return_value={"data": {"meeting_info_list": [reused], "has_more": False}}) as run:
            sessions = client.list_ended(dt.date(2026, 12, 13), dt.date(2026, 12, 13))
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0].date, "2026-12-13")
        self.assertEqual(sessions[0].raw["sub_meeting_id"], "sub-1206")
        run.assert_called_once()

    def test_single_day_ignores_future_sub_meeting(self):
        client = self._client()
        future = self._meeting("sub-1220", "2026-12-20T09:30:00+08:00")
        with patch.object(client, "_run", return_value={"data": {"meeting_info_list": [future], "has_more": False}}):
            sessions = client.list_ended(dt.date(2026, 12, 13), dt.date(2026, 12, 13))
        self.assertEqual(sessions, [])

    def test_single_day_keeps_multiple_distinct_sub_meetings_for_review(self):
        client = self._client()
        m1 = self._meeting("sub-1206", "2026-12-06T09:30:00+08:00")
        m2 = self._meeting("sub-1213", "2026-12-13T09:30:00+08:00")
        with patch.object(client, "_run", return_value={"data": {"meeting_info_list": [m1, m2], "has_more": False}}):
            sessions = client.list_ended(dt.date(2026, 12, 13), dt.date(2026, 12, 13))
        self.assertEqual([s.date for s in sessions], ["2026-12-13", "2026-12-13"])
        self.assertEqual({s.raw["sub_meeting_id"] for s in sessions}, {"sub-1206", "sub-1213"})

    def test_multi_day_recovers_missing_sunday_reused_sub_meeting_without_requerying_matched_sunday(self):
        client = self._client()
        sub_1206 = self._meeting("sub-1206", "2026-12-06T09:30:00+08:00")
        calls = []

        def fake_run(*args):
            start_arg = args[args.index("--start") + 1]
            end_arg = args[args.index("--end") + 1]
            calls.append((start_arg[:10], end_arg[:10]))
            return {"data": {"meeting_info_list": [sub_1206], "has_more": False}}

        with patch.object(client, "_run", side_effect=fake_run):
            sessions = client.list_ended(dt.date(2026, 12, 6), dt.date(2026, 12, 13))
        self.assertEqual([s.date for s in sessions], ["2026-12-06", "2026-12-13"])
        self.assertEqual(calls, [("2026-12-06", "2026-12-14"), ("2026-12-13", "2026-12-14")])

    def test_validate_report_accepts_target_day_and_empty_participants(self):
        client = self._client()
        session = Session("2026-12-13", self._meeting("sub-1206", "2026-12-06T09:30:00+08:00"))
        client._validate_report(session, {
            "meeting_code": "39340952035",
            "participants": [
                {
                    "first_join_time": self._ts("2026-12-13T09:15:00+08:00"),
                    "last_left_time": self._ts("2026-12-13T12:10:00+08:00"),
                }
            ],
        })
        client._validate_report(session, {"meeting_code": "39340952035", "participants": []})

    def test_validate_report_rejects_off_day_participant(self):
        client = self._client()
        session = Session("2026-12-13", self._meeting("sub-1206", "2026-12-06T09:30:00+08:00"))
        with self.assertRaisesRegex(SyncError, "非当日参会记录"):
            client._validate_report(session, {
                "meeting_code": "39340952035",
                "participants": [
                    {
                        "first_join_time": self._ts("2026-12-06T09:30:00+08:00"),
                        "last_left_time": self._ts("2026-12-06T12:00:00+08:00"),
                    },
                    {
                        "first_join_time": self._ts("2026-12-13T09:30:00+08:00"),
                        "last_left_time": self._ts("2026-12-13T12:00:00+08:00"),
                    },
                ],
            })


if __name__ == "__main__":
    unittest.main()
