"""
Tests for the OSC server's wait methods. No UDP server is started.
"""

import threading
import time

import pytest

from bitwig_mcp_server.osc.server import BitwigOSCServer


@pytest.fixture
def server():
    return BitwigOSCServer()


def _send_later(server, delay, address, value):
    timer = threading.Timer(delay, server._default_handler, (address, value))
    timer.start()
    return timer


def _send_repeatedly(server, address, stop):
    def run():
        while not stop.wait(0.01):
            server._default_handler(address, 1)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_wait_for_quiet_after_burst(server):
    since = time.monotonic()
    timers = [
        _send_later(server, 0.02 * i, f"/track/{i}/name", "x") for i in range(1, 5)
    ]

    assert server.wait_for_quiet(since, quiet=0.1, timeout=1.0)
    for i in range(1, 5):
        assert server.get_message(f"/track/{i}/name") == "x"
    for timer in timers:
        timer.join()


def test_wait_for_quiet_times_out_without_new_messages(server):
    server._default_handler("/track/1/name", "before")
    since = time.monotonic()

    assert not server.wait_for_quiet(since, quiet=0.05, timeout=0.3)


@pytest.mark.parametrize(
    "address",
    [
        "/track/1/vu",
        "/master/vu/left",
        "/update",
        "/time/str",
        "/beat/str",
        "/vkb_midi/note/60/color",
    ],
)
def test_wait_for_quiet_ignores_continuous_addresses(server, address):
    since = time.monotonic()
    stop = threading.Event()
    stream = _send_repeatedly(server, address, stop)
    try:
        # The stream alone is not activity
        assert not server.wait_for_quiet(since, quiet=0.05, timeout=0.2)
        # Nor does it stop a real update from settling
        server._default_handler("/track/1/name", "Drums")
        assert server.wait_for_quiet(since, quiet=0.1, timeout=0.5)
    finally:
        stop.set()
        stream.join()


def test_wait_for_value_arrives_late(server):
    server._default_handler("/track/1/recarm", 0)
    timer = _send_later(server, 0.1, "/track/1/recarm", 1)

    assert server.wait_for_value("/track/1/recarm", lambda v: v == 1, timeout=1.0)
    timer.join()


def test_wait_for_value_times_out(server):
    assert not server.wait_for_value("/track/1/recarm", lambda v: v == 1, timeout=0.2)


def test_recent_addresses_counts_non_continuous_only(server):
    for address, count in [("/foo", 3), ("/bar", 2), ("/track/1/vu", 5)]:
        for _ in range(count):
            server._default_handler(address, 1)

    assert server.recent_addresses() == [("/foo", 3), ("/bar", 2)]
    assert server.recent_addresses(limit=1) == [("/foo", 3)]


def test_recent_addresses_forgets_old_messages(server):
    server._default_handler("/old", 1)
    time.sleep(0.6)

    assert server.recent_addresses() == []


def test_wait_for_quiet_timeout_logs_busy_addresses(server, caplog):
    since = time.monotonic()
    server._default_handler("/foo", 1)

    with caplog.at_level("INFO"):
        assert not server.wait_for_quiet(since, quiet=1.0, timeout=0.1)

    assert "still sending: [('/foo', 1)]" in caplog.text


def test_wait_for_value_refreshes_until_value_arrives(server):
    calls = []

    def refresh():
        # Bitwig only reports the value on the second request
        calls.append(1)
        if len(calls) == 2:
            server._default_handler("/track/1/recarm", 1)

    assert server.wait_for_value(
        "/track/1/recarm",
        lambda v: v == 1,
        timeout=1.0,
        refresh=refresh,
        refresh_interval=0.05,
    )
    assert len(calls) == 2


def test_wait_for_address_after_late_message(server):
    since = time.monotonic()
    timer = threading.Timer(0.05, server._default_handler, ("/track/1/exists", 1))
    timer.start()

    assert server.wait_for_address("/track/1/exists", since, timeout=1.0)
    timer.join()


def test_wait_for_address_times_out(server):
    assert not server.wait_for_address("/track/1/exists", time.monotonic(), 0.05)


def test_wait_for_address_ignores_older_message(server):
    server._default_handler("/track/1/exists", 1)
    time.sleep(0.001)

    assert not server.wait_for_address("/track/1/exists", time.monotonic(), 0.05)
