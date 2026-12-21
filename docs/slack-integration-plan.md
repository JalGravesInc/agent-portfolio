# Plan: Add Slack as an Agent Interface

## Goal

Let a user mention the bot in a Slack channel (and optionally message it directly), have the existing Strands agent process the request, and receive the response in the same Slack thread.

This plan describes an implementation; no Slack app, credentials, dependencies, or application code have been added.

## Current application

- [app/main.py](../app/main.py) exposes `/health` and `POST /v1/invoke`. The API route authenticates callers with `AGENT_API_KEY`, then calls the asynchronous `run_agent(message, request_id)`.
- `run_agent` builds a Bedrock model and a Strands Harness agent for each request. It disables Harness memory and sessions, and supplies a custom, lazy AgentCore Browser tool.
- The agent returns one text response. There is no Slack event endpoint, Slack SDK dependency, persistent job queue, or Slack installation/token configuration.
- The [Dockerfile](../Dockerfile) runs the API as a non-root user. A Slack request URL requires a publicly reachable HTTPS endpoint if using Events API HTTP delivery.

## Recommended first version

Use the Slack Events API over HTTPS, integrated into the existing FastAPI process with Slack Bolt for Python's async app and a compatible ASGI adapter. Begin with channel mentions only (`app_mention`) and reply in a thread. This is a conservative starting scope: the bot receives only messages directed to it, rather than reading all messages in channels.

Do not run the model inline before acknowledging Slack. Slack expects event requests to be acknowledged promptly and may retry unacknowledged deliveries. The endpoint should verify and enqueue each event, return success, and let a worker run the agent and post the reply.

### Event-to-reply flow

1. A user mentions the installed bot in a channel where the bot is present.
2. Slack POSTs an `app_mention` event to `/slack/events`.
3. Slack Bolt verifies the request signature using the raw request body and `SLACK_SIGNING_SECRET`; it handles Slack's URL-verification challenge.
4. The handler validates the event type and required fields, ignores bot-generated messages, and submits a normalized job to a durable queue.
5. The endpoint acknowledges the event after it has been safely accepted into the queue.
6. A worker deduplicates the event, removes the bot mention from the prompt, and calls the existing `run_agent` function.
7. The worker posts the result with Slack's `chat.postMessage`, using the source channel and the original message timestamp as `thread_ts`.
8. The worker records completion or failure, and logs correlation IDs without logging message text, tokens, or secrets.

For production reliability, use a durable queue (for example, Amazon SQS) and a persistent idempotency/job record. A process-local background task or in-memory queue is simpler for a local proof of concept but can lose accepted work on restart and should not be treated as reliable delivery.

## Implementation phases

### 1. Decide product and deployment scope

- Confirm whether the initial bot is for one Slack workspace or multiple installations.
- Start with channel mentions only. Add direct messages as a separate follow-up; they use `message.im` and require additional event permissions.
- Choose where to run the public HTTPS endpoint and worker, and whether a managed queue such as SQS is available.
- Decide whether a Slack conversation should resume by thread, whether facts should persist across threads, and what retention/deletion policy is acceptable. These are different capabilities (sessions versus long-term memory); neither should be enabled implicitly.

### 2. Create and configure a Slack app

- Create a Slack app in a development workspace and add a bot user.
- Enable Event Subscriptions and configure `/slack/events` as its HTTPS Request URL.
- Subscribe to `app_mention`; add `message.im` only if direct-message support is approved.
- Request the least permissions needed: `app_mentions:read` for mentions and `chat:write` to post replies. For direct messages, request the additional scope documented for the selected DM event.
- Install the app into the workspace and store its signing secret and bot token in the deployment's secret manager, not in source control or Docker image layers.
- Complete Slack's URL verification challenge through the Events API handler.

### 3. Add Slack ingress and validation

- Add the Slack Bolt dependency to `requirements.in`, compile the lock/pinned dependency file, and install it in the runtime image.
- Integrate Bolt's async request handler with FastAPI at `/slack/events`; keep the existing `/v1/invoke` authentication and behavior unchanged.
- Configure Bolt request verification with `SLACK_SIGNING_SECRET`. Do not replace signature validation with Slack's legacy verification token or the app's `AGENT_API_KEY`.
- Verify request timestamps to reject stale/replayed requests; process exact raw body bytes when validating signatures.
- Validate the event envelope, allow only explicitly subscribed event types, ignore bot messages and unsupported message subtypes, and normalize mentions before passing text to the agent.
- Never trust a Slack-supplied workspace, user, channel, or thread ID as authorization to access another tenant's stored state.

### 4. Queue jobs and process them safely

- Define a small job schema containing Slack `event_id`, workspace ID, channel ID, message timestamp, user ID, and normalized prompt. Do not include signing secrets or bot tokens.
- Acknowledge only after the queue accepts the job. Keep queue failures visible so Slack can retry rather than falsely reporting success.
- Make processing idempotent using the Slack `event_id`; event deliveries can be retried. Prevent two workers from processing the same event at once.
- Limit concurrency and apply per-workspace or per-user rate limits so Slack bursts do not overwhelm Bedrock quotas or exhaust model budgets.
- Set explicit processing timeouts and retry policies. Avoid posting duplicate replies when a worker retries after the agent completed but before Slack accepted the reply.
- Reuse `run_agent` rather than duplicating model, browser, or response-extraction logic. Refactor it only as needed to accept a conversation/session identifier and any per-request context.

### 5. Format and send responses

- Post replies using `chat.postMessage` with the original channel ID and parent `thread_ts`, so the response stays with the request.
- Keep replies within Slack's message limits; split long agent output into bounded chunks or provide a short response with an approved link to longer output.
- Render model output as untrusted text. Escape or disable unintended Slack markup and do not let model text trigger broad user/group mentions.
- Send a brief progress acknowledgment only if needed; avoid publishing intermediate chain-of-thought or tool details.
- If the agent fails, send a safe, concise failure response and retain diagnostic details only in server logs keyed by request/event ID.

### 6. Choose conversation continuity and persistence

- **No continuity (simplest):** keep `session=False` and treat every Slack message as an independent request.
- **Thread continuity:** map a stable key derived from `team_id`, `channel_id`, and the root `thread_ts` to a Strands session ID. Do not use a raw client-provided session ID. Keep the mapping and session storage durable across container restarts.
- **Long-term memory:** only add it if the product needs facts carried across separate threads. Scope memory by workspace and, if appropriate, user; define consent, inspection, deletion, retention, and backup controls first.
- The current container launcher uses ephemeral container execution semantics in local Docker examples. Any file-backed session or memory state needs a durable volume or a supported shared storage backend. Multiple replicas must share state safely; a local file on one container is not sufficient.
- Treat restored session contents as trusted application data: restrict who can write them, avoid session-ID collisions, and never allow one Slack workspace/user to select another's session.

### 7. Configure deployment and observability

- Add `SLACK_SIGNING_SECRET` and `SLACK_BOT_TOKEN` as runtime secrets. Use the platform's secret manager; do not print their values or pass them in user-facing API requests.
- Expose the Slack endpoint over HTTPS and configure the Slack Request URL. Keep `/v1/invoke`'s API-key protection separate from Slack's signature validation.
- Grant the runtime AWS identity only the extra permissions required by the chosen queue, persistent store, and existing Bedrock/AgentCore calls.
- Log request/event IDs, workspace ID (or a safe hash), event type, queue outcome, processing duration, and Slack API status. Do not log full Slack messages, model prompts/responses, tokens, or signing secrets.
- Add metrics and alerts for signature failures, event retries/duplicates, queue depth/age, agent errors/throttles, Slack API failures, and processing latency.

### 8. Test and roll out

- Unit-test valid/invalid/stale signatures, URL challenge handling, mention parsing, unsupported events, bot-message filtering, and event validation.
- Test that Slack is acknowledged after enqueue and before a deliberately slow `run_agent` finishes.
- Test duplicate delivery, queue failures, worker retries, model throttling, Slack `chat.postMessage` failures, and safe error replies.
- Test that thread replies use the root thread timestamp and that one workspace/user cannot resume another's session or memory.
- Run integration tests in a development Slack workspace with a non-production Bedrock account/model budget.
- Deploy behind HTTPS, install the app only to the test workspace, monitor failures and usage, then expand workspace access deliberately.

## Key decisions before implementation

1. Channel mentions only, or mentions plus direct messages?
2. One workspace, or multi-workspace installs and OAuth/token storage?
3. Is a durable queue required for the first release? Production recommendation: yes.
4. Should each Slack thread have a resumable session? Should any facts persist across threads?
5. What retention and deletion guarantees apply to messages, session files, and memories?

## References

- [Strands Harness in this application](../app/main.py)
- [Slack Events API](https://docs.slack.dev/apis/events-api/)
- [Slack HTTP request URLs and URL verification](https://docs.slack.dev/apis/events-api/using-http-request-urls/)
- [Verifying requests from Slack](https://docs.slack.dev/authentication/verifying-requests-from-slack/)
- [`app_mention` event and required scope](https://docs.slack.dev/reference/events/app_mention/)
- [`message.im` event and required scope](https://docs.slack.dev/reference/events/message.im/)
- [`chat.postMessage` method and `chat:write` scope](https://docs.slack.dev/reference/methods/chat.postMessage/)
- [Bolt for Python async apps](https://docs.slack.dev/tools/bolt-python/concepts/async/)
