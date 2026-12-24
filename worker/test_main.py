"""Unit checks for worker auth, Stripe price placeholders, and shutdown helpers."""

import json
import os
import sys
import threading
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


if __name__ == "__main__":
    unittest.main()
