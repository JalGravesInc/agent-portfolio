import os
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import app, require_api_key


class AgentApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)

    def test_health_is_available_without_api_key(self) -> None:
        response = self.client.get("/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    @patch.dict(os.environ, {"AGENT_API_KEY": "test-key"})
    @patch("app.main.run_agent", return_value="Task completed")
    def test_invoke_returns_agent_response(self, run_agent: Mock) -> None:
        response = self.client.post(
            "/v1/invoke",
            headers={"X-API-Key": "test-key"},
            json={"message": "Open the page"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"response": "Task completed"})
        run_agent.assert_called_once_with("Open the page")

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
