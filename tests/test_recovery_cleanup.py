"""Cleanup must stay on the session owner and never race another exchange."""

import threading
from contextlib import contextmanager

import pytest

from custom_components.nice_bidiwifi.scheduler import OperationExpired, SessionScheduler
from tests.test_connection_router import _router


def test_busy_router_close_defers_without_masking_original_error(monkeypatch):
    router, _, clients = _router("local_only")
    started, finish = threading.Event(), threading.Event()
    failures = []

    def read(**kwargs):
        started.set()
        assert finish.wait(2)
        return "read"

    clients[0].read_status = read
    thread = threading.Thread(target=lambda: router.read_status())
    thread.start()
    assert started.wait(1)
    hold = router._lock.hold

    @contextmanager
    def short_hold(priority, **kwargs):
        with hold(priority, **(kwargs | {"timeout": 0.01})):
            yield

    monkeypatch.setattr(router._lock, "hold", short_hold)
    try:
        try:
            router.close()
        except OperationExpired as error:
            failures.append(error)
        assert not failures
        assert clients[0].close_count == 0
        assert router._lock.should_yield()
    finally:
        finish.set()
        thread.join(2)
    assert not thread.is_alive()
    assert clients[0].close_count == 1


def test_deferred_close_finishes_before_next_exchange():
    router, _, clients = _router("local_only")
    started, finish = threading.Event(), threading.Event()
    closing, close_finish, second_started = (
        threading.Event(), threading.Event(), threading.Event()
    )
    calls = []
    errors = []

    def read(**kwargs):
        calls.append(("read", threading.get_ident()))
        if len(calls) == 1:
            started.set()
            assert finish.wait(2)
        else:
            second_started.set()
        return "ok"

    def close():
        calls.append(("close", threading.get_ident()))
        closing.set()
        assert close_finish.wait(2)

    def request():
        try:
            router.read_status()
        except Exception as error:
            errors.append(error)

    clients[0].read_status = read
    clients[0].close = close
    first = threading.Thread(target=request)
    second = threading.Thread(target=request)
    first.start()
    assert started.wait(1)
    try:
        router.close()
        second.start()
        finish.set()
        assert closing.wait(1)
        assert not second_started.is_set()
    finally:
        finish.set()
        close_finish.set()
        first.join(2)
        if second.ident is not None:
            second.join(2)
    assert not errors
    assert [name for name, _ in calls] == ["read", "close", "read"]
    assert calls[0][1] == calls[1][1]


def test_cleanup_failure_keeps_original_exception_and_fences_session():
    scheduler = SessionScheduler()
    scheduler.acquire()

    def broken_close():
        raise ValueError("cleanup failed")

    with pytest.raises(OSError, match="original timeout"):
        try:
            scheduler.defer_cleanup(broken_close)
            raise OSError("original timeout")
        finally:
            scheduler.release()
    assert scheduler.diagnostics()["cleanup_error"] == "ValueError"
    with pytest.raises(OperationExpired):
        scheduler.acquire()


def test_deferred_close_and_shutdown_both_complete():
    router, _, clients = _router("local_only")
    router._lock.acquire()
    router.close()
    router.shutdown()
    assert not router.wait_closed(0.01)
    router._lock.release()
    assert router.wait_closed(0.1)
    assert clients[0].close_count >= 1
    with pytest.raises(OperationExpired):
        router.read_status()
