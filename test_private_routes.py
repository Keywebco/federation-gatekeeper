"""Private routes need the key; /status, /health and the /ask sample stay open.

Roger, 2026-12-08: "lockdown after sample". Deploy approved 2026-12-14 6:55 PM CT.
"""

import importlib
import os
import unittest

PRIVATE = [
    ("get", "/files", {}),
    ("get", "/file/README.md", {}),
    ("get", "/query", {"q": "x"}),
    ("get", "/query", {}),
    ("post", "/sync", {}),
    ("get", "/api/workflows", {}),
    ("get", "/api/workflows/x/run", {}),
    ("get", "/api/workflows/heartbeat/run", {}),
    ("get", "/api/workflows/x/logs", {}),
    ("get", "/api/logs", {}),
    ("get", "/api/federation", {}),
]


class PrivateRouteTests(unittest.TestCase):
    def load(self, key=None):
        os.environ.pop("GATEKEEPER_ASK_KEY", None)
        if key is not None:
            os.environ["GATEKEEPER_ASK_KEY"] = key
        import app.ask_guard as g
        importlib.reload(g)
        import app.main as main
        importlib.reload(main)

        async def fake_llm(*a, **k):
            return "ok"
        main.llm_query = fake_llm
        main.search_vault = lambda q, max_results=5: []
        main.clone_or_pull = lambda: {"ok": True}
        from fastapi.testclient import TestClient
        return TestClient(main.app)

    def tearDown(self):
        os.environ.pop("GATEKEEPER_ASK_KEY", None)

    def call(self, c, method, path, params, headers=None):
        return getattr(c, method)(path, params=params, headers=headers or {})

    def test_fail_closed_when_key_unset(self):
        c = self.load()
        for method, path, params in PRIVATE:
            self.assertEqual(self.call(c, method, path, params).status_code, 401, path)
            # an empty or made-up key must not open anything when none is configured
            self.assertEqual(self.call(c, method, path, params, {"X-Gatekeeper-Key": ""}).status_code, 401, path)
            self.assertEqual(self.call(c, method, path, params, {"Authorization": "Bearer "}).status_code, 401, path)
            self.assertEqual(self.call(c, method, path, params, {"X-Gatekeeper-Key": "guess"}).status_code, 401, path)

    def test_wrong_key_401_and_actions_token_not_accepted(self):
        c = self.load("s3cret-test-key")
        for method, path, params in PRIVATE:
            for h in ({}, {"X-Gatekeeper-Key": "wrong"}, {"Authorization": "Bearer wrong"},
                      {"X-GitHub-Actions-Token": "ghs_anything"}, {"Origin": "https://next-xus.net"}):
                self.assertEqual(self.call(c, method, path, params, h).status_code, 401, (path, h))

    def test_right_key_passes(self):
        c = self.load("s3cret-test-key")
        for h in ({"X-Gatekeeper-Key": "s3cret-test-key"}, {"Authorization": "Bearer s3cret-test-key"}):
            self.assertNotEqual(c.get("/files", headers=h).status_code, 401)
            self.assertEqual(c.get("/api/workflows", headers=h).status_code, 200)
            self.assertEqual(c.get("/api/workflows/nope/run", headers=h).status_code, 404)

    def test_public_routes_stay_open(self):
        c = self.load()
        self.assertEqual(c.get("/status").status_code, 200)
        self.assertEqual(c.get("/health").status_code, 200)
        self.assertEqual(c.get("/ask", params={"q": "hi"}, headers={"Origin": "https://next-xus.net"}).status_code, 200)
        self.assertEqual(c.get("/ask", params={"q": "hi"}, headers={"Origin": "https://evil.example"}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
