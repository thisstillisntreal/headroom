"""Usage Loops collector: parsers, fail-closed writes, cookie ingest.

No network. No secrets. A missing used_percent must never become 0.
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "usage-loops"))

import collect as loops  # noqa: E402


class PercentTest(unittest.TestCase):
    def test_copies_provider_percent(self):
        self.assertEqual(loops.as_percent(58.648811), 59)
        self.assertEqual(loops.as_percent(0), 0)
        self.assertEqual(loops.as_percent("12.4"), 12)
        self.assertEqual(loops.as_percent("100%"), 100)

    def test_never_invents(self):
        self.assertIsNone(loops.as_percent(None))
        self.assertIsNone(loops.as_percent(""))
        self.assertIsNone(loops.as_percent(True))
        self.assertIsNone(loops.as_percent(-1))
        self.assertIsNone(loops.as_percent(140))
        self.assertIsNone(loops.as_percent("n/a"))


class ClaudeParseTest(unittest.TestCase):
    def test_limits_array_session_weekly_fable(self):
        payload = {
            "limits": [
                {"kind": "session", "utilization": 0, "resets_at": None,
                 "is_active": True, "severity": "normal"},
                {"kind": "weekly_all", "utilization": 12.4,
                 "resets_at": "2026-09-06T05:00:00.371942+00:00",
                 "is_active": False},
                {"kind": "weekly_scoped",
                 "scope": {"model": {"display_name": "Fable"}},
                 "utilization": 3, "resets_at": None},
            ]
        }
        rows = loops.parse_claude_usage(payload)
        self.assertEqual([r["id"] for r in rows],
                         ["session", "weekly_all", "weekly_fable"])
        self.assertEqual(rows[0]["clock"], "5-hour")
        self.assertEqual(rows[1]["clock"], "weekly")
        self.assertEqual(rows[1]["used_percent"], 12)
        self.assertIn("5-hour", rows[0]["label"])
        self.assertIn("Weekly", rows[1]["label"])
        self.assertIn("Fable", rows[2]["label"])

    def test_five_hour_object_shape(self):
        rows = loops.parse_claude_usage({
            "five_hour": {"utilization": 17.0, "resets_at": "2026-02-08T18:59:59Z"},
            "seven_day": {"utilization": 11.0, "resets_at": "2026-02-14T16:59:59Z"},
        })
        self.assertEqual(rows[0]["used_percent"], 17)
        self.assertEqual(rows[1]["used_percent"], 11)

    def test_missing_percent_raises(self):
        with self.assertRaises(loops.CollectError):
            loops.parse_claude_usage({"limits": [{"kind": "session"}]})


class ChatGPTParseTest(unittest.TestCase):
    def test_wham_windows(self):
        payload = {
            "rate_limit": {
                "primary_window": {
                    "used_percent": 0,
                    "limit_window_seconds": 18000,
                    "reset_at": 1788152634,
                },
                "secondary_window": {
                    "used_percent": 8.2,
                    "limit_window_seconds": 604800,
                    "reset_after_seconds": 3600,
                },
            }
        }
        rows = loops.parse_chatgpt_usage(payload)
        self.assertEqual(rows[0]["id"], "5h")
        self.assertEqual(rows[0]["clock"], "5-hour")
        self.assertEqual(rows[0]["used_percent"], 0)
        self.assertEqual(rows[1]["id"], "weekly")
        self.assertEqual(rows[1]["used_percent"], 8)
        self.assertIn("5-hour", rows[0]["label"])
        self.assertIn("Weekly", rows[1]["label"])

    def test_merge_does_not_blend_percents(self):
        wham = loops.parse_chatgpt_usage({
            "rate_limit": {
                "primary_window": {"used_percent": 10},
                "secondary_window": {"used_percent": 20},
            }
        })
        codex = loops.parse_chatgpt_usage({
            "rate_limit": {
                "primary_window": {"used_percent": 99},
                "secondary_window": {"used_percent": 99},
            }
        })
        merged = loops.merge_chatgpt_limits(wham, codex)
        self.assertEqual(merged[0]["used_percent"], 10)
        self.assertEqual(merged[1]["used_percent"], 20)

    def test_missing_raises(self):
        with self.assertRaises(loops.CollectError):
            loops.parse_chatgpt_usage({"rate_limit": {}})


class GrokParseTest(unittest.TestCase):
    def test_weekly_pool_and_split(self):
        payload = {
            "config": {
                "currentPeriod": {
                    "type": "USAGE_PERIOD_TYPE_WEEKLY",
                    "end": "2026-08-31T23:15:00+00:00",
                },
                "creditUsagePercent": 100.0,
                "productUsage": [
                    {"product": "GrokBuild", "usagePercent": 72},
                    {"product": "GrokImagine", "usagePercent": 26},
                    {"product": "GrokChat", "usagePercent": 1},
                    {"product": "GrokAutomations", "usagePercent": 1},
                ],
            }
        }
        rows, sub = loops.parse_grok_credits(payload)
        self.assertEqual(rows[0]["id"], "weekly")
        self.assertEqual(rows[0]["clock"], "weekly")
        self.assertEqual(rows[0]["used_percent"], 100)
        self.assertEqual(rows[0]["severity"], "critical")
        self.assertEqual([r["id"] for r in rows[1:]],
                         ["build", "imagine", "chat", "automations"])
        self.assertEqual(rows[1]["used_percent"], 72)
        self.assertIn("week", rows[1]["label"].lower())
        self.assertEqual(sub["plan_name"], "SuperGrok Heavy")

    def test_refuses_monthly_units_without_credits_percent(self):
        """hub-pulse / old CLI monthly shape must not become a weekly %."""
        with self.assertRaises(loops.CollectError):
            loops.parse_grok_credits({
                "config": {
                    "monthlyLimit": {"val": 150000},
                    "used": {"val": 33750},
                    "billingPeriodEnd": "2026-09-18T15:17:43Z",
                }
            })

    def test_billing_end_is_subscription_not_weekly_reset(self):
        rows, sub = loops.parse_grok_credits({
            "config": {
                "creditUsagePercent": 100.0,
                "currentPeriod": {
                    "type": "USAGE_PERIOD_TYPE_WEEKLY",
                    "end": "2026-08-31T23:15:00+00:00",
                },
                "billingPeriodEnd": "2026-09-18T15:17:43Z",
            }
        })
        self.assertTrue(rows[0]["resets_at"].startswith("2026-08-31T23:15:00"))
        self.assertTrue(sub["next_renewal_at"].startswith("2026-09-18T15:17:43"))
        self.assertNotEqual(rows[0]["resets_at"][:16], sub["next_renewal_at"][:16])

    def test_billing_end_alone_does_not_become_weekly_reset(self):
        rows, sub = loops.parse_grok_credits({
            "config": {
                "creditUsagePercent": 40,
                "billingPeriodEnd": "2026-09-18T15:17:43Z",
            }
        })
        self.assertIsNone(rows[0]["resets_at"])
        self.assertTrue(sub["next_renewal_at"].startswith("2026-09-18"))

    def test_product_enum_names(self):
        rows, _ = loops.parse_grok_credits({
            "config": {
                "creditUsagePercent": 42.5,
                "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY",
                                  "end": "2026-09-07T00:00:00Z"},
                "productUsage": [
                    {"product": "PRODUCT_GROK_BUILD", "usagePercent": 61.2},
                ],
            }
        })
        self.assertEqual(rows[1]["id"], "build")
        self.assertEqual(rows[1]["used_percent"], 61)


class CursorParseTest(unittest.TestCase):
    def test_period_auto_and_api(self):
        rows, extra = loops.parse_cursor_period_usage({
            "billingCycleEnd": "2026-09-13T14:47:45+00:00",
            "planUsage": {
                "autoPercentUsed": 2.2,
                "apiPercentUsed": 0.8,
            },
        })
        self.assertEqual(rows[0]["id"], "cursor_models")
        self.assertEqual(rows[0]["clock"], "monthly")
        self.assertEqual(rows[0]["used_percent"], 2)
        self.assertEqual(rows[1]["id"], "other_models")
        self.assertEqual(rows[1]["used_percent"], 1)
        self.assertEqual(rows[1]["clock"], "monthly")
        self.assertTrue(extra["next_renewal_at"].startswith("2026-09-13"))

    def test_sand_rounds_like_the_dashboard(self):
        row = loops.parse_cursor_sand({
            "usagePercent": 58.648811,
            "resetsAt": "2026-09-03T15:22:41.319Z",
            "hasNonZeroIncludedLimit": True,
        })
        self.assertEqual(row["id"], "grok_bot_weekly")
        self.assertEqual(row["clock"], "weekly")
        self.assertEqual(row["used_percent"], 59)
        self.assertIn("weekly", row["label"].lower())

    def test_sand_omitted_without_allowance(self):
        self.assertIsNone(loops.parse_cursor_sand({
            "hasNonZeroIncludedLimit": False,
            "usagePercent": 10,
        }))

    def test_sand_missing_percent_is_none_not_zero(self):
        self.assertIsNone(loops.parse_cursor_sand({"resetsAt": "2026-09-03T00:00:00Z"}))

    def test_plan_info_ultra(self):
        sub = loops.parse_cursor_plan_info({
            "planInfo": {
                "planName": "Ultra",
                "price": "$200/mo",
                "billingCycleEnd": "1771077734000",
            }
        })
        self.assertEqual(sub["plan_name"], "Ultra")
        self.assertEqual(sub["cost_monthly_usd"], 200)

    def _cursor_store(self):
        store = loops.CookieStore()
        store.add("WorkosCursorSessionToken", "user::jwt", "cursor.com")
        return store

    def test_collect_cursor_includes_sand_weekly(self):
        def fake_http(url, store, **_kwargs):
            if "get-plan-info" in url or "GetPlanInfo" in url:
                return {"planInfo": {"planName": "Ultra"}}
            if "get-current-period-usage" in url or "GetCurrentPeriodUsage" in url:
                return {
                    "billingCycleEnd": "2026-09-13T14:47:45+00:00",
                    "planUsage": {"autoPercentUsed": 2.2, "apiPercentUsed": 0.8},
                }
            if "get-sand-usage-status" in url or "GetSandUsageStatus" in url:
                return {
                    "usagePercent": 58.648811,
                    "resetsAt": "2026-09-03T15:22:41.319Z",
                    "hasNonZeroIncludedLimit": True,
                }
            raise loops.CollectError("unexpected " + url)

        with mock.patch.object(loops, "http_json", side_effect=fake_http):
            snap = loops.collect_cursor(self._cursor_store(), "server3 cron")
        ids = [row["id"] for row in snap["limits"]]
        self.assertEqual(ids, ["cursor_models", "other_models", "grok_bot_weekly"])
        self.assertEqual(snap["limits"][2]["used_percent"], 59)
        self.assertEqual(snap["limits"][2]["clock"], "weekly")
        self.assertEqual(snap["machine"], "server3 cron")

    def test_collect_cursor_sand_http_failure_is_fail_closed(self):
        def fake_http(url, store, **_kwargs):
            if "get-plan-info" in url or "GetPlanInfo" in url:
                return {"planInfo": {"planName": "Ultra"}}
            if "get-current-period-usage" in url or "GetCurrentPeriodUsage" in url:
                return {
                    "billingCycleEnd": "2026-09-13T14:47:45+00:00",
                    "planUsage": {"autoPercentUsed": 2, "apiPercentUsed": 1},
                }
            if "sand" in url.lower() or "Sand" in url:
                raise loops.CollectError("HTTP 401")
            raise loops.CollectError("unexpected " + url)

        with mock.patch.object(loops, "http_json", side_effect=fake_http):
            with self.assertRaises(loops.CollectError) as ctx:
                loops.collect_cursor(self._cursor_store(), "server3 cron")
        self.assertIn("Grok Bot weekly", str(ctx.exception))

    def test_collect_cursor_sand_no_allowance_ok(self):
        def fake_http(url, store, **_kwargs):
            if "get-plan-info" in url or "GetPlanInfo" in url:
                return {"planInfo": {"planName": "Ultra"}}
            if "get-current-period-usage" in url or "GetCurrentPeriodUsage" in url:
                return {
                    "billingCycleEnd": "2026-09-13T14:47:45+00:00",
                    "planUsage": {"autoPercentUsed": 2, "apiPercentUsed": 1},
                }
            if "sand" in url.lower() or "Sand" in url:
                return {"hasNonZeroIncludedLimit": False, "usagePercent": 10}
            raise loops.CollectError("unexpected " + url)

        with mock.patch.object(loops, "http_json", side_effect=fake_http):
            snap = loops.collect_cursor(self._cursor_store(), "server3 cron")
        self.assertEqual(
            [row["id"] for row in snap["limits"]],
            ["cursor_models", "other_models"],
        )


class FailClosedWriteTest(unittest.TestCase):
    def test_failed_provider_leaves_previous_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            secrets = os.path.join(tmp, "secrets")
            out = os.path.join(tmp, "out")
            os.makedirs(secrets)
            os.makedirs(out)
            previous = {
                "provider": "claude",
                "plan": "Max 5x",
                "machine": "box Chrome",
                "fetched_at": "2026-08-30T00:00:00+00:00",
                "limits": [{"id": "session", "used_percent": 7}],
            }
            path = os.path.join(out, "usage-claude.json")
            with open(path, "w") as handle:
                json.dump(previous, handle)
            # empty secrets → collect fails
            rc = loops.main(["--secrets", secrets, "--out", out, "--provider", "claude"])
            self.assertEqual(rc, 1)
            with open(path) as handle:
                kept = json.load(handle)
            self.assertEqual(kept["fetched_at"], previous["fetched_at"])
            self.assertEqual(kept["limits"][0]["used_percent"], 7)

    def test_atomic_write_replaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "usage-claude.json")
            loops.atomic_write_json(path, {"ok": True})
            with open(path) as handle:
                self.assertTrue(json.load(handle)["ok"])
            leftovers = [name for name in os.listdir(tmp) if name.startswith(".usage-")]
            self.assertEqual(leftovers, [])


class CookieIngestTest(unittest.TestCase):
    def test_cookie_editor_list(self):
        store = loops.CookieStore()
        loops.ingest_blob(store, [
            {"name": "sessionKey", "value": "sk-ant-sid-test",
             "domain": ".claude.ai"},
            {"name": "lastActiveOrg", "value": "org-1", "domain": "claude.ai"},
        ], "claude.ai")
        self.assertIn("sessionKey", store.names_for("claude.ai"))
        self.assertEqual(store.get("lastActiveOrg", "claude.ai"), "org-1")

    def test_netscape_jar(self):
        store = loops.CookieStore()
        loops.ingest_blob(store, (
            "# Netscape HTTP Cookie File\n"
            ".chatgpt.com\tTRUE\t/\tTRUE\t0\t"
            "__Secure-next-auth.session-token\tabc.def\n"
        ))
        self.assertTrue(store.header_for("chatgpt.com"))

    def test_sharded_session_token_joined(self):
        store = loops.CookieStore()
        store.add("__Secure-next-auth.session-token.0", "AAA", "chatgpt.com")
        store.add("__Secure-next-auth.session-token.1", "BBB", "chatgpt.com")
        header = store.header_for("chatgpt.com")
        self.assertIn("__Secure-next-auth.session-token=AAABBB", header)

    def test_unified_cookies_json(self):
        stores = {name: loops.CookieStore() for name in loops.PROVIDERS}
        blob = {
            "claude.ai": {"sessionKey": "sk-ant-sid-x"},
            "cursor.com": {"WorkosCursorSessionToken": "user::jwt"},
            "grok": {"sso": "sso-value", "token": "oidc-jwt"},
        }
        for provider in stores:
            loops.ingest_blob(stores[provider], blob, provider=provider)
        self.assertTrue(stores["claude"].get("sessionKey", "claude.ai"))
        self.assertTrue(stores["cursor"].get("WorkosCursorSessionToken", "cursor.com"))
        self.assertEqual(stores["grok"].tokens.get("token"), "oidc-jwt")
        self.assertIsNone(stores["claude"].tokens.get("token"))
        self.assertIsNone(stores["cursor"].tokens.get("token"))
        self.assertFalse(stores["claude"].get("sso", "grok.com"))
        self.assertIsNone(loops.bearer_for_host(stores["grok"], "claude.ai"))
        self.assertEqual(loops.bearer_for_host(stores["grok"], "grok.com"), "oidc-jwt")

    def test_load_secrets_from_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "cookies.json"), "w") as handle:
                json.dump({
                    "claude.ai": [
                        {"name": "sessionKey", "value": "sk", "domain": ".claude.ai"}
                    ]
                }, handle)
            stores = loops.load_secrets(tmp)
            self.assertIn("sessionKey", stores["claude"].names_for("claude.ai"))
            self.assertNotIn("sessionKey", stores["grok"].names_for("claude.ai"))
            self.assertFalse(stores["chatgpt"].tokens)

    def test_unified_file_does_not_leak_grok_token_to_other_stores(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "cookies.json"), "w") as handle:
                json.dump({
                    "claude.ai": [
                        {"name": "sessionKey", "value": "sk", "domain": ".claude.ai"}
                    ],
                    "grok": {"sso": "sso-value", "token": "oidc-jwt-must-not-leak"},
                    "chatgpt.com": [
                        {"name": "__Secure-next-auth.session-token",
                         "value": "cg", "domain": ".chatgpt.com"}
                    ],
                    "cursor.com": [
                        {"name": "WorkosCursorSessionToken",
                         "value": "user::jwt", "domain": ".cursor.com"}
                    ],
                }, handle)
            stores = loops.load_secrets(tmp)
            self.assertEqual(stores["grok"].tokens.get("token"), "oidc-jwt-must-not-leak")
            self.assertIsNone(stores["claude"].tokens.get("token"))
            self.assertIsNone(stores["chatgpt"].tokens.get("token"))
            self.assertIsNone(stores["cursor"].tokens.get("token"))
            self.assertIsNone(loops.bearer_for_host(stores["claude"], "claude.ai"))
            self.assertIsNone(loops.bearer_for_host(stores["cursor"], "cursor.com"))
            self.assertEqual(
                loops.bearer_for_host(stores["grok"], "cli-chat-proxy.grok.com"),
                "oidc-jwt-must-not-leak",
            )


class SnapshotContractTest(unittest.TestCase):
    def test_machine_and_clock_fields(self):
        snap = loops.snapshot(
            "claude", "Max 5x",
            [loops.limit_row(
                id="session", label="Session (5-hour window)",
                clock="5-hour", used_percent=0, resets_at=None,
                active_now=True,
            )],
            machine="server3 cron",
        )
        self.assertEqual(snap["machine"], "server3 cron")
        self.assertEqual(snap["limits"][0]["clock"], "5-hour")
        datetime.fromisoformat(snap["fetched_at"].replace("Z", "+00:00"))

    def test_empty_limits_refused(self):
        with self.assertRaises(loops.CollectError):
            loops.snapshot("claude", "Max 5x", [])

    def test_limit_row_without_percent_is_none(self):
        self.assertIsNone(loops.limit_row(
            id="session", label="x", clock="5-hour", used_percent=None
        ))


class PageContractTest(unittest.TestCase):
    def test_copied_page_has_clock_badges_and_tight_stale(self):
        path = os.path.join(ROOT, "usage-loops", "index.html")
        with open(path, encoding="utf-8") as handle:
            html = handle.read()
        self.assertIn('id:"cursor"', html.replace(" ", ""))
        self.assertIn("clock", html)
        self.assertIn("5-hour", html)
        self.assertIn("weekly", html)
        self.assertIn("monthly", html)
        self.assertIn("% left", html)
        self.assertIn("STALE_MS = 45 * 60 * 1000", html)
        self.assertNotIn("6*3600*1000", html)
        self.assertIn("--paper", html)
        self.assertIn("Cursor Ultra", html)
        self.assertIn("% left", html)
        self.assertIn("hub-pulse", html.lower())
        # Hub-pulse must be skipped, never rendered as SuperGrok.
        self.assertIn('lim.kind === "pulse"', html)
        self.assertIn("continue", html)


class DryRunTest(unittest.TestCase):
    def test_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            secrets = os.path.join(tmp, "secrets")
            out = os.path.join(tmp, "out")
            os.makedirs(secrets)
            os.makedirs(out)
            with open(os.path.join(secrets, "claude.json"), "w") as handle:
                json.dump({"sessionKey": "sk-ant-sid-x"}, handle)
            rc = loops.main([
                "--secrets", secrets, "--out", out, "--dry-run",
                "--provider", "claude",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(os.listdir(out), [])


class SecretsPathGuardTest(unittest.TestCase):
    def test_refuses_secrets_under_www(self):
        with tempfile.TemporaryDirectory() as tmp:
            secrets = os.path.join(tmp, "var", "www", "secrets")
            out = os.path.join(tmp, "out")
            os.makedirs(secrets)
            os.makedirs(out)
            rc = loops.main(["--secrets", secrets, "--out", out, "--dry-run"])
            self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
