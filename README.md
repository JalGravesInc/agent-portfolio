# Agent Portfolio

A FastAPI service that accepts tasks and runs a Strands agent using Amazon Bedrock and the Amazon Bedrock AgentCore Browser.

## How it works

1. `POST /v1/invoke` validates a JSON message and requires the `X-API-Key` header.
2. The service creates a Bedrock model client with a 1,024-token output limit and gives the agent a lazy Playwright browser tool. The harness's other built-in tools are disabled to avoid unnecessary tool/model calls.
3. Strands Harness answers ordinary prompts directly. If a task needs website interaction or current website content, the agent can call the async Playwright browser tool, which starts an ephemeral AgentCore Browser session on demand and keeps browser operations on the agent's event loop.
4. The service returns the agent's text response and closes any browser resources it opened.

Each request gets a new agent. A browser session is created only when the agent uses the browser tool; browser state and console logins do not persist across requests. The request body must not contain passwords, MFA codes, session cookies, or other credentials. Browser actions are guided by the agent instructions, but those instructions are not a security boundary; do not expose this service publicly without appropriate authentication, network controls, and human approval for consequential actions.

## Repository layout

- [app/main.py](./app/main.py) defines the FastAPI endpoints, API-key check, browser tool, and per-request agent lifecycle.
- [requirements.in](./requirements.in) lists direct dependencies; [requirements.txt](./requirements.txt) contains pinned dependencies used by Docker.
- [Dockerfile](./Dockerfile) installs dependencies and starts Uvicorn as a non-root user.
- [swagger.yaml](./swagger.yaml) describes the HTTP API and supplies the image version used by the Makefile.
- [Makefile](./Makefile) provides dependency compilation and image build/publish helpers.
- [tests/test_api.py](./tests/test_api.py) covers the API routes and authentication behavior.
- [infra/slack-events.tf](./infra/slack-events.tf) provisions the durable Slack event queue, dead-letter queue, and idempotency table.

## Requirements

- Python 3.12 for local development (the Docker image uses Python 3.12)
- An AWS identity available to the process through the AWS SDK credential chain, preferably an IAM role
- Amazon Bedrock access to the configured model
- IAM permissions for invoking that model and starting/stopping and connecting to an AgentCore Browser session
- Docker for container builds

See the [AgentCore Browser guide](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/browser-tool.html) for current browser-region and IAM requirements. Do not put AWS credentials or web-console credentials in this repository or in API requests.

## Configure and run locally

Create and activate a virtual environment, then install the pinned dependencies:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Set the API key and, optionally, the AWS region and model ID:

```bash
export AGENT_API_KEY='replace-with-a-long-random-secret'
export AWS_REGION='us-east-1'
export BEDROCK_MODEL_ID='us.amazon.nova-2-lite-v1:0'
```

`AGENT_API_KEY` is required for `/v1/invoke`; if it is unset, the endpoint responds with `503`. The region defaults to `us-east-1` (`AWS_REGION` takes precedence over `AWS_DEFAULT_REGION`), and the model defaults to `us.amazon.nova-2-lite-v1:0`. AWS credentials are not accepted by the API; configure them for the server process using your organization's normal AWS identity method.

Start the development server:

```bash
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

- Health check: `http://127.0.0.1:8000/health`
- Interactive API documentation: `http://127.0.0.1:8000/docs`
- Generated OpenAPI document: `http://127.0.0.1:8000/openapi.json`
- The checked-in API description is [swagger.yaml](./swagger.yaml).

## Logs

The app writes request method, path, status, duration, and a generated request ID to the Uvicorn logs. Agent logs include the selected Bedrock region/model and lifecycle timings; throttling errors are identified by request ID. Request bodies, API keys, browser content, and browser inputs are not logged by the app. In Docker, view output with:

```bash
docker logs -f agent-portfolio
```

Use the `X-Request-ID` response header to match completed requests to their server log entries. For unhandled exceptions, the app logs the generated ID before re-raising; Uvicorn's generated 500 response may not include that header.

## API usage

Send a task as a JSON `message` and include the API key in the `X-API-Key` header:

```bash
curl -X POST http://127.0.0.1:8000/v1/invoke \
  -H "X-API-Key: $AGENT_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"message":"Open https://example.com and summarize the page"}'
```

Successful responses have this shape:

```json
{"response": "The page says ..."}
```

Messages must contain non-whitespace text and be no longer than 10,000 characters. Browser page text returned to the agent is limited to 12,000 characters. Requests missing or using an invalid API key receive `401`; invalid request bodies receive `422`.

## Slack integration

The optional Slack Events API integration accepts bot mentions in one configured workspace and replies in the original message thread. It is disabled when none of the five required Slack settings are present; partial configuration prevents the application from starting. It does not enable direct messages, session history, or long-term memory.

1. Deploy the queue and event-state table using CloudFormation. The current `infra/slack-events.tf` file contains CloudFormation YAML despite its extension.

   ```bash
   aws cloudformation deploy \
     --template-file infra/slack-events.tf \
     --stack-name agent-portfolio-slack-events
   ```

   Use the stack outputs for `SLACK_EVENTS_QUEUE_URL` and `SLACK_JOBS_TABLE`. The queue has a dead-letter queue after five unsuccessful deliveries; monitor and review that queue.

2. In [Slack app settings](https://api.slack.com/apps), enable Socket Mode and Event Subscriptions. Subscribe to the bot event `app_mention` and grant `app_mentions:read` and `chat:write`. See [the app manifest](./infra/slack-manifest.json) for these settings. Install the app in one workspace and reinstall after scope changes. Under Basic Information, generate an app-level token with `connections:write`. Switching to Socket Mode stops HTTP delivery, so coordinate the switch with service startup.

3. Configure the following values as runtime environment variables/secrets:

   - `SLACK_APP_TOKEN`: app-level token (`xapp-...`) with `connections:write`
   - `SLACK_BOT_TOKEN`: installed app's bot token
   - `SLACK_TEAM_ID`: the one allowed workspace ID
   - `SLACK_EVENTS_QUEUE_URL`: queue URL from CloudFormation
   - `SLACK_JOBS_TABLE`: table name from CloudFormation
   - `SLACK_ALLOWED_CHANNEL_IDS`: optional comma-separated allowlist; unset means any channel where the bot is mentioned and installed
   - `SLACK_USER_REQUESTS_PER_MINUTE`: optional positive integer per-user limit; defaults to `10`

   The process also needs the application's existing AWS permissions plus `sqs:SendMessage`, `sqs:ReceiveMessage`, `sqs:DeleteMessage`, and `sqs:ChangeMessageVisibility` on the event queue, and `dynamodb:GetItem`, `dynamodb:PutItem`, and `dynamodb:UpdateItem` on the jobs table. Use the AWS SDK credential chain or a runtime role; never put tokens in source control or an image.

4. Allow outbound HTTPS and secure WebSockets to Slack. Restart Uvicorn with the updated environment. Invite the bot to an allowed channel and mention it to check for a threaded reply. No public Slack endpoint, Request URL, or signing secret is required.

FastAPI opens the Socket Mode connection at startup and closes it on shutdown. Mention events are queued before being acknowledged; a worker then calls the same agent used by `/v1/invoke` and posts a plain-text, bounded response into the source thread. Event IDs are deduplicated in DynamoDB, and an agent response is stored until Slack accepts the reply so a retry does not repeat the model call. A crash after Slack accepts a reply but before the job is marked complete can still cause a duplicate reply.

The queue and table contain user prompts and, temporarily, agent responses. SQS and DynamoDB server-side encryption are enabled by the template; queue messages can remain for up to 14 days (including in the dead-letter queue), while DynamoDB removes completed response text and expires job records after 30 days (DynamoDB TTL deletion is asynchronous). Restrict access to both resources and define any additional retention requirements before production use. Logs include event IDs and error types, not message content or secret values.

The worker processes one job at a time per application replica. A DynamoDB fixed-window counter enforces `SLACK_USER_REQUESTS_PER_MINUTE` per user across replicas. Restrict channels with `SLACK_ALLOWED_CHANNEL_IDS`; scaling replicas still increases possible concurrent Bedrock calls across different users, so account for model quotas.

## Build and run with Docker

Build the image from the repository root:

```bash
docker build -t agent-portfolio:0.1.16 .
```

Run it with the API key and AWS region configured:

```bash
docker run --rm -p 8000:8000 \
  -e AGENT_API_KEY \
  -e AWS_REGION=us-east-1 \
  -e BEDROCK_MODEL_ID=us.amazon.nova-2-lite-v1:0 \
  agent-portfolio:0.1.16
```

The image installs `libatomic1`, a native library required by Playwright's Node driver. The container runs as a non-root user and starts Uvicorn on port `8000`. Change the region/model values if needed. The container also needs AWS credentials through an appropriate runtime role or the AWS SDK credential chain. Do not bake credentials into the image; use a role for deployed workloads.

The `make build` target derives the image tag from `swagger.yaml` and the current Git commit, and builds for `linux/x86_64`; it requires Docker, Git, and `yq`. `make build_no_cache` builds without Docker's cache. `make publish` and `make latest` push images to the configured Docker Hub repository—review the target and registry credentials before running them.

## Tests and dependency updates

Run the API tests with the standard library test runner:

```bash
python -m unittest discover -s tests -v
```

`requirements.in` lists top-level dependencies; `requirements.txt` is the pinned install file. `make compile` snapshots the current `requirements.txt` to `requirements-dev.txt`, then compiles a new `requirements.txt` from `requirements.in` using `pip-compile`. Use a current `pip-tools` release compatible with the installed `pip` version when compiling.
