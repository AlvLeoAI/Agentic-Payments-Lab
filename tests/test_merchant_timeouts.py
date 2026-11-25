"""Gap 9: every merchant call has its own limit, per route.

The limits are shortened so no test waits for the 5-second default. A stalled
merchant is either a handler that does not return or a real lock held on the
merchant's database. Nothing here is retried.
"""

import asyncio
import sqlite3
import threading
import time
from contextlib import closing, contextmanager

import pytest
from conftest import authorize
from fastapi import FastAPI
from test_buyer_agent import SequenceModel, authority, buy_quote, drive

from agentic_payments_lab import storage
from agentic_payments_lab.buyer_agent.scripted import final_response, tool_response
from agentic_payments_lab.coordinator import Checkpoint
from agentic_payments_lab.provider import MERCHANT_TIMEOUTS, MerchantClient, MerchantTimeout

QUOTE = tool_response("get_quote", {"service_id": "report-standard"}, "quote")
SHORT = 0.3
ROUTES = [("GET", "/services"), ("POST", "/quotes"), ("POST", "/resources")]


@contextmanager
def merchant_lock(runtime):
    """Another writer holds the merchant's database."""
    with closing(sqlite3.connect(runtime.provider.db.path, isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            holder.execute("ROLLBACK")


@pytest.fixture
def waits(monkeypatch):
    seen, real = [], sqlite3.connect

    def connect(*args, **kwargs):
        if "timeout" in kwargs:
            seen.append(kwargs["timeout"])
        return real(*args, **kwargs)

    monkeypatch.setattr(storage.sqlite3, "connect", connect)
    return seen


def test_every_route_has_a_limit_and_overrides_are_bounded():
    app = FastAPI()
    assert set(MERCHANT_TIMEOUTS) == {route for _, route in ROUTES}
    assert MerchantClient(app).timeouts == MERCHANT_TIMEOUTS
    assert MerchantClient(app, timeouts={"/quotes": 1}).timeouts == {
        **MERCHANT_TIMEOUTS,
        "/quotes": 1,
    }
    for invalid in ({"/quotes": 0}, {"/quotes": 31}, {"/resources": -1}, {"/other": 1}):
        with pytest.raises(ValueError):
            MerchantClient(app, timeouts=invalid)


@pytest.mark.parametrize(("method", "route"), ROUTES)
@pytest.mark.parametrize("handler", ["coroutine", "thread"])
def test_stalled_merchant_call_ends_at_its_own_limit(method, route, handler):
    app, calls, release = FastAPI(), [], threading.Event()

    async def stalled_coroutine():
        calls.append(route)
        await asyncio.Event().wait()

    def stalled_thread():
        calls.append(route)
        release.wait(10)

    app.add_api_route(
        route, stalled_coroutine if handler == "coroutine" else stalled_thread, methods=[method]
    )
    client = MerchantClient(app, timeouts={route: SHORT})

    async def scenario():
        started = time.monotonic()
        with pytest.raises(MerchantTimeout):
            await client.request(method, route, None if method == "GET" else {})
        return time.monotonic() - started

    try:
        elapsed = asyncio.run(scenario())
    finally:
        release.set()
    assert SHORT <= elapsed < 3
    assert calls == [route]  # One request: the stalled call is not sent again.


def test_merchant_lock_wait_is_capped_by_the_call_limit(runtime, request_data, waits):
    authorize(runtime)
    runtime.merchant.timeouts["/quotes"] = SHORT
    del waits[:]
    started = time.monotonic()
    with merchant_lock(runtime), pytest.raises(MerchantTimeout):
        asyncio.run(runtime.coordinator.quote(request_data))
    assert time.monotonic() - started < 3  # The store's configured wait is 30 seconds.
    assert waits and max(waits) <= SHORT


def test_quote_timeout_ends_the_agent_run_as_timeout(runtime, tmp_path):
    authorize(runtime)
    runtime.merchant.timeouts["/quotes"] = SHORT
    started = time.monotonic()
    with merchant_lock(runtime):
        result = drive(
            runtime, tmp_path, model=SequenceModel([QUOTE, buy_quote, final_response("late")])
        )
    assert time.monotonic() - started < 10  # The run deadline is 30 seconds.
    assert result.termination == "timeout"
    assert (result.events[-1].tool, result.events[-1].outcome) == ("get_quote", "timeout")
    assert result.purchase.payment_state == "not_started"
    assert runtime.ledger.budget("grant").reserved == 0
    assert authority(runtime) == (0, 0, 0)


def test_delivery_timeout_keeps_the_settlement_and_is_not_retried(prepared):
    runtime, request, quote = prepared
    runtime.merchant.timeouts["/resources"] = SHORT
    held = []

    def checkpoint(reached):
        if reached == Checkpoint.AFTER_SETTLEMENT:
            holder = sqlite3.connect(runtime.provider.db.path, isolation_level=None)
            holder.execute("BEGIN IMMEDIATE")
            held.append(holder)

    runtime.coordinator.checkpoint = checkpoint
    started = time.monotonic()
    try:
        outcome = asyncio.run(runtime.buyer("task").purchase(request, quote))
    finally:
        for holder in held:
            holder.execute("ROLLBACK")
            holder.close()
    assert time.monotonic() - started < 3
    assert (outcome.payment_state, outcome.delivery_state) == ("settled", "failed")
    budget = runtime.ledger.budget("grant")
    assert (budget.reserved, budget.spent) == (0, 10_000)
    assert runtime.payments.execute.call_count == 1
    assert authority(runtime) == (1, 1, 10_000)
    # The operator retrieves the paid resource; nothing is charged again.
    runtime.coordinator.checkpoint = lambda reached: None
    recovered = asyncio.run(runtime.coordinator.reconcile("task"))
    assert recovered.delivery_state == "delivered"
    assert runtime.payments.execute.call_count == 1
    assert authority(runtime) == (1, 1, 10_000)
