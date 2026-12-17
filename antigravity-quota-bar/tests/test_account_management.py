import contextlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import call, patch
from urllib.error import HTTPError


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import check_quota


PLUGIN_PATH = ROOT / "plugins" / "antigravity_bar.1m.py"
PLUGIN_SPEC = importlib.util.spec_from_file_location("quota_bar_plugin", PLUGIN_PATH)
quota_bar = importlib.util.module_from_spec(PLUGIN_SPEC)
_prev_dont_write_bytecode = sys.dont_write_bytecode
sys.dont_write_bytecode = True
try:
    PLUGIN_SPEC.loader.exec_module(quota_bar)
finally:
    sys.dont_write_bytecode = _prev_dont_write_bytecode

FIRST = "primary@GMAIL.COM"
SECOND = "work@example.com"
THIRD = "third@example.com"
SUMMARY = {
    "groups": [{
        "displayName": name,
        "buckets": [{"displayName": "Five Hour Limit Remaining", "remainingFraction": 0.5}],
    } for name in ("Gemini Models", "Claude and GPT models")],
}


def quota(email, percentage=43):
    return {
        "email": email, "status": "ok", "models": [{
            "name": "Gemini", "pool_id": "gemini", "percentage": percentage,
            "reset": "1ч", "fraction": percentage / 100,
        }],
    }


class AccountManagementTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = directory / "accounts.json"
        self.backup = directory / "global.json"
        self.cache = directory / ".quota_cache.json"
        self.token_cache = directory / ".token_cache.json"
        self.dashboard = directory / "dashboard.html"
        self.enterContext(patch.multiple(
            check_quota, CONFIG_FILE=str(self.config), GLOBAL_CONFIG_FILE=str(self.backup),
            CACHE_FILE=str(self.cache), SCRIPT_DIR=str(directory),
        ))
        self.enterContext(patch.object(check_quota, "TOKEN_CACHE_FILE", str(self.token_cache), create=True))
        self.active = self.enterContext(patch.object(
            check_quota, "get_active_antigravity_account", return_value=None,
        ))
        self.ide_running = self.enterContext(patch.object(
            check_quota, "is_local_ide_running", return_value=True, create=True,
        ))
        self.enterContext(patch.object(check_quota, "load_token_analytics_data", return_value=None))
        self.sync_tokens = quota_bar.trigger_background_token_sync
        self.enterContext(patch.object(quota_bar, "trigger_background_token_sync"))
        self.swiftbar_refresh = self.enterContext(patch.object(check_quota, "trigger_swiftbar_refresh"))
        self.config.write_text(json.dumps([
            {"email": FIRST, "refresh_token": "fixture-one"},
            {"email": SECOND, "refresh_token": "fixture-two"},
        ]))
        self.cache.write_text(json.dumps([quota(FIRST), quota(SECOND, 79)]))

    def plugin_output(self):
        output = io.StringIO()
        with patch.object(check_quota, "fetch_account_quota", side_effect=lambda row, **_: quota(
            row["email"], 43 if row["email"] == FIRST else 79,
        )), contextlib.redirect_stdout(output):
            quota_bar.main()
        return output.getvalue()

    def request(self, path, body=None, *, origin=None):
        host = f"127.0.0.1:{check_quota.DASHBOARD_PORT}"
        encoded = json.dumps(body).encode() if body is not None else b""
        method = "POST" if body is not None else "GET"
        raw = (f"{method} {path} HTTP/1.0\r\nHost: {host}\r\n"
               f"Origin: {origin or 'http://' + host}\r\nContent-Type: application/json\r\n"
               f"Content-Length: {len(encoded)}\r\n\r\n").encode() + encoded

        class Connection:
            def __init__(self):
                self.output = bytearray()

            def makefile(self, *_args):
                return io.BytesIO(raw)

            def sendall(self, data):
                self.output.extend(data)

        connection = Connection()
        check_quota.DashboardHTTPHandler(connection, ("127.0.0.1", 0), None)
        headers, payload = connection.output.split(b"\r\n\r\n", 1)
        return int(headers.split(b" ", 2)[1]), payload.decode()

    def test_gmail_shortens_only_in_dropdown(self):
        output = self.plugin_output()
        self.assertIn("\nprimary | font=", output)
        self.assertNotIn(FIRST, output)
        self.assertIn(f"\n{SECOND} | font=", output)
        self.assertIn(FIRST, self.dashboard.read_text())

    def test_swiftbar_requests_background_polling(self):
        with patch.object(check_quota, "get_all_quotas_data", return_value=[]) as poll:
            self.plugin_output()
        poll.assert_called_once_with(force_refresh=True, poll_mode="background")

    def test_token_sync_runs_only_when_analysis_is_stale_or_missing(self):
        project = self.config.parent / "antigravity-quota-bar"
        analytics = project.parent / "token_analytics"
        analytics.mkdir()
        script = analytics / "sync_cache.py"
        script.touch()
        analysis = analytics / "antigravity_token_analysis.json"
        now = datetime.now(timezone.utc).timestamp()
        with patch.object(quota_bar, "PROJECT_DIR", str(project)), \
             patch.object(quota_bar.subprocess, "Popen") as launch:
            for age in (60, 301, None):
                with self.subTest(age=age):
                    if age is None:
                        analysis.unlink()
                    else:
                        analysis.touch()
                        os.utime(analysis, (now - age, now - age))
                    self.sync_tokens()
                    if age == 60:
                        launch.assert_not_called()
                    else:
                        launch.assert_called_once()
                        self.assertEqual(launch.call_args.args[0], [sys.executable, str(script)])
                    launch.reset_mock()

    def test_swiftbar_omits_archived_accounts_entirely(self):
        self.active.return_value = SECOND
        rows = [quota(FIRST)]
        with patch.object(check_quota, "get_all_quotas_data", return_value=rows):
            without_archive = self.plugin_output()
            rows.append(dict(quota(SECOND, 79), archived=True, show_in_swiftbar=True))
            output = self.plugin_output()

        self.assertIn("primary | font=", output)
        self.assertNotIn(SECOND, output)
        self.assertEqual(output, without_archive)

    def test_swiftbar_empty_state_with_hidden_and_archived_accounts(self):
        rows = [
            dict(quota(FIRST), show_in_swiftbar=False),
            dict(quota(SECOND), archived=True),
        ]
        with patch.object(check_quota, "get_all_quotas_data", return_value=rows):
            output = self.plugin_output()

        self.assertTrue(output.startswith("Antigravity"))
        self.assertIn("Все аккаунты скрыты или в архиве", output)
        self.assertNotIn("primary", output)
        self.assertNotIn(SECOND, output)

    def test_note_is_saved_and_displayed_as_text_in_both_views(self):
        note = 'подписка | "Jio" </script>'
        status, payload = self.request("/api/account/preferences", {
            "email": FIRST.lower(), "note": note,
        })
        self.assertEqual(status, 200)
        self.assertEqual(check_quota.load_accounts()[0]["note"], note)
        self.assertEqual(json.loads(payload)["accounts"][0]["note"], note)
        self.assertIn('primary (подписка ｜ "Jio" </script>) | font=', self.plugin_output())
        html = self.dashboard.read_text()
        self.assertNotIn('fixture-one', html + payload)
        self.assertNotIn('Jio\\" </script>', html)
        self.assertEqual(self.request("/api/account/preferences", {"email": FIRST, "note": ""})[0], 200)
        self.assertEqual(check_quota.load_accounts()[0].get("note", ""), "")

    def test_hidden_active_stays_first_and_supplies_menu_bar_quota(self):
        self.active.return_value = FIRST.lower()
        status, _ = self.request("/api/account/preferences", {
            "email": FIRST, "show_in_swiftbar": False,
        })
        self.assertEqual(status, 200)
        output = self.plugin_output()
        self.assertTrue(output.startswith("43%"))
        self.assertLess(output.index("primary (Активен)"), output.index(SECOND))
        self.active.return_value = SECOND
        output = self.plugin_output()
        self.assertTrue(output.startswith("79%"))
        self.assertNotIn("primary", output)
        self.assertIn(FIRST, self.dashboard.read_text())

    def test_rejects_cross_origin_account_mutation(self):
        status, _ = self.request("/api/account/delete", {"email": FIRST}, origin="https://external.example")
        self.assertEqual(status, 403)
        self.assertEqual(len(check_quota.load_accounts()), 2)

    def test_dashboard_add_launches_existing_oauth_callback_flow(self):
        with patch.object(check_quota.subprocess, "Popen") as launch:
            status, _ = self.request("/api/add-account", {})
        self.assertEqual(status, 202)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0][-1], "--add")

    def test_parallel_edits_and_reauthorization_preserve_both_settings(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            note = pool.submit(self.request, "/api/account/preferences", {
                "email": FIRST, "note": "До 31 мая",
            })
            visibility = pool.submit(self.request, "/api/account/preferences", {
                "email": FIRST, "show_in_swiftbar": False,
            })
            refresh = pool.submit(check_quota.register_account, FIRST.lower(), "new-fixture")
            self.assertEqual(note.result()[0], 200)
            self.assertEqual(visibility.result()[0], 200)
            refresh.result()
        account = check_quota.load_accounts()[0]
        self.assertEqual(account["note"], "До 31 мая")
        self.assertFalse(account["show_in_swiftbar"])
        self.assertEqual(account["refresh_token"], "new-fixture")
        self.assertEqual(len(check_quota.load_accounts()), 2)

    def test_uses_first_visible_quota_when_active_account_is_unknown(self):
        self.assertEqual(self.request("/api/account/preferences", {
            "email": FIRST, "show_in_swiftbar": False,
        })[0], 200)
        self.assertTrue(self.plugin_output().startswith("79%"))
        self.assertEqual(self.request("/api/account/preferences", {
            "email": SECOND, "show_in_swiftbar": False,
        })[0], 200)
        output = self.plugin_output()
        self.assertTrue(output.startswith("Antigravity"))
        self.assertIn("Все аккаунты скрыты", output)
        self.assertIn("Открыть Liquid Glass Dashboard", output)

    def test_delete_filters_caches_and_global_list_even_for_last_account(self):
        self.config.replace(self.backup)
        status, payload = self.request("/api/account/delete", {"email": FIRST.lower()})
        self.assertEqual(status, 200)
        self.assertEqual([row["email"] for row in json.loads(payload)["accounts"]], [SECOND])
        self.assertNotIn(FIRST, self.cache.read_text() + self.dashboard.read_text())
        self.assertEqual(self.request("/api/account/delete", {"email": SECOND})[0], 200)
        self.assertEqual(check_quota.get_all_quotas_data(), [])
        self.assertNotIn(FIRST, self.dashboard.read_text())
        self.assertIn("Добавить", self.plugin_output())

    def test_in_flight_poll_cannot_restore_deleted_or_replaced_account(self):
        self.active.return_value = FIRST
        started = threading.Event()
        deleted = threading.Event()

        def fetch(row, **_):
            if row["email"] == FIRST:
                started.set()
                if not deleted.wait(5):
                    raise AssertionError("Delete was blocked by quota polling")
            return quota(row["email"])

        output = []
        with patch.object(check_quota, "fetch_account_quota", side_effect=fetch):
            thread = threading.Thread(target=lambda: output.extend(check_quota.get_all_quotas_data(True)))
            thread.start()
            try:
                self.assertTrue(started.wait(3))
                self.assertEqual(self.request("/api/account/delete", {"email": FIRST})[0], 200)
                check_quota.register_account(FIRST.lower(), "fixture-new")
            finally:
                deleted.set()
                thread.join(5)

        self.assertFalse(thread.is_alive())
        self.assertEqual([row["email"] for row in output if row["status"] == "ok"], [SECOND])
        self.assertNotIn(FIRST, self.cache.read_text())

    def test_archived_accounts_are_never_polled_even_if_old_quota_exists(self):
        accounts = check_quota.load_accounts()
        for account in accounts:
            account["archived"] = True
        accounts[1].update(note="Сохранено", show_in_swiftbar=False, last_used_at="2026-01-01")
        check_quota.save_accounts(accounts)
        stale = quota(SECOND)
        stale.update(error="old", error_type="network_error", transient_error="old",
                     cached_fallback=True, fetched_at="2026-01-01T00:00:00+00:00")
        for mode in ("background", "manual"):
            with self.subTest(mode=mode), patch.object(check_quota, "fetch_account_quota") as fetch:
                check_quota.save_quota_cache([quota(FIRST), stale])
                view = check_quota.get_all_quotas_data(force_refresh=True, poll_mode=mode)
                fetch.assert_not_called()
                self.assertEqual(check_quota.read_quota_cache(), [])
                self.assertEqual([row["email"] for row in view], [SECOND, FIRST])
                self.assertEqual([row["status"] for row in view], ["archived", "archived"])
                self.assertEqual(view[0]["note"], "Сохранено")
                self.assertFalse(view[0]["show_in_swiftbar"])
                stale_view = check_quota.account_view([stale], accounts)[0]
                self.assertTrue(stale_view["archived"])
                self.assertEqual(stale_view["models"], [])
                self.assertIsNone(stale_view["error"])
                self.assertFalse(stale_view["cached_fallback"])
                self.assertEqual(stale_view["fetched_at"], stale["fetched_at"])
                self.assertNotIn("error_type", stale_view)
                self.assertNotIn("transient_error", stale_view)

    def test_background_polls_only_active_via_local_ipc_and_preserves_cached_inactive(self):
        self.active.return_value = FIRST
        self.ide_running.return_value = True
        now = datetime.now(timezone.utc)
        overdue = "overdue@example.com"
        unregistered = "removed@example.com"
        accounts = check_quota.load_accounts()
        accounts.extend({"email": email} for email in (THIRD, overdue))
        check_quota.save_accounts(accounts)
        healthy = quota(SECOND, 79)
        healthy.update(fetched_at=(now - timedelta(minutes=5)).isoformat(),
                       next_poll_at=(now + timedelta(minutes=55)).isoformat())
        healthy["models"][0].update(reset="старый отсчёт", reset_iso=(now + timedelta(hours=2)).isoformat())
        overdue_row = dict(quota(overdue), fetched_at=(now - timedelta(hours=1)).isoformat(),
                           next_poll_at=(now - timedelta(minutes=1)).isoformat())
        check_quota.save_quota_cache([
            quota(FIRST), healthy, overdue_row,
            {"email": THIRD, "status": "pending"}, quota(unregistered),
        ])
        with patch.object(check_quota, "fetch_account_quota", side_effect=lambda row, **_: quota(row["email"])) as fetch:
            view = check_quota.get_all_quotas_data(force_refresh=True)

        self.assertEqual(len(fetch.call_args_list), 1)
        self.assertEqual(fetch.call_args_list[0].args[0]["email"], FIRST)
        self.assertEqual(fetch.call_args_list[0].kwargs.get("allow_cloud"), False)

        saved = {row["email"]: row for row in check_quota.read_quota_cache()}
        self.assertNotIn(unregistered, saved)
        self.assertEqual(saved[SECOND], healthy)
        self.assertEqual(saved[overdue], overdue_row)
        shown = next(row for row in view if row["email"] == SECOND)
        self.assertEqual(shown["status"], "ok")
        self.assertFalse(shown.get("cached_fallback", False))
        self.assertNotEqual(shown["models"][0]["reset"], healthy["models"][0]["reset"])
        self.assertEqual(shown["next_poll_at"], healthy["next_poll_at"])

    def test_background_makes_zero_polls_when_ide_closed(self):
        self.active.return_value = FIRST
        self.ide_running.return_value = False
        now = datetime.now(timezone.utc)
        active = dict(quota(FIRST), poll_source="local_ipc",
                      fetched_at=(now - timedelta(hours=2)).isoformat(),
                      next_poll_at=(now - timedelta(minutes=5)).isoformat())
        inactive = dict(quota(SECOND), poll_source="cloud_api",
                        fetched_at=(now - timedelta(hours=2)).isoformat(),
                        next_poll_at=(now - timedelta(minutes=5)).isoformat())
        check_quota.save_quota_cache([active, inactive])
        with patch.object(check_quota, "fetch_account_quota") as fetch:
            rows = check_quota.get_all_quotas_data(force_refresh=True)
        fetch.assert_not_called()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["email"], FIRST)

    def test_background_local_ipc_miss_skips_cloud_fallback_and_keeps_cache(self):
        self.active.return_value = FIRST
        self.ide_running.return_value = True
        check_quota.save_quota_cache([quota(FIRST, 43), quota(SECOND, 79)])
        with patch.object(check_quota, "query_local_quota_summary", return_value=None), \
             patch.object(check_quota, "refresh_access_token", side_effect=AssertionError("Cloud OAuth should not run in background")):
            rows = check_quota.get_all_quotas_data(poll_mode="background")
        first_row = next(row for row in rows if row["email"] == FIRST)
        self.assertEqual(first_row["status"], "ok")
        self.assertEqual(first_row["models"][0]["percentage"], 43)

    def test_manual_poll_runs_active_first_and_staggers_inactive_accounts(self):
        self.active.return_value = SECOND
        self.ide_running.return_value = False
        archived = "archived@example.com"
        accounts = check_quota.load_accounts()
        accounts.extend([{"email": THIRD}, {"email": archived, "archived": True}])
        check_quota.save_accounts(accounts)
        with patch.object(check_quota, "fetch_account_quota", side_effect=lambda row: quota(row["email"])) as fetch, \
             patch.object(check_quota.time, "sleep") as sleep:
            rows = check_quota.get_all_quotas_data(force_refresh=True, poll_mode="manual")
        polled = [arg.args[0]["email"] for arg in fetch.call_args_list]
        self.assertEqual(polled[0], SECOND)
        self.assertCountEqual(polled[1:], [FIRST, THIRD])
        sleep.assert_called_once()
        self.assertTrue(0.4 <= sleep.call_args.args[0] <= 1.2)
        self.assertEqual(next(row for row in rows if row["email"] == archived)["status"], "archived")

    def test_archive_rejects_active_account_and_non_boolean_values(self):
        self.active.return_value = FIRST
        status, payload = self.request("/api/account/preferences", {"email": FIRST.lower(), "archived": True})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(payload), {"error": "Нельзя архивировать текущий активный аккаунт IDE."})
        for invalid in ("true", 1, None):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.request("/api/account/preferences", {"email": SECOND, "archived": invalid})[0], 400)
        self.assertFalse(check_quota.load_accounts()[0].get("archived", False))

    def test_archive_purges_quota_and_unarchive_returns_pending_without_poll(self):
        self.active.return_value = FIRST
        with patch.object(check_quota, "fetch_account_quota") as fetch:
            status, payload = self.request("/api/account/preferences", {"email": SECOND, "archived": True})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(payload)["accounts"][1]["status"], "archived")
            self.assertEqual([row["email"] for row in check_quota.read_quota_cache()], [FIRST])
            self.swiftbar_refresh.reset_mock()
            status, payload = self.request("/api/account/preferences", {"email": SECOND, "archived": False})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload)["accounts"][1]["status"], "pending")
        self.swiftbar_refresh.assert_not_called()
        fetch.assert_not_called()

    def test_switching_to_archived_active_account_restores_and_persists_it(self):
        accounts = check_quota.load_accounts()
        accounts[0]["last_used_at"] = "2026-02-01"
        accounts[1].update(archived=True, last_used_at="2026-01-01")
        self.config.replace(self.backup)  # Only the fallback roster exists.
        self.backup.write_text(json.dumps(accounts))
        self.active.return_value = SECOND
        with check_quota.roster_lock(check_quota.CONFIG_FILE):
            self.assertTrue(check_quota._touch_active_account_locked(accounts))
        view = check_quota.account_view([], check_quota.load_accounts())
        self.assertTrue(self.config.is_file())
        self.assertFalse(check_quota.load_accounts()[1]["archived"])
        self.assertGreater(check_quota.load_accounts()[1]["last_used_at"], "2026-02-01")
        self.assertEqual(view[0]["email"], SECOND)
        self.assertTrue(view[0]["is_active"])

    def test_http_and_cli_choose_polling_modes(self):
        rows = [dict(quota(FIRST), is_active=False, archived=False),
                {"email": SECOND, "is_active": False, "archived": True, "status": "archived"}]
        with patch.object(check_quota, "get_all_quotas_data", return_value=rows) as poll, \
             patch.object(check_quota, "parse_and_display_quota") as render, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.request("/api/quotas")[0], 200)
            self.assertEqual(self.request("/api/quotas?refresh=true")[0], 200)
            with patch.object(sys, "argv", ["check_quota.py"]):
                check_quota.main()
            with patch.object(sys, "argv", ["check_quota.py", "--json"]):
                check_quota.main()
        self.assertEqual(poll.call_args_list, [
            call(force_refresh=False, poll_mode="background"),
            call(force_refresh=True, poll_mode="manual"),
            call(force_refresh=True, poll_mode="manual"),
            call(force_refresh=True, poll_mode="manual"),
        ])
        render.assert_called_once_with(FIRST, rows[0])
        self.assertIn(f"📦 В архиве (не опрашиваются): {SECOND}", output.getvalue())

    def test_refresh_access_token_preserves_previous_return_types(self):
        def oauth_response(*_args, **_kwargs):
            return io.BytesIO(b'{"access_token": "fixture"}')

        with patch.object(check_quota.urllib.request, "urlopen", side_effect=oauth_response):
            self.assertEqual(check_quota.refresh_access_token("refresh"), "fixture")
            self.assertEqual(check_quota.refresh_access_token("refresh", retries=1, return_details=True),
                             ("fixture", None, None))

    def test_oauth_token_cache_uses_expiry_fingerprint_and_private_permissions(self):
        account = check_quota.load_accounts()[1]
        response = b'{"access_token": "fixture", "expires_in": 600}'
        with patch.object(check_quota.urllib.request, "urlopen", side_effect=lambda *_a, **_k: io.BytesIO(response)) as oauth, \
             patch.object(check_quota, "query_quota_summary", return_value=SUMMARY), \
             patch.object(check_quota.time, "time", return_value=1000) as clock:
            check_quota.fetch_account_quota(account)
            clock.return_value = 1299
            check_quota.fetch_account_quota(dict(account, email=SECOND.upper()))
            oauth.assert_called_once()
            cached = json.loads(self.token_cache.read_text())
            self.assertEqual(cached[SECOND]["access_token"], "fixture")
            self.assertEqual(cached[SECOND]["refresh_token_fingerprint"],
                             hashlib.sha256(b"fixture-two").hexdigest())
            self.assertNotIn("fixture-two", self.token_cache.read_text())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(self.token_cache.stat().st_mode), 0o600)
            self.assertIsNone(check_quota.get_cached_access_token(SECOND, "rotated-token"))
            clock.return_value = 1300
            check_quota.fetch_account_quota(account)
            self.assertEqual(oauth.call_count, 2)

    def test_cached_token_401_retries_only_the_rejected_query(self):
        account = check_quota.load_accounts()[1]
        for rejected_query in ("loadCodeAssist", "retrieveUserQuotaSummary", "fetchAvailableModels"):
            with self.subTest(query=rejected_query):
                self.token_cache.unlink(missing_ok=True)
                requests = []

                def urlopen(request, **_kwargs):
                    endpoint = request.full_url.rsplit(":", 1)[-1]
                    authorization = request.get_header("Authorization")
                    requests.append((endpoint, authorization))
                    if request.full_url.endswith("/token"):
                        token = "fresh" if len(requests) > 1 else "cached"
                        return io.BytesIO(json.dumps({"access_token": token}).encode())
                    if endpoint == rejected_query and authorization == "Bearer cached":
                        raise HTTPError(request.full_url, 401, "Unauthorized", {}, None)
                    if endpoint == "retrieveUserQuotaSummary":
                        groups = SUMMARY["groups"][1:] if rejected_query == "fetchAvailableModels" else SUMMARY["groups"]
                        data = {"groups": groups}
                    elif endpoint == "fetchAvailableModels":
                        data = {"models": {"gemini-3.1-flash-lite": {"quotaInfo": {"remainingFraction": 0.6}}}}
                    else:
                        data = {"cloudaicompanionProject": "test-project"}
                    response = io.BytesIO(json.dumps(data).encode())
                    response.status = 200
                    return response

                with patch.object(check_quota.urllib.request, "urlopen", side_effect=urlopen), \
                     patch.object(check_quota, "query_quota_summary", return_value=SUMMARY):
                    self.assertEqual(check_quota.fetch_account_quota(account)["status"], "ok")
                self.assertEqual(check_quota.get_cached_access_token(SECOND, "fixture-two"), "cached")
                requests[:] = [("seed", None)]
                with patch.object(check_quota.urllib.request, "urlopen", side_effect=urlopen):
                    self.assertEqual(check_quota.fetch_account_quota(account)["status"], "ok")
                self.assertEqual([auth for endpoint, auth in requests if endpoint == rejected_query],
                                 ["Bearer cached", "Bearer fresh"])
                self.assertEqual(sum(endpoint.endswith("/token") for endpoint, _ in requests), 1)
                if rejected_query == "fetchAvailableModels":
                    self.assertEqual(sum(endpoint == "retrieveUserQuotaSummary" for endpoint, _ in requests), 1)
                self.assertEqual(check_quota.get_cached_access_token(SECOND, "fixture-two"), "fresh")

    def test_token_cache_is_invalidated_by_reauth_archive_and_delete(self):
        with patch.object(check_quota.urllib.request, "urlopen",
                          side_effect=lambda *_a, **_k: io.BytesIO(b'{"access_token": "fixture"}')), \
             patch.object(check_quota, "query_quota_summary", return_value=SUMMARY):
            for action in ("reauth", "archive", "delete"):
                with self.subTest(action=action):
                    check_quota.fetch_account_quota(check_quota.load_accounts()[1])
                    self.assertIn(SECOND, json.loads(self.token_cache.read_text()))
                    if action == "reauth":
                        check_quota.register_account(SECOND.upper(), "rotated-token")
                    else:
                        body = {"email": SECOND}
                        if action == "archive":
                            body["archived"] = True
                        self.assertEqual(self.request("/api/account/" + ("preferences" if action == "archive" else "delete"), body)[0], 200)
                    self.assertNotIn(SECOND, json.loads(self.token_cache.read_text()))
                    if action == "archive":
                        check_quota.register_account(SECOND, "archived-refresh")
                        self.assertTrue(check_quota.load_accounts()[1]["archived"])
                        self.assertEqual(self.request("/api/account/preferences", {"email": SECOND, "archived": False})[0], 200)

    def test_generated_dashboard_includes_compact_archived_cards(self):
        self.assertEqual(self.request("/api/account/preferences", {
            "email": SECOND, "archived": True,
        })[0], 200)
        check_quota.generate_static_dashboard()
        html = self.dashboard.read_text(encoding="utf-8")

        self.assertIn('id="archived-section" class="archived-section" hidden', html)
        self.assertLess(html.index('id="accounts-container"'), html.index('id="archived-section"'))
        self.assertLess(html.index('id="archived-section"'), html.index('id="token-analytics-section"'))
        self.assertIn('class="icon-button archive-account"', html)
        self.assertIn('<article class="archived-card">', html)
        archived_card = html.split('<article class="archived-card">', 1)[1].split("</article>", 1)[0]
        self.assertIn("unarchive-account", archived_card)
        self.assertIn("Вернуть в пинг", archived_card)
        self.assertIn('<form class="note-editor" hidden>', html)
        self.assertIn("${noteEditorHtml}", archived_card)
        for control in ("email-text", "account-note", "edit-note", "delete-account"):
            self.assertIn(control, archived_card)
        for control in ("switch-account-btn", "toggle-visible", "models-list", "progress-track", "progress-fill"):
            self.assertNotIn(control, archived_card)

    def test_generated_dashboard_avoids_heavy_blur_and_blocking_chart_script(self):
        self.plugin_output()
        html = self.dashboard.read_text(encoding="utf-8")
        self.assertNotIn("filter: blur(100px)", html)
        self.assertNotIn('<div class="orb ', html)
        self.assertIn("chart.umd.min.js\" async", html)
        card_css = html.split(".account-card {", 1)[1].split("}", 1)[0]
        analytics_css = html.split(".analytics-section {", 1)[1].split("}", 1)[0]
        self.assertNotIn("backdrop-filter", card_css)
        self.assertNotIn("backdrop-filter", analytics_css)

    def test_mru_rotation_orders_swiftbar_and_dashboard_by_last_used(self):
        third = "third@example.com"
        accounts = json.loads(self.config.read_text())
        accounts.append({"email": third, "refresh_token": "fixture-three"})
        self.config.write_text(json.dumps(accounts))
        self.cache.write_text(json.dumps([quota(FIRST), quota(SECOND, 79), quota(third, 55)]))

        # Rotate active account: FIRST -> third -> SECOND
        for active_email in (FIRST, third, SECOND):
            self.active.return_value = active_email
            self.plugin_output()

        # Verify SwiftBar dropdown order: SECOND (active), third (prev), FIRST (oldest)
        output = self.plugin_output()
        idx_second = output.index(f"{SECOND} (Активен)")
        idx_third = output.index(third)
        idx_first = output.index("\nprimary |")
        self.assertLess(idx_second, idx_third)
        self.assertLess(idx_third, idx_first)

        # Verify Dashboard (/api/quotas and static dashboard.html) shares the exact MRU order
        _, payload = self.request("/api/quotas")
        api_emails = [row["email"] for row in json.loads(payload)["accounts"]]
        self.assertEqual(api_emails, [SECOND, third, FIRST])

        html = self.dashboard.read_text(encoding="utf-8")
        marker = "const EMBEDDED_DATA = "
        embedded_line = next(line for line in html.splitlines() if marker in line)
        embedded_json = embedded_line.split(marker, 1)[1].rstrip(";")
        static_emails = [row["email"] for row in json.loads(embedded_json)["accounts"]]
        self.assertEqual(static_emails, [SECOND, third, FIRST])

        # Hiding 'third' removes it from SwiftBar, preserves MRU position in Dashboard and when re-enabled
        self.assertEqual(self.request("/api/account/preferences", {"email": third, "show_in_swiftbar": False})[0], 200)
        hidden_output = self.plugin_output()
        self.assertNotIn(third, hidden_output)
        self.assertLess(hidden_output.index(f"{SECOND} (Активен)"), hidden_output.index("\nprimary |"))

        self.assertEqual(self.request("/api/account/preferences", {"email": third, "show_in_swiftbar": True})[0], 200)
        restored_output = self.plugin_output()
        self.assertLess(restored_output.index(f"{SECOND} (Активен)"), restored_output.index(third))
        self.assertLess(restored_output.index(third), restored_output.index("\nprimary |"))

    def test_argon_is_excluded_from_parsing_cache_swiftbar_and_dashboard(self):
        parsed = check_quota.parse_quota_groups([
            {"displayName": "Gemini Models", "buckets": [{"displayName": "Five Hour Limit Remaining", "remainingFraction": 0.9}]},
            {"displayName": "Claude and GPT models", "buckets": [{"displayName": "Five Hour Limit Remaining", "remainingFraction": 1.0}]},
            {"displayName": "Gemini 4 Argon", "buckets": [{"displayName": "Gemini 4 Argon Weekly Limit", "remainingFraction": 0.22}]},
        ])
        self.assertEqual([m["pool_id"] for m in parsed], ["gemini", "claude"])

        stale_argon = {"name": "Gemini 4 Argon", "pool_id": "argon", "percentage": 22, "weekly_percentage": 22, "weekly_reset": "5д"}
        row_with_argon = quota(FIRST)
        row_with_argon["models"].append(stale_argon)
        self.cache.write_text(json.dumps([row_with_argon, quota(SECOND, 79)]))

        merged = check_quota.merge_quota_results([quota(SECOND, 79)], [row_with_argon])
        self.assertFalse(any(m.get("pool_id") == "argon" for m in merged[0]["models"]))

        _, payload = self.request("/api/quotas")
        api_models = json.loads(payload)["accounts"][0]["models"]
        self.assertFalse(any(m.get("pool_id") == "argon" for m in api_models))

        output = self.plugin_output()
        self.assertNotIn("Argon", output)
        html = self.dashboard.read_text(encoding="utf-8")
        marker = "const EMBEDDED_DATA = "
        embedded_line = next(line for line in html.splitlines() if marker in line)
        embedded_json = embedded_line.split(marker, 1)[1].rstrip(";")
        static_models = [m for acc in json.loads(embedded_json)["accounts"] for m in acc.get("models", [])]
        self.assertFalse(any(m.get("pool_id") == "argon" for m in static_models))

    def test_partial_summary_falls_back_to_fetch_available_models_with_weekly_percent(self):
        from datetime import datetime, timedelta, timezone

        reset_iso = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat().replace("+00:00", "Z")
        summary_only_claude = {
            "groups": [
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [{"displayName": "Five Hour Limit Remaining", "remainingFraction": 1.0}],
                }
            ]
        }
        available_models = {
            "models": {
                "gemini-3-argon": {"quotaInfo": {"remainingFraction": 0.99, "resetTime": reset_iso}},
                "gemini-3.1-pro": {"quotaInfo": {"remainingFraction": 0.13724574, "resetTime": reset_iso}},
                "claude-sonnet": {"quotaInfo": {"remainingFraction": 0.5}},
            }
        }

        with patch.object(check_quota, "refresh_access_token", return_value=("tok", None, None)), \
             patch.object(check_quota, "query_quota_summary", return_value=summary_only_claude), \
             patch.object(check_quota, "query_quota", return_value=available_models):
            fetched = check_quota.fetch_account_quota({"email": SECOND, "refresh_token": "fixture-two"})

        self.assertEqual(fetched["status"], "ok")
        self.assertEqual([m["pool_id"] for m in fetched["models"]], ["gemini", "claude"])
        gemini = fetched["models"][0]
        self.assertFalse(gemini["has_5h"])
        self.assertTrue(gemini["has_weekly"])
        self.assertEqual(gemini["weekly_percentage"], 14)
        self.assertAlmostEqual(gemini["weekly_fraction"], 0.13724574, places=6)
        self.assertEqual(gemini["weekly_reset_iso"], reset_iso)

        self.active.return_value = FIRST
        output_buf = io.StringIO()
        with patch.object(
            check_quota,
            "fetch_account_quota",
            side_effect=lambda row, **_: quota(FIRST) if row["email"] == FIRST else fetched,
        ), patch.object(check_quota, "_stagger_manual_poll"), contextlib.redirect_stdout(output_buf):
            check_quota.get_all_quotas_data(poll_mode="manual")
            quota_bar.main()
        output = output_buf.getvalue()
        self.assertIn(SECOND, output)
        self.assertIn("7дн:", output)
        self.assertIn("14%", output)

    def test_merge_preserves_valid_cached_weekly_quota_without_clamping_to_5h(self):
        from datetime import datetime, timedelta, timezone

        future_reset = (datetime.now(timezone.utc) + timedelta(days=5, hours=3)).isoformat().replace("+00:00", "Z")
        previous = {
            "email": SECOND,
            "status": "ok",
            "models": [{
                "name": "Gemini",
                "pool_id": "gemini",
                "has_5h": True,
                "has_weekly": True,
                "fraction": 0.99,
                "percentage": 99,
                "reset": "4ч 50м",
                "weekly_fraction": 0.9448652,
                "weekly_percentage": 94,
                "weekly_reset": "5д 3ч",
                "weekly_reset_iso": future_reset,
                "icon": "✨",
            }],
        }
        fresh = {
            "email": SECOND,
            "status": "ok",
            "models": [{
                "name": "Gemini",
                "pool_id": "gemini",
                "has_5h": True,
                "has_weekly": False,
                "fraction": 0.77946067,
                "percentage": 78,
                "reset": "3ч 47м",
                "weekly_fraction": 1.0,
                "weekly_percentage": 100,
                "weekly_reset": "готов",
                "weekly_reset_iso": None,
                "icon": "✨",
            }],
        }

        merged = check_quota.merge_quota_results([fresh], [previous])
        gemini = merged[0]["models"][0]
        self.assertTrue(gemini["has_weekly"])
        self.assertTrue(gemini["weekly_cached"])
        self.assertEqual(gemini["weekly_percentage"], 94)
        self.assertAlmostEqual(gemini["weekly_fraction"], 0.9448652, places=6)
        self.assertEqual(gemini["weekly_reset_iso"], future_reset)
        self.assertNotEqual(gemini["weekly_reset"], "готов")

        self.active.return_value = FIRST
        output_buf = io.StringIO()
        with patch.object(
            check_quota,
            "fetch_account_quota",
            side_effect=lambda row, **_: quota(FIRST) if row["email"] == FIRST else fresh,
        ), patch.object(check_quota, "_stagger_manual_poll"), contextlib.redirect_stdout(output_buf):
            self.cache.write_text(json.dumps([quota(FIRST), previous]))
            check_quota.get_all_quotas_data(poll_mode="manual")
            quota_bar.main()
        output = output_buf.getvalue()
        self.assertIn("94%", output)
        self.assertIn(" · кэш)", output)

    def test_merge_does_not_preserve_expired_weekly_and_renders_honest_nodata(self):
        from datetime import datetime, timedelta, timezone

        expired_iso = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        previous = {
            "email": SECOND,
            "status": "ok",
            "models": [{
                "name": "Gemini",
                "pool_id": "gemini",
                "has_5h": True,
                "has_weekly": True,
                "fraction": 0.5,
                "percentage": 50,
                "reset": "готов",
                "weekly_fraction": 0.14,
                "weekly_percentage": 14,
                "weekly_reset": "готов",
                "weekly_reset_iso": expired_iso,
                "weekly_cached": True,
                "icon": "✨",
            }],
        }
        fresh_no_weekly = {
            "email": SECOND,
            "status": "ok",
            "models": [{
                "name": "Gemini",
                "pool_id": "gemini",
                "has_5h": True,
                "has_weekly": False,
                "fraction": 0.91,
                "percentage": 91,
                "reset": "1ч 24м",
                "weekly_fraction": 1.0,
                "weekly_percentage": 100,
                "weekly_reset": "готов",
                "weekly_reset_iso": None,
                "icon": "✨",
            }],
        }

        merged = check_quota.merge_quota_results([fresh_no_weekly], [previous])
        gemini = merged[0]["models"][0]
        self.assertFalse(gemini["has_weekly"])
        self.assertFalse(gemini.get("weekly_cached", False))

        self.active.return_value = FIRST
        output_buf = io.StringIO()
        with patch.object(
            check_quota,
            "fetch_account_quota",
            side_effect=lambda row, **_: quota(FIRST) if row["email"] == FIRST else fresh_no_weekly,
        ), patch.object(check_quota, "_stagger_manual_poll"), contextlib.redirect_stdout(output_buf):
            self.cache.write_text(json.dumps([quota(FIRST), previous]))
            check_quota.get_all_quotas_data(poll_mode="manual")
            quota_bar.main()
        output = output_buf.getvalue()
        self.assertIn("нет данных", output)
        second_block = output.split(SECOND, 1)[1].split("---", 1)[0]
        self.assertNotIn("100%  (готов)", second_block)

        cli_buf = io.StringIO()
        with contextlib.redirect_stdout(cli_buf):
            check_quota.parse_and_display_quota(SECOND, merged[0])
        self.assertIn("нет данных", cli_buf.getvalue())

        # Hot TTL cache hit via account_view must recalculate expired weekly_cached entries
        hot_view = check_quota.account_view([previous], [
            {"email": FIRST, "refresh_token": "fixture-one"},
            {"email": SECOND, "refresh_token": "fixture-two"},
        ])
        hot_gemini = next(acc for acc in hot_view if acc["email"] == SECOND)["models"][0]
        self.assertEqual(hot_gemini["weekly_percentage"], 100)
        self.assertEqual(hot_gemini["weekly_reset"], "готов")
        self.assertFalse(hot_gemini.get("weekly_cached", False))

    def test_snapshot_active_account_cache_saves_local_ls_before_switch(self):
        from datetime import datetime, timedelta, timezone

        future_5h = (datetime.now(timezone.utc) + timedelta(hours=3, minutes=47)).isoformat().replace("+00:00", "Z")
        future_7d = (datetime.now(timezone.utc) + timedelta(days=6, hours=22)).isoformat().replace("+00:00", "Z")
        ls_groups = [{
            "displayName": "Gemini Models",
            "buckets": [
                {"bucketId": "gemini-5h", "displayName": "Five Hour Limit Remaining", "remainingFraction": 0.78, "resetTime": future_5h},
                {"bucketId": "gemini-weekly", "displayName": "Weekly Limit Remaining", "remainingFraction": 0.94, "resetTime": future_7d},
            ],
        }]
        self.active.return_value = FIRST
        with patch.object(check_quota, "query_local_quota_summary", return_value=ls_groups):
            check_quota.snapshot_active_account_cache()

        saved = {row["email"]: row for row in check_quota.read_quota_cache()}
        self.assertEqual(saved[FIRST]["models"][0]["percentage"], 78)
        self.assertEqual(saved[FIRST]["models"][0]["weekly_percentage"], 94)
        self.assertEqual(saved[SECOND]["models"][0]["percentage"], 79)
        self.assertIsNotNone(check_quota._parse_iso_utc(saved[FIRST].get("fetched_at")))
        self.assertGreater(
            check_quota._parse_iso_utc(saved[FIRST].get("next_poll_at")),
            check_quota._parse_iso_utc(saved[FIRST].get("fetched_at")),
        )

        with patch.object(check_quota, "query_local_quota_summary", side_effect=RuntimeError("LS busy")):
            check_quota.snapshot_active_account_cache()

    def test_omitted_remaining_fraction_with_future_reset_reports_zero_percent(self):
        from datetime import datetime, timedelta, timezone

        future_2h = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        summary_only_claude = {
            "groups": [{
                "displayName": "Claude and GPT models",
                "buckets": [{"displayName": "Five Hour Limit Remaining", "remainingFraction": 1.0}],
            }]
        }
        exhausted_5h = {"models": {"gemini-3.1-flash-lite": {"quotaInfo": {"resetTime": future_2h}}}}

        with patch.object(check_quota, "refresh_access_token", return_value=("tok", None, None)), \
             patch.object(check_quota, "query_quota_summary", return_value=summary_only_claude), \
             patch.object(check_quota, "query_quota", return_value=exhausted_5h):
            fetched = check_quota.fetch_account_quota({"email": SECOND, "refresh_token": "fixture-two"})

        self.assertEqual(fetched["status"], "ok")
        gemini = fetched["models"][0]
        self.assertEqual(gemini["pool_id"], "gemini")
        self.assertEqual(gemini["percentage"], 0)
        self.assertEqual(gemini["fraction"], 0.0)

    def test_partial_gemini_timeout_restores_cached_gemini_or_surfaces_error(self):
        summary_only_claude = {
            "groups": [{
                "displayName": "Claude and GPT models",
                "buckets": [{"displayName": "Five Hour Limit Remaining", "remainingFraction": 0.5}],
            }]
        }
        with patch.object(check_quota, "refresh_access_token", return_value=("tok", None, None)), \
             patch.object(check_quota, "query_quota_summary", return_value=summary_only_claude), \
             patch.object(check_quota, "query_quota", return_value=None):
            fetched = check_quota.fetch_account_quota({"email": SECOND, "refresh_token": "fixture-two"})

        self.assertEqual(fetched["status"], "error")
        self.assertEqual(fetched["error_type"], "network_error")
        self.assertEqual(fetched["missing_pools"], ["gemini"])

        previous_with_gemini = quota(SECOND, 66)
        merged_ok = check_quota.merge_quota_results([fetched], [previous_with_gemini])
        self.assertEqual(merged_ok[0]["status"], "ok")
        self.assertTrue(merged_ok[0]["cached_fallback"])
        self.assertEqual([m["pool_id"] for m in merged_ok[0]["models"]], ["gemini", "claude"])
        self.assertEqual(merged_ok[0]["models"][0]["percentage"], 66)
        self.assertEqual(merged_ok[0]["models"][1]["percentage"], 50)

        previous_only_claude = {
            "email": SECOND,
            "status": "ok",
            "models": [{"name": "Claude", "pool_id": "claude", "percentage": 100}],
        }
        merged_err = check_quota.merge_quota_results([fetched], [previous_only_claude])
        self.assertEqual(merged_err[0]["status"], "error")

    def _pool_model(
        self,
        pool_id,
        percentage=100,
        weekly_percentage=100,
        has_5h=True,
        has_weekly=True,
        weekly_reset_iso=None,
        weekly_reset="готов",
        weekly_cached=False,
    ):
        name = "Gemini" if pool_id == "gemini" else "Claude"
        return {
            "name": name,
            "pool_id": pool_id,
            "has_5h": has_5h,
            "has_weekly": has_weekly,
            "fraction": percentage / 100.0,
            "percentage": percentage,
            "reset": "4ч 59м" if has_5h else "2д 4ч",
            "weekly_fraction": weekly_percentage / 100.0 if has_weekly else 1.0,
            "weekly_percentage": weekly_percentage if has_weekly else 100,
            "weekly_reset": weekly_reset if has_weekly else "готов",
            "weekly_reset_iso": weekly_reset_iso,
            "weekly_cached": weekly_cached,
            "icon": "✨" if pool_id == "gemini" else "🤖",
        }

    def test_early_reset_on_active_account_triggers_background_catchup_and_resets_gemini_only(self):
        self.active.return_value = FIRST
        self.ide_running.return_value = True
        now = datetime.now(timezone.utc)
        future_weekly = (now + timedelta(days=4)).isoformat()
        recent_poll = (now - timedelta(minutes=2)).isoformat()
        distant_next_poll = (now + timedelta(minutes=55)).isoformat()

        accounts = check_quota.load_accounts()
        accounts.append({"email": THIRD})
        check_quota.save_accounts(accounts)

        cached_rows = [
            {
                "email": FIRST,
                "status": "ok",
                "poll_source": "local_ipc",
                "fetched_at": recent_poll,
                "next_poll_at": distant_next_poll,
                "models": [
                    self._pool_model("gemini", percentage=40, weekly_percentage=40, weekly_reset_iso=future_weekly, weekly_reset="4д"),
                    self._pool_model("claude", percentage=50, weekly_percentage=50, weekly_reset_iso=future_weekly, weekly_reset="4д"),
                ],
            },
            {
                "email": SECOND,
                "status": "ok",
                "poll_source": "cloud_api",
                "fetched_at": recent_poll,
                "next_poll_at": distant_next_poll,
                "models": [
                    self._pool_model("gemini", percentage=100, weekly_percentage=53, weekly_reset_iso=future_weekly, weekly_reset="4д · кэш", weekly_cached=True),
                    self._pool_model("claude", percentage=50, weekly_percentage=50, weekly_reset_iso=future_weekly, weekly_reset="4д"),
                ],
            },
            {
                "email": THIRD,
                "status": "ok",
                "poll_source": "cloud_api",
                "fetched_at": recent_poll,
                "next_poll_at": distant_next_poll,
                "models": [
                    self._pool_model("gemini", percentage=0, weekly_percentage=0, has_5h=False, weekly_reset_iso=future_weekly, weekly_reset="4д"),
                    self._pool_model("claude", percentage=50, weekly_percentage=50, weekly_reset_iso=future_weekly, weekly_reset="4д"),
                ],
            },
        ]
        check_quota.save_quota_cache(cached_rows)

        new_weekly = (now + timedelta(days=7)).isoformat()
        fresh_by_email = {
            FIRST.lower(): {
                "email": FIRST,
                "status": "ok",
                "poll_source": "local_ipc",
                "models": [
                    self._pool_model("gemini", percentage=100, weekly_percentage=100, weekly_reset_iso=new_weekly, weekly_reset="6д 23ч"),
                    self._pool_model("claude", percentage=50, weekly_percentage=50, weekly_reset_iso=future_weekly, weekly_reset="4д"),
                ],
            },
            SECOND.lower(): {
                "email": SECOND,
                "status": "ok",
                "poll_source": "cloud_api",
                "models": [
                    self._pool_model("gemini", percentage=100, has_weekly=False),
                    self._pool_model("claude", percentage=50, weekly_percentage=50, weekly_reset_iso=future_weekly, weekly_reset="4д"),
                ],
            },
            THIRD.lower(): {
                "email": THIRD,
                "status": "ok",
                "poll_source": "cloud_api",
                "models": [
                    self._pool_model("gemini", percentage=100, has_weekly=False),
                    self._pool_model("claude", percentage=50, weekly_percentage=50, weekly_reset_iso=future_weekly, weekly_reset="4д"),
                ],
            },
        }

        with patch.object(check_quota, "fetch_account_quota", side_effect=lambda acc, **_: fresh_by_email[acc["email"].lower()]) as fetch, \
             patch.object(check_quota, "_stagger_manual_poll"):
            view = check_quota.get_all_quotas_data(poll_mode="manual")

        polled_emails = {arg.args[0]["email"].lower() for arg in fetch.call_args_list}
        self.assertEqual(polled_emails, {FIRST.lower(), SECOND.lower(), THIRD.lower()})

        by_key = {row["email"].lower(): row for row in view}
        for key in (SECOND.lower(), THIRD.lower()):
            gemini = by_key[key]["models"][0]
            claude = by_key[key]["models"][1]
            self.assertTrue(gemini["has_weekly"])
            self.assertEqual(gemini["weekly_percentage"], 100)
            self.assertEqual(gemini["weekly_reset"], "готов")
            self.assertIsNone(gemini["weekly_reset_iso"])
            self.assertFalse(gemini["weekly_cached"])
            self.assertEqual(claude["weekly_percentage"], 50)
            self.assertEqual(claude["weekly_reset_iso"], future_weekly)

        # Follow-up routine poll later must preserve synthetic 100% (готов) while 5h remains 100%.
        merged_followup = check_quota.merge_quota_results(
            [fresh_by_email[SECOND.lower()]],
            check_quota.read_quota_cache(),
        )
        followup_gemini = merged_followup[0]["models"][0]
        self.assertTrue(followup_gemini["has_weekly"])
        self.assertEqual(followup_gemini["weekly_percentage"], 100)
        self.assertEqual(followup_gemini["weekly_reset"], "готов")

    def test_early_reset_does_not_overwrite_5h_below_100_or_cached_fallback(self):
        now = datetime.now(timezone.utc)
        future_weekly = (now + timedelta(days=4)).isoformat()
        new_weekly = (now + timedelta(days=7)).isoformat()

        previous = [
            {
                "email": FIRST,
                "status": "ok",
                "models": [self._pool_model("gemini", percentage=40, weekly_percentage=40, weekly_reset_iso=future_weekly)],
            },
            {
                "email": SECOND,
                "status": "ok",
                "models": [self._pool_model("gemini", percentage=40, weekly_percentage=53, weekly_reset_iso=future_weekly, weekly_cached=True)],
            },
            {
                "email": THIRD,
                "status": "ok",
                "models": [self._pool_model("gemini", percentage=40, weekly_percentage=25, weekly_reset_iso=future_weekly, weekly_cached=True)],
            },
        ]
        results = [
            {
                "email": FIRST,
                "status": "ok",
                "models": [self._pool_model("gemini", percentage=100, weekly_percentage=100, weekly_reset_iso=new_weekly)],
            },
            {
                "email": SECOND,
                "status": "ok",
                "models": [self._pool_model("gemini", percentage=40, has_weekly=False)],
            },
            {
                "email": THIRD,
                "status": "error",
                "error_type": "network_error",
                "error": "timeout",
            },
        ]

        merged = check_quota.merge_quota_results(results, previous)
        by_key = {row["email"].lower(): row for row in merged}

        # SECOND still returned 5h=40% (< 100%), so 7d stays omitted rather than fabricated as 100%.
        second_gemini = by_key[SECOND.lower()]["models"][0]
        self.assertEqual(second_gemini["percentage"], 40)
        self.assertFalse(second_gemini["has_weekly"])

        # THIRD failed with network_error, so cached_fallback stays at pre-reset 25% untouched.
        self.assertTrue(by_key[THIRD.lower()].get("cached_fallback"))
        self.assertEqual(by_key[THIRD.lower()]["models"][0]["weekly_percentage"], 25)

    def test_weekly_lockout_clearance_in_fetch_available_models_triggers_early_reset(self):
        now = datetime.now(timezone.utc)
        future_weekly = (now + timedelta(days=3)).isoformat()
        previous = [
            {
                "email": SECOND,
                "status": "ok",
                "models": [
                    self._pool_model("gemini", percentage=5, weekly_percentage=5, has_5h=False, has_weekly=True, weekly_reset_iso=future_weekly, weekly_reset="3д"),
                ],
            },
            {
                "email": THIRD,
                "status": "ok",
                "models": [
                    self._pool_model("gemini", percentage=100, weekly_percentage=53, has_5h=True, has_weekly=True, weekly_reset_iso=future_weekly, weekly_reset="3д · кэш", weekly_cached=True),
                ],
            },
        ]
        results = [
            {
                "email": SECOND,
                "status": "ok",
                "models": [self._pool_model("gemini", percentage=100, has_5h=True, has_weekly=False)],
            },
            {
                "email": THIRD,
                "status": "ok",
                "models": [self._pool_model("gemini", percentage=100, has_5h=True, has_weekly=False)],
            },
        ]

        merged = check_quota.merge_quota_results(results, previous)
        for row in merged:
            gemini = row["models"][0]
            self.assertTrue(gemini["has_weekly"])
            self.assertEqual(gemini["weekly_percentage"], 100)
            self.assertEqual(gemini["weekly_reset"], "готов")
            self.assertIsNone(gemini["weekly_reset_iso"])
            self.assertFalse(gemini["weekly_cached"])

    def test_normal_5h_expiration_with_weekly_cached_does_not_trigger_global_reset(self):
        self.active.return_value = FIRST
        self.ide_running.return_value = True
        now = datetime.now(timezone.utc)
        future_weekly = (now + timedelta(days=4)).isoformat()
        recent_poll = (now - timedelta(minutes=2)).isoformat()
        distant_next_poll = (now + timedelta(minutes=55)).isoformat()

        check_quota.save_quota_cache([
            {
                "email": FIRST,
                "status": "ok",
                "poll_source": "local_ipc",
                "fetched_at": recent_poll,
                "next_poll_at": distant_next_poll,
                "models": [
                    self._pool_model("gemini", percentage=60, weekly_percentage=53, weekly_reset_iso=future_weekly, weekly_reset="4д"),
                ],
            },
            {
                "email": SECOND,
                "status": "ok",
                "poll_source": "cloud_api",
                "fetched_at": recent_poll,
                "next_poll_at": distant_next_poll,
                "models": [
                    self._pool_model("gemini", percentage=80, weekly_percentage=53, weekly_reset_iso=future_weekly, weekly_reset="4д · кэш", weekly_cached=True),
                ],
            },
        ])

        fresh_first = {
            "email": FIRST,
            "status": "ok",
            "poll_source": "local_ipc",
            "models": [
                self._pool_model("gemini", percentage=100, weekly_percentage=53, weekly_reset_iso=future_weekly, weekly_reset="4д"),
            ],
        }
        with patch.object(check_quota, "fetch_account_quota", return_value=fresh_first) as fetch:
            view = check_quota.get_all_quotas_data(poll_mode="background")

        self.assertEqual([arg.args[0]["email"] for arg in fetch.call_args_list], [FIRST])
        by_key = {row["email"].lower(): row for row in view}
        self.assertEqual(by_key[SECOND.lower()]["models"][0]["weekly_percentage"], 53)

    def test_early_reset_preserves_newer_local_ipc_weekly_and_accepts_rounded_100_fraction(self):
        now = datetime.now(timezone.utc)
        old_weekly = (now + timedelta(days=2)).isoformat()
        fresh_weekly = (now + timedelta(days=6, hours=20)).isoformat()
        full_weekly = (now + timedelta(days=6, hours=23)).isoformat()
        fourth = "fourth@example.com"

        previous = [
            {
                "email": FIRST,
                "status": "ok",
                "poll_source": "cloud_api",
                "fetched_at": (now - timedelta(hours=3)).isoformat(),
                "models": [
                    self._pool_model("gemini", percentage=5, weekly_percentage=5, has_5h=False, weekly_reset_iso=old_weekly, weekly_reset="2д"),
                ],
            },
            {
                "email": SECOND,
                "status": "ok",
                "poll_source": "local_ipc",
                "fetched_at": (now - timedelta(minutes=10)).isoformat(),
                "models": [
                    self._pool_model("gemini", percentage=6, weekly_percentage=82, weekly_reset_iso=fresh_weekly, weekly_reset="6д 20ч"),
                ],
            },
            {
                "email": THIRD,
                "status": "ok",
                "poll_source": "cloud_api",
                "fetched_at": (now - timedelta(hours=4)).isoformat(),
                "models": [
                    self._pool_model("gemini", percentage=0, weekly_percentage=0, has_5h=False, weekly_reset_iso=old_weekly, weekly_reset="2д"),
                ],
            },
            {
                "email": fourth,
                "status": "ok",
                "poll_source": "cloud_api",
                "fetched_at": (now - timedelta(hours=3)).isoformat(),
                "models": [
                    self._pool_model("gemini", percentage=100, weekly_percentage=100, weekly_reset_iso=full_weekly, weekly_reset="6д 23ч"),
                ],
            },
        ]

        third_model = self._pool_model("gemini", percentage=100, has_weekly=False)
        third_model["fraction"] = 0.99857694

        results = [
            {
                "email": FIRST,
                "status": "ok",
                "poll_source": "local_ipc",
                "models": [
                    self._pool_model("gemini", percentage=100, weekly_percentage=100, weekly_reset_iso=full_weekly, weekly_reset="6д 23ч"),
                ],
            },
            {
                "email": SECOND,
                "status": "ok",
                "poll_source": "cloud_api",
                "models": [
                    self._pool_model("gemini", percentage=6, has_weekly=False),
                ],
            },
            {
                "email": THIRD,
                "status": "ok",
                "poll_source": "cloud_api",
                "models": [third_model],
            },
            {
                "email": fourth,
                "status": "ok",
                "poll_source": "cloud_api",
                "models": [
                    self._pool_model("gemini", percentage=100, has_weekly=False),
                ],
            },
        ]

        merged = check_quota.merge_quota_results(results, previous)
        by_key = {row["email"].lower(): row for row in merged}

        # SECOND already had newer local_ipc 7d after FIRST went stale -> preserved even at 5h=6%.
        second_gemini = by_key[SECOND.lower()]["models"][0]
        self.assertTrue(second_gemini["has_weekly"])
        self.assertEqual(second_gemini["weekly_percentage"], 82)
        self.assertEqual(second_gemini["weekly_reset_iso"], fresh_weekly)
        self.assertTrue(second_gemini["weekly_cached"])

        # THIRD rounded 0.99857694 -> 100% -> matches early reset -> 100% (готов).
        third_gemini = by_key[THIRD.lower()]["models"][0]
        self.assertTrue(third_gemini["has_weekly"])
        self.assertEqual(third_gemini["weekly_percentage"], 100)
        self.assertEqual(third_gemini["weekly_reset"], "готов")

        # fourth already had weekly_percentage == 100 with live weekly_reset_iso -> preserved.
        fourth_gemini = by_key[fourth]["models"][0]
        self.assertTrue(fourth_gemini["has_weekly"])
        self.assertEqual(fourth_gemini["weekly_percentage"], 100)
        self.assertEqual(fourth_gemini["weekly_reset_iso"], full_weekly)
        self.assertTrue(fourth_gemini["weekly_cached"])

    def test_active_local_ipc_miss_sets_short_retry_and_clears_on_recovery(self):
        self.active.return_value = FIRST
        self.ide_running.return_value = False
        now = datetime.now(timezone.utc)
        claude_only = {
            "groups": [{
                "displayName": "Claude and GPT models",
                "buckets": [{"displayName": "Five Hour Limit Remaining", "remainingFraction": 1.0}],
            }],
        }
        gemini_models = {
            "models": {
                "gemini-2.5-pro": {
                    "quotaInfo": {
                        "remainingFraction": 1.0,
                        "resetTime": (now + timedelta(hours=5)).isoformat(),
                    }
                }
            }
        }
        accounts = check_quota.load_accounts()
        first_acc = next(row for row in accounts if row["email"] == FIRST)

        with patch.object(check_quota, "query_local_quota_summary", return_value=None), \
             patch.object(check_quota, "refresh_access_token", return_value=("tok-1", None, None, 3600)), \
             patch.object(check_quota, "query_quota_summary", return_value=claude_only), \
             patch.object(check_quota, "query_quota", return_value=gemini_models):
            missed = check_quota._poll_account(first_acc)

        self.assertEqual(missed["poll_source"], "cloud_api")
        self.assertTrue(missed["local_ipc_missed"])
        fetched_dt = datetime.fromisoformat(missed["fetched_at"])
        next_dt = datetime.fromisoformat(missed["next_poll_at"])
        self.assertEqual((next_dt - fetched_dt).total_seconds(), check_quota.LOCAL_IPC_RETRY_TTL_SEC)

        # Even if background sees ide_running=False later, active account becomes due after 60s.
        stale_miss = dict(
            missed,
            fetched_at=(now - timedelta(minutes=6)).isoformat(),
            next_poll_at=(now - timedelta(minutes=5)).isoformat(),
        )
        second_fresh = dict(
            quota(SECOND),
            poll_source="cloud_api",
            fetched_at=(now - timedelta(minutes=10)).isoformat(),
            next_poll_at=(now + timedelta(minutes=45)).isoformat(),
        )
        check_quota.save_quota_cache([stale_miss, second_fresh])

        recovered = dict(quota(FIRST), poll_source="local_ipc")
        self.ide_running.return_value = True
        with patch.object(check_quota, "fetch_account_quota", return_value=recovered) as fetch:
            view = check_quota.get_all_quotas_data(poll_mode="background")

        self.assertEqual([arg.args[0]["email"] for arg in fetch.call_args_list], [FIRST])
        first_view = next(row for row in view if row["email"] == FIRST)
        self.assertEqual(first_view["poll_source"], "local_ipc")
        self.assertNotIn("local_ipc_missed", first_view)

    def test_jio_rolling_99_to_100_without_5h_does_not_trigger_global_reset(self):
        self.active.return_value = FIRST
        self.ide_running.return_value = False
        now = datetime.now(timezone.utc)
        old_weekly = (now + timedelta(days=5)).isoformat()
        rolled_weekly = (now + timedelta(days=7)).isoformat()
        recent = (now - timedelta(minutes=10)).isoformat()
        future_poll = (now + timedelta(minutes=45)).isoformat()
        overdue_poll = (now - timedelta(minutes=5)).isoformat()

        accounts = check_quota.load_accounts()
        accounts.append({"email": THIRD})
        check_quota.save_accounts(accounts)

        check_quota.save_quota_cache([
            {
                "email": FIRST,
                "status": "ok",
                "poll_source": "cloud_api",
                "fetched_at": recent,
                "next_poll_at": future_poll,
                "models": [self._pool_model("gemini", percentage=50, weekly_percentage=58, weekly_reset_iso=old_weekly, weekly_reset="5д · кэш", weekly_cached=True)],
            },
            {
                "email": SECOND,
                "status": "ok",
                "poll_source": "cloud_api",
                "fetched_at": (now - timedelta(hours=2)).isoformat(),
                "next_poll_at": overdue_poll,
                "models": [self._pool_model("gemini", percentage=100, weekly_percentage=99, weekly_reset_iso=old_weekly, weekly_reset="5д")],
            },
            {
                "email": THIRD,
                "status": "ok",
                "poll_source": "cloud_api",
                "fetched_at": recent,
                "next_poll_at": future_poll,
                "models": [self._pool_model("gemini", percentage=100, weekly_percentage=26, weekly_reset_iso=old_weekly, weekly_reset="5д · кэш", weekly_cached=True)],
            },
        ])

        responses = {
            FIRST.lower(): {
                "email": FIRST,
                "status": "ok",
                "poll_source": "cloud_api",
                "models": [self._pool_model("gemini", percentage=50, has_weekly=False)],
            },
            SECOND.lower(): {
                "email": SECOND,
                "status": "ok",
                "poll_source": "cloud_api",
                "models": [self._pool_model("gemini", percentage=100, weekly_percentage=100, has_5h=False, has_weekly=True, weekly_reset_iso=rolled_weekly, weekly_reset="6д 23ч")],
            },
            THIRD.lower(): {
                "email": THIRD,
                "status": "ok",
                "poll_source": "cloud_api",
                "models": [self._pool_model("gemini", percentage=100, has_weekly=False)],
            },
        }
        with patch.object(check_quota, "fetch_account_quota", side_effect=lambda acc, **_: responses[acc["email"].lower()]) as fetch, \
             patch.object(check_quota, "_stagger_manual_poll"):
            view = check_quota.get_all_quotas_data(poll_mode="manual")

        self.assertEqual({arg.args[0]["email"].lower() for arg in fetch.call_args_list}, {FIRST.lower(), SECOND.lower(), THIRD.lower()})
        by_key = {row["email"].lower(): row for row in view}
        self.assertEqual(by_key[FIRST.lower()]["models"][0]["weekly_percentage"], 58)
        self.assertEqual(by_key[THIRD.lower()]["models"][0]["weekly_percentage"], 26)

    def test_early_reset_vetoed_when_active_local_ipc_still_below_100_weekly(self):
        self.active.return_value = FIRST
        self.ide_running.return_value = True
        now = datetime.now(timezone.utc)
        old_weekly = (now + timedelta(days=5)).isoformat()
        rolled_weekly = (now + timedelta(days=7)).isoformat()
        recent = (now - timedelta(minutes=10)).isoformat()
        future_poll = (now + timedelta(minutes=45)).isoformat()
        overdue_poll = (now - timedelta(minutes=5)).isoformat()

        accounts = check_quota.load_accounts()
        accounts.append({"email": THIRD})
        check_quota.save_accounts(accounts)

        check_quota.save_quota_cache([
            {
                "email": FIRST,
                "status": "ok",
                "poll_source": "local_ipc",
                "fetched_at": recent,
                "next_poll_at": future_poll,
                "models": [self._pool_model("gemini", percentage=50, weekly_percentage=59, weekly_reset_iso=old_weekly, weekly_reset="5д")],
            },
            {
                "email": SECOND,
                "status": "ok",
                "poll_source": "cloud_api",
                "fetched_at": (now - timedelta(hours=2)).isoformat(),
                "next_poll_at": overdue_poll,
                "models": [self._pool_model("gemini", percentage=70, weekly_percentage=70, weekly_reset_iso=old_weekly, weekly_reset="5д")],
            },
            {
                "email": THIRD,
                "status": "ok",
                "poll_source": "cloud_api",
                "fetched_at": recent,
                "next_poll_at": future_poll,
                "models": [self._pool_model("gemini", percentage=100, weekly_percentage=44, weekly_reset_iso=old_weekly, weekly_reset="5д · кэш", weekly_cached=True)],
            },
        ])

        responses = {
            FIRST.lower(): {
                "email": FIRST,
                "status": "ok",
                "poll_source": "local_ipc",
                "models": [self._pool_model("gemini", percentage=47, weekly_percentage=58, weekly_reset_iso=old_weekly, weekly_reset="5д")],
            },
            SECOND.lower(): {
                "email": SECOND,
                "status": "ok",
                "poll_source": "cloud_api",
                "models": [self._pool_model("gemini", percentage=100, weekly_percentage=100, has_5h=True, has_weekly=True, weekly_reset_iso=rolled_weekly, weekly_reset="6д 23ч")],
            },
            THIRD.lower(): {
                "email": THIRD,
                "status": "ok",
                "poll_source": "cloud_api",
                "models": [self._pool_model("gemini", percentage=100, has_weekly=False)],
            },
        }
        with patch.object(check_quota, "fetch_account_quota", side_effect=lambda acc, **_: responses[acc["email"].lower()]) as fetch, \
             patch.object(check_quota, "_stagger_manual_poll"):
            view = check_quota.get_all_quotas_data(poll_mode="manual")

        # FIRST is actively at 58% weekly, so it vetoes SECOND's single-account 100% jump; THIRD keeps 44% weekly.
        self.assertEqual({arg.args[0]["email"].lower() for arg in fetch.call_args_list}, {FIRST.lower(), SECOND.lower(), THIRD.lower()})
        by_key = {row["email"].lower(): row for row in view}
        self.assertEqual(by_key[FIRST.lower()]["models"][0]["weekly_percentage"], 58)
        self.assertEqual(by_key[THIRD.lower()]["models"][0]["weekly_percentage"], 44)

    def test_register_unified_token_preserves_legacy_fields_and_captures_from_keychain(self):
        self.config.write_text(json.dumps([
            {
                "email": FIRST,
                "refresh_token": "legacy-rt-1",
                "note": "Pro",
                "show_in_swiftbar": False,
                "archived": True,
            }
        ]))
        mock_creds = {
            "unified": True,
            "id_token_email": FIRST.upper(),
            "token": {"refresh_token": "unified-rt-1"},
        }
        with patch.object(check_quota.sys, "platform", "darwin"), \
             patch.object(check_quota.account_switcher, "KeychainManager") as km_cls:
            km_cls.return_value.get_credentials.return_value = mock_creds
            captured = check_quota.capture_active_unified_token_from_keychain()

        self.assertTrue(captured)
        km_cls.return_value.get_credentials.assert_called_once_with(account="antigravity-unified")
        saved = check_quota.load_accounts()
        self.assertEqual(len(saved), 1)
        row = saved[0]
        self.assertEqual(row["refresh_token"], "legacy-rt-1")
        self.assertEqual(row["unified_refresh_token"], "unified-rt-1")
        self.assertEqual(row["note"], "Pro")
        self.assertIs(row["show_in_swiftbar"], False)
        self.assertIs(row["archived"], True)
        self.assertIn("unified_updated_at", row)

    def test_local_ipc_partial_claude_only_preserves_cached_gemini_in_swiftbar(self):
        self.active.return_value = FIRST
        self.ide_running.return_value = True
        now = datetime.now(timezone.utc)
        future_5h = (now + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        future_7d = (now + timedelta(days=4)).isoformat().replace("+00:00", "Z")
        cached_gemini = self._pool_model("gemini", percentage=57, weekly_percentage=89, weekly_reset="4д", weekly_reset_iso=future_7d)
        cached_gemini.update(reset="2ч", reset_iso=future_5h)
        cached_first = {
            "email": FIRST,
            "status": "ok",
            "poll_source": "local_ipc",
            "fetched_at": (now - timedelta(minutes=5)).isoformat(),
            "models": [
                cached_gemini,
                self._pool_model("claude", percentage=100, weekly_percentage=100),
            ],
        }
        check_quota.save_quota_cache([cached_first, quota(SECOND, 79)])
        claude_only_ls = [{
            "displayName": "Claude and GPT models",
            "buckets": [
                {"bucketId": "3p-5h", "displayName": "Five Hour Limit Remaining", "remainingFraction": 0.9},
                {"bucketId": "3p-weekly", "displayName": "Weekly Limit Remaining", "remainingFraction": 0.9},
            ],
        }]

        with patch.object(check_quota, "query_local_quota_summary", return_value=claude_only_ls):
            self.assertFalse(check_quota.snapshot_active_account_cache())
            rows = check_quota.get_all_quotas_data(poll_mode="background")

        first_row = next(r for r in rows if r["email"] == FIRST)
        self.assertEqual(first_row["status"], "ok")
        self.assertTrue(first_row.get("cached_fallback"))
        self.assertEqual([m["pool_id"] for m in first_row["models"]], ["gemini", "claude"])
        self.assertEqual(first_row["models"][0]["percentage"], 57)
        self.assertEqual(first_row["models"][0]["weekly_percentage"], 89)
        self.assertEqual(first_row["models"][1]["percentage"], 90)

    def test_background_auto_captures_unified_token_only_when_missing(self):
        self.active.return_value = FIRST
        self.ide_running.return_value = True
        with patch.object(check_quota, "fetch_account_quota", return_value=quota(FIRST)), \
             patch.object(check_quota, "capture_active_unified_token_from_keychain", return_value=True) as capture:
            check_quota.get_all_quotas_data(poll_mode="background")
        capture.assert_called_once()

        accounts = check_quota.load_accounts()
        accounts[0]["unified_refresh_token"] = "already-present"
        check_quota.save_accounts(accounts)
        with patch.object(check_quota, "fetch_account_quota", return_value=quota(FIRST)), \
             patch.object(check_quota, "capture_active_unified_token_from_keychain") as capture2:
            check_quota.get_all_quotas_data(poll_mode="background")
        capture2.assert_not_called()

    def test_swiftbar_includes_cloud_refresh_action_and_format_switch_quota_warning(self):
        output = self.plugin_output()
        self.assertIn("☁️ Обновить все (облако)", output)
        self.assertIn("--refresh-cloud", output)

        with patch.object(check_quota, "get_all_quotas_data", return_value=[]) as poll, \
             patch.object(check_quota, "generate_static_dashboard") as gen_dash, \
             patch.object(sys, "argv", ["check_quota.py", "--refresh-cloud"]):
            check_quota.main()
        poll.assert_called_once_with(force_refresh=True, poll_mode="manual")
        gen_dash.assert_called_once()

        now = datetime.now(timezone.utc)
        future_5h = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        future_7d = (now + timedelta(days=2)).isoformat().replace("+00:00", "Z")
        past_5h = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        m_low = self._pool_model("gemini", percentage=74, weekly_percentage=3, weekly_reset="2д", weekly_reset_iso=future_7d)
        m_low.update(reset="1ч", reset_iso=future_5h)
        m_expired = self._pool_model("gemini", percentage=0, weekly_percentage=80, weekly_reset="2д", weekly_reset_iso=future_7d)
        m_expired.update(reset="1ч", reset_iso=past_5h)
        check_quota.save_quota_cache([
            {
                "email": SECOND,
                "status": "ok",
                "models": [m_low],
            },
            {
                "email": THIRD,
                "status": "ok",
                "models": [m_expired],
            },
        ])
        warn_low = check_quota.format_switch_quota_warning(SECOND)
        self.assertIn("⚠️ Низкий остаток Gemini", warn_low)
        self.assertIn("7дн 3%", warn_low)
        # Expired 5h window recalculates to 100% -> no false warning
        self.assertEqual(check_quota.format_switch_quota_warning(THIRD), "")


if __name__ == "__main__":
    unittest.main()
