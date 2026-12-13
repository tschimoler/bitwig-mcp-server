"""
Tests for the OSC server's meter capture.
"""

from bitwig_mcp_server.osc.server import BitwigOSCServer


def test_capture_collects_meter_values():
    server = BitwigOSCServer()
    server.start_meter_capture()

    server._default_handler("/track/1/vu", 10)
    server._default_handler("/track/1/vu", 70)

    assert server.stop_meter_capture() == {"/track/1/vu": [10, 70]}


def test_capture_starts_from_cached_meter_values():
    """An unchanged meter is not sent again, so the cached value must count."""
    server = BitwigOSCServer()
    server._default_handler("/track/1/vu", 0)
    server._default_handler("/track/2/vu", 65)
    server._default_handler("/track/1/volume", 100)

    server.start_meter_capture()
    server._default_handler("/track/2/vu", 68)

    assert server.stop_meter_capture() == {"/track/1/vu": [0], "/track/2/vu": [65, 68]}


def test_capture_ignores_other_messages():
    server = BitwigOSCServer()
    server.start_meter_capture()

    server._default_handler("/track/1/volume", 100)
    server._default_handler("/track/1/vu", "loud")
    server._default_handler("/track/1/vu")

    assert server.stop_meter_capture() == {}


def test_nothing_collected_without_capture():
    server = BitwigOSCServer()

    server._default_handler("/track/1/vu", 10)

    assert server.stop_meter_capture() == {}


def test_stop_resets_capture():
    server = BitwigOSCServer()
    server.start_meter_capture()
    server._default_handler("/track/1/vu", 10)
    server.stop_meter_capture()

    server._default_handler("/track/1/vu", 20)

    assert server.stop_meter_capture() == {}
