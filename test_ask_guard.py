"""Tests for the /ask guard (app/ask_guard.py). No network, no real keys.

    python3 test_ask_guard.py
"""
import importlib
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
os.environ["MIMO_API_KEY"] = "dummy-mimo"


class FakeGitHubResponse:
    def __init__(self, status, payload):
        self.status_code = status
        self._p = payload

    def json(self):
        return self._p


class FakeGitHub:
    owner = "Keywebco"
    status = 200

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *e):
        return False

    async def get(self, url, headers=None):
        assert url.startswith("https://api.github.com/installation/repositories")
        return FakeGitHubResponse(FakeGitHub.status, {"repositories": [{"owner": {"login": FakeGitHub.owner}}]})


class AskGuardTests(unittest.TestCase):
    def setUp(self):
        for k in ("GATEKEEPER_ASK_KEY", "ASK_IP_LIMIT"):
            os.environ.pop(k, None)
        os.environ["ASK_IP_LIMIT"] = "3"
        os.environ["ASK_ANON_DAILY_CAP"] = "200"
        import app.ask_guard as g
        importlib.reload(g)
        import app.main as main
        importlib.reload(main)
        self.g, self.main = g, main

        async def fake_llm(*a, **k):
            return "ok"
        main.llm_query = fake_llm
        main.search_vault = lambda q, max_results=5: []
        g.httpx.AsyncClient = FakeGitHub
        FakeGitHub.owner, FakeGitHub.status = "Keywebco", 200
        from fastapi.testclient import TestClient
        self.client = TestClient(main.app)

    def get(self, headers=None):
        return self.client.get("/ask", params={"q": "hi"}, headers=headers or {})

    def test_anonymous_limited_per_ip(self):
        for _ in range(3):
            self.assertEqual(self.get({"cf-connecting-ip": "1.1.1.1"}).status_code, 200)
        r = self.get({"cf-connecting-ip": "1.1.1.1"})
        self.assertEqual(r.status_code, 429)
        self.assertIn("retry-after", r.headers)
        # another address has its own allowance; a forged X-Forwarded-For does not help
        self.assertEqual(self.get({"cf-connecting-ip": "2.2.2.2"}).status_code, 200)
        self.assertEqual(self.get({"cf-connecting-ip": "1.1.1.1", "x-forwarded-for": "9.9.9.9"}).status_code, 429)

    def test_post_is_guarded_too(self):
        for _ in range(3):
            self.assertEqual(self.client.post("/ask", json={"q": "x", "raw": True}, headers={"cf-connecting-ip": "3.3.3.3"}).status_code, 200)
        self.assertEqual(self.client.post("/ask", json={"q": "x", "raw": True}, headers={"cf-connecting-ip": "3.3.3.3"}).status_code, 429)

    def test_origin_allowlist(self):
        ok = self.get({"origin": "https://next-xus.net", "cf-connecting-ip": "4.4.4.4"})
        self.assertEqual(ok.status_code, 200)
        for bad in ("https://evil.example", "https://next-xus.net.evil.example", "http://next-xus.net", "https://nextxus.online", "null"):
            self.assertEqual(self.get({"origin": bad, "cf-connecting-ip": "5.5.5.5"}).status_code, 403, bad)
        self.assertEqual(self.get({"referer": "https://www.next-xus.org/page", "cf-connecting-ip": "6.6.6.6"}).status_code, 200)
        self.assertEqual(self.get({"referer": "https://evil.example/x", "cf-connecting-ip": "6.6.6.6"}).status_code, 403)

    def test_key_skips_ip_limit_and_wrong_key_does_not(self):
        os.environ["GATEKEEPER_ASK_KEY"] = "s3cret-test-value"
        h = {"cf-connecting-ip": "7.7.7.7", "x-gatekeeper-key": "s3cret-test-value"}
        for _ in range(10):
            self.assertEqual(self.get(h).status_code, 200)
        bad = {"cf-connecting-ip": "8.8.8.8", "x-gatekeeper-key": "wrong"}
        for _ in range(3):
            self.get(bad)
        self.assertEqual(self.get(bad).status_code, 429)
        # a keyed call is never refused for its Origin header
        self.assertEqual(self.get({**h, "origin": "https://evil.example"}).status_code, 200)

    def test_no_key_configured_means_empty_header_is_not_a_key(self):
        h = {"cf-connecting-ip": "9.9.9.1", "x-gatekeeper-key": ""}
        for _ in range(3):
            self.get(h)
        self.assertEqual(self.get(h).status_code, 429)

    def test_actions_token(self):
        h = {"cf-connecting-ip": "9.9.9.2", "x-github-actions-token": "ghs_fake"}
        for _ in range(8):
            self.assertEqual(self.get(h).status_code, 200)
        FakeGitHub.owner = "someone-else"
        h2 = {"cf-connecting-ip": "9.9.9.3", "x-github-actions-token": "ghs_other"}
        for _ in range(3):
            self.get(h2)
        self.assertEqual(self.get(h2).status_code, 429)
        FakeGitHub.status = 401
        h3 = {"cf-connecting-ip": "9.9.9.4", "x-github-actions-token": "ghs_bad"}
        for _ in range(3):
            self.get(h3)
        self.assertEqual(self.get(h3).status_code, 429)

    def test_global_daily_cap(self):
        self.g.ANON_DAILY_CAP = 2
        self.assertEqual(self.get({"cf-connecting-ip": "10.0.0.1"}).status_code, 200)
        self.assertEqual(self.get({"cf-connecting-ip": "10.0.0.2"}).status_code, 200)
        self.assertEqual(self.get({"cf-connecting-ip": "10.0.0.3"}).status_code, 429)

    def test_status_open_and_shows_no_key(self):
        os.environ["GATEKEEPER_ASK_KEY"] = "s3cret-test-value"
        r = self.client.get("/status")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("s3cret-test-value", r.text)
        self.assertTrue(r.json()["ask_protection"]["key_configured"])
        self.assertEqual(self.client.get("/health").status_code, 200)


if __name__ == "__main__":
    unittest.main()
