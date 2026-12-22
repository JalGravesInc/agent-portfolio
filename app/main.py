from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, AsyncGenerator, Awaitable, Callable, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, field_validator

from app.slack_integration import SlackIntegration

if TYPE_CHECKING:
    from playwright.async_api import Page

DEFAULT_REGION = "us-east-1"
DEFAULT_MODEL_ID = "us.amazon.nova-2-lite-v1:0"
MAX_MESSAGE_LENGTH = 10_000
MAX_PAGE_TEXT_LENGTH = 12_000

logger = logging.getLogger(__name__)
api_key_header = APIKeyHeader(
    name="X-API-Key",
    scheme_name="ApiKeyAuth",
    auto_error=False,
)


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
    integration = SlackIntegration.from_env(run_agent)
    if integration is None:
        yield
        return

    try:
        await integration.connect()
        worker = asyncio.create_task(integration.run_worker(), name="slack-queue-worker")
        try:
            yield
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
    finally:
        await integration.close()


app = FastAPI(
    title="Agent Portfolio API",
    version="0.1.16",
    lifespan=lifespan,
)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    request_id = uuid4().hex
    request.state.request_id = request_id
    started_at = time.perf_counter()

    try:
        response = await call_next(request)
    except Exception as exc:
        duration_ms = (time.perf_counter() - started_at) * 1000
        logger.error(
            "request failed request_id=%s method=%s path=%s duration_ms=%.2f error_type=%s",
            request_id,
            request.method,
            request.url.path,
            duration_ms,
            type(exc).__name__,
        )
        raise

    duration_ms = (time.perf_counter() - started_at) * 1000
    response.headers["X-Request-ID"] = request_id
    logger.info(
        "request completed request_id=%s method=%s path=%s status_code=%d duration_ms=%.2f",
        request_id,
        request.method,
        request.url.path,
        response.status_code,
        duration_ms,
    )
    return response


class AgentRequest(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_LENGTH)

    @field_validator("message")
    @classmethod
    def reject_blank_message(cls, value: str) -> str:
        message = value.strip()
        if not message:
            raise ValueError("message must not be blank")
        return message


class AgentResponse(BaseModel):
    response: str


def require_api_key(api_key: str | None = Depends(api_key_header)) -> None:
    expected_api_key = os.getenv("AGENT_API_KEY")
    if not expected_api_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API authentication is not configured",
        )
    if not expected_api_key.isascii():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API authentication is misconfigured",
        )
    if (
        api_key is None
        or not api_key.isascii()
        or not secrets.compare_digest(api_key, expected_api_key)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key",
        )


def create_browser_tool(get_page: Callable[[], Awaitable[Page]]):
    from strands import tool

    @tool
    async def browser(
        action: Literal["navigate", "click", "fill", "read"],
        url: str | None = None,
        selector: str | None = None,
        text: str | None = None,
    ) -> str:
        """Interact with the current browser page.

        Use navigate with an HTTP(S) URL, click with a CSS selector, fill with a
        CSS selector and text, or read with an optional CSS selector.
        """
        if action == "navigate":
            if not url or len(url) > 2048:
                raise ValueError("Provide a URL no longer than 2048 characters")
            parsed_url = urlsplit(url)
            if (
                parsed_url.scheme not in {"http", "https"}
                or not parsed_url.netloc
                or parsed_url.username
                or parsed_url.password
            ):
                raise ValueError("URL must be HTTP(S) and must not contain credentials")
            page = await get_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            return f"Page title: {await page.title()}\nURL: {page.url}"

        if action in {"click", "fill"}:
            if not selector or len(selector) > 500:
                raise ValueError("Provide a CSS selector no longer than 500 characters")
            page = await get_page()
            element = page.locator(selector)
            if action == "click":
                await element.click(timeout=15_000)
                return f"Clicked selector: {selector}"
            if text is None or len(text) > MAX_MESSAGE_LENGTH:
                raise ValueError("Provide fill text no longer than 10000 characters")
            await element.fill(text, timeout=15_000)
            return f"Filled selector: {selector}"

        if action == "read":
            if selector is not None and len(selector) > 500:
                raise ValueError("CSS selector must not exceed 500 characters")
            page = await get_page()
            content = await page.locator(selector or "body").inner_text(timeout=15_000)
            return content[:MAX_PAGE_TEXT_LENGTH]

        raise ValueError(f"Unsupported browser action: {action}")

    return browser


async def run_agent(message: str, request_id: str) -> str:
    from bedrock_agentcore.tools.browser_client import browser_session
    from playwright.async_api import async_playwright
    from strands.models import BedrockModel, CacheConfig
    from strands_harness import create_harness
    from strands.tools.executors import SequentialToolExecutor
    from strands.types.exceptions import ModelThrottledException

    region = os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", DEFAULT_REGION))
    model_id = os.getenv("BEDROCK_MODEL_ID", DEFAULT_MODEL_ID)
    started_at = time.perf_counter()
    logger.info(
        "agent invocation started request_id=%s region=%s model_id=%s",
        request_id,
        region,
        model_id,
    )
    model = BedrockModel(
        model_id=model_id,
        region_name=region,
        max_tokens=1024,
        cache_config=CacheConfig(strategy="auto", tools_ttl=True),
    )

    browser_resources = AsyncExitStack()
    browser_page: Page | None = None
    browser_session_started = False
    browser_connection_started = False

    async def get_browser_page() -> Page:
        nonlocal browser_page, browser_session_started, browser_connection_started
        if browser_page is None:
            browser_client = browser_resources.enter_context(browser_session(region))
            browser_session_started = True
            logger.info("browser session started request_id=%s", request_id)
            websocket_url, headers = browser_client.generate_ws_headers()
            playwright = await browser_resources.enter_async_context(async_playwright())
            browser_connection = await playwright.chromium.connect_over_cdp(
                websocket_url,
                headers=headers,
            )
            browser_resources.push_async_callback(browser_connection.close)
            browser_connection_started = True
            browser_page = browser_connection.contexts[0].pages[0]
        return browser_page

    try:
        async with browser_resources:
            agent = create_harness(
                model=model,
                tools=[create_browser_tool(get_browser_page)],
                instructions=(
                    "Answer ordinary questions directly without using the browser. "
                    "Use the browser only when the task requires interacting with or "
                    "retrieving current information from a website. Never request, "
                    "reveal, or store passwords, MFA codes, or session cookies. Do not "
                    "submit purchases or make irreversible changes; explain what "
                    "requires human action."
                ),
                builtin_tools={"*": False},
                caching=False,
                tool_executor=SequentialToolExecutor(),
                memory=False,
                session=False,
                skills=False,
            )
            try:
                result = await agent.invoke_async(message)
            except ModelThrottledException:
                logger.warning(
                    "Bedrock throttled agent invocation request_id=%s region=%s model_id=%s",
                    request_id,
                    region,
                    model_id,
                )
                raise
    finally:
        if browser_connection_started:
            logger.info("browser connection closed request_id=%s", request_id)
        if browser_session_started:
            logger.info("browser session closed request_id=%s", request_id)

    logger.info(
        "agent invocation completed request_id=%s duration_ms=%.2f",
        request_id,
        (time.perf_counter() - started_at) * 1000,
    )
    content = result.message.get("content", [])
    response_text = "\n".join(
        block["text"]
        for block in content
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    ).strip()
    if not response_text:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The agent returned no text response",
        )
    return response_text


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/v1/invoke",
    response_model=AgentResponse,
    dependencies=[Depends(require_api_key)],
)
async def invoke_agent(http_request: Request, request: AgentRequest) -> AgentResponse:
    logger.info("invoking agent")
    request_id = getattr(http_request.state, "request_id", "unknown")
    return AgentResponse(response=await run_agent(request.message, request_id))
