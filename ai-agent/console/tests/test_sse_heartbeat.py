import sys
import threading
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server


class Capture:
    def __init__(self, disconnect=False):
        self.chunks = []
        self.ping = threading.Event()
        self.disconnect = disconnect

    def write(self, data):
        self.chunks.append(data)
        if data == b": ping\n\n":
            self.ping.set()
            if self.disconnect:
                raise BrokenPipeError()

    def flush(self):
        pass


def test_heartbeat_arrives_before_silent_generator_returns(monkeypatch):
    monkeypatch.setattr(server, "STREAM_PING", 0.02)
    release = threading.Event()
    def slow_model():
        release.wait(2)
        yield "delta", {"text": "model result"}
        yield "done", {"ok": True}
    handler = server.Handler.__new__(server.Handler)
    handler._sse_headers = Mock()
    handler.wfile = Capture()
    thread = threading.Thread(target=handler._sse, args=(slow_model(),))
    thread.start()
    try:
        assert handler.wfile.ping.wait(0.5), "A silent upstream must not prevent heartbeats"
        assert thread.is_alive()
        assert not any(b"model result" in chunk for chunk in handler.wfile.chunks)
    finally:
        release.set()
        thread.join(1)
    assert not thread.is_alive()
    assert b"event: delta" in b"".join(handler.wfile.chunks)
    assert b"event: done" in b"".join(handler.wfile.chunks)


def test_disconnect_stops_sending_and_closes_generator_when_it_unblocks(monkeypatch):
    monkeypatch.setattr(server, "STREAM_PING", 0.02)
    release, closed = threading.Event(), threading.Event()
    def slow_model():
        try:
            release.wait(2)
            yield "delta", {"text": "late result"}
        finally:
            closed.set()
    handler = server.Handler.__new__(server.Handler)
    handler._sse_headers = Mock()
    handler.wfile = Capture(disconnect=True)
    thread = threading.Thread(target=handler._sse, args=(slow_model(),))
    thread.start()
    try:
        assert handler.wfile.ping.wait(0.5)
        thread.join(0.5)
        assert not thread.is_alive()
    finally:
        release.set()
    assert closed.wait(0.5)
    assert not any(b"late result" in chunk for chunk in handler.wfile.chunks)


def test_generator_error_is_sent_as_sse_instead_of_second_http_response():
    def failed_model():
        raise RuntimeError("model unavailable")
        yield
    handler = server.Handler.__new__(server.Handler)
    handler._sse_headers = Mock()
    handler.wfile = Capture()
    handler._sse(failed_model())
    assert b'event: error\ndata: {"error": "model unavailable"}' in b"".join(handler.wfile.chunks)
