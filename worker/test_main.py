"""Unit checks for worker auth, Stripe price placeholders, and shutdown helpers."""

import json
import os
import sys
import threading
import unittest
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


if __name__ == "__main__":
    unittest.main()
