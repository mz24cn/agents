"""R2 regression: the three HTTP round-trips of a tunnel share one contract.

``_TunnelConn.call`` / ``call_stream`` / ``call_stream_reader`` used to carry
their own copy of the same three phases -- reserve an in-flight slot, hand the
request over, wait for the response -- so a fix had to be applied three times.
They now call ``_reserve_slot`` / ``_send_whole_body`` / ``_release_slot`` /
``_await_result``.  These tests pin the behaviour the extraction had to
preserve, including the parts where the three entry points are deliberately
*not* the same:

* the closed check and the INFLIGHT_MAX cap run under the lock and both abort
  *before* anything is sent,
* a whole-body send failure turns OSError into TunnelOfflineError and re-raises
  TunnelError unchanged, while a chunked (``call_stream_reader``) send failure
  re-raises the original exception untouched and releases the child's half body,
* the response chunk queue must already exist when the request leaves,
* the in-flight slot is released on every exit path (success, child-reported
  error, timeout, send failure),
* a child-reported error keeps its own type and message.

No sockets here: the send side is stubbed on the instance, while the response
side (``complete_resp`` / ``feed_body`` / ``finalize_body``) is the real one.
Socketpair end-to-end round-trips stay covered by tests/test_tunnel.py.
"""

from __future__ import annotations

import inspect
import threading

import pytest

from runtime.tunnel_manager import (
    INFLIGHT_MAX,
    TunnelError,
    TunnelOfflineError,
    TunnelTimeoutError,
    _Pending,
    _TunnelConn,
)


def _conn(caps=()):
    """A tunnel connection whose wire side is stubbed out."""
    conn = _TunnelConn(sock=None, tunnel_id="t-1", caps=caps)
    sent: list[tuple] = []
    conn.send_request = lambda method, path, headers, body, rid: sent.append(
        ("whole", rid, method, path, headers, body)
    )
    return conn, sent


def _reader_chunks(conn: _TunnelConn):
    """Watch the chunked-send sequence of call_stream_reader."""
    frames: list[tuple] = []
    aborted: list[str] = []
    conn._send_req_header = lambda method, path, headers, rid: frames.append(
        ("header", rid))
    conn._send_req_chunk = lambda rid, chunk: frames.append(("chunk", rid, chunk))
    conn._send_req_eof = lambda rid: frames.append(("eof", rid))
    conn._abort_req_body = lambda rid: aborted.append(rid)
    return frames, aborted


def _complete(conn: _TunnelConn, rid: str, status=200, headers=None,
              body=b"ok") -> None:
    """Drive the real response plumbing for one rid."""
    conn.complete_resp({"id": rid, "status": status, "headers": headers or {}})
    if body:
        conn.feed_body(rid, body)
    conn.finalize_body(rid)


class TestSharedPrologue:
    def test_closed_tunnel_refuses_every_entry_point_before_sending(self):
        for name in ("call", "call_stream", "call_stream_reader"):
            conn, sent = _conn()
            conn.closed = True
            with pytest.raises(TunnelOfflineError,
                               match="tunnel connection closed"):
                if name == "call_stream_reader":
                    conn.call_stream_reader("GET", "/p", {}, lambda: iter(()),
                                            timeout=0.2)
                else:
                    getattr(conn, name)("GET", "/p", {}, None, timeout=0.2)
            assert sent == [], f"{name} sent a frame on a closed tunnel"
            assert conn._in_flight == {}, f"{name} left a slot on a closed tunnel"

    def test_inflight_cap_is_enforced_identically(self):
        for name in ("call", "call_stream", "call_stream_reader"):
            conn, sent = _conn()
            for i in range(INFLIGHT_MAX):
                conn._in_flight[f"full-{i}"] = _Pending()
            with pytest.raises(TunnelError,
                               match="too many in-flight tunnel calls"):
                if name == "call_stream_reader":
                    conn.call_stream_reader("GET", "/p", {}, lambda: iter(()),
                                            timeout=0.2)
                else:
                    getattr(conn, name)("GET", "/p", {}, None, timeout=0.2)
            assert sent == []
            # The refusal must not disturb the slots that are already in flight.
            assert len(conn._in_flight) == INFLIGHT_MAX

    def test_stream_queue_exists_before_the_request_leaves(self):
        # Response chunks can arrive the instant the child sees the request, so
        # attaching the queue after the send would already be too late.
        conn, _ = _conn()
        seen: dict = {}

        def send_and_complete(method, path, headers, body, rid):
            seen["queue"] = conn._in_flight[rid]._stream
            seen["slots"] = list(conn._in_flight)
            _complete(conn, rid, body=b"")

        conn.send_request = send_and_complete
        status, hdrs, q = conn.call_stream("GET", "/big", {"h": "1"}, b"x",
                                           timeout=0.5)
        assert seen["queue"] is q
        assert seen["slots"]                      # the rid was registered
        assert status == 200 and hdrs == {}
        assert q.get() is None                    # EOF sentinel
        assert conn._in_flight == {}

    def test_a_nonstreaming_call_never_attaches_a_chunk_queue(self):
        conn, _ = _conn()
        seen: dict = {}

        def send_and_complete(method, path, headers, body, rid):
            seen["stream"] = conn._in_flight[rid]._stream
            _complete(conn, rid)

        conn.send_request = send_and_complete
        assert conn.call("GET", "/p", {}, None, timeout=0.5) == (200, {}, b"ok")
        assert seen["stream"] is None

    def test_slot_count_never_exceeds_the_cap(self):
        # The cap has to hold when calls race, not just one at a time: each
        # parked call keeps its slot registered while the next one arrives.
        conn, _ = _conn()
        inside = threading.Semaphore(0)
        release = threading.Event()
        peaks: list[int] = []

        def send_and_park(method, path, headers, body, rid):
            peaks.append(len(conn._in_flight))
            inside.release()
            release.wait(5)

        conn.send_request = send_and_park

        def worker():
            try:
                conn.call("GET", "/p", {}, None, timeout=0.5)
            except TunnelTimeoutError:
                pass

        threads = [threading.Thread(target=worker) for _ in range(INFLIGHT_MAX)]
        for t in threads:
            t.start()
        for _ in range(INFLIGHT_MAX):
            assert inside.acquire(timeout=5)
        with pytest.raises(TunnelError, match="too many in-flight"):
            conn.call("GET", "/p", {}, None, timeout=0.5)
        release.set()
        for t in threads:
            t.join(5)
            assert not t.is_alive()
        assert max(peaks) == INFLIGHT_MAX
        assert conn._in_flight == {}              # every timed-out slot released


class TestSendFailureRollsBackTheSlot:
    def test_oserror_on_a_whole_body_send_becomes_offline(self):
        for name in ("call", "call_stream"):
            conn, _ = _conn()

            def boom(method, path, headers, body, rid):
                raise OSError("pipe closed")

            conn.send_request = boom
            with pytest.raises(TunnelOfflineError,
                               match="tunnel send failed: pipe closed"):
                getattr(conn, name)("GET", "/p", {}, b"body", timeout=0.2)
            assert conn._in_flight == {}

    def test_tunnel_error_on_send_is_re_raised_unchanged(self):
        conn, _ = _conn()
        original = TunnelError("request-level refusal")

        def boom(method, path, headers, body, rid):
            raise original

        conn.send_request = boom
        with pytest.raises(TunnelError) as ei:
            conn.call("GET", "/p", {}, b"body", timeout=0.2)
        assert ei.value is original
        assert conn._in_flight == {}

    def test_chunked_send_failure_keeps_its_own_type(self):
        # call_stream_reader deliberately does NOT wrap: an OSError from the
        # header send propagates as OSError, unlike call / call_stream.
        conn, _ = _conn()
        frames, aborted = _reader_chunks(conn)

        def boom_header(method, path, headers, rid):
            raise OSError("child went away")

        conn._send_req_header = boom_header
        with pytest.raises(OSError, match="child went away"):
            conn.call_stream_reader("POST", "/up", {}, lambda: iter([b"x"]),
                                    timeout=0.2)
        assert conn._in_flight == {}
        assert frames == [] and aborted == []     # nothing half-sent: no eof needed

    def test_body_producer_failure_aborts_the_half_sent_body(self):
        conn, _ = _conn()
        frames, aborted = _reader_chunks(conn)

        def flaky_reader():
            yield b"first"
            raise ValueError("browser hung up")

        with pytest.raises(ValueError, match="browser hung up"):
            conn.call_stream_reader("POST", "/up", {}, flaky_reader, timeout=0.2)

        assert [f[0] for f in frames] == ["header", "chunk"]
        assert len(aborted) == 1 and aborted[0] == frames[0][1]
        assert conn._in_flight == {}

    def test_a_baseexception_during_the_upload_still_cleans_up(self):
        # The chunked path catches BaseException, not Exception: a Ctrl-C in the
        # middle of an upload must still free the child's body and the slot.
        conn, _ = _conn()
        frames, aborted = _reader_chunks(conn)

        def interrupted_reader():
            yield b"partial"
            raise KeyboardInterrupt()

        with pytest.raises(KeyboardInterrupt):
            conn.call_stream_reader("POST", "/up", {}, interrupted_reader,
                                    timeout=0.2)
        assert len(aborted) == 1
        assert conn._in_flight == {}

    def test_empty_chunks_are_not_forwarded_but_the_eof_is(self):
        conn, _ = _conn()
        frames, aborted = _reader_chunks(conn)

        def eof_and_complete(rid):
            frames.append(("eof", rid))
            _complete(conn, rid, body=b"")

        conn._send_req_eof = eof_and_complete

        def chunks():
            yield b""
            yield b""

        status, hdrs, q = conn.call_stream_reader("POST", "/up", {}, chunks,
                                                  timeout=0.5)
        assert [f[0] for f in frames] == ["header", "eof"]
        assert aborted == []
        assert status == 200 and q.get() is None
        assert conn._in_flight == {}


class TestAwaitEpilogue:
    def test_success_returns_the_assembled_result_and_frees_the_slot(self):
        conn, _ = _conn()

        def send_and_complete(method, path, headers, body, rid):
            _complete(conn, rid, status=201, headers={"a": "b"},
                      body=b"chunked-body")

        conn.send_request = send_and_complete
        assert conn.call("POST", "/p", {"h": "1"}, b"x", timeout=0.5) == (
            201, {"a": "b"}, b"chunked-body")
        assert conn._in_flight == {}

    def test_timeout_releases_the_slot_and_names_the_timeout(self):
        conn, _ = _conn()
        with pytest.raises(TunnelTimeoutError) as ei:
            conn.call("GET", "/slow", {}, None, timeout=0.05)
        assert "timed out after 0s" in str(ei.value)
        assert conn._in_flight == {}

    def test_child_reported_error_keeps_its_type_and_message(self):
        conn, _ = _conn()
        original = TunnelError("child refused: 404")

        def send_and_fail(method, path, headers, body, rid):
            pending = conn._in_flight[rid]
            pending.error = original
            pending.event.set()

        conn.send_request = send_and_fail
        with pytest.raises(TunnelError) as ei:
            conn.call("GET", "/p", {}, None, timeout=0.5)
        assert ei.value is original
        assert conn._in_flight == {}

    def test_late_answer_after_a_timeout_does_not_resurrect_a_slot(self):
        conn, _ = _conn()
        captured: dict = {}
        conn.send_request = lambda method, path, headers, body, rid: captured.update(
            rid=rid)
        with pytest.raises(TunnelTimeoutError):
            conn.call("GET", "/p", {}, None, timeout=0.05)
        _complete(conn, captured["rid"])          # the child finally answers
        assert conn._in_flight == {}              # no zombie slot, no KeyError

    def test_stream_reader_returns_its_chunk_queue_and_reuses_the_slot_path(self):
        conn, _ = _conn()
        frames, _aborted = _reader_chunks(conn)

        def eof_and_answer(rid):
            # The eof is handed over synchronously, so the "child" can answer
            # right there; the shared epilogue then has to hand back the stream
            # tuple rather than an assembled body.
            frames.append(("eof", rid))
            conn.complete_resp({"id": rid, "status": 200, "headers": {}})
            conn.feed_body(rid, b"payload")
            conn.finalize_body(rid)

        conn._send_req_eof = eof_and_answer

        def chunks():
            yield b"a"
            yield b"b"

        status, hdrs, q = conn.call_stream_reader("POST", "/up", {}, chunks,
                                                  timeout=2.0)
        assert [f[0] for f in frames] == ["header", "chunk", "chunk", "eof"]
        assert status == 200 and hdrs == {}
        assert q.get() == b"payload"
        assert q.get() is None
        assert conn._in_flight == {}


class TestExtractionIsReal:
    """Guards against the three bodies silently growing their own copy again."""

    def test_all_three_entry_points_delegate(self):
        for name in ("call", "call_stream", "call_stream_reader"):
            src = inspect.getsource(getattr(_TunnelConn, name))
            assert "_reserve_slot(" in src, name
            assert "_await_result(" in src, name
        for name in ("call", "call_stream"):
            src = inspect.getsource(getattr(_TunnelConn, name))
            assert "_send_whole_body(" in src, name

    def test_the_prologue_no_longer_applies_three_times(self):
        src = inspect.getsource(_TunnelConn)
        assert src.count("rid = uuid.uuid4().hex") == 1
        assert src.count("too many in-flight tunnel calls") == 1
        assert src.count("tunnel call timed out after") == 1
