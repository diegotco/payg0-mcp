"""
Thin HTTP client for the public Payg0 API.

This MCP server has no database and no business logic of its own: every tool
forwards the user's API key to the Payg0 API, which is the only authority
that validates it. The server never stores or logs the key.
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Mapping
from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ToolError

# At INFO level httpx logs the full URL of every request, including query
# params (e.g. the email searched in lookup_user). User data must stay out of
# the server logs.
logging.getLogger("httpx").setLevel(logging.WARNING)

API_URL = os.environ.get("PAYG0_API_URL", "https://api.payg0.io").rstrip("/") + "/api/v1"
TIMEOUT = httpx.Timeout(15.0, connect=5.0)
KEY_PREFIX = "pyg0_"
IDEMPOTENCY_HEADER = "Idempotency-Key"
RETRY_DELAY = 1.0  # seconds before the single retry


def resolve_api_key(headers: Mapping[str, str] | None) -> str:
    """
    Returns the user's API key.

    - HTTP transport: from the `X-API-Key` or `Authorization: Bearer <key>` header.
    - stdio transport: from the `PAYG0_API_KEY` environment variable.

    Only the format is checked. Whether the key is valid is decided by the Payg0 API.
    """
    key = ""
    if headers is not None:
        # HTTP header names are case-insensitive; normalize them.
        lowered = {k.lower(): v for k, v in headers.items()}
        key = lowered.get("x-api-key", "")
        if not key:
            auth = lowered.get("authorization", "")
            if auth.lower().startswith("bearer "):
                key = auth[7:]
    else:
        key = os.environ.get("PAYG0_API_KEY", "")

    key = key.strip()
    if not key:
        raise ToolError(
            "Missing Payg0 API key. Set it in your MCP client with the 'X-API-Key' header. "
            "You can create one at payg0.io → \"My profile\" (\"Mi perfil\" in Spanish) → \"API & Dev\"."
        )
    if not key.startswith(KEY_PREFIX):
        raise ToolError(f"The API key has an unexpected format (it must start with '{KEY_PREFIX}').")
    return key


def _retry_hint(idempotency_key: str | None) -> str:
    """For a payment whose result is unknown: how to retry it without creating it twice."""
    if idempotency_key is None:
        return ""
    return (
        " The payment request may or may not have been created. To find out without creating it"
        f' twice, call send_payment again with the same details and idempotency_key "{idempotency_key}".'
    )


def _error_message(response: httpx.Response, idempotency_key: str | None = None) -> str:
    """Turns API errors into clear messages for the agent."""
    try:
        detail = response.json().get("detail")
    except Exception:
        detail = None

    status = response.status_code
    code = detail.get("error_code") if isinstance(detail, dict) else None
    if code == "IDEMPOTENCY_KEY_IN_PROGRESS":
        return (
            "Payg0 is still processing this payment request. Do not create a new one: wait a few"
            " seconds, then call send_payment again with the same details and idempotency_key"
            f' "{idempotency_key}" to get its result.'
        )
    if code == "IDEMPOTENCY_KEY_REUSED":
        return (
            "This idempotency_key was already used for a different payment request, so nothing was"
            " created. For a new payment, call send_payment without idempotency_key."
        )
    if status == 401:
        return "The API key is invalid or has been revoked. Create a new one at payg0.io."
    if status == 404:
        # e.g. {"error_code": "RECIPIENT_NOT_FOUND", "message": ...}
        if isinstance(detail, dict) and isinstance(detail.get("message"), str):
            return detail["message"]
        return detail if isinstance(detail, str) and detail else "The requested resource was not found."
    if status == 429:
        return "Too many requests. Wait a minute before trying again."
    if status >= 500:
        return "Payg0 is unavailable right now. Try again later." + _retry_hint(idempotency_key)
    if isinstance(detail, str):
        return detail
    # Limit errors arrive as an object: {"error_code": ..., "message": ...}
    if isinstance(detail, dict) and isinstance(detail.get("message"), str):
        return detail["message"]
    return f"Payg0 error (HTTP {status})."


async def request(
    method: str,
    path: str,
    api_key: str,
    *,
    params: dict[str, Any] | None = None,
    json: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> Any:
    """
    Calls the Payg0 API and returns the JSON body, or raises ToolError.

    With an idempotency_key, the request carries it as the Idempotency-Key
    header and is retried once, with the same key, after a timeout, a
    connection error or a 5xx. Payg0 answers a repeat with the first request's
    result, so a retry never creates a second payment. A 4xx is never retried.
    """
    clean_params = {k: v for k, v in (params or {}).items() if v is not None}
    headers = {"X-API-Key": api_key, "User-Agent": "payg0-mcp"}
    if idempotency_key is not None:
        headers[IDEMPOTENCY_HEADER] = idempotency_key
    attempts = 2 if idempotency_key is not None else 1

    for attempt in range(1, attempts + 1):
        last = attempt == attempts
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                response = await client.request(
                    method, f"{API_URL}{path}", headers=headers, params=clean_params, json=json,
                )
        # `from None` avoids chaining the httpx exception, which carries the
        # request (including the X-API-Key header) and could end up in logs.
        except httpx.TimeoutException:
            if last:
                raise ToolError("Payg0 took too long to respond. Try again." + _retry_hint(idempotency_key)) from None
        except httpx.HTTPError:
            if last:
                raise ToolError("Could not connect to Payg0. Try again later." + _retry_hint(idempotency_key)) from None
        else:
            if response.status_code < 500 or last:
                break
        await asyncio.sleep(RETRY_DELAY)

    if response.is_error:
        raise ToolError(_error_message(response, idempotency_key))
    return response.json()
