"""
The MCP server against Payg0's API v2 (ledger piece 2c): every tool calls
/api/v2 and passes v2's answers (amounts as strings, no "_str" twins) to the
agent unchanged; cancel_payment sends an Idempotency-Key like send_payment;
amounts always go out as v2 accepts them; the tools' inputs did not change.
The Payg0 API is simulated with httpx.MockTransport: nothing touches the network.
"""
import json
import uuid

import httpx
import pytest
from mcp import Client

from payg0_mcp import client
from payg0_mcp.server import mcp

VALID_KEY = "pyg0_test_abc123"
TX_ID = "7a9e2f10-0000-4000-8000-000000000001"
INTENT_ID = "3f1c1b9e-0000-4000-8000-000000000000"

# What API v2 answers (amounts are strings everywhere).
BALANCE = {"balance": "1000.00", "held_balance": "100.00", "available_balance": "900.00", "currency": "MXN"}
TX = {"id": TX_ID, "amount": "100.00", "currency": "MXN", "status": "PENDING", "receiver_email": "ana@example.com",
      "expires_at": "2026-12-06T18:02:00+00:00"}
HISTORY = {"transactions": [TX], "total": 1, "page": 1, "limit": 20}
LOOKUP = {"found": True, "user": {"nickname": "carlos", "display_name": "Carlos L."}}
VALIDATE = {"valid": True, "tier": 0, "tier_label": "Basic account", "amount": "150.50", "recipient": "@carlos",
            "limits": {"max_single_tx": "1500.00", "max_balance": "8000.00", "max_monthly_deposit": "8000.00",
                       "max_monthly_withdrawal": "8000.00"},
            "monthly_withdrawals_used": "0.00", "monthly_withdrawals_remaining": "8000.00"}
INTENT = {"id": INTENT_ID, "status": "AWAITING_CONFIRMATION", "amount": "250.00",
          "confirm_url": f"https://api.payg0.io/confirm-payment/{INTENT_ID}"}
CANCELLED = {**TX, "status": "CANCELLED"}


@pytest.fixture
def v2(monkeypatch):
    """Simulated API v2: answers by path, or with queued outcomes; records every request."""
    calls: list[httpx.Request] = []
    by_path: dict[str, httpx.Response] = {}
    queue: list[httpx.Response | Exception] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if queue:
            outcome = queue.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return by_path.get(request.url.path, httpx.Response(404, json={"detail": "Not found"}))

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(client, "RETRY_DELAY", 0)
    monkeypatch.setenv("PAYG0_API_KEY", VALID_KEY)
    return calls, by_path, queue


@pytest.mark.parametrize("tool, args, path, answer", [
    ("get_balance", {}, "/api/v2/wallet/balance", BALANCE),
    ("get_history", {}, "/api/v2/payments/history", HISTORY),
    ("get_transaction", {"transaction_id": TX_ID}, f"/api/v2/payments/{TX_ID}", TX),
    ("lookup_user", {"query": "@carlos"}, "/api/v2/users/lookup", LOOKUP),
    ("validate_payment", {"recipient": "@carlos", "amount": "150.50"}, "/api/v2/payments/validate", VALIDATE),
    ("check_payment_status", {"payment_id": INTENT_ID}, f"/api/v2/payments/intents/{INTENT_ID}", INTENT),
    ("cancel_payment", {"transaction_id": TX_ID}, f"/api/v2/payments/{TX_ID}/cancel", CANCELLED),
])
async def test_every_tool_calls_v2_and_passes_its_answer_unchanged(v2, tool, args, path, answer):
    calls, by_path, _ = v2
    by_path[path] = httpx.Response(200, json=answer)

    async with Client(mcp) as c:
        result = await c.call_tool(tool, args)

    assert not result.is_error, result.content[0].text
    assert [call.url.path for call in calls] == [path]
    assert result.structured_content == answer      # amounts stay strings, nothing is converted


async def test_send_payment_gets_v2_text_amounts_and_adds_only_next_step(v2):
    calls, by_path, _ = v2
    by_path["/api/v2/payments/intents"] = httpx.Response(201, json=INTENT)

    async with Client(mcp) as c:
        result = await c.call_tool("send_payment", {"recipient": "@carlos", "amount": "250"})

    assert calls[0].url.path == "/api/v2/payments/intents"
    assert json.loads(calls[0].content)["amount"] == "250.00"
    assert result.structured_content["amount"] == "250.00"
    assert set(result.structured_content) == set(INTENT) | {"next_step"}


@pytest.mark.parametrize("given, sent", [("150.5", "150.50"), ("1e2", "100.00"), ("0.1", "0.10"), ("7", "7.00")])
async def test_amounts_always_go_out_as_v2_accepts_them(v2, given, sent):
    calls, by_path, _ = v2
    by_path["/api/v2/payments/validate"] = httpx.Response(200, json=VALIDATE)
    by_path["/api/v2/payments/intents"] = httpx.Response(201, json=INTENT)

    async with Client(mcp) as c:
        await c.call_tool("validate_payment", {"recipient": "@carlos", "amount": given})
        await c.call_tool("send_payment", {"recipient": "@carlos", "amount": given})

    assert [json.loads(call.content)["amount"] for call in calls] == [sent, sent]


# ─── cancel_payment: an Idempotency-Key on every call ────────────────────────

def keys(calls):
    return [call.headers.get("Idempotency-Key") for call in calls]


async def test_cancel_sends_a_new_key_on_each_call(v2):
    calls, by_path, _ = v2
    by_path[f"/api/v2/payments/{TX_ID}/cancel"] = httpx.Response(200, json=CANCELLED)

    async with Client(mcp) as c:
        await c.call_tool("cancel_payment", {"transaction_id": TX_ID})
        await c.call_tool("cancel_payment", {"transaction_id": TX_ID})

    assert all(keys(calls)) and keys(calls)[0] != keys(calls)[1]
    uuid.UUID(keys(calls)[0])


@pytest.mark.parametrize("first", [
    httpx.ConnectError("connection refused"), httpx.ReadTimeout("timed out"), httpx.Response(503, json={"detail": "x"}),
])
async def test_cancel_retries_once_with_the_same_key(v2, first):
    calls, _, queue = v2
    queue += [first, httpx.Response(200, json=CANCELLED)]

    async with Client(mcp) as c:
        result = await c.call_tool("cancel_payment", {"transaction_id": TX_ID})

    assert not result.is_error and result.structured_content["status"] == "CANCELLED"
    assert len(calls) == 2 and keys(calls)[0] == keys(calls)[1]


async def test_cancel_with_unknown_result_points_to_get_transaction(v2):
    calls, _, queue = v2
    queue += [httpx.ReadTimeout("timed out"), httpx.ReadTimeout("timed out")]

    async with Client(mcp) as c:
        result = await c.call_tool("cancel_payment", {"transaction_id": TX_ID})

    message = result.content[0].text
    assert result.is_error and len(calls) == 2
    assert "may or may not have gone through" in message and "get_transaction" in message
    assert "send_payment" not in message and "idempotency_key" not in message
    assert VALID_KEY not in message


async def test_cancel_in_progress_says_wait_and_check(v2):
    calls, _, queue = v2
    queue.append(httpx.Response(409, json={"detail": {"error_code": "IDEMPOTENCY_KEY_IN_PROGRESS", "message": "x"}}))

    async with Client(mcp) as c:
        result = await c.call_tool("cancel_payment", {"transaction_id": TX_ID})

    message = result.content[0].text
    assert "still processing this cancellation" in message and "get_transaction" in message
    assert len(calls) == 1


async def test_a_cancel_4xx_shows_payg0_message_and_is_not_retried(v2):
    calls, _, queue = v2
    queue.append(httpx.Response(400, json={"detail": "Only PENDING transactions can be cancelled"}))

    async with Client(mcp) as c:
        result = await c.call_tool("cancel_payment", {"transaction_id": TX_ID})

    assert result.is_error and result.content[0].text.endswith("Only PENDING transactions can be cancelled")
    assert len(calls) == 1


# ─── What the agent sees did not change ──────────────────────────────────────

# Each tool's input parameters, exactly as on main before v2 (0b56c8d).
EXPECTED_INPUTS = {
    "get_balance": set(),
    "get_history": {"status", "page", "limit"},
    "get_transaction": {"transaction_id"},
    "lookup_user": {"query"},
    "validate_payment": {"recipient", "amount"},
    "cancel_payment": {"transaction_id"},
    "send_payment": {"recipient", "amount", "description", "idempotency_key"},
    "check_payment_status": {"payment_id"},
}


async def test_tool_inputs_are_unchanged():
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}

    assert {name: set(t.input_schema.get("properties", {})) for name, t in tools.items()} == EXPECTED_INPUTS
    assert tools["cancel_payment"].input_schema.get("required") == ["transaction_id"]
