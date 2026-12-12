"""Spans and contexts that several threads use at once, and the GIL on free-threaded builds.

The threads only run in parallel on free-threaded builds, where the borrow helpers in
src/native/py_lock.rs make them wait for each other.
"""

from concurrent.futures import ThreadPoolExecutor
import sysconfig
import threading
import time
from typing import Callable

import msgpack
import pytest

from ddtrace._trace.processor import SpanAggregator
from ddtrace._trace.sampler import DatadogSampler
from ddtrace.constants import AUTO_KEEP
from ddtrace.constants import USER_KEEP
from ddtrace.internal.constants import SamplingMechanism
from ddtrace.internal.native._msgpack import Packer
from ddtrace.internal.sampling import _set_sampling_tags
from ddtrace.internal.writer import NativeWriter
from ddtrace.propagation.http import HTTPPropagator
from ddtrace.trace import Context
from ddtrace.trace import Span


def _run_in_threads(targets: list[Callable[[int], object]], iterations: int = 300) -> list[BaseException]:
    """Call every target iterations times on its own thread and return what the calls raised.

    The list includes panics of the native code, which do not derive from Exception.
    """
    errors: list[BaseException] = []
    barrier = threading.Barrier(len(targets), timeout=30)

    def worker(target: Callable[[int], object]) -> None:
        try:
            barrier.wait()
            for n in range(iterations):
                target(n)
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(target,)) for target in targets]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return errors


def test_span_attributes_from_threads():
    span = Span("shared")
    writers = 4
    iterations = 300

    def writer(i: int) -> Callable[[int], None]:
        def write(n: int) -> None:
            span._set_attribute(f"tag.{i}.{n}", "value")
            span._set_attribute(f"metric.{i}.{n}", n)
            span._set_struct_tag(f"struct.{i}", {"n": n})

        return write

    targets: list[Callable[[int], object]] = [writer(i) for i in range(writers)]
    targets += [
        lambda n: span.get_tags(),
        lambda n: span.get_metrics(),
        lambda n: span.get_tag("tag.0.0"),
        lambda n: span._get_struct_tag("struct.0"),
    ]

    assert _run_in_threads(targets, iterations) == []
    assert len(span.get_tags()) == writers * iterations
    assert len(span.get_metrics()) == writers * iterations
    for i in range(writers):
        assert span._get_struct_tag(f"struct.{i}") == {"n": iterations - 1}


def test_span_attributes_from_dict_that_another_thread_grows():
    span = Span("shared")
    attributes: dict[str, str] = {}

    def grow(n: int) -> None:
        attributes[f"key.{n}"] = "value"

    assert _run_in_threads([grow, lambda n: span._set_attributes(attributes)], 2000) == []
    span._set_attributes(attributes)
    assert span.get_tags() == attributes


def test_context_shared_by_threads():
    """Child contexts built while other threads sample and inject share the trace's decision."""
    parent = Span("parent")
    context = parent.context
    children: list[Span] = []
    carriers: list[dict[str, str]] = []

    def child(n: int) -> None:
        span = Span("child", trace_id=parent.trace_id, parent_id=parent.span_id, context=context)
        span.context.sampling_priority
        span.finish()
        children.append(span)

    def inject(n: int) -> None:
        carrier: dict[str, str] = {}
        HTTPPropagator.inject(context, carrier)
        carriers.append(carrier)

    def sample(n: int) -> None:
        mechanism = SamplingMechanism.LOCAL_USER_TRACE_SAMPLING_RULE
        _set_sampling_tags(parent, True, 0.1, mechanism, probabilistic_decision=True)

    def set_origin(n: int) -> None:
        context.dd_origin = "synthetics" if n % 2 else "rum"

    def update_baggage(n: int) -> None:
        key = f"key{n % 32}"
        context.set_baggage_item(key, str(n))
        context.remove_baggage_item(key)

    assert _run_in_threads([child, child, inject, inject, sample, set_origin, update_baggage]) == []
    assert {carrier["x-datadog-parent-id"] for carrier in carriers} == {str(parent.span_id)}
    assert {span.context.sampling_priority for span in children} == {USER_KEEP}


def test_baggage_item_and_struct_tag_removed_by_several_threads():
    context = Context(trace_id=1, span_id=2)
    span = Span("shared")

    def set_and_remove(n: int) -> None:
        context.set_baggage_item("key", "value")
        context.remove_baggage_item("key")
        span._set_struct_tag("key", {"n": n})
        span._remove_struct_tag("key")

    assert _run_in_threads([set_and_remove] * 4, 2000) == []
    assert context.get_baggage_item("key") is None
    assert span._get_struct_tag("key") is None


@pytest.mark.skipif(not sysconfig.get_config_var("Py_GIL_DISABLED"), reason="free-threaded sampling guard")
def test_automatic_sampling_uses_one_token() -> None:
    sampler = DatadogSampler(rate_limit=1, rate_limit_always_on=True)
    root = Span("root")
    results: list[bool] = []
    assert not _run_in_threads([lambda _: results.append(sampler.sample_once(root)[0])] * 8, iterations=1)
    assert results == [True] * 8
    assert sampler.limiter.tokens_total == 1


def test_finish_once() -> None:
    callbacks: list[Span] = []
    span = Span("shared", on_finish=[callbacks.append])
    assert not _run_in_threads([lambda _: span.finish()] * 8, iterations=1)
    assert callbacks == [span]


def test_partial_flush_waits_for_finish_hooks() -> None:
    from tests.utils import DummyWriter

    aggregator = SpanAggregator(partial_flush_enabled=True, partial_flush_min_spans=1)
    writer = DummyWriter()
    aggregator.writer = writer
    root = Span("root", on_finish=[aggregator.on_span_finish])
    first = Span("first", trace_id=root.trace_id, on_finish=[aggregator.on_span_finish])

    def finish_sibling(span: Span) -> None:
        first.finish()
        assert writer.pop() == [first]
        span.set_tag("hook", "done")

    second = Span("second", trace_id=root.trace_id, on_finish=[finish_sibling, aggregator.on_span_finish])
    for span in (root, first, second):
        aggregator.on_span_start(span)
    second.finish()
    assert writer.pop() == [second]
    root.finish()
    assert writer.pop() == [root]


def test_shared_context_writer_flush() -> None:
    payloads: list[bytes] = []

    class RecordingWriter(NativeWriter):
        def _send_payload(self, payload, count, client):
            payloads.append(payload)

    writer = RecordingWriter("http://127.0.0.1:9126", api_version="v0.4", sync_mode=True)
    root = Span("root", trace_id=42, span_id=7)
    context = root.context
    context.sampling_priority = AUTO_KEEP
    producers = 8
    iterations = 50
    barrier = threading.Barrier(producers + 1, timeout=30)

    def produce(worker: int) -> None:
        barrier.wait()
        for index in range(iterations):
            key = worker * iterations + index + 100
            child = Span("child", trace_id=42, parent_id=7, span_id=key, context=context)
            child.set_tag("key", str(key))
            child._set_attribute("index", index)
            child.link_span(context)
            root.link_span(child.context)
            child.finish()
            writer._write_without_flush([child])

    try:
        with ThreadPoolExecutor(max_workers=producers) as pool:
            futures = [pool.submit(produce, worker) for worker in range(producers)]
            barrier.wait()
            while not all(f.done() for f in futures):
                writer.flush_queue(raise_exc=True)
                time.sleep(0.001)
            for future in futures:
                future.result()
        writer.flush_queue(raise_exc=True)
    finally:
        writer.shutdown_exporter()

    spans = [span for payload in payloads for trace in msgpack.unpackb(payload, raw=False) for span in trace]
    expected = set(range(100, 100 + producers * iterations))
    assert len(spans) == len(expected)
    assert {s["span_id"] for s in spans} == expected
    assert {link.span_id for link in root._get_links()} == expected
    for s in spans:
        assert (s["trace_id"], s["parent_id"]) == (42, 7)
        assert s["meta"]["key"] == str(s["span_id"])
        assert s["metrics"]["index"] == (s["span_id"] - 100) % iterations
        assert s["span_links"][0]["span_id"] == 7


def test_shared_packer() -> None:
    packer = Packer()

    def pack(n: int) -> None:
        value = [n, {"index": n}, bytearray(b"value")]
        assert msgpack.unpackb(packer.pack(value), raw=False) == value

    assert not _run_in_threads([pack] * 4)


def test_span_context_first_build_wins():
    """A build of a span's context that finishes after another build returns the stored context."""
    nested: list[Context] = []

    class ReentrantContext(Context):
        def copy(self, trace_id, span_id):
            if not nested:
                nested.append(self)
                nested[0] = span.context
            return super().copy(trace_id, span_id)

    span = Span("child", context=ReentrantContext(trace_id=1, span_id=2))

    context = span.context

    assert context is nested[0]
    assert span.context is context


def test_span_trace_id_finalizer_reads_span():
    """The finalizer of a replaced trace id object runs when the span can be read again."""
    seen: list[int] = []

    class TraceId(int):
        def __del__(self) -> None:
            seen.append(span.trace_id)

    span = Span("operation", trace_id=TraceId(5))

    span.trace_id = 7

    assert seen == [7]


def test_context_keeps_decision_published_during_tracestate_build():
    """A manual decision that arrives while the tracestate is built removes the threshold on the next build."""
    republished: list[bool] = []

    class Meta(dict):
        def __setitem__(self, key: str, value: str) -> None:
            super().__setitem__(key, value)
            if not republished:
                republished.append(True)
                context._publish_sampling_decision(USER_KEEP, 1.0, False)

    context = Context(trace_id=1, span_id=2, meta=Meta())
    context._publish_sampling_decision(AUTO_KEEP, 0.25, True)

    assert "th:" in context._tracestate
    assert "th:" not in context._tracestate


def test_span_write_under_a_read_on_the_same_thread_fails_at_once():
    """The hash of a key runs while get_tags borrows the span, and writes to the span from there."""
    errors: list[RuntimeError] = []

    class Key(str):
        def __hash__(self) -> int:
            try:
                span._set_attribute("nested", "value")
            except RuntimeError as e:
                errors.append(e)
            return super().__hash__()

    span = Span("operation")
    span._set_attribute(Key("key"), "value")

    started = time.monotonic()
    tags = span.get_tags()
    elapsed = time.monotonic() - started

    assert tags == {"key": "value"}
    assert [str(e) for e in errors] == ["Already borrowed"]
    assert elapsed < 1


@pytest.mark.skipif(not sysconfig.get_config_var("Py_GIL_DISABLED"), reason="with the GIL the write fails at once")
def test_span_write_waits_for_a_read_on_another_thread():
    """The hash of a key blocks while get_tags borrows the span, until the writer has started to wait."""
    inside = threading.Event()
    release = threading.Event()

    class Key(str):
        def __hash__(self) -> int:
            inside.set()
            release.wait(10)
            return super().__hash__()

    span = Span("operation")
    span._set_attribute(Key("key"), "value")
    reader = threading.Thread(target=span.get_tags)
    writer = threading.Thread(target=span._set_attribute, args=("written", "value"))

    reader.start()
    inside.wait(10)
    writer.start()
    writer.join(0.3)
    waiting = writer.is_alive()
    release.set()
    reader.join()
    writer.join()

    assert waiting
    assert span.get_tag("written") == "value"


@pytest.mark.skipif(not sysconfig.get_config_var("Py_GIL_DISABLED"), reason="needs a free-threaded build")
@pytest.mark.subprocess(env=dict(PYTHON_GIL=None), out="OK\n", err=None)
def test_tracing_keeps_the_gil_disabled():
    import sys

    import ddtrace.auto  # noqa: F401
    from ddtrace.trace import tracer

    with tracer.trace("operation") as span:
        span.set_tag("key", "value")

    assert not sys._is_gil_enabled()

    print("OK")
