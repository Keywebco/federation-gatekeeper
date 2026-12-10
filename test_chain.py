"""Gatekeeper three-provider chain — smoke tests.

No real keys, no real network: httpx is faked. Run with:
    python3 test_chain.py
from the repo root (or anywhere with the app package importable).
"""
import asyncio
import importlib
import os
import sys
import unittest
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))

CHAIN_KEYS = ["MIMO_API_KEY", "DEEPSEEK_API_KEY", "GEMINI_API_KEY", "DEEPAI_API_KEY", "GEMINI_MODELS"]
DUMMY = {k: "dummy-" + k.lower() for k in ["MIMO_API_KEY", "DEEPSEEK_API_KEY", "GEMINI_API_KEY"]}


class FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"{self.status_code} error",
                request=httpx.Request("POST", "http://test.invalid"),
                response=self,
            )

    def json(self):
        return self._payload


class FakeClient:
    """Stands in for httpx.AsyncClient. handler decides the reply per URL."""
    handler = None
    calls = []

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None, data=None):
        FakeClient.calls.append({"url": url, "headers": headers, "json": json, "data": data})
        return await FakeClient.handler(url, headers, json, data)


def load_main(env):
    """(Re)import app.main with exactly `env` as the chain-key environment."""
    for k in CHAIN_KEYS:
        os.environ.pop(k, None)
    os.environ.update(env)
    import app.main as main
    importlib.reload(main)
    return main


class ChainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app.main as main
        cls._real_client = main.httpx.AsyncClient
        main.httpx.AsyncClient = FakeClient

    @classmethod
    def tearDownClass(cls):
        import app.main as main
        main.httpx.AsyncClient = cls._real_client

    def setUp(self):
        FakeClient.calls = []
        FakeClient.handler = None

    def test_provider_table_order_and_models(self):
        main = load_main(DUMMY)
        names = [p["name"] for p in main.PROVIDERS]
        self.assertEqual(names, ["mimo", "deepseek", "gemini"])
        models = {p["name"]: p["model"] for p in main.PROVIDERS}
        self.assertEqual(models, {
            "mimo": "mimo-v2.6-flash",
            "deepseek": "deepseek-chat",
            "gemini": "gemini-3.8-flash",
        })
        kinds = {p["name"]: p["kind"] for p in main.PROVIDERS}
        self.assertTrue(all(kinds[n] == "openai" for n in names))
        gem = [p for p in main.PROVIDERS if p["name"] == "gemini"][0]
        self.assertEqual(gem["models"], ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite"])
        # chain order is the configured order when all keys are set
        self.assertEqual([p["name"] for p in main.build_providers()], names)

    def test_no_emergent_host_anywhere(self):
        main = load_main(DUMMY)
        src = Path(main.__file__).read_text()
        self.assertNotIn("emergentagent.com", src.lower())
        for p in main.PROVIDERS:
            self.assertNotIn("emergent", (p["base"] + p["path"]).lower())
        # no Emergent env names are read
        self.assertNotIn('os.getenv("API_KEY"', src)
        self.assertNotIn('os.getenv("API_BASE"', src)

    def test_no_keys_configured(self):
        main = load_main({})
        self.assertEqual(main.build_providers(), [])
        answer = asyncio.run(main.llm_query("hello"))
        self.assertEqual(answer, "(LLM not configured)")
        self.assertEqual(FakeClient.calls, [])

    def test_chain_falls_through_to_deepseek(self):
        main = load_main(DUMMY)

        async def handler(url, headers, json, data):
            if "xiaomimimo" in url:
                return FakeResponse(401, {"error": "bad key"})
            if "deepseek" in url:
                return FakeResponse(200, {"choices": [{"message": {"content": "deepseek answered"}}]})
            return FakeResponse(500, {})

        FakeClient.handler = handler
        answer = asyncio.run(main.llm_query("what is in the vault?"))
        self.assertEqual(answer, "deepseek answered")
        self.assertEqual(main.LAST_PROVIDER, "deepseek")
        tried = [c["url"] for c in FakeClient.calls]
        self.assertTrue(any("xiaomimimo" in u for u in tried))
        self.assertTrue(any("deepseek" in u for u in tried))
        self.assertFalse(any("generativelanguage" in u for u in tried))
        # the deepseek call carried a Bearer key and the model name
        ds = [c for c in FakeClient.calls if "deepseek" in c["url"]][0]
        self.assertTrue(ds["headers"]["Authorization"].startswith("Bearer dummy-"))
        self.assertEqual(ds["json"]["model"], "deepseek-chat")

    def test_deepai_is_gone(self):
        # A leftover DEEPAI_API_KEY must not add a provider or call deepai.org.
        main = load_main({**DUMMY, "DEEPAI_API_KEY": "dummy-deepai_api_key"})
        self.assertNotIn("deepai", [p["name"] for p in main.PROVIDERS])
        src = Path(main.__file__).read_text().lower()
        self.assertNotIn("deepai.org/api", src.replace("(api.deepai.org/api/text-generator)", ""))
        self.assertNotIn("_call_deepai", src)
        self.assertNotIn('getenv("deepai_api_key"', src)
        from fastapi.testclient import TestClient
        with TestClient(main.app) as c:
            self.assertEqual(c.post("/ask", json={"q": "x", "provider": "deepai"}).status_code, 400)

    def test_all_providers_down_reports_failure(self):
        main = load_main(DUMMY)

        async def handler(url, headers, json, data):
            return FakeResponse(500, {"error": "down"})

        FakeClient.handler = handler
        answer = asyncio.run(main.llm_query("hello"))
        self.assertTrue(answer.startswith("(LLM query failed:"))
        # mimo 1, deepseek 1, gemini tries all four model names
        self.assertEqual(len(FakeClient.calls), 6)
        self.assertIn("gemini HTTP 500", answer)

    def test_leftover_xai_key_is_ignored(self):
        # A leftover XAI_API_KEY must not add a Grok leg or call api.x.ai.
        main = load_main({**DUMMY, "XAI_API_KEY": "dummy-xai_api_key"})
        names = [p["name"] for p in main.PROVIDERS]
        self.assertEqual(names, ["mimo", "deepseek", "gemini"])
        self.assertNotIn("grok", names)
        src = Path(main.__file__).read_text()
        self.assertNotIn("api.x.ai", src)
        self.assertNotIn('os.getenv("XAI_API_KEY"', src)

        async def handler(url, headers, json, data):
            if "xiaomimimo" in url:
                return FakeResponse(200, {"choices": [{"message": {"content": "mimo answered"}}]})
            return FakeResponse(500, {})

        FakeClient.handler = handler
        answer = asyncio.run(main.llm_query("hello"))
        self.assertEqual(answer, "mimo answered")
        self.assertFalse(any("x.ai" in c["url"] for c in FakeClient.calls))

    def test_pinned_provider_has_no_fallback(self):
        # Advisor loop: provider="gemini" must call only Gemini, never MiMo.
        main = load_main(DUMMY)

        async def handler(url, headers, json, data):
            if "generativelanguage" in url:
                return FakeResponse(200, {"choices": [{"message": {"content": "gemini review"}}]})
            return FakeResponse(200, {"choices": [{"message": {"content": "wrong provider"}}]})

        FakeClient.handler = handler
        answer = asyncio.run(main.llm_query("review this", only="gemini", system="advisor", max_tokens=1500))
        self.assertEqual(answer, "gemini review")
        self.assertEqual(len(FakeClient.calls), 1)
        self.assertEqual(FakeClient.calls[0]["json"]["max_tokens"], 1500)
        self.assertEqual(FakeClient.calls[0]["json"]["messages"][0]["content"], "advisor")

    def test_pinned_provider_down_does_not_fall_back(self):
        main = load_main(DUMMY)

        async def handler(url, headers, json, data):
            if "deepseek" in url:
                return FakeResponse(500, {})
            return FakeResponse(200, {"choices": [{"message": {"content": "wrong provider"}}]})

        FakeClient.handler = handler
        answer = asyncio.run(main.llm_query("review this", only="deepseek"))
        self.assertTrue(answer.startswith("(LLM query failed:"))
        self.assertEqual(len(FakeClient.calls), 1)

    def test_pinned_provider_without_key(self):
        main = load_main({"MIMO_API_KEY": "dummy-mimo_api_key"})
        answer = asyncio.run(main.llm_query("x", only="gemini"))
        self.assertEqual(answer, "(LLM provider not configured: gemini)")
        self.assertEqual(FakeClient.calls, [])

    def test_post_ask_raw_pinned(self):
        from fastapi.testclient import TestClient
        main = load_main(DUMMY)

        async def handler(url, headers, json, data):
            if "deepseek" in url:
                return FakeResponse(200, {"choices": [{"message": {"content": "AGREE"}}]})
            return FakeResponse(500, {})

        FakeClient.handler = handler
        with TestClient(main.app) as c:
            r = c.post("/ask", json={"q": "diff", "provider": "deepseek", "raw": True, "system": "s"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["answer"], "AGREE")
            self.assertEqual(r.json()["provider"], "deepseek")
            self.assertEqual(r.json()["sources"], [])
            self.assertEqual(c.post("/ask", json={"q": "x", "provider": "grok"}).status_code, 400)
            self.assertEqual(c.post("/ask", json={"q": ""}).status_code, 400)

    def test_gemini_retired_model_moves_to_next_name(self):
        main = load_main({"GEMINI_API_KEY": "dummy-gemini_api_key"})
        seen = []

        async def handler(url, headers, json, data):
            seen.append(json["model"])
            if json["model"] == "gemini-3.8-flash":
                return FakeResponse(404, {"error": "model not found"})
            return FakeResponse(200, {"choices": [{"message": {"content": "gemini ok"}}]})

        FakeClient.handler = handler
        answer = asyncio.run(main.llm_query("hi", only="gemini"))
        self.assertEqual(answer, "gemini ok")
        self.assertEqual(seen, ["gemini-3.8-flash", "gemini-3.5-flash-lite"])

    def test_400_retries_without_temperature(self):
        main = load_main({"GEMINI_API_KEY": "dummy-gemini_api_key"})
        seen = []

        async def handler(url, headers, json, data):
            seen.append("temperature" in json)
            if "temperature" in json:
                return FakeResponse(400, {"error": "temperature not supported"})
            return FakeResponse(200, {"choices": [{"message": {"content": "no temp ok"}}]})

        FakeClient.handler = handler
        self.assertEqual(asyncio.run(main.llm_query("hi", only="gemini")), "no temp ok")
        self.assertEqual(seen, [True, False])

    def test_status_reports_chain_names_only(self):
        main = load_main({"MIMO_API_KEY": "dummy-mimo_api_key", "GEMINI_API_KEY": "dummy-gemini_api_key"})
        # /status is a plain async function returning a dict
        result = asyncio.run(main.status())
        self.assertEqual(result["llm"]["providers"], ["mimo", "gemini"])
        self.assertTrue(result["llm"]["configured"])
        self.assertNotIn("dummy-", str(result))


    def test_gemini_429_falls_through_to_flash_lite(self):
        main = load_main({"GEMINI_API_KEY": "dummy-gemini_api_key"})
        seen = []

        async def handler(url, headers, json, data):
            seen.append(json["model"])
            if json["model"] in ("gemini-3.8-flash", "gemini-3.5-flash-lite"):
                return FakeResponse(429, {"error": "quota"})
            return FakeResponse(200, {"choices": [{"message": {"content": "lite ok"}}]})

        FakeClient.handler = handler
        self.assertEqual(asyncio.run(main.llm_query("hi", only="gemini")), "lite ok")
        self.assertEqual(seen, ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])
        self.assertEqual(main.PROVIDER_STATE["gemini"]["last_model"], "gemini-3.1-flash-lite")

    def test_gemini_503_and_empty_reply_fall_through(self):
        main = load_main({"GEMINI_API_KEY": "dummy-gemini_api_key"})
        seen = []

        async def handler(url, headers, json, data):
            seen.append(json["model"])
            if json["model"] == "gemini-3.8-flash":
                return FakeResponse(503, {})
            if json["model"] == "gemini-3.5-flash-lite":
                return FakeResponse(200, {"choices": [{"message": {"content": "  "}}]})
            return FakeResponse(200, {"choices": [{"message": {"content": "third ok"}}]})

        FakeClient.handler = handler
        self.assertEqual(asyncio.run(main.llm_query("hi", only="gemini")), "third ok")
        self.assertEqual(seen, ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])

    def test_gemini_auth_error_does_not_fall_through(self):
        main = load_main({"GEMINI_API_KEY": "dummy-gemini_api_key"})

        async def handler(url, headers, json, data):
            return FakeResponse(403, {})

        FakeClient.handler = handler
        answer = asyncio.run(main.llm_query("hi", only="gemini"))
        self.assertEqual(len(FakeClient.calls), 1)
        self.assertIn("gemini HTTP 403", answer)

    def test_single_model_provider_429_is_raised_not_retried(self):
        main = load_main({"DEEPSEEK_API_KEY": "dummy-deepseek_api_key"})

        async def handler(url, headers, json, data):
            return FakeResponse(429, {})

        FakeClient.handler = handler
        answer = asyncio.run(main.llm_query("hi", only="deepseek"))
        self.assertEqual(len(FakeClient.calls), 1)
        self.assertIn("deepseek HTTP 429", answer)

    def test_error_text_is_never_empty_and_names_status(self):
        main = load_main({"DEEPSEEK_API_KEY": "dummy-deepseek_api_key"})

        async def handler(url, headers, json, data):
            return FakeResponse(402, {})

        FakeClient.handler = handler
        answer = asyncio.run(main.llm_query("hi", only="deepseek"))
        self.assertEqual(answer, "(LLM query failed: deepseek HTTP 402)")
        err = main.PROVIDER_STATE["deepseek"]["last_error"]
        self.assertEqual(err["status"], 402)
        self.assertEqual(err["model"], "deepseek-chat")

    def test_timeout_error_reports_class_name(self):
        main = load_main({"MIMO_API_KEY": "dummy-mimo_api_key"})

        async def handler(url, headers, json, data):
            raise httpx.ReadTimeout("")

        FakeClient.handler = handler
        answer = asyncio.run(main.llm_query("hi", only="mimo"))
        self.assertEqual(answer, "(LLM query failed: mimo ReadTimeout)")
        self.assertIsNone(main.PROVIDER_STATE["mimo"]["last_error"]["status"])

    def test_status_shows_provider_state_without_secrets(self):
        main = load_main({"DEEPSEEK_API_KEY": "dummy-deepseek_api_key"})

        async def handler(url, headers, json, data):
            return FakeResponse(402, {})

        FakeClient.handler = handler
        asyncio.run(main.llm_query("hi", only="deepseek"))
        result = asyncio.run(main.status())
        self.assertEqual(result["llm"]["provider_state"]["deepseek"]["last_error"]["status"], 402)
        self.assertNotIn("dummy-", str(result))
        self.assertNotIn("://", str(result["llm"]["provider_state"]))

    def test_post_ask_reports_model(self):
        from fastapi.testclient import TestClient
        main = load_main({"GEMINI_API_KEY": "dummy-gemini_api_key"})

        async def handler(url, headers, json, data):
            if json["model"] == "gemini-3.8-flash":
                return FakeResponse(429, {})
            return FakeResponse(200, {"choices": [{"message": {"content": "PASS"}}]})

        FakeClient.handler = handler
        with TestClient(main.app) as c:
            r = c.post("/ask", json={"q": "x", "provider": "gemini", "raw": True})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["provider"], "gemini")
            self.assertEqual(r.json()["model"], "gemini-3.5-flash-lite")

    def test_mimo_thinking_is_disabled_and_dropped_on_400(self):
        main = load_main({"MIMO_API_KEY": "dummy-mimo_api_key"})

        async def handler(url, headers, json, data):
            if "thinking" in json:
                return FakeResponse(400, {})
            return FakeResponse(200, {"choices": [{"message": {"content": "ok"}}]})

        FakeClient.handler = handler
        FakeClient.calls = []
        self.assertEqual(asyncio.run(main.llm_query("x", only="mimo")), "ok")
        self.assertEqual(FakeClient.calls[0]["json"]["thinking"], {"type": "disabled"})
        self.assertNotIn("thinking", FakeClient.calls[-1]["json"])
        self.assertNotIn("thinking", str(main.PROVIDERS[1:]))

    def test_mimo_thinking_can_be_re_enabled(self):
        os.environ["MIMO_THINKING"] = "enabled"
        try:
            main = load_main({"MIMO_API_KEY": "dummy-mimo_api_key"})
        finally:
            os.environ.pop("MIMO_THINKING", None)
        self.assertEqual(main.PROVIDERS[0]["extra"], {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
