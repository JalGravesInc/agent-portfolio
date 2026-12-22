from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import asdict, dataclass
from typing import Awaitable, Callable

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

logger = logging.getLogger(__name__)

MAX_PROMPT_LENGTH = 10_000
SLACK_MESSAGE_CHUNK_LENGTH = 3_500
INITIAL_VISIBILITY_SECONDS = 120
HEARTBEAT_INTERVAL_SECONDS = 30
LEASE_DURATION_SECONDS = 120
JOB_TTL_SECONDS = 30 * 24 * 60 * 60
SAFE_FAILURE_RESPONSE = "I couldn't complete that request right now. Please try again later."
RATE_LIMIT_RESPONSE = "You're sending requests too quickly. Please wait a minute and try again."
DEFAULT_USER_REQUESTS_PER_MINUTE = 10
BOT_MENTION_PATTERN = re.compile(r"<@[A-Z0-9]+>")


@dataclass(frozen=True)
class SlackSettings:
    app_token: str
    bot_token: str
    team_id: str
    queue_url: str
    jobs_table_name: str
    region: str
    allowed_channel_ids: frozenset[str]
    requests_per_minute: int = DEFAULT_USER_REQUESTS_PER_MINUTE

    @classmethod
    def from_env(cls) -> SlackSettings | None:
        names = {
            "SLACK_APP_TOKEN": os.getenv("SLACK_APP_TOKEN"),
            "SLACK_BOT_TOKEN": os.getenv("SLACK_BOT_TOKEN"),
            "SLACK_TEAM_ID": os.getenv("SLACK_TEAM_ID"),
            "SLACK_EVENTS_QUEUE_URL": os.getenv("SLACK_EVENTS_QUEUE_URL"),
            "SLACK_JOBS_TABLE": os.getenv("SLACK_JOBS_TABLE"),
        }
        configured = {name: value for name, value in names.items() if value}
        if not configured:
            return None

        missing = sorted(set(names) - set(configured))
        if missing:
            raise RuntimeError(
                "Slack integration configuration is incomplete: "
                + ", ".join(missing)
            )

        channel_ids = frozenset(
            channel_id.strip()
            for channel_id in os.getenv("SLACK_ALLOWED_CHANNEL_IDS", "").split(",")
            if channel_id.strip()
        )
        try:
            requests_per_minute = int(
                os.getenv(
                    "SLACK_USER_REQUESTS_PER_MINUTE",
                    str(DEFAULT_USER_REQUESTS_PER_MINUTE),
                )
            )
        except ValueError as exc:
            raise RuntimeError(
                "SLACK_USER_REQUESTS_PER_MINUTE must be a positive integer"
            ) from exc
        if requests_per_minute < 1:
            raise RuntimeError(
                "SLACK_USER_REQUESTS_PER_MINUTE must be a positive integer"
            )
        return cls(
            app_token=names["SLACK_APP_TOKEN"] or "",
            bot_token=names["SLACK_BOT_TOKEN"] or "",
            team_id=names["SLACK_TEAM_ID"] or "",
            queue_url=names["SLACK_EVENTS_QUEUE_URL"] or "",
            jobs_table_name=names["SLACK_JOBS_TABLE"] or "",
            region=os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "us-east-1")),
            allowed_channel_ids=channel_ids,
            requests_per_minute=requests_per_minute,
        )


@dataclass(frozen=True)
class SlackJob:
    event_id: str
    team_id: str
    channel_id: str
    user_id: str
    thread_ts: str
    prompt: str

    @classmethod
    def from_json(cls, body: str) -> SlackJob:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("Slack queue message must be a JSON object")
        try:
            job = cls(**payload)
        except TypeError as exc:
            raise ValueError("Slack queue message has an invalid shape") from exc
        if not all(
            isinstance(value, str) and value
            for value in asdict(job).values()
        ):
            raise ValueError("Slack queue message fields must be non-empty strings")
        if len(job.prompt) > MAX_PROMPT_LENGTH:
            raise ValueError("Slack prompt exceeds the supported length")
        return job


def build_slack_job(
    *,
    event_id: object,
    team_id: object,
    event: dict[str, object],
) -> SlackJob | None:
    if not isinstance(event_id, str) or not event_id:
        raise ValueError("Slack event is missing its event ID")
    if not isinstance(team_id, str) or not team_id:
        raise ValueError("Slack event is missing its workspace ID")

    channel_id = event.get("channel")
    user_id = event.get("user")
    message_ts = event.get("ts")
    text = event.get("text")
    if not all(
        isinstance(value, str) and value
        for value in (channel_id, user_id, message_ts, text)
    ):
        raise ValueError("Slack mention is missing required message fields")

    prompt = " ".join(BOT_MENTION_PATTERN.sub(" ", text).split())
    if not prompt:
        return None
    if len(prompt) > MAX_PROMPT_LENGTH:
        raise ValueError("Slack prompt exceeds the supported length")

    thread_ts = event.get("thread_ts") or message_ts
    if not isinstance(thread_ts, str) or not thread_ts:
        raise ValueError("Slack mention has an invalid thread timestamp")

    return SlackJob(
        event_id=event_id,
        team_id=team_id,
        channel_id=channel_id,
        user_id=user_id,
        thread_ts=thread_ts,
        prompt=prompt,
    )


class DynamoJobStore:
    def __init__(self, table):
        self.table = table
        self.conditional_failure = (
            table.meta.client.exceptions.ConditionalCheckFailedException
        )

    def claim(self, event_id: str) -> tuple[str, str | None]:
        now = int(time.time())
        try:
            self.table.put_item(
                Item={
                    "event_id": event_id,
                    "status": "PROCESSING",
                    "lease_expires_at": now + LEASE_DURATION_SECONDS,
                    "expires_at": now + JOB_TTL_SECONDS,
                },
                ConditionExpression=Attr("event_id").not_exists(),
            )
            return "process", None
        except self.conditional_failure:
            item = self.table.get_item(
                Key={"event_id": event_id},
                ConsistentRead=True,
            ).get("Item")
            if item is None:
                return "busy", None

        status_value = item.get("status")
        if status_value == "COMPLETED":
            return "completed", None

        lease_expires_at = item.get("lease_expires_at", 0)
        if lease_expires_at > now:
            return "busy", None

        if status_value == "PROCESSING":
            try:
                self.table.update_item(
                    Key={"event_id": event_id},
                    UpdateExpression="SET #status = :processing, lease_expires_at = :lease",
                    ConditionExpression=(
                        Attr("status").eq("PROCESSING")
                        & (
                            Attr("lease_expires_at").not_exists()
                            | Attr("lease_expires_at").lt(now)
                        )
                    ),
                    ExpressionAttributeNames={"#status": "status"},
                    ExpressionAttributeValues={
                        ":processing": "PROCESSING",
                        ":lease": now + LEASE_DURATION_SECONDS,
                    },
                )
                return "process", None
            except self.conditional_failure:
                return "busy", None

        if status_value in {"REPLY_PENDING", "REPLYING"}:
            response = item.get("response")
            if not isinstance(response, str) or not response:
                raise RuntimeError("Slack job has no saved response to deliver")
            try:
                self.table.update_item(
                    Key={"event_id": event_id},
                    UpdateExpression="SET #status = :replying, lease_expires_at = :lease",
                    ConditionExpression=(
                        Attr("status").eq(status_value)
                        & (
                            Attr("lease_expires_at").not_exists()
                            | Attr("lease_expires_at").lt(now)
                        )
                    ),
                    ExpressionAttributeNames={"#status": "status"},
                    ExpressionAttributeValues={
                        ":replying": "REPLYING",
                        ":lease": now + LEASE_DURATION_SECONDS,
                    },
                )
                return "reply", response
            except self.conditional_failure:
                return "busy", None

        return "busy", None

    def save_reply(self, event_id: str, response: str) -> None:
        now = int(time.time())
        self.table.update_item(
            Key={"event_id": event_id},
            UpdateExpression=(
                "SET #status = :pending, #response = :response, "
                "lease_expires_at = :lease"
            ),
            ConditionExpression=Attr("status").eq("PROCESSING"),
            ExpressionAttributeNames={"#status": "status", "#response": "response"},
            ExpressionAttributeValues={
                ":pending": "REPLY_PENDING",
                ":response": response,
                ":lease": now + LEASE_DURATION_SECONDS,
            },
        )

    def claim_reply(self, event_id: str) -> None:
        now = int(time.time())
        self.table.update_item(
            Key={"event_id": event_id},
            UpdateExpression="SET #status = :replying, lease_expires_at = :lease",
            ConditionExpression=Attr("status").eq("REPLY_PENDING"),
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":replying": "REPLYING",
                ":lease": now + LEASE_DURATION_SECONDS,
            },
        )

    def extend_lease(self, event_id: str) -> None:
        self.table.update_item(
            Key={"event_id": event_id},
            UpdateExpression="SET lease_expires_at = :lease",
            ConditionExpression=Attr("status").is_in(["PROCESSING", "REPLYING"]),
            ExpressionAttributeValues={
                ":lease": int(time.time()) + LEASE_DURATION_SECONDS,
            },
        )

    def complete(self, event_id: str) -> None:
        self.table.update_item(
            Key={"event_id": event_id},
            UpdateExpression=(
                "SET #status = :completed, expires_at = :expires "
                "REMOVE #response, lease_expires_at"
            ),
            ConditionExpression=Attr("status").eq("REPLYING"),
            ExpressionAttributeNames={"#status": "status", "#response": "response"},
            ExpressionAttributeValues={
                ":completed": "COMPLETED",
                ":expires": int(time.time()) + JOB_TTL_SECONDS,
            },
        )

    def allow_user_request(
        self,
        team_id: str,
        user_id: str,
        event_id: str,
        requests_per_minute: int,
    ) -> bool:
        now = int(time.time())
        window_start = now - now % 60
        rate_key = f"rate#{team_id}#{user_id}#{window_start}"
        try:
            self.table.update_item(
                Key={"event_id": rate_key},
                UpdateExpression=(
                    "SET expires_at = :expires "
                    "ADD request_count :one, event_ids :event_ids"
                ),
                ConditionExpression=(
                    (
                        Attr("request_count").not_exists()
                        | Attr("request_count").lt(requests_per_minute)
                    )
                    & (
                        Attr("event_ids").not_exists()
                        | ~Attr("event_ids").contains(event_id)
                    )
                ),
                ExpressionAttributeValues={
                    ":expires": window_start + 180,
                    ":one": 1,
                    ":event_ids": {event_id},
                },
            )
            return True
        except self.conditional_failure:
            item = self.table.get_item(
                Key={"event_id": rate_key},
                ConsistentRead=True,
            ).get("Item", {})
            return event_id in item.get("event_ids", set())


class SlackIntegration:
    def __init__(
        self,
        settings: SlackSettings,
        sqs_client,
        job_store: DynamoJobStore,
        agent_runner: Callable[[str, str], Awaitable[str]],
        worker_sqs_client=None,
    ):
        self.settings = settings
        self.sqs_client = sqs_client
        self.worker_sqs_client = worker_sqs_client or sqs_client
        self.job_store = job_store
        self.agent_runner = agent_runner
        self.slack_app = AsyncApp(
            token=settings.bot_token,
            # Bolt otherwise auto-acknowledges events before SQS accepts them.
            process_before_response=True,
        )
        self.socket_handler: AsyncSocketModeHandler | None = None
        self.slack_app.event("app_mention")(self._handle_mention)

    @classmethod
    def from_env(
        cls,
        agent_runner: Callable[[str, str], Awaitable[str]],
    ) -> SlackIntegration | None:
        settings = SlackSettings.from_env()
        if settings is None:
            return None

        import boto3
        from botocore.config import Config

        enqueue_config = Config(
            connect_timeout=1,
            read_timeout=2,
            retries={"total_max_attempts": 1, "mode": "standard"},
        )
        worker_config = Config(
            connect_timeout=2,
            read_timeout=25,
            retries={"total_max_attempts": 2, "mode": "standard"},
        )
        sqs_client = boto3.client(
            "sqs",
            region_name=settings.region,
            config=enqueue_config,
        )
        worker_sqs_client = boto3.client(
            "sqs",
            region_name=settings.region,
            config=worker_config,
        )
        dynamodb = boto3.resource(
            "dynamodb",
            region_name=settings.region,
            config=worker_config,
        )
        table = dynamodb.Table(settings.jobs_table_name)
        return cls(
            settings=settings,
            sqs_client=sqs_client,
            job_store=DynamoJobStore(table),
            agent_runner=agent_runner,
            worker_sqs_client=worker_sqs_client,
        )

    async def _handle_mention(
        self,
        body: dict[str, object],
        event: dict[str, object],
        ack: Callable[[], Awaitable[None]],
        **_: object,
    ) -> None:
        event_id = body.get("event_id")
        if event.get("bot_id") or event.get("subtype"):
            logger.info("ignored Slack bot or subtype event event_id=%s", event_id)
            await ack()
            return

        team_id = body.get("team_id")
        if team_id != self.settings.team_id:
            logger.warning("ignored Slack event from unexpected workspace event_id=%s", event_id)
            await ack()
            return

        try:
            job = build_slack_job(
                event_id=event_id,
                team_id=team_id,
                event=event,
            )
        except ValueError as exc:
            logger.warning(
                "ignored invalid Slack mention event_id=%s reason=%s",
                event_id,
                exc,
            )
            await ack()
            return

        if job is None:
            logger.info("ignored empty Slack mention event_id=%s", event_id)
            await ack()
            return
        if (
            self.settings.allowed_channel_ids
            and job.channel_id not in self.settings.allowed_channel_ids
        ):
            logger.info(
                "ignored Slack mention from unapproved channel event_id=%s",
                event_id,
            )
            await ack()
            return

        try:
            await asyncio.to_thread(
                self.sqs_client.send_message,
                QueueUrl=self.settings.queue_url,
                MessageBody=json.dumps(asdict(job), separators=(",", ":")),
            )
        except Exception as exc:
            logger.error(
                "failed to enqueue Slack mention event_id=%s error_type=%s",
                event_id,
                type(exc).__name__,
            )
            raise

        logger.info(
            "queued Slack mention event_id=%s team_id=%s",
            event_id,
            job.team_id,
        )
        await ack()

    async def run_worker(self) -> None:
        while True:
            try:
                response = await asyncio.to_thread(
                    self.worker_sqs_client.receive_message,
                    QueueUrl=self.settings.queue_url,
                    MaxNumberOfMessages=1,
                    WaitTimeSeconds=20,
                    VisibilityTimeout=INITIAL_VISIBILITY_SECONDS,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("Slack queue receive failed error_type=%s", type(exc).__name__)
                await asyncio.sleep(5)
                continue

            for message in response.get("Messages", []):
                try:
                    await self._process_message(message)
                except asyncio.CancelledError:
                    raise
                except ClientError as exc:
                    logger.error(
                        "Slack job processing failed operation=%s code=%s aws_request_id=%s",
                        exc.operation_name,
                        exc.response.get("Error", {}).get("Code"),
                        exc.response.get("ResponseMetadata", {}).get("RequestId"),
                    )
                except Exception as exc:
                    logger.error(
                        "Slack job processing failed error_type=%s",
                        type(exc).__name__,
                    )

    async def _process_message(self, message: dict[str, str]) -> None:
        job = SlackJob.from_json(message["Body"])
        receipt_handle = message["ReceiptHandle"]
        action, saved_response = await asyncio.to_thread(
            self.job_store.claim,
            job.event_id,
        )
        if action == "completed":
            await self._delete_message(receipt_handle)
            return
        if action == "busy":
            await asyncio.to_thread(
                self.worker_sqs_client.change_message_visibility,
                QueueUrl=self.settings.queue_url,
                ReceiptHandle=receipt_handle,
                VisibilityTimeout=HEARTBEAT_INTERVAL_SECONDS,
            )
            return
        if action not in {"process", "reply"}:
            raise RuntimeError(f"Unexpected Slack job state: {action}")

        heartbeat = asyncio.create_task(
            self._heartbeat(job.event_id, receipt_handle),
        )
        try:
            if action == "process":
                allowed = await asyncio.to_thread(
                    self.job_store.allow_user_request,
                    job.team_id,
                    job.user_id,
                    job.event_id,
                    self.settings.requests_per_minute,
                )
                if not allowed:
                    response_text = RATE_LIMIT_RESPONSE
                    logger.info(
                        "rate limited Slack user request event_id=%s team_id=%s",
                        job.event_id,
                        job.team_id,
                    )
                else:
                    try:
                        response_text = await self.agent_runner(
                            job.prompt,
                            f"slack-{job.event_id}",
                        )
                    except Exception as exc:
                        logger.error(
                            "Slack agent invocation failed event_id=%s error_type=%s",
                            job.event_id,
                            type(exc).__name__,
                        )
                        response_text = SAFE_FAILURE_RESPONSE
                await asyncio.to_thread(
                    self.job_store.save_reply,
                    job.event_id,
                    response_text,
                )
                await asyncio.to_thread(self.job_store.claim_reply, job.event_id)
            else:
                response_text = saved_response or SAFE_FAILURE_RESPONSE

            await self._post_reply(job, response_text)
            await asyncio.to_thread(self.job_store.complete, job.event_id)
            await self._delete_message(receipt_handle)
            logger.info(
                "completed Slack job event_id=%s team_id=%s",
                job.event_id,
                job.team_id,
            )
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    async def _heartbeat(self, event_id: str, receipt_handle: str) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
            try:
                await asyncio.to_thread(
                    self.worker_sqs_client.change_message_visibility,
                    QueueUrl=self.settings.queue_url,
                    ReceiptHandle=receipt_handle,
                    VisibilityTimeout=INITIAL_VISIBILITY_SECONDS,
                )
                await asyncio.to_thread(self.job_store.extend_lease, event_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(
                    "Slack job lease renewal failed event_id=%s error_type=%s",
                    event_id,
                    type(exc).__name__,
                )

    async def _post_reply(self, job: SlackJob, response_text: str) -> None:
        chunks = [
            response_text[index : index + SLACK_MESSAGE_CHUNK_LENGTH]
            for index in range(0, len(response_text), SLACK_MESSAGE_CHUNK_LENGTH)
        ]
        if not chunks:
            chunks = [SAFE_FAILURE_RESPONSE]

        for chunk in chunks:
            await self.slack_app.client.chat_postMessage(
                channel=job.channel_id,
                thread_ts=job.thread_ts,
                text=chunk,
                mrkdwn=False,
                parse="none",
                link_names=False,
                unfurl_links=False,
                unfurl_media=False,
            )

    async def _delete_message(self, receipt_handle: str) -> None:
        await asyncio.to_thread(
            self.worker_sqs_client.delete_message,
            QueueUrl=self.settings.queue_url,
            ReceiptHandle=receipt_handle,
        )

    async def connect(self) -> None:
        self.socket_handler = AsyncSocketModeHandler(
            self.slack_app, self.settings.app_token
        )
        await self.socket_handler.connect_async()

    async def close(self) -> None:
        if self.socket_handler is not None:
            await self.socket_handler.close_async()
        session = self.slack_app.client.session
        if session is not None and not session.closed:
            await session.close()
