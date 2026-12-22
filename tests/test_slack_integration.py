import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from slack_sdk.socket_mode.request import SocketModeRequest

from app.main import app
from app.slack_integration import (
    RATE_LIMIT_RESPONSE,
    SAFE_FAILURE_RESPONSE,
    DynamoJobStore,
    SlackIntegration,
    SlackJob,
    SlackSettings,
    build_slack_job,
)


class FakeJobStore:
    def __init__(
        self,
        claim_result: tuple[str, str | None] = ("process", None),
        allow_request: bool = True,
    ):
        self.claim_result = claim_result
        self.allow_request = allow_request
        self.saved_replies: list[tuple[str, str]] = []
        self.claimed_replies: list[str] = []
        self.completed: list[str] = []

    def claim(self, event_id: str) -> tuple[str, str | None]:
        return self.claim_result

    def save_reply(self, event_id: str, response: str) -> None:
        self.saved_replies.append((event_id, response))

    def claim_reply(self, event_id: str) -> None:
        self.claimed_replies.append(event_id)

    def complete(self, event_id: str) -> None:
        self.completed.append(event_id)

    def extend_lease(self, _event_id: str) -> None:
        pass

    def allow_user_request(
        self,
        _team_id: str,
        _user_id: str,
        _event_id: str,
        _requests_per_minute: int,
    ) -> bool:
        return self.allow_request


class SlackIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = SlackSettings(
            app_token="xapp-test",
            bot_token="xoxb-test-token",
            team_id="T123",
            queue_url="https://sqs.example/queue",
            jobs_table_name="slack-jobs",
            region="us-east-1",
            allowed_channel_ids=frozenset({"C123"}),
        )

    def test_reply_updates_alias_reserved_response_attribute(self) -> None:
        table = Mock()
        store = DynamoJobStore(table)
        store.save_reply("Ev123", "answer")
        store.complete("Ev123")
        save, complete = table.update_item.call_args_list
        for call in (save, complete):
            self.assertEqual(call.kwargs["ExpressionAttributeNames"]["#response"], "response")
        self.assertIn("#response = :response", save.kwargs["UpdateExpression"])
        self.assertIn("REMOVE #response", complete.kwargs["UpdateExpression"])

    def test_worker_logs_aws_metadata_without_message_contents(self) -> None:
        sqs = Mock()
        sqs.receive_message.side_effect = [
            {"Messages": [{"Body": "private prompt"}]},
            asyncio.CancelledError(),
        ]
        integration = SlackIntegration(self.settings, sqs, FakeJobStore(), AsyncMock())
        integration._process_message = AsyncMock(side_effect=ClientError(
            {
                "Error": {"Code": "ValidationException", "Message": "private details"},
                "ResponseMetadata": {"RequestId": "request123"},
            },
            "UpdateItem",
        ))
        with self.assertLogs("app.slack_integration", level="ERROR") as logs:
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(integration.run_worker())
        self.assertIn("operation=UpdateItem code=ValidationException aws_request_id=request123", logs.output[0])
        self.assertNotIn("private", str(logs.output))

    def test_build_slack_job_removes_bot_mention_and_uses_thread_root(self) -> None:
        job = build_slack_job(
            event_id="Ev123",
            team_id="T123",
            event={
                "channel": "C123",
                "user": "U123",
                "ts": "100.002",
                "thread_ts": "100.001",
                "text": "<@UBOT>  Please summarize this page",
            },
        )

        self.assertEqual(
            job,
            SlackJob(
                event_id="Ev123",
                team_id="T123",
                channel_id="C123",
                user_id="U123",
                thread_ts="100.001",
                prompt="Please summarize this page",
            ),
        )

    def test_build_slack_job_ignores_mention_without_a_prompt(self) -> None:
        job = build_slack_job(
            event_id="Ev123",
            team_id="T123",
            event={
                "channel": "C123",
                "user": "U123",
                "ts": "100.002",
                "text": "<@UBOT>",
            },
        )

        self.assertIsNone(job)

    def test_build_slack_job_rejects_oversized_prompt(self) -> None:
        with self.assertRaisesRegex(ValueError, "exceeds the supported length"):
            build_slack_job(
                event_id="Ev123",
                team_id="T123",
                event={
                    "channel": "C123",
                    "user": "U123",
                    "ts": "100.002",
                    "text": "x" * 10_001,
                },
            )

    def test_partial_slack_configuration_fails_explicitly(self) -> None:
        with patch.dict(
            os.environ,
            {"SLACK_APP_TOKEN": "configured"},
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "SLACK_BOT_TOKEN"):
                SlackSettings.from_env()

    def test_mention_is_queued_before_acknowledgement(self) -> None:
        order: list[str] = []
        sqs = Mock()
        sqs.send_message.side_effect = lambda **_kwargs: order.append("queued")
        store = FakeJobStore()
        runner = AsyncMock()
        integration = SlackIntegration(self.settings, sqs, store, runner)
        ack = AsyncMock(side_effect=lambda: order.append("acknowledged"))

        asyncio.run(
            integration._handle_mention(
                body={"event_id": "Ev123", "team_id": "T123"},
                event={
                    "channel": "C123",
                    "user": "U123",
                    "ts": "100.002",
                    "text": "<@UBOT> hello",
                },
                ack=ack,
            )
        )

        self.assertEqual(order, ["queued", "acknowledged"])
        message = json.loads(sqs.send_message.call_args.kwargs["MessageBody"])
        self.assertEqual(message["prompt"], "hello")
        self.assertEqual(message["thread_ts"], "100.002")

    def test_queue_failure_does_not_acknowledge_slack_event(self) -> None:
        sqs = Mock()
        sqs.send_message.side_effect = TimeoutError("queue unavailable")
        integration = SlackIntegration(
            self.settings,
            sqs,
            FakeJobStore(),
            AsyncMock(),
        )
        ack = AsyncMock()

        with self.assertLogs("app.slack_integration", level="ERROR"):
            with self.assertRaises(TimeoutError):
                asyncio.run(
                    integration._handle_mention(
                        body={"event_id": "Ev123", "team_id": "T123"},
                        event={
                            "channel": "C123",
                            "user": "U123",
                            "ts": "100.002",
                            "text": "<@UBOT> hello",
                        },
                        ack=ack,
                    )
                )

        ack.assert_not_awaited()

    def test_mention_from_another_workspace_is_acknowledged_without_enqueue(self) -> None:
        sqs = Mock()
        integration = SlackIntegration(
            self.settings,
            sqs,
            FakeJobStore(),
            AsyncMock(),
        )
        ack = AsyncMock()

        asyncio.run(
            integration._handle_mention(
                body={"event_id": "Ev123", "team_id": "T999"},
                event={
                    "channel": "C123",
                    "user": "U123",
                    "ts": "100.002",
                    "text": "<@UBOT> hello",
                },
                ack=ack,
            )
        )

        sqs.send_message.assert_not_called()
        ack.assert_awaited_once()

    def test_worker_calls_agent_and_replies_in_parent_thread(self) -> None:
        sqs = Mock()
        store = FakeJobStore()
        runner = AsyncMock(return_value="Agent response")
        integration = SlackIntegration(self.settings, sqs, store, runner)
        integration.slack_app.client.chat_postMessage = AsyncMock()
        job = SlackJob(
            event_id="Ev123",
            team_id="T123",
            channel_id="C123",
            user_id="U123",
            thread_ts="100.001",
            prompt="hello",
        )
        message = {"Body": json.dumps(job.__dict__), "ReceiptHandle": "receipt"}

        asyncio.run(integration._process_message(message))

        runner.assert_awaited_once_with("hello", "slack-Ev123")
        integration.slack_app.client.chat_postMessage.assert_awaited_once()
        self.assertEqual(
            integration.slack_app.client.chat_postMessage.call_args.kwargs["thread_ts"],
            "100.001",
        )
        self.assertFalse(
            integration.slack_app.client.chat_postMessage.call_args.kwargs["mrkdwn"]
        )
        self.assertEqual(store.saved_replies, [("Ev123", "Agent response")])
        self.assertEqual(store.completed, ["Ev123"])
        sqs.delete_message.assert_called_once_with(
            QueueUrl=self.settings.queue_url,
            ReceiptHandle="receipt",
        )

    def test_worker_retries_reply_without_running_agent_again(self) -> None:
        sqs = Mock()
        store = FakeJobStore(("reply", "Previously generated response"))
        runner = AsyncMock()
        integration = SlackIntegration(self.settings, sqs, store, runner)
        integration.slack_app.client.chat_postMessage = AsyncMock()
        job = SlackJob(
            event_id="Ev123",
            team_id="T123",
            channel_id="C123",
            user_id="U123",
            thread_ts="100.001",
            prompt="hello",
        )

        asyncio.run(
            integration._process_message(
                {"Body": json.dumps(job.__dict__), "ReceiptHandle": "receipt"}
            )
        )

        runner.assert_not_awaited()
        self.assertEqual(
            integration.slack_app.client.chat_postMessage.call_args.kwargs["text"],
            "Previously generated response",
        )

    def test_worker_sends_safe_reply_when_agent_fails(self) -> None:
        sqs = Mock()
        store = FakeJobStore()
        runner = AsyncMock(side_effect=RuntimeError("private diagnostic"))
        integration = SlackIntegration(self.settings, sqs, store, runner)
        integration.slack_app.client.chat_postMessage = AsyncMock()
        job = SlackJob(
            event_id="Ev123",
            team_id="T123",
            channel_id="C123",
            user_id="U123",
            thread_ts="100.001",
            prompt="hello",
        )

        with self.assertLogs("app.slack_integration", level="ERROR") as logs:
            asyncio.run(
                integration._process_message(
                    {"Body": json.dumps(job.__dict__), "ReceiptHandle": "receipt"}
                )
            )

        self.assertEqual(
            integration.slack_app.client.chat_postMessage.call_args.kwargs["text"],
            SAFE_FAILURE_RESPONSE,
        )
        self.assertNotIn("private diagnostic", "\n".join(logs.output))

    def test_worker_replies_when_user_rate_limit_is_exceeded(self) -> None:
        sqs = Mock()
        store = FakeJobStore(allow_request=False)
        runner = AsyncMock()
        integration = SlackIntegration(self.settings, sqs, store, runner)
        integration.slack_app.client.chat_postMessage = AsyncMock()
        job = SlackJob(
            event_id="Ev123",
            team_id="T123",
            channel_id="C123",
            user_id="U123",
            thread_ts="100.001",
            prompt="hello",
        )

        asyncio.run(
            integration._process_message(
                {"Body": json.dumps(job.__dict__), "ReceiptHandle": "receipt"}
            )
        )

        runner.assert_not_awaited()
        self.assertEqual(
            integration.slack_app.client.chat_postMessage.call_args.kwargs["text"],
            RATE_LIMIT_RESPONSE,
        )

    def test_worker_drops_already_completed_event(self) -> None:
        sqs = Mock()
        store = FakeJobStore(("completed", None))
        runner = AsyncMock()
        integration = SlackIntegration(self.settings, sqs, store, runner)
        job = SlackJob(
            event_id="Ev123",
            team_id="T123",
            channel_id="C123",
            user_id="U123",
            thread_ts="100.001",
            prompt="hello",
        )

        asyncio.run(
            integration._process_message(
                {"Body": json.dumps(job.__dict__), "ReceiptHandle": "receipt"}
            )
        )

        runner.assert_not_awaited()
        sqs.delete_message.assert_called_once()

    def test_socket_acknowledges_only_after_successful_enqueue(self) -> None:
        sqs = Mock()
        integration = SlackIntegration(
            self.settings,
            sqs,
            FakeJobStore(),
            AsyncMock(),
        )
        integration.run_worker = AsyncMock()
        for middleware in integration.slack_app._async_middleware_list:
            if hasattr(middleware, "auth_test_result"):
                middleware.auth_test_result = SimpleNamespace(
                    headers={},
                    get=lambda key: {
                        "team_id": "T123",
                        "user_id": "UBOT",
                        "bot_id": "B123",
                    }.get(key),
                )
        event_payload = {
            "type": "event_callback",
            "team_id": "T123",
            "event_id": "Ev123",
            "event": {
                "type": "app_mention",
                "channel": "C123",
                "user": "U123",
                "ts": "100.002",
                "text": "<@UBOT> hello",
            },
        }
        async def deliver():
            order = []
            client = Mock()
            client.logger.level = 20
            client.send_socket_mode_response = AsyncMock(
                side_effect=lambda response: order.append(response.envelope_id)
            )
            request = SocketModeRequest(
                type="events_api", envelope_id="envelope", payload=event_payload
            )
            with patch("app.slack_integration.AsyncSocketModeHandler.connect_async"):
                await integration.connect()
            try:
                sqs.send_message.side_effect = RuntimeError("queue unavailable")
                with self.assertLogs(level="ERROR"):
                    await integration.socket_handler.handle(client, request)
                client.send_socket_mode_response.assert_not_awaited()
                sqs.send_message.side_effect = lambda **kwargs: order.append("queued")
                await integration.socket_handler.handle(client, request)
                self.assertEqual(order, ["queued", "envelope"])
            finally:
                await integration.close()

        asyncio.run(deliver())
        self.assertEqual(
            json.loads(sqs.send_message.call_args.kwargs["MessageBody"])["prompt"],
            "hello",
        )

    def test_socket_lifecycle(self) -> None:
        integration = SlackIntegration(self.settings, Mock(), FakeJobStore(), AsyncMock())
        integration.run_worker = AsyncMock()
        with (
            patch("app.main.SlackIntegration.from_env", return_value=integration),
            patch("app.slack_integration.AsyncSocketModeHandler", autospec=True) as factory,
        ):
            handler = factory.return_value
            with TestClient(app):
                factory.assert_called_once_with(integration.slack_app, "xapp-test")
                handler.connect_async.assert_awaited_once()
                handler.close_async.assert_not_awaited()
            handler.close_async.assert_awaited_once()
            handler.connect_async.side_effect = RuntimeError("connection failed")
            with self.assertRaisesRegex(RuntimeError, "connection failed"):
                with TestClient(app):
                    self.fail("startup should fail")
            self.assertEqual(handler.close_async.await_count, 2)


if __name__ == "__main__":
    unittest.main()
