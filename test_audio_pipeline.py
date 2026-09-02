#!/usr/bin/env python3
"""
Tests for the full-duplex audio pipeline (no hardware, no API key, no network).

PyAudio, OpenCV, PIL, dotenv and google-genai are stubbed in sys.modules before
halloween_roaster is imported, so these exercise the real functions rather than
mock reimplementations of them.

Run with:  python3 test_audio_pipeline.py
"""

import asyncio
import sys
import threading
import time
import types as pytypes


# ----------------------------------------------------------------------------
# Stub out the hardware / API modules
# ----------------------------------------------------------------------------

class FakeStream:
    """Stands in for a PyAudio stream. Reads return scripted chunks."""

    def __init__(self, chunks=None, **kwargs):
        self.kwargs  = kwargs
        self.written = []
        self._chunks = list(chunks or [])
        self.closed  = False

    def read(self, n, exception_on_overflow=True):
        if self._chunks:
            return self._chunks.pop(0)
        time.sleep(0.005)
        return b"\x00" * (n * 2)

    def write(self, data):
        self.written.append(data)

    def stop_stream(self):
        pass

    def close(self):
        self.closed = True


class FakePyAudio:
    def __init__(self):
        self.opened = []
        self.next_input_chunks = None

    def open(self, **kwargs):
        chunks = self.next_input_chunks if kwargs.get("input") else None
        stream = FakeStream(chunks=chunks, **kwargs)
        self.opened.append(stream)
        return stream

    def terminate(self):
        pass


def _install_stubs():
    pyaudio = pytypes.ModuleType("pyaudio")
    pyaudio.paInt16 = 8
    pyaudio.PyAudio = FakePyAudio
    sys.modules["pyaudio"] = pyaudio

    cv2 = pytypes.ModuleType("cv2")
    for name in ("CAP_V4L2", "CAP_PROP_FOURCC", "CAP_PROP_FRAME_WIDTH",
                 "CAP_PROP_FRAME_HEIGHT", "CAP_PROP_FPS", "COLOR_BGR2RGB",
                 "RETR_EXTERNAL", "CHAIN_APPROX_SIMPLE"):
        setattr(cv2, name, 0)
    cv2.VideoCapture = lambda *a, **k: None
    cv2.VideoWriter_fourcc = lambda *a: 0
    cv2.createBackgroundSubtractorMOG2 = lambda **k: None
    cv2.cvtColor = lambda *a: None
    cv2.findContours = lambda *a: ([], None)
    cv2.contourArea = lambda c: 0
    sys.modules["cv2"] = cv2

    pil = pytypes.ModuleType("PIL")
    pil_image = pytypes.ModuleType("PIL.Image")
    pil_image.Image = object
    pil_image.fromarray = lambda a: None
    pil.Image = pil_image
    sys.modules["PIL"] = pil
    sys.modules["PIL.Image"] = pil_image

    dotenv = pytypes.ModuleType("dotenv")
    dotenv.load_dotenv = lambda *a, **k: None
    sys.modules["dotenv"] = dotenv

    google = sys.modules.setdefault("google", pytypes.ModuleType("google"))
    genai = pytypes.ModuleType("google.genai")
    genai.Client = lambda **k: None
    gtypes = pytypes.ModuleType("google.genai.types")

    class Blob:
        def __init__(self, data=None, mime_type=None):
            self.data = data
            self.mime_type = mime_type

    gtypes.Blob = Blob
    genai.types = gtypes
    google.genai = genai
    sys.modules["google.genai"] = genai
    sys.modules["google.genai.types"] = gtypes


_install_stubs()
import halloween_roaster as hr   # noqa: E402


def make_roaster(barge_in=True):
    """Build a HalloweenRoaster with no camera, no client, no API key."""
    r = object.__new__(hr.HalloweenRoaster)
    r.pa             = FakePyAudio()
    r.barge_in       = barge_in
    r.speaker_stream = None
    r.play_thread    = None
    r.play_q         = hr.queue.Queue()
    r.play_stop      = threading.Event()
    r.playback_until = 0.0
    return r


# ----------------------------------------------------------------------------
# Fake Live session
# ----------------------------------------------------------------------------

class Part:
    def __init__(self, audio=None):
        self.inline_data = pytypes.SimpleNamespace(data=audio) if audio else None


class ServerContent:
    def __init__(self, audio=None, user_text=None, model_text=None,
                 turn_complete=False, interrupted=False):
        self.interrupted   = interrupted
        self.model_turn    = pytypes.SimpleNamespace(parts=[Part(audio)]) if audio else None
        self.turn_complete = turn_complete
        self.input_transcription = (
            pytypes.SimpleNamespace(text=user_text) if user_text else None
        )
        self.output_transcription = (
            pytypes.SimpleNamespace(text=model_text) if model_text else None
        )


class Response:
    def __init__(self, sc):
        self.server_content = sc


class FakeSession:
    """
    Replays scripted turns. Turn 0 fires when the opening text prompt is sent;
    each later turn fires once `chunks_per_turn` more mic chunks have arrived,
    standing in for "the person spoke and Gemini answered".
    """

    def __init__(self, turns, chunks_per_turn=5):
        self.turns           = list(turns)
        self.chunks_per_turn = chunks_per_turn
        self.sent            = []
        self.audio_sends     = 0
        self._q              = asyncio.Queue()

    async def send_realtime_input(self, **kwargs):
        self.sent.append(kwargs)
        if "text" in kwargs or "video" in kwargs:
            if "text" in kwargs:
                self._fire_turn()
        elif "audio" in kwargs:
            self.audio_sends += 1
            if self.audio_sends % self.chunks_per_turn == 0:
                self._fire_turn()

    def _fire_turn(self):
        if not self.turns:
            return
        for event in self.turns.pop(0):
            self._q.put_nowait(Response(event))

    async def receive(self):
        while True:
            yield await self._q.get()


class FakeConnect:
    def __init__(self, session):
        self.session = session
        self.model = None
        self.config = None

    def __call__(self, model=None, config=None):
        self.model, self.config = model, config
        return self

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


class fast_timeouts:
    """Shrink the production waits so the session tests don't idle for a minute."""

    def __enter__(self):
        self.saved = (hr.IDLE_TIMEOUT_S, hr.TURN_TIMEOUT_S)
        hr.IDLE_TIMEOUT_S = 0.4
        hr.TURN_TIMEOUT_S = 0.6

    def __exit__(self, *exc):
        hr.IDLE_TIMEOUT_S, hr.TURN_TIMEOUT_S = self.saved
        return False


def attach_session(roaster, session):
    connect = FakeConnect(session)
    roaster.client = pytypes.SimpleNamespace(
        aio=pytypes.SimpleNamespace(live=pytypes.SimpleNamespace(connect=connect))
    )
    return connect


# ----------------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------------

def test_speaker_opened_once():
    """Item 3: the output stream is opened once, not per turn."""
    print("Testing persistent speaker stream...")
    r = make_roaster()
    r._ensure_speaker()
    r._ensure_speaker()
    r._ensure_speaker()

    outputs = [s for s in r.pa.opened if s.kwargs.get("output")]
    assert len(outputs) == 1, f"expected 1 speaker stream, opened {len(outputs)}"
    assert outputs[0].kwargs["rate"] == hr.SPEAKER_RATE
    assert r.play_thread.is_alive()

    r.play_stop.set()
    r.play_thread.join(timeout=2)
    print("  ✓ speaker stream opened once and reused")


def test_playback_window():
    """The echo guard needs to know when audio actually stops coming out."""
    print("Testing playback window accounting...")
    r = make_roaster()
    r._ensure_speaker()

    assert not r.is_speaking(), "idle roaster reported as speaking"

    one_second = b"\x00" * (hr.SPEAKER_RATE * hr.SAMPLE_WIDTH)
    start = time.monotonic()
    r._enqueue_audio(one_second)
    assert r.is_speaking(), "did not register as speaking after enqueue"
    remaining = r.playback_until - start
    assert 0.9 < remaining < 1.1, f"expected ~1.0 s of audio, got {remaining:.3f}"

    # A second chunk extends the window rather than restarting it.
    r._enqueue_audio(one_second)
    remaining = r.playback_until - start
    assert 1.9 < remaining < 2.1, f"expected ~2.0 s queued, got {remaining:.3f}"

    r._flush_playback()
    assert not r.is_speaking(), "still speaking after flush"
    assert r.play_q.empty(), "queue not drained by flush"

    r.play_stop.set()
    r.play_thread.join(timeout=2)
    print("  ✓ playback window tracks queued audio; flush clears it")


def _run_mic(roaster, chunks, speaking):
    """Run _mic_worker over scripted chunks and return what it forwarded."""
    forwarded = []

    async def drive():
        loop = asyncio.get_running_loop()
        mic_q = asyncio.Queue()
        stop = threading.Event()
        roaster.pa.next_input_chunks = list(chunks)
        if speaking:
            roaster.playback_until = time.monotonic() + 30
        thread = threading.Thread(
            target=roaster._mic_worker, args=(loop, mic_q, stop), daemon=True
        )
        thread.start()
        for _ in range(len(chunks)):
            forwarded.append(await asyncio.wait_for(mic_q.get(), timeout=5))
        stop.set()
        thread.join(timeout=2)

    asyncio.run(drive())
    return forwarded


def test_echo_guard():
    """Item 2: barge-in works, but the roaster must not interrupt itself."""
    print("Testing echo guard / barge-in...")
    import numpy as np

    frames = hr.CHUNK
    quiet = (np.full(frames, 200, dtype=np.int16)).tobytes()        # speaker bleed
    loud  = (np.full(frames, 6000, dtype=np.int16)).tobytes()       # someone shouting
    silence = b"\x00" * (frames * hr.SAMPLE_WIDTH)

    r = make_roaster(barge_in=True)
    out = _run_mic(r, [quiet, loud, quiet], speaking=True)
    assert out[0] == silence, "speaker bleed was forwarded to Gemini"
    assert out[1] == loud,    "a genuine interruption was suppressed"
    assert out[2] == silence, "speaker bleed was forwarded to Gemini"

    # Not speaking: everything goes through, server-side VAD decides.
    r = make_roaster(barge_in=True)
    out = _run_mic(r, [quiet, loud], speaking=False)
    assert out == [quiet, loud], "audio was suppressed while the roaster was idle"

    # --no-barge-in: fully deaf while talking.
    r = make_roaster(barge_in=False)
    out = _run_mic(r, [quiet, loud], speaking=True)
    assert out == [silence, silence], "barge_in=False still let audio through"

    # The stream stays continuous either way — VAD needs unbroken audio.
    assert all(len(c) == frames * hr.SAMPLE_WIDTH for c in out), "chunk size changed"
    print("  ✓ suppresses speaker bleed, passes real interruptions, never gaps")


def test_await_turn_extends_on_activity():
    """A slow reply must not be cut off by the idle timeout."""
    print("Testing turn deadline extension...")

    async def scenario():
        r = make_roaster()
        turn_done = asyncio.Event()
        pending = {"user": "", "model": "", "activity": False}
        recv = asyncio.create_task(asyncio.sleep(30))

        # Nudge activity for longer than the idle timeout, then complete.
        async def nudge():
            for _ in range(6):
                await asyncio.sleep(0.1)
                pending["activity"] = True
            turn_done.set()

        asyncio.create_task(nudge())
        got = await r._await_turn(
            turn_done, pending, recv,
            idle_timeout=0.3, deadline=time.monotonic() + 30,
        )
        recv.cancel()
        assert got, "turn was abandoned despite ongoing activity"

    asyncio.run(scenario())
    print("  ✓ activity resets the deadline; a slow reply survives")


def test_await_turn_gives_up_when_quiet():
    print("Testing idle timeout...")

    async def scenario():
        r = make_roaster()
        recv = asyncio.create_task(asyncio.sleep(30))
        start = time.monotonic()
        got = await r._await_turn(
            asyncio.Event(), {"user": "", "model": "", "activity": False}, recv,
            idle_timeout=0.4, deadline=time.monotonic() + 30,
        )
        recv.cancel()
        elapsed = time.monotonic() - start
        assert not got, "reported a turn that never happened"
        assert elapsed < 2.0, f"took {elapsed:.2f}s to give up on silence"

    asyncio.run(scenario())
    print("  ✓ gives up after the idle timeout")


def test_await_turn_detects_dead_stream():
    print("Testing dead-stream detection...")

    async def scenario():
        r = make_roaster()

        async def die():
            raise RuntimeError("websocket closed")

        recv = asyncio.create_task(die())
        await asyncio.sleep(0.05)
        got = await r._await_turn(
            asyncio.Event(), {"user": "", "model": "", "activity": False}, recv,
            idle_timeout=30, deadline=time.monotonic() + 30,
        )
        assert not got, "kept waiting on a dead receive loop"

    asyncio.run(scenario())
    print("  ✓ stops waiting when the Live stream dies")


def test_live_session_logs_both_sides():
    """Item 1: user turns land in the trace as text, not '[voice]'."""
    print("Testing session config and conversation log...")
    r = make_roaster()
    r._ensure_speaker()

    session = FakeSession(
        turns=[
            # Opening roast
            [ServerContent(audio=b"\x01" * 480, model_text="Nice bedsheet."),
             ServerContent(turn_complete=True)],
            # They answer, roaster comes back
            [ServerContent(user_text="I'm a ghost!"),
             ServerContent(audio=b"\x02" * 480, model_text="You're a laundry accident."),
             ServerContent(turn_complete=True)],
            # Second exchange
            [ServerContent(user_text="Rude."),
             ServerContent(model_text="Accurate."),
             ServerContent(turn_complete=True)],
        ],
        chunks_per_turn=3,
    )
    connect = attach_session(r, session)

    with fast_timeouts():
        result = asyncio.run(r._live_session(b"jpeg-bytes"))

    cfg = connect.config
    assert "input_audio_transcription" in cfg, "input transcription not enabled"
    assert "output_audio_transcription" in cfg, "output transcription not enabled"
    vad = cfg["realtime_input_config"]["automatic_activity_detection"]
    assert vad["disabled"] is False, "server-side VAD is disabled"
    assert vad["silence_duration_ms"] == hr.VAD_SILENCE_MS
    assert vad["silence_duration_ms"] < 2000, "VAD wait is no better than the old 2 s stall"

    log = result["conversation_history"]
    roles = [m["role"] for m in log]
    assert roles == ["assistant", "user", "assistant", "user", "assistant"], roles
    assert log[0]["content"] == "Nice bedsheet."
    assert log[1]["content"] == "I'm a ghost!", "user turn not transcribed"
    assert log[3]["content"] == "Rude.", "user turn not transcribed"
    assert "[voice]" not in str(log), "user turns still logged as a placeholder"
    assert result["exchanges_count"] == 2, result["exchanges_count"]

    # Mic audio was streamed as it arrived, not buffered and sent in one blob.
    audio_sends = [s for s in session.sent if "audio" in s]
    assert len(audio_sends) >= 6, f"only {len(audio_sends)} mic sends — not streaming"
    assert all(s["audio"].mime_type == f"audio/pcm;rate={hr.MIC_RATE}"
               for s in audio_sends)
    assert not any("audio_stream_end" in s for s in session.sent), \
        "still signalling end-of-stream manually; server VAD should handle it"

    r.play_stop.set()
    r.play_thread.join(timeout=2)
    print("  ✓ both sides transcribed, VAD configured, mic streamed continuously")


def test_interruption_flushes_playback():
    print("Testing barge-in flushes queued audio...")
    r = make_roaster()
    r._ensure_speaker()

    session = FakeSession(
        turns=[
            [ServerContent(audio=b"\x01" * (hr.SPEAKER_RATE * hr.SAMPLE_WIDTH),
                           model_text="Long roast"),
             ServerContent(interrupted=True),
             ServerContent(model_text="Fine, talk.", turn_complete=True)],
        ],
        chunks_per_turn=3,
    )
    attach_session(r, session)
    with fast_timeouts():
        asyncio.run(r._live_session(b"jpeg-bytes"))

    assert r.play_q.empty(), "queued audio survived an interruption"

    r.play_stop.set()
    r.play_thread.join(timeout=2)
    print("  ✓ interruption drops queued audio")


def main():
    print("=" * 60)
    print("Audio Pipeline Tests (no hardware required)")
    print("=" * 60 + "\n")

    tests = [
        test_speaker_opened_once,
        test_playback_window,
        test_echo_guard,
        test_await_turn_extends_on_activity,
        test_await_turn_gives_up_when_quiet,
        test_await_turn_detects_dead_stream,
        test_live_session_logs_both_sides,
        test_interruption_flushes_playback,
    ]

    failed = 0
    for test in tests:
        try:
            test()
        except Exception as exc:
            failed += 1
            print(f"  ✗ {test.__name__}: {exc}")
        print()

    print("=" * 60)
    if failed:
        print(f"✗ {failed}/{len(tests)} test(s) failed")
        return 1
    print(f"✓ All {len(tests)} tests passed")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
