# Plan: Add Slack as an Agent Interface

## Goal

Let a user mention the bot in a Slack channel (and optionally message it directly), have the existing Strands agent process the request, and receive the response in the same Slack thread.

The first-release integration described below is implemented in the application and deployment template. Creating/installing a Slack app, provisioning AWS resources, and supplying runtime secrets remain operator tasks; no Slack app or credentials were created as part of this work.

## Current application

- [app/main.py](../app/main.py) exposes `/health` and `POST /v1/invoke`. The API route authenticates callers with `AGENT_API_KEY`, then calls the asynchronous `run_agent(message, request_id)`.
- `run_agent` builds a Bedrock model and a Strands Harness agent for each request. It disables Harness memory and sessions, and supplies a custom, lazy AgentCore Browser tool.
- Bolt for Python receives channel mentions from one configured workspace over Socket Mode.
- Mention events are placed on SQS before acknowledgement. The application polls the queue, records idempotency/response state in DynamoDB, invokes the existing agent, and posts a bounded plain-text reply in the originating thread.
- [infra/slack-events.tf](../infra/slack-events.tf) defines the queue, dead-letter queue, and DynamoDB table. Runtime Slack settings are documented in the [README](../README.md#slack-integration).
- The [Dockerfile](../Dockerfile) runs the API as a non-root user. Slack requires outbound HTTPS and secure WebSocket access.

## Implemented first version

The application receives `app_mention` events over an outbound WebSocket and replies in the originating thread.

The listener queues work before acknowledging the envelope. Model calls run in the worker so they do not delay acknowledgment.

### Event-to-reply flow

1. A user mentions the installed bot in a channel where the bot is present.
2. Slack sends an `app_mention` envelope over the authenticated connection.
3. Bolt dispatches the event to the listener, which checks the workspace and optional channel allowlist.
4. The handler validates the event type and required fields, ignores bot-generated messages, and submits a normalized job to a durable queue.
5. The listener acknowledges the event after it has been safely accepted into the queue.
6. A worker deduplicates the event, removes the bot mention from the prompt, and calls the existing `run_agent` function.
7. The worker posts the result with Slack's `chat.postMessage`, using the source channel and the original message timestamp as `thread_ts`.
8. The worker records completion and logs correlation IDs without logging message text, tokens, or secrets.

The integration uses Amazon SQS and a DynamoDB idempotency/job record. A saved response avoids rerunning the agent when Slack message delivery fails. A process crash in the small window after Slack accepts a reply but before DynamoDB records completion can still produce a duplicate Slack reply; delivery is at-least-once, not exactly-once.

## Operator setup still required

1. Deploy `infra/slack-events.tf` and configure the runtime with the stack's queue URL and table name.
2. Install the [Slack app manifest](../infra/slack-manifest.json) in one workspace and generate an app-level token with `connections:write`.
3. Store `SLACK_APP_TOKEN` and `SLACK_BOT_TOKEN` using the deployment's secret manager; set `SLACK_TEAM_ID`. Optionally set `SLACK_ALLOWED_CHANNEL_IDS`.
4. Grant the runtime role queue send/receive/delete/change-visibility actions and DynamoDB get/put/update actions on only these resources.
5. Monitor the SQS dead-letter queue and configure an alarm. No direct-message support, multi-workspace OAuth flow, long-term memory, or conversation sessions are enabled.

## Implementation phases

### 1. Product and deployment scope

- The initial implementation is configured for one workspace and channel mentions only. Add direct messages only as an explicitly scoped follow-up; they use `message.im` and require additional event permissions.
- The web process also runs one sequential queue worker. Each replica adds another worker; coordinate deployment scaling with Bedrock quota and queue throughput.
- The implementation does not resume a conversation or persist long-term agent memory. Decide separately whether sessions or memory are needed; these features have different retention and isolation implications.

### 2. Create and configure a Slack app (operator task)

- Create a Slack app in a development workspace and add a bot user.
- Enable Socket Mode and Event Subscriptions. No public Request URL is needed.
- Subscribe to `app_mention`; add `message.im` only if direct-message support is approved.
- Request the least permissions needed: `app_mentions:read` for mentions and `chat:write` to post replies. For direct messages, request the additional scope documented for the selected DM event.
- Install the app into the workspace and store its app-level token and bot token in the deployment's secret manager, not in source control or Docker image layers.
- Generate an app-level token with the `connections:write` scope.

### 3. Slack ingress and validation (implemented)

- Added Slack Bolt and its async HTTP dependency to `requirements.in` and the compiled `requirements.txt`.
- FastAPI connects the async Socket Mode handler at startup and closes it on shutdown. API-key authentication for `/v1/invoke` is unchanged.
- Bolt waits for the listener to finish before acknowledging each envelope.
- The handler accepts only `app_mention`, ignores bot/subtype and empty mentions, removes mention syntax, and enforces the configured workspace and optional channel allowlist.
- The current deployment is intentionally single-workspace; a future multi-workspace installation must use per-workspace OAuth/token storage and authorization.

### 4. Queue jobs and process them safely (implemented)

- Queue jobs contain Slack `event_id`, workspace, channel, user, thread timestamp, and normalized prompt; they exclude app-level tokens and bot tokens.
- The listener acknowledges only after SQS accepts a job. If sending fails, it leaves the envelope unacknowledged for Slack retry.
- DynamoDB conditionally claims jobs by Slack `event_id`; leases prevent concurrent processing of the same event and allow recovery after a worker crash.
- The worker handles one message at a time per process, supports an optional channel allowlist, and enforces a DynamoDB fixed-window per-user request limit (default 10/minute). Each additional replica can still add Bedrock concurrency for different users.
- SQS long polling uses a 25-second read timeout and the worker extends visibility and the DynamoDB lease while processing. The queue redrives after five unsuccessful receives.
- The generated response is saved before posting; retrying a failed Slack post reuses it instead of invoking the model again. A crash after Slack accepts the post but before completion is recorded can still duplicate a reply.
- The worker calls the existing `run_agent` without adding session or memory state.

### 5. Format and send responses (implemented)

- Post replies using `chat.postMessage` with the original channel ID and parent `thread_ts`, so the response stays with the request.
- Keep replies within Slack's message limits; split long agent output into bounded chunks or provide a short response with an approved link to longer output.
- Render model output as untrusted text. Escape or disable unintended Slack markup and do not let model text trigger broad user/group mentions.
- Send a brief progress acknowledgment only if needed; avoid publishing intermediate chain-of-thought or tool details.
- If the agent fails, send a safe, concise failure response and retain diagnostic details only in server logs keyed by request/event ID.

### 6. Conversation continuity and persistence (deferred)

- **No continuity (simplest):** keep `session=False` and treat every Slack message as an independent request.
- **Thread continuity:** map a stable key derived from `team_id`, `channel_id`, and the root `thread_ts` to a Strands session ID. Do not use a raw client-provided session ID. Keep the mapping and session storage durable across container restarts.
- **Long-term memory:** only add it if the product needs facts carried across separate threads. Scope memory by workspace and, if appropriate, user; define consent, inspection, deletion, retention, and backup controls first.
- The current container launcher uses ephemeral container execution semantics in local Docker examples. Any file-backed session or memory state needs a durable volume or a supported shared storage backend. Multiple replicas must share state safely; a local file on one container is not sufficient.
- Treat restored session contents as trusted application data: restrict who can write them, avoid session-ID collisions, and never allow one Slack workspace/user to select another's session.

### 7. Configure deployment and observability (operator follow-up)

- `infra/slack-events.tf` provisions encrypted SQS and DynamoDB resources with a DLQ and a 30-day idempotency TTL. The operator must deploy it and configure its outputs.
- Set `SLACK_APP_TOKEN`, `SLACK_BOT_TOKEN`, `SLACK_TEAM_ID`, `SLACK_EVENTS_QUEUE_URL`, and `SLACK_JOBS_TABLE` through the deployment's secret/configuration system.
- Allow outbound HTTPS and secure WebSocket connections to Slack.
- Grant the runtime AWS identity only SQS send/receive/delete/change-visibility and DynamoDB get/put/update access on these resources, in addition to the existing Bedrock/AgentCore permissions.
- Application logs avoid message bodies, model prompts/responses, and secrets. Operators should still add alarms for queue depth/age, DLQ messages, agent errors/throttles, Slack API failures, and processing latency.

### 8. Test and roll out (integration rollout remains)

- Unit tests cover Socket Mode startup, shutdown, enqueue failure, mention parsing, queue-before-ack ordering, workspace filtering, duplicate job handling, response retry, and safe agent failures.
- Integration tests against a real development Slack workspace and AWS queue/model remain an operator rollout task.
- Install the app only to a test workspace, monitor errors/usage/DLQ, and expand access deliberately.

## Future decisions

- Whether to expand beyond one workspace and channel mentions; direct messages and multi-workspace OAuth need separate implementation work.
- Whether threads should resume sessions or persist long-term memory, and what consent, isolation, retention, and deletion guarantees those features require.
- What operational alarms, dashboards, and integration rollout gates to add for the target deployment.

## References

- [Strands Harness in this application](../app/main.py)
- [Slack Events API](https://docs.slack.dev/apis/events-api/)
- [Slack Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/)
- [Verifying requests from Slack](https://docs.slack.dev/authentication/verifying-requests-from-slack/)
- [`app_mention` event and required scope](https://docs.slack.dev/reference/events/app_mention/)
- [`message.im` event and required scope](https://docs.slack.dev/reference/events/message.im/)
- [`chat.postMessage` method and `chat:write` scope](https://docs.slack.dev/reference/methods/chat.postMessage/)
- [Bolt for Python async apps](https://docs.slack.dev/tools/bolt-python/concepts/async/)
