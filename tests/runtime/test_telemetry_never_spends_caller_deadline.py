"""Telemetry must not spend its caller's deadline.

Failure this pins: ``LangfuseTrace`` was documented as fire-and-forget but awaited
every POST. ``arif_judge`` makes three of them inside an 8 s budget, so a slow
collector produced "LATENCY_TIMEOUT ... NO VERDICT RENDERED" for judgments whose
own work takes milliseconds.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from arifosmcp import memory_engine


def _tracer(monkeypatch, handler) -> memory_engine.LangfuseTrace:
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    tracer = memory_engine.LangfuseTrace(base_url="http://collector.test")
    tracer._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=15.0)
    return tracer


@pytest.mark.asyncio
async def test_slow_collector_does_not_delay_the_caller(monkeypatch):
    async def never_answers(_request):
        await asyncio.sleep(3)
        return httpx.Response(200)

    tracer = _tracer(monkeypatch, never_answers)
    started = time.monotonic()
    root = await tracer.trace("888_JUDGE")
    await root.span("deliberate")
    await root.end()
    assert time.monotonic() - started < 0.5
    tracer._sender.cancel()


@pytest.mark.asyncio
async def test_events_still_arrive_and_in_order(monkeypatch):
    seen: list[str] = []

    async def collect(request):
        seen.extend(e["type"] for e in json.loads(request.content)["batch"])
        return httpx.Response(207)

    tracer = _tracer(monkeypatch, collect)
    root = await tracer.trace("888_JUDGE")
    await root.span("deliberate")
    await root.end()
    await tracer.close()
    assert seen == ["trace-create", "span-create", "observation-update"]


@pytest.mark.asyncio
async def test_dead_collector_is_bounded_counted_and_silent(monkeypatch):
    async def never_answers(_request):
        await asyncio.sleep(3)
        return httpx.Response(200)

    monkeypatch.setattr(memory_engine, "_MAX_QUEUED_BATCHES", 3)
    monkeypatch.setattr(memory_engine, "_CLOSE_FLUSH_SECONDS", 0.05)
    tracer = _tracer(monkeypatch, never_answers)
    for _ in range(10):
        await tracer.trace("888_JUDGE")
    assert len(tracer._queue) <= 3
    assert tracer.dropped >= 6
    started = time.monotonic()
    await tracer.close()
    assert time.monotonic() - started < 1.0


@pytest.mark.asyncio
async def test_one_failed_post_does_not_stop_the_next(monkeypatch):
    calls: list[int] = []

    async def fails_once(_request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("collector down")
        return httpx.Response(207)

    tracer = _tracer(monkeypatch, fails_once)
    await tracer.trace("first")
    await tracer.trace("second")
    await tracer.close()
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_judge_with_a_slow_collector_keeps_its_whole_budget(monkeypatch):
    """End to end: the exact shape that timed out in the contrast experiment."""
    from arifosmcp.runtime import tools as runtime_tools

    async def never_answers(_request):
        await asyncio.sleep(3)
        return httpx.Response(200)

    tracer = _tracer(monkeypatch, never_answers)
    monkeypatch.setattr(runtime_tools, "_LANGFUSE_TRACER", tracer)
    started = time.monotonic()
    result = await runtime_tools._arif_judge_deliberate_tool(
        mode="judge", candidate="Read-only claim check.", session_id="SEAL-test"
    )
    assert time.monotonic() - started < 3.0
    assert result
    tracer._sender.cancel()
