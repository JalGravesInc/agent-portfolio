from __future__ import annotations

import os
import secrets
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, field_validator

if TYPE_CHECKING:
    from playwright.sync_api import Page

DEFAULT_REGION = "us-east-1"
DEFAULT_MODEL_ID = "us.amazon.nova-2-lite-v1:0"
MAX_MESSAGE_LENGTH = 10_000
MAX_PAGE_TEXT_LENGTH = 12_000

api_key_header = APIKeyHeader(
    name="X-API-Key",
    scheme_name="ApiKeyAuth",
    auto_error=False,
)
app = FastAPI(title="Agent Portfolio API", version="0.1.16")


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


def create_browser_tool(page: Page):
    from strands import tool

    @tool
    def browser(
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
            page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            return f"Page title: {page.title()}\nURL: {page.url}"

        if action in {"click", "fill"}:
            if not selector or len(selector) > 500:
                raise ValueError("Provide a CSS selector no longer than 500 characters")
            element = page.locator(selector)
            if action == "click":
                element.click(timeout=15_000)
                return f"Clicked selector: {selector}"
            if text is None or len(text) > MAX_MESSAGE_LENGTH:
                raise ValueError("Provide fill text no longer than 10000 characters")
            element.fill(text, timeout=15_000)
            return f"Filled selector: {selector}"

        if action == "read":
            if selector is not None and len(selector) > 500:
                raise ValueError("CSS selector must not exceed 500 characters")
            content = page.locator(selector or "body").inner_text(timeout=15_000)
            return content[:MAX_PAGE_TEXT_LENGTH]

        raise ValueError(f"Unsupported browser action: {action}")

    return browser


def run_agent(message: str) -> str:
    from bedrock_agentcore.tools.browser_client import browser_session
    from playwright.sync_api import sync_playwright
    from strands.models import BedrockModel
    from strands_harness import create_harness
    from strands.tools.executors import SequentialToolExecutor

    region = os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", DEFAULT_REGION))
    model = BedrockModel(
        model_id=os.getenv("BEDROCK_MODEL_ID", DEFAULT_MODEL_ID),
        region_name=region,
        max_tokens=1024,
    )

    with browser_session(region) as browser_client:
        websocket_url, headers = browser_client.generate_ws_headers()
        with sync_playwright() as playwright:
            browser_connection = playwright.chromium.connect_over_cdp(
                websocket_url,
                headers=headers,
            )
            try:
                page = browser_connection.contexts[0].pages[0]
                agent = create_harness(
                    model=model,
                    tools=[create_browser_tool(page)],
                    instructions=(
                        "Use the browser for interactive web tasks. Never request, "
                        "reveal, or store passwords, MFA codes, or session cookies. "
                        "Do not submit purchases or make irreversible changes; "
                        "explain what requires human action."
                    ),
                    builtin_tools={
                        "shell": False,
                        "read": False,
                        "write": False,
                        "edit": False,
                    },
                    tool_executor=SequentialToolExecutor(),
                    memory=False,
                    session=False,
                    skills=False,
                )
                result = agent(message)
            finally:
                browser_connection.close()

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
def invoke_agent(request: AgentRequest) -> AgentResponse:
    return AgentResponse(response=run_agent(request.message))
