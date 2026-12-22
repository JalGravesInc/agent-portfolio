import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import app, require_api_key, run_agent


class AgentApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)

    def test_health_is_available_without_api_key(self) -> None:
        response = self.client.get("/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    @patch.dict(os.environ, {}, clear=True)
    def test_slack_http_route_is_absent(self) -> None:
        response = self.client.post("/slack/events", json={})

        self.assertEqual(response.status_code, 404)

    @patch.dict(os.environ, {"AGENT_API_KEY": "test-key"})
    @patch(
        "app.main.run_agent",
        new_callable=AsyncMock,
        return_value="Task completed",
    )
    def test_invoke_returns_agent_response(self, run_agent: Mock) -> None:
        with self.assertLogs("app.main", level="INFO") as logs:
            response = self.client.post(
                "/v1/invoke",
                headers={"X-API-Key": "test-key"},
                json={"message": "Open the page"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"response": "Task completed"})
        self.assertTrue(response.headers["X-Request-ID"])
        run_agent.assert_called_once_with("Open the page", response.headers["X-Request-ID"])
        self.assertTrue(any("request completed" in record for record in logs.output))
        self.assertNotIn("Open the page", "\n".join(logs.output))

    @patch.dict(os.environ, {"AGENT_API_KEY": "test-key"})
    @patch(
        "app.main.run_agent",
        new_callable=AsyncMock,
        side_effect=RuntimeError("agent failed"),
    )
    def test_invoke_logs_unhandled_failure(self, run_agent: Mock) -> None:
        client = TestClient(app, raise_server_exceptions=False)

        with self.assertLogs("app.main", level="ERROR") as logs:
            response = client.post(
                "/v1/invoke",
                headers={"X-API-Key": "test-key"},
                json={"message": "Open the page"},
            )

        self.assertEqual(response.status_code, 500)
        self.assertTrue(any("request failed" in record for record in logs.output))
        self.assertTrue(any("RuntimeError" in record for record in logs.output))
        self.assertNotIn("Open the page", "\n".join(logs.output))
        run_agent.assert_called_once()

    @patch.dict(os.environ, {"AGENT_API_KEY": "test-key"})
    def test_invoke_requires_api_key(self) -> None:
        response = self.client.post("/v1/invoke", json={"message": "Do something"})

        self.assertEqual(response.status_code, 401)

    @patch.dict(os.environ, {"AGENT_API_KEY": "test-key"})
    def test_invoke_rejects_non_ascii_api_key(self) -> None:
        with self.assertRaises(HTTPException) as error:
            require_api_key("clé")

        self.assertEqual(error.exception.status_code, 401)

    @patch.dict(os.environ, {}, clear=True)
    def test_invoke_fails_closed_without_configured_api_key(self) -> None:
        response = self.client.post("/v1/invoke", json={"message": "Do something"})

        self.assertEqual(response.status_code, 503)

    @patch.dict(os.environ, {"AWS_REGION": "us-east-1"})
    @patch("bedrock_agentcore.tools.browser_client.browser_session")
    @patch("playwright.async_api.async_playwright")
    @patch("strands.models.BedrockModel")
    @patch("strands_harness.create_harness")
    def test_normal_prompt_does_not_start_browser(
        self,
        create_harness: Mock,
        bedrock_model: Mock,
        async_playwright: Mock,
        browser_session: Mock,
    ) -> None:
        create_harness.return_value.invoke_async = AsyncMock(
            return_value=SimpleNamespace(message={"content": [{"text": "Hello"}]})
        )

        response = asyncio.run(run_agent("Say hello", "test-request"))

        self.assertEqual(response, "Hello")
        create_harness.assert_called_once()
        bedrock_model.assert_called_once()
        self.assertEqual(bedrock_model.call_args.kwargs["max_tokens"], 1024)
        self.assertEqual(
            create_harness.call_args.kwargs["builtin_tools"],
            {"*": False},
        )
        async_playwright.assert_not_called()
        browser_session.assert_not_called()

    @patch.dict(os.environ, {"AWS_REGION": "us-east-1"})
    @patch("bedrock_agentcore.tools.browser_client.browser_session")
    @patch("playwright.async_api.async_playwright")
    @patch("strands.models.BedrockModel")
    @patch("strands_harness.create_harness")
    def test_browser_tool_reuses_and_closes_async_browser_resources(
        self,
        create_harness: Mock,
        bedrock_model: Mock,
        async_playwright: Mock,
        browser_session: Mock,
    ) -> None:
        del bedrock_model
        page = SimpleNamespace(
            goto=AsyncMock(),
            title=AsyncMock(return_value="Example"),
            url="https://example.com",
            locator=Mock(),
        )
        page.locator.return_value.inner_text = AsyncMock(return_value="Example page")
        browser_connection = SimpleNamespace(
            contexts=[SimpleNamespace(pages=[page])],
            close=AsyncMock(),
        )
        playwright = SimpleNamespace(
            chromium=SimpleNamespace(
                connect_over_cdp=AsyncMock(return_value=browser_connection)
            )
        )
        playwright_context = AsyncMock()
        playwright_context.__aenter__.return_value = playwright
        async_playwright.return_value = playwright_context

        browser_client = SimpleNamespace(
            generate_ws_headers=Mock(return_value=("wss://browser", {}))
        )
        browser_session_context = MagicMock()
        browser_session_context.__enter__.return_value = browser_client
        browser_session.return_value = browser_session_context

        async def invoke_with_browser_tools(message: str) -> SimpleNamespace:
            del message
            browser_tool = create_harness.call_args.kwargs["tools"][0]
            async for _ in browser_tool.stream(
                {
                    "toolUseId": "navigate",
                    "input": {
                        "action": "navigate",
                        "url": "https://example.com",
                    },
                },
                {},
            ):
                pass
            async for _ in browser_tool.stream(
                {
                    "toolUseId": "read",
                    "input": {"action": "read"},
                },
                {},
            ):
                pass
            return SimpleNamespace(message={"content": [{"text": "Done"}]})

        create_harness.return_value.invoke_async = AsyncMock(
            side_effect=invoke_with_browser_tools
        )

        response = asyncio.run(run_agent("Read example.com", "test-request"))

        self.assertEqual(response, "Done")
        browser_session.assert_called_once_with("us-east-1")
        browser_session_context.__enter__.assert_called_once()
        browser_session_context.__exit__.assert_called_once()
        async_playwright.assert_called_once()
        playwright.chromium.connect_over_cdp.assert_awaited_once_with(
            "wss://browser",
            headers={},
        )
        page.goto.assert_awaited_once_with(
            "https://example.com",
            wait_until="domcontentloaded",
            timeout=30_000,
        )
        page.locator.assert_called_once_with("body")
        browser_connection.close.assert_awaited_once()

    @patch.dict(os.environ, {"AGENT_API_KEY": "test-key"})
    def test_invoke_rejects_blank_message(self) -> None:
        response = self.client.post(
            "/v1/invoke",
            headers={"X-API-Key": "test-key"},
            json={"message": "  "},
        )

        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
