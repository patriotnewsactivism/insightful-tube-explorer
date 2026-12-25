"""Unit checks for worker auth, Stripe price placeholders, and shutdown helpers."""

import json
import os
import sys
import threading
import time
import unittest
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest.mock import patch

os.environ.setdefault("SUPABASE_URL", "http://127.0.0.1:9")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "test-service-role")

sys.path.insert(0, os.path.dirname(__file__))
import main  # noqa: E402


class StripePriceTests(unittest.TestCase):
    def test_empty_and_placeholder_values_use_default(self):
        default = "price_1UkpNsLqbDDXxFmBShLfUKuL"
        for value in ("", "   ", "price_...", "price_xxx", "changeme"):
            with self.subTest(value=value):
                with patch.dict(os.environ, {"STRIPE_PRICE_MONTHLY": value}, clear=False):
                    self.assertEqual(main.resolve_stripe_price("STRIPE_PRICE_MONTHLY", default), default)

    def test_real_price_id_is_kept(self):
        real = "price_1RealPriceIdValue"
        with patch.dict(os.environ, {"STRIPE_PRICE_MONTHLY": real}, clear=False):
            self.assertEqual(main.resolve_stripe_price("STRIPE_PRICE_MONTHLY", "price_default"), real)


class AuthHelperTests(unittest.TestCase):
    def test_bearer_token_strips_prefix(self):
        self.assertEqual(main.bearer_token("Bearer abc.def"), "abc.def")
        self.assertEqual(main.bearer_token("abc.def"), "abc.def")
        self.assertEqual(main.bearer_token(""), "")

    def test_missing_or_service_role_token_is_rejected(self):
        self.assertIsNone(main.authenticate_user(""))
        self.assertIsNone(main.authenticate_user("Bearer "))
        self.assertIsNone(main.authenticate_user(f"Bearer {main.SUPABASE_SERVICE_ROLE}"))


class AnalysisLookupAuthTests(unittest.TestCase):
    def test_lookup_requires_user_id(self):
        self.assertEqual(main.handle_analysis_lookup("abc", None)["error"], "unauthorized")
        self.assertEqual(main.handle_analysis_lookup("", "user-1")["error"], "id required")

    def test_lookup_forbids_other_users(self):
        with patch.object(main, "sb_get", return_value=[{"id": "abc", "user_id": "owner"}]):
            result = main.handle_analysis_lookup("abc", "someone-else")
        self.assertEqual(result["error"], "forbidden")


class ShutdownJobTests(unittest.TestCase):
    def setUp(self):
        main._shutdown.clear()
        with main._jobs_lock:
            main._inflight_jobs.clear()

    def tearDown(self):
        main._shutdown.clear()
        with main._jobs_lock:
            main._inflight_jobs.clear()

    def test_tracked_job_runs_and_drains(self):
        done = threading.Event()

        def _job():
            done.set()

        self.assertTrue(main.start_tracked_job("pipeline", "analysis-1", _job))
        self.assertTrue(done.wait(2))
        self.assertTrue(main.drain_inflight_jobs(2))

    def test_shutdown_refuses_new_jobs(self):
        main._shutdown.set()
        started = main.start_tracked_job("pipeline", "analysis-2", lambda: None)
        self.assertFalse(started)
        self.assertFalse(main.accepting_jobs())

    def test_interrupted_processing_job_is_reset_to_pending(self):
        blocker = threading.Event()

        def _job():
            blocker.wait(5)

        self.assertTrue(main.start_tracked_job("pipeline", "analysis-3", _job))
        patches = []

        def _fake_get(table, match, select="*"):
            return [{"id": "analysis-3", "status": "processing"}]

        def _fake_patch(table, match, data):
            patches.append((table, match, data))

        with patch.object(main, "sb_get", side_effect=_fake_get), patch.object(main, "sb_patch", side_effect=_fake_patch):
            main.mark_interrupted_jobs()

        blocker.set()
        main.drain_inflight_jobs(2)
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0][2]["status"], "pending")


class AnalysisHttpAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), main.Handler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _get(self, path, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, body

    def test_health_stays_public(self):
        status, body = self._get("/health")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["status"], "ok")

    def test_analysis_without_auth_is_401(self):
        status, body = self._get("/analysis?id=00000000-0000-0000-0000-000000000001")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body)["error"], "unauthorized")

    def test_analysis_with_invalid_token_is_401(self):
        status, body = self._get(
            "/analysis?id=00000000-0000-0000-0000-000000000001",
            headers={"Authorization": "Bearer not-a-real-token"},
        )
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body)["error"], "unauthorized")

    def test_authenticated_owner_can_read_analysis(self):
        fake_user = {"id": "owner-1"}
        fake_report = {"id": "analysis-9", "title": "Owned report"}
        with patch.object(main, "authenticate_user", return_value=fake_user), patch.object(
            main, "handle_analysis_lookup", return_value=fake_report
        ) as lookup:
            status, body = self._get(
                "/analysis?id=analysis-9",
                headers={"Authorization": "Bearer user-token"},
            )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["title"], "Owned report")
        lookup.assert_called_once_with("analysis-9", "owner-1")

    def test_authenticated_non_owner_is_403(self):
        with patch.object(main, "authenticate_user", return_value={"id": "other"}), patch.object(
            main, "handle_analysis_lookup", return_value={"error": "forbidden"}
        ):
            status, body = self._get(
                "/analysis?id=analysis-9",
                headers={"Authorization": "Bearer user-token"},
            )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["error"], "forbidden")


class ExportHandlerTests(unittest.TestCase):
    def _export(self, row, utts=None, user_id=None):
        def fake_get(table, match, select="*"):
            if table == "analyses":
                return [row]
            return utts or []

        with patch.object(main, "sb_get", side_effect=fake_get), patch.object(main, "log_custody"):
            return main.handle_export({"analysis_id": row.get("id", "a")}, user_id=user_id)

    def test_null_title_and_fields_do_not_crash(self):
        row = {
            "id": "a",
            "user_id": "owner",
            "title": None,
            "channel": None,
            "youtube_url": None,
            "created_at": None,
            "summary": None,
            "sentiment": {"overall": "mixed", "key_emotions": [{"label": "concern"}]},
            "polished_transcript": None,
            "expanded_notes": None,
            "raw_transcript": {"speakers_info": ["Speaker 1"]},
        }
        result = self._export(row, utts=[{"text": None, "diarization_label": None, "start_seconds": "1.5"}])
        self.assertIn("UNTITLED VIDEO", result["text"])
        self.assertIn("SUMMARY", result["text"])
        self.assertEqual(result["title"], "export")

    def test_export_includes_upload_date(self):
        row = {
            "id": "a",
            "user_id": "owner",
            "title": "Demonetization update",
            "channel": "News",
            "youtube_url": "https://youtu.be/abcdefghijk",
            "created_at": "2026-12-01T00:00:00Z",
            "published_at": "2026-11-02T00:00:00Z",
            "summary": "Summary",
            "sentiment": {},
            "polished_transcript": "Hello",
            "expanded_notes": "Notes",
            "likely_production_date": "On or shortly before November 2, 2026",
            "raw_transcript": {},
        }
        result = self._export(row)
        self.assertIn("YouTube upload date: 2026-11-02", result["text"])
        self.assertIn("Demonetization update".upper(), result["text"])

    def test_export_forbids_other_users(self):
        row = {"id": "a", "user_id": "owner", "title": "T", "raw_transcript": {}}
        result = self._export(row, user_id="someone-else")
        self.assertEqual(result["error"], "forbidden")

    def test_forensic_export_null_fields_do_not_crash(self):
        row = {
            "id": "a",
            "user_id": "owner",
            "title": None,
            "channel": None,
            "youtube_url": None,
            "captured_at": None,
            "evidence_hash": "abc",
            "preserved_raw_hash": None,
            "preserved_raw_transcript": None,
            "polished_transcript": None,
            "capture_metadata": None,
        }
        with patch.object(main, "sb_get", return_value=[row]), patch.object(
            main, "get_custody_chain", return_value=[{"created_at": None, "action": "exported", "actor": "worker", "details": None}]
        ), patch.object(main, "verify_evidence_hash", return_value={"verified": False}), patch.object(main, "log_custody"):
            result = main.handle_forensic_export({"analysis_id": "a"}, user_id="owner")
        self.assertIn("CERTIFICATE OF DIGITAL EVIDENCE EXTRACTION", result["text"])
        self.assertTrue(result["title"].startswith("Forensic Evidence"))


class ExportHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), main.Handler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _request(self, method, path, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        payload = json.dumps(body).encode() if body is not None else None
        req_headers = dict(headers or {})
        if payload is not None:
            req_headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        headers_out = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, headers_out, data

    def test_options_export_allows_auth_preflight(self):
        status, headers, _ = self._request(
            "OPTIONS",
            "/export",
            headers={
                "Origin": "https://tubescribe.donmatthews.live",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("access-control-allow-origin"), "https://tubescribe.donmatthews.live")
        self.assertIn("Authorization", headers.get("access-control-allow-headers", ""))
        self.assertIn("POST", headers.get("access-control-allow-methods", ""))

    def test_export_without_auth_is_401_with_cors(self):
        status, headers, body = self._request(
            "POST",
            "/export",
            body={"analysis_id": "a"},
            headers={"Origin": "https://tubescribe.donmatthews.live"},
        )
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body)["error"], "unauthorized")
        self.assertEqual(headers.get("access-control-allow-origin"), "https://tubescribe.donmatthews.live")

    def test_authenticated_export_returns_json(self):
        fake_user = {"id": "owner"}
        fake_export = {"text": "EXPORT BODY", "title": "Demo"}
        with patch.object(main, "authenticate_user", return_value=fake_user), patch.object(
            main, "handle_export", return_value=fake_export
        ) as exporter:
            status, headers, body = self._request(
                "POST",
                "/export",
                body={"analysis_id": "analysis-9"},
                headers={
                    "Origin": "https://tubescribe.donmatthews.live",
                    "Authorization": "Bearer user-token",
                },
            )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["text"], "EXPORT BODY")
        self.assertEqual(headers.get("access-control-allow-origin"), "https://tubescribe.donmatthews.live")
        exporter.assert_called_once()
        self.assertEqual(exporter.call_args.kwargs.get("user_id") or exporter.call_args[1].get("user_id"), "owner")

    def test_export_handler_crash_returns_cors_json_500(self):
        with patch.object(main, "authenticate_user", return_value={"id": "owner"}), patch.object(
            main, "handle_export", side_effect=RuntimeError("boom")
        ):
            status, headers, body = self._request(
                "POST",
                "/export",
                body={"analysis_id": "analysis-9"},
                headers={
                    "Origin": "https://tubescribe.donmatthews.live",
                    "Authorization": "Bearer user-token",
                },
            )
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(body)["error"], "internal server error")
        self.assertEqual(headers.get("access-control-allow-origin"), "https://tubescribe.donmatthews.live")


class DateInferenceTests(unittest.TestCase):
    def test_prompt_includes_today_and_upload_date(self):
        prompt = main.build_date_estimation_prompt(
            "research",
            published_at="2026-11-02T12:00:00Z",
            now=datetime(2026, 12, 24, tzinfo=timezone.utc),
        )
        self.assertIn("Today's date is 2026-12-24", prompt)
        self.assertIn("uploaded/published on 2026-11-02", prompt)
        self.assertIn("Do not assume the current year is 2023 or 2024", prompt)

    def test_watch_page_parser_reads_upload_date(self):
        html = '{"uploadDate":"2026-11-02T15:04:05-07:00","shortDescription":"2026 demonetization update","title":"Audit news"}'
        meta = main.parse_youtube_watch_metadata(html)
        self.assertEqual(meta["published_at"], "2026-11-02T15:04:05-07:00")
        self.assertIn("2026 demonetization", meta["description"])

    def test_stale_2024_guess_is_replaced_for_2026_upload(self):
        likely, reasoning = main.reconcile_production_date(
            "February 2024 to April 2024",
            "The model assumed an early-2024 recording window.",
            published_at="2026-11-02",
            now=datetime(2026, 12, 24, tzinfo=timezone.utc),
            title="YouTube 2026 demonetization of First Amendment auditors",
            description="Coverage of YouTube's 2026 policy change",
            transcript="In 2026 YouTube demonetized First Amendment auditor channels.",
        )
        self.assertIn("November 2, 2026", likely)
        self.assertIn("2026-11-02", reasoning)
        self.assertNotIn("February 2024 to April 2024", likely)

    def test_plausible_2026_range_is_kept(self):
        likely, reasoning = main.reconcile_production_date(
            "October 2026 to November 2026",
            "The transcript discusses events from October 2026.",
            published_at="2026-11-02",
            now=datetime(2026, 12, 24, tzinfo=timezone.utc),
            title="YouTube 2026 demonetization",
            transcript="This week in October 2026 the policy changed.",
        )
        self.assertEqual(likely, "October 2026 to November 2026")
        self.assertIn("October 2026", reasoning)

    def test_recording_after_upload_is_rejected(self):
        likely, _reasoning = main.reconcile_production_date(
            "December 20, 2026",
            "Guessed from relative language.",
            published_at="2026-11-02",
            now=datetime(2026, 12, 24, tzinfo=timezone.utc),
            title="Audit news",
            transcript="Hello",
        )
        self.assertIn("November 2, 2026", likely)

    def test_explicit_archival_recording_year_can_stand(self):
        likely, reasoning = main.reconcile_production_date(
            "Recorded in 2019",
            "The speaker says the interview was recorded in 2019.",
            published_at="2026-11-02",
            now=datetime(2026, 12, 24, tzinfo=timezone.utc),
            title="Archival interview",
            transcript="This interview was recorded in 2019 and uploaded later.",
        )
        self.assertEqual(likely, "Recorded in 2019")
        self.assertIn("2019", reasoning)

    def test_generate_insights_reconciles_model_date(self):
        def fake_call(instructions, input_text, max_tokens=2000, _track_model=None):
            if "likely_production_date" in instructions:
                return '{"likely_production_date":"February 2024 to April 2024","reasoning":"cutoff guess"}'
            if "overall" in instructions:
                return '{"overall":"neutral","score":0,"tone":"flat","key_emotions":[]}'
            if "speakers" in instructions:
                return '{"speakers":[]}'
            return "plain text"

        with patch.object(main, "call_openai", side_effect=fake_call):
            insights = main.generate_insights(
                "In 2026 YouTube changed monetization for auditors.",
                "2026 demonetization update",
                "Uploaded after the 2026 policy change",
                published_at="2026-11-02",
                now=datetime(2026, 12, 24, tzinfo=timezone.utc),
            )
        self.assertIn("November 2, 2026", insights["likely_production_date"])
        self.assertNotEqual(insights["likely_production_date"], "February 2024 to April 2024")


class SupadataRateLimitTests(unittest.TestCase):
    def setUp(self):
        self._orig_keys = list(main.SUPADATA_KEYS)
        self._orig_interval = main.SUPADATA_MIN_INTERVAL_SEC
        main.SUPADATA_KEYS = ["key-aaaa", "key-bbbb"]
        main.SUPADATA_MIN_INTERVAL_SEC = 0
        main._supadata_exhausted.clear()
        main._supadata_last_call.clear()

    def tearDown(self):
        main.SUPADATA_KEYS = self._orig_keys
        main.SUPADATA_MIN_INTERVAL_SEC = self._orig_interval
        main._supadata_exhausted.clear()
        main._supadata_last_call.clear()

    def test_http_429_is_rate_limit_not_quota_exhaustion(self):
        self.assertTrue(main._is_supadata_rate_limited(429, {"error": "limit-exceeded"}))
        self.assertFalse(main._is_supadata_quota_exhausted(429, {"error": "limit-exceeded"}))
        self.assertTrue(main._is_supadata_quota_exhausted(402, {"error": "payment required"}))

    def test_concurrent_supadata_curl_calls_are_paced(self):
        main.SUPADATA_MIN_INTERVAL_SEC = 0.12
        call_times = []
        lock = threading.Lock()

        def fake_request(url, key):
            with lock:
                call_times.append(time.time())
            return {"ok": True, "url": url}, 200, None

        errors = []

        def _call():
            try:
                result = main._supadata_curl("https://api.supadata.ai/v1/youtube/transcript?videoId=abcdefghijk")
                if not result or not result.get("ok"):
                    errors.append(result)
            except Exception as exc:
                errors.append(exc)

        with patch.object(main, "_supadata_request", side_effect=fake_request), patch.object(
            main, "_log_supadata_key_status"
        ):
            threads = [threading.Thread(target=_call) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)

        self.assertEqual(errors, [])
        self.assertEqual(len(call_times), 4)
        ordered = sorted(call_times)
        for earlier, later in zip(ordered, ordered[1:]):
            self.assertGreaterEqual(later - earlier, 0.10)

    def test_transient_429_with_remaining_credits_retries_without_hour_lockout(self):
        attempts = {"n": 0}

        def fake_request(url, key):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return {"error": "limit-exceeded", "message": "Too many requests"}, 429, 0
            return {"content": "hello transcript"}, 200, None

        with patch.object(main, "_supadata_request", side_effect=fake_request), patch.object(
            main, "_supadata_check_quota", return_value={"usedCredits": 103, "maxCredits": 225}
        ) as quota, patch.object(main, "_log_supadata_key_status") as telemetry, patch.object(
            main.time, "sleep"
        ):
            result = main._supadata_curl("https://api.supadata.ai/v1/youtube/transcript?videoId=abcdefghijk")

        self.assertEqual(result, {"content": "hello transcript"})
        self.assertEqual(attempts["n"], 2)
        self.assertNotIn("key-aaaa", main._supadata_exhausted)
        quota.assert_not_called()
        telemetry.assert_not_called()

    def test_http_402_parks_key_for_one_hour_and_rotates(self):
        def fake_request(url, key):
            if key == "key-aaaa":
                return {"error": "payment required"}, 402, None
            return {"content": "from second key"}, 200, None

        before = time.time()
        with patch.object(main, "_supadata_request", side_effect=fake_request), patch.object(
            main, "_log_supadata_key_status"
        ) as telemetry:
            result = main._supadata_curl("https://api.supadata.ai/v1/youtube/transcript?videoId=abcdefghijk")

        self.assertEqual(result, {"content": "from second key"})
        parked_until = main._supadata_exhausted.get("key-aaaa")
        self.assertIsNotNone(parked_until)
        self.assertGreaterEqual(parked_until - before, 3500)
        self.assertLessEqual(parked_until - before, 3700)
        self.assertNotIn("key-bbbb", main._supadata_exhausted)
        telemetry.assert_called()
        self.assertTrue(telemetry.call_args.kwargs.get("exhausted") or telemetry.call_args[1].get("exhausted"))

    def test_429_after_retries_with_exhausted_credits_parks_and_rotates(self):
        def fake_request(url, key):
            if key == "key-aaaa":
                return {"error": "limit-exceeded"}, 429, 0
            return {"content": "rotated"}, 200, None

        def fake_quota(key):
            if key == "key-aaaa":
                return {"usedCredits": 225, "maxCredits": 225}
            return {"usedCredits": 10, "maxCredits": 225}

        before = time.time()
        with patch.object(main, "_supadata_request", side_effect=fake_request), patch.object(
            main, "_supadata_check_quota", side_effect=fake_quota
        ), patch.object(main, "_log_supadata_key_status") as telemetry, patch.object(main.time, "sleep"):
            result = main._supadata_curl("https://api.supadata.ai/v1/youtube/transcript?videoId=abcdefghijk")

        self.assertEqual(result, {"content": "rotated"})
        parked_until = main._supadata_exhausted.get("key-aaaa")
        self.assertIsNotNone(parked_until)
        self.assertGreaterEqual(parked_until - before, 3500)
        telemetry.assert_called()

    def test_persistent_429_with_remaining_credits_uses_short_cooldown(self):
        def fake_request(url, key):
            if key == "key-aaaa":
                return {"error": "limit-exceeded"}, 429, 0
            return {"content": "other key"}, 200, None

        before = time.time()
        with patch.object(main, "_supadata_request", side_effect=fake_request), patch.object(
            main, "_supadata_check_quota", return_value={"usedCredits": 103, "maxCredits": 225}
        ), patch.object(main, "_log_supadata_key_status") as telemetry, patch.object(main.time, "sleep"):
            result = main._supadata_curl("https://api.supadata.ai/v1/youtube/transcript?videoId=abcdefghijk")

        self.assertEqual(result, {"content": "other key"})
        parked_until = main._supadata_exhausted.get("key-aaaa")
        self.assertIsNotNone(parked_until)
        remaining = parked_until - before
        self.assertGreaterEqual(remaining, 20)
        self.assertLess(remaining, 120)
        exhausted_calls = [
            call for call in telemetry.call_args_list
            if call.kwargs.get("exhausted") or (len(call.args) > 1 and call.args[1] is True)
        ]
        self.assertEqual(exhausted_calls, [])


class RetryPendingAnalysisTests(unittest.TestCase):
    def test_retried_pipeline_clears_stale_error_message(self):
        patches = []

        def fake_patch(table, match, data):
            patches.append(data)

        record = {
            "id": "retry-1",
            "youtube_url": "https://example.com/not-a-youtube-url",
            "pasted_transcript": "",
            "error_message": "Could not extract transcript.",
        }
        with patch.object(main, "sb_patch", side_effect=fake_patch), patch.object(
            main, "sb_get", return_value=[]
        ), patch.object(main, "fail_analysis") as failed:
            main.run_pipeline(record)

        self.assertEqual(patches[0], {"error_message": None})
        failed.assert_called_once()


if __name__ == "__main__":
    unittest.main()
