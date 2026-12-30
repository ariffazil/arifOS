"""Telemetry must not spend its caller's deadline.

Failure this pins: ``LangfuseTrace`` was documented as fire-and-forget but awaited
every POST. ``arif_judge`` makes three of them inside an 8 s budget, so a slow
collector produced "LATENCY_TIMEOUT ... NO VERDICT RENDERED" for judgments whose
own work takes milliseconds.

The two synchronous senders made the same promise and froze the event loop for up
to 5 s per trace.
"""

from __future__ import annotations

import asyncio
import contextlib
import queue
import time

import httpx
import pytest

from arifosmcp import memory_engine
from arifosmcp.runtime import telemetry


@pytest.fixture
def collector(monkeypatch):
    """A tracer, and a collector that answers after ``delay`` s or fails on demand."""
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setattr(telemetry, "_trace_queue", queue.Queue(maxsize=256), raising=False)
    monkeypatch.setattr(telemetry, "_trace_thread", None, raising=False)

    class Collector:
        delay = 0.0
        fail_first = False
        calls = 0
        seen: list[str] = []
        tracer = memory_engine.LangfuseTrace(base_url="http://collector.test")

    def receive(batch):
        Collector.calls += 1
        if Collector.fail_first and Collector.calls == 1:
            raise httpx.ConnectError("collector down")
        Collector.seen.extend(event["type"] for event in batch)

    def post(_client, _url, *, json, auth):  # noqa: ARG001
        time.sleep(Collector.delay)
        receive(json["batch"])

    async def post_async(_client, _url, *, json, auth):  # noqa: ARG001
        await asyncio.sleep(Collector.delay)
        receive(json["batch"])

    monkeypatch.setattr(httpx.Client, "post", post)
    monkeypatch.setattr(httpx.AsyncClient, "post", post_async)
    yield Collector
    with contextlib.suppress(queue.Empty):  # leave nothing for the next test's collector
        while True:
            telemetry._trace_queue.get_nowait()


def _wait_until(done, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not done() and time.monotonic() < deadline:
        time.sleep(0.02)


@pytest.mark.asyncio
async def test_slow_collector_does_not_delay_the_caller(collector):
    collector.delay = 1.0
    started = time.monotonic()
    root = await collector.tracer.trace("888_JUDGE")
    await root.span("deliberate")
    await root.end()
    assert time.monotonic() - started < 0.5


@pytest.mark.asyncio
async def test_events_still_arrive_and_in_order(collector):
    root = await collector.tracer.trace("888_JUDGE")
    await root.span("deliberate")
    await root.end()
    _wait_until(lambda: len(collector.seen) >= 3)
    assert collector.seen == ["trace-create", "span-create", "observation-update"]


def test_traces_outlive_the_event_loop_that_queued_them(collector):
    """stdio runs each tool call in its own ``asyncio.run``, which cancels tasks."""
    collector.delay = 0.01

    async def one_call():
        root = await collector.tracer.trace("888_JUDGE")
        await root.end()

    for _ in range(3):
        asyncio.run(one_call())
    _wait_until(lambda: len(collector.seen) >= 6, seconds=2.0)
    assert collector.seen == ["trace-create", "observation-update"] * 3


@pytest.mark.asyncio
async def test_dead_collector_is_bounded_counted_and_silent(collector, monkeypatch):
    collector.delay = 1.0
    monkeypatch.setattr(telemetry, "_trace_queue", queue.Queue(maxsize=3))
    monkeypatch.setattr(telemetry, "traces_dropped", 0)
    for _ in range(10):
        await collector.tracer.trace("888_JUDGE")
    assert telemetry._trace_queue.qsize() <= 3
    assert telemetry.traces_dropped >= 6
    started = time.monotonic()
    telemetry.flush_traces(0.1)
    assert time.monotonic() - started < 0.5


@pytest.mark.asyncio
async def test_close_lets_queued_traces_leave(collector):
    collector.delay = 0.05
    await collector.tracer.trace("888_JUDGE")
    await collector.tracer.close()
    assert collector.seen == ["trace-create"]


@pytest.mark.asyncio
async def test_one_failed_post_does_not_stop_the_next(collector):
    collector.fail_first = True
    await collector.tracer.trace("first")
    await collector.tracer.trace("second")
    _wait_until(lambda: collector.calls >= 2 and collector.seen)
    assert collector.calls == 2
    assert collector.seen == ["trace-create"]


@pytest.mark.asyncio
async def test_judge_with_a_slow_collector_keeps_its_whole_budget(collector, monkeypatch):
    """End to end: the exact shape that timed out in the contrast experiment."""
    from arifosmcp.runtime import tools as runtime_tools

    collector.delay = 3.0
    monkeypatch.setattr(runtime_tools, "_LANGFUSE_TRACER", collector.tracer)
    started = time.monotonic()
    result = await runtime_tools._arif_judge_deliberate_tool(
        mode="judge", candidate="Read-only claim check.", session_id="SEAL-test"
    )
    assert time.monotonic() - started < 3.0
    assert result


@pytest.mark.parametrize("which", ["telemetry", "tools"])
def test_synchronous_senders_do_not_wait_either(which, monkeypatch):
    from arifosmcp.runtime import tools as runtime_tools

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://collector.test")
    monkeypatch.setattr(telemetry, "_trace_queue", queue.Queue(maxsize=256))
    monkeypatch.setattr(telemetry, "_trace_thread", None)
    monkeypatch.setattr(telemetry, "_lf_client", None)
    monkeypatch.setattr(telemetry, "_OBSERVABILITY_BACKEND", "langfuse")
    delivered: list[str] = []

    def slow_post(_client, _url, *, json, auth):  # noqa: ARG001
        time.sleep(0.4)
        delivered.append(json["batch"][0]["body"]["name"])

    monkeypatch.setattr(httpx.Client, "post", slow_post)
    make = {
        "telemetry": telemetry._get_langfuse,
        "tools": runtime_tools._get_sync_langfuse_tracer,
    }[which]
    emit = make()
    started = time.monotonic()
    for name in ("a", "b", "c"):
        emit(name, "SEAL-test", {"k": 1}, ["t"])
    assert time.monotonic() - started < 0.3
    _wait_until(lambda: len(delivered) >= 3)
    assert delivered == ["a", "b", "c"]  # still sent, in order


def test_a_full_trace_queue_drops_instead_of_waiting(monkeypatch):
    monkeypatch.setattr(telemetry, "_trace_queue", queue.Queue(maxsize=1))
    monkeypatch.setattr(telemetry, "_send_traces", lambda _queue: time.sleep(1))  # never drains
    monkeypatch.setattr(telemetry, "_trace_thread", None)
    assert telemetry.post_trace_later("http://x", {}, ("a", "b")) is True
    started = time.monotonic()
    assert telemetry.post_trace_later("http://x", {}, ("a", "b")) is False
    assert time.monotonic() - started < 0.2
