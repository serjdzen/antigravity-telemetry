#!/usr/bin/env python3
"""Unit tests for unified Antigravity + Codex quota watchdog."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_quota_watchdog as watchdog  # noqa: E402


def _agy_result(rem_5h: float = 0.95, rem_weekly: float = 0.90) -> dict:
    return {
        "provider": "antigravity",
        "title": "Antigravity",
        "account": "agy@example.com",
        "buckets": [
            {
                "provider": "antigravity",
                "group": "Gemini Models",
                "id": "gemini-5h",
                "name": "Five Hour Limit Remaining",
                "remaining_fraction": rem_5h,
                "remaining_pct": round(rem_5h * 100, 1),
                "reset_time": "2026-11-25T16:00:00Z",
                "time_left": "2 ч 10 мин",
            },
            {
                "provider": "antigravity",
                "group": "Gemini Models",
                "id": "gemini-weekly",
                "name": "Weekly Limit Remaining",
                "remaining_fraction": rem_weekly,
                "remaining_pct": round(rem_weekly * 100, 1),
                "reset_time": "2026-12-01T16:00:00Z",
                "time_left": "5 д 2 ч",
            },
        ],
        "error": None,
        "error_kind": None,
    }


def _codex_result(rem_5h: float = 0.95, rem_weekly: float = 0.90) -> dict:
    return {
        "provider": "codex",
        "title": "Codex",
        "account": "codex@example.com",
        "buckets": [
            {
                "provider": "codex",
                "group": "Codex (plus)",
                "id": "codex-5h",
                "name": "Five Hour Limit Remaining",
                "remaining_fraction": rem_5h,
                "remaining_pct": round(rem_5h * 100, 1),
                "reset_time": "2026-11-25T16:00:00Z",
                "time_left": "1 ч 45 мин",
            },
            {
                "provider": "codex",
                "group": "Codex (plus)",
                "id": "codex-weekly",
                "name": "Weekly Limit Remaining",
                "remaining_fraction": rem_weekly,
                "remaining_pct": round(rem_weekly * 100, 1),
                "reset_time": "2026-12-01T16:00:00Z",
                "time_left": "4 д 10 ч",
            },
        ],
        "error": None,
        "error_kind": None,
    }


class CodexUsageParsingTests(unittest.TestCase):
    def test_normal_and_swapped_windows(self) -> None:
        now = datetime(2026, 11, 25, 12, 0, 0, tzinfo=timezone.utc)
        payload = {
            "plan_type": "plus",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 82.0,
                    "limit_window_seconds": 604800,
                    "reset_at": int(now.timestamp()) + 7200,
                },
                "secondary_window": {
                    "used_percent": 27.0,
                    "limit_window_seconds": 18000,
                    "reset_at": int(now.timestamp()) + 3600,
                },
            },
        }
        buckets = watchdog.parse_codex_usage_payload(payload, now=now)
        self.assertEqual(2, len(buckets))
        self.assertEqual("codex-5h", buckets[0]["id"])
        self.assertEqual(73.0, buckets[0]["remaining_pct"])
        self.assertEqual("codex-weekly", buckets[1]["id"])
        self.assertEqual(18.0, buckets[1]["remaining_pct"])

    def test_weekly_only_in_primary_promoted_to_weekly_slot(self) -> None:
        now = datetime(2026, 11, 25, 12, 0, 0, tzinfo=timezone.utc)
        payload = {
            "plan_type": "pro",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 35.0,
                    "limit_window_seconds": 604800,
                    "reset_at": int(now.timestamp()) + 3600,
                },
                "secondary_window": None,
            },
        }
        buckets = watchdog.parse_codex_usage_payload(payload, now=now)
        self.assertEqual(1, len(buckets))
        self.assertEqual("codex-weekly", buckets[0]["id"])
        self.assertEqual(65.0, buckets[0]["remaining_pct"])


class AlertEvaluationTests(unittest.TestCase):
    def _empty_state(self) -> dict:
        return {
            "antigravity": {"alert_active": False, "critical_alerted": False, "error_alerted": False},
            "codex": {"alert_active": False, "critical_alerted": False, "error_alerted": False},
            "last_check": None,
        }

    def test_only_codex_low_alerts_only_codex(self) -> None:
        msgs, st = watchdog.evaluate_providers(
            [_agy_result(0.95, 0.90), _codex_result(0.15, 0.80)],
            self._empty_state(),
        )
        self.assertEqual(1, len(msgs))
        self.assertIn("Codex", msgs[0])
        self.assertNotIn("Antigravity", msgs[0])
        self.assertTrue(st["codex"]["alert_active"])
        self.assertFalse(st["antigravity"]["alert_active"])

        # Repeated check at same level does not spam
        msgs2, _ = watchdog.evaluate_providers(
            [_agy_result(0.95, 0.90), _codex_result(0.14, 0.80)],
            st,
        )
        self.assertEqual([], msgs2)

    def test_only_antigravity_low_alerts_only_antigravity(self) -> None:
        msgs, st = watchdog.evaluate_providers(
            [_agy_result(0.18, 0.90), _codex_result(0.95, 0.90)],
            self._empty_state(),
        )
        self.assertEqual(1, len(msgs))
        self.assertIn("Antigravity", msgs[0])
        self.assertNotIn("Codex", msgs[0])
        self.assertTrue(st["antigravity"]["alert_active"])
        self.assertFalse(st["codex"]["alert_active"])

    def test_both_low_sends_single_combined_alert(self) -> None:
        msgs, st = watchdog.evaluate_providers(
            [_agy_result(0.12, 0.90), _codex_result(0.04, 0.70)],
            self._empty_state(),
        )
        self.assertEqual(1, len(msgs))
        self.assertIn("Antigravity + Codex", msgs[0])
        self.assertIn("КРИТИЧЕСКИЙ ЛИМИТ", msgs[0])
        self.assertTrue(st["antigravity"]["alert_active"])
        self.assertFalse(st["antigravity"]["critical_alerted"])
        self.assertTrue(st["codex"]["alert_active"])
        self.assertTrue(st["codex"]["critical_alerted"])

    def test_independent_recovery(self) -> None:
        state = {
            "antigravity": {"alert_active": True, "critical_alerted": False, "error_alerted": False},
            "codex": {"alert_active": True, "critical_alerted": True, "error_alerted": False},
            "last_check": None,
        }
        msgs, st = watchdog.evaluate_providers(
            [_agy_result(0.80, 0.90), _codex_result(0.10, 0.70)],
            state,
        )
        self.assertEqual(1, len(msgs))
        self.assertIn("восстановлены (Antigravity)", msgs[0])
        self.assertNotIn("Codex", msgs[0])
        self.assertFalse(st["antigravity"]["alert_active"])
        self.assertTrue(st["codex"]["alert_active"])

    def test_legacy_state_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({"alert_active": True, "critical_alerted": False}), encoding="utf-8")
            loaded = watchdog.load_state(str(path))
            self.assertTrue(loaded["antigravity"]["alert_active"])
            self.assertFalse(loaded["codex"]["alert_active"])


if __name__ == "__main__":
    unittest.main()
