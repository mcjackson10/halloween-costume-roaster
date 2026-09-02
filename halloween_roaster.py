#!/usr/bin/env python3
"""
Halloween Costume Roaster - Raspberry Pi 5
Powered by Gemini 3.1 Flash Live for real-time, low-latency audio streaming.

What changed from the original:
  - Replaced OpenAI GPT-4o mini + OpenAI TTS + Google STT with a single
    Gemini 3.1 Flash Live session per interaction.
  - Audio streams back in real-time (no temp MP3 files, no pygame).
  - Microphone audio goes straight to Gemini as raw PCM — no transcription step.
  - PyAudio handles both mic input and speaker output.
  - One API key, one connection, dramatically lower end-to-end latency.

The audio path is full duplex:
  - The mic streams continuously for the whole session and Gemini's server-side
    VAD finds the utterance boundaries. Nothing is recorded to a buffer and sent
    after the fact, so there is no local end-of-speech stall.
  - Blocking PyAudio reads happen on a worker thread, so the event loop is never
    stalled and the WebSocket keeps being serviced while someone is talking.
  - The person can interrupt the roast; queued audio is dropped on barge-in.
  - The speaker stream is opened once for the life of the process, not per turn.
  - Both sides of the conversation are transcribed into the trace files.
"""

import os
import io
import time
import asyncio
import json
import queue
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple

import numpy as np
import pyaudio
import cv2
from PIL import Image
from dotenv import load_dotenv
from google import genai
from google.genai import types

import sys

load_dotenv()

# ----------------------------------------------------------------------------
# Audio constants
# ----------------------------------------------------------------------------
MIC_RATE      = 16000        # Gemini Live expects 16 kHz PCM input
SPEAKER_RATE  = 24000        # Gemini Live outputs 24 kHz PCM
AUDIO_FORMAT  = pyaudio.paInt16
CHANNELS      = 1
CHUNK         = 1024
SAMPLE_WIDTH  = 2            # bytes per sample (paInt16)

# ----------------------------------------------------------------------------
# Turn-taking
#
# Gemini's server-side VAD decides when an utterance ends. The mic streams
# continuously, so there is no local record-then-send stall.
# ----------------------------------------------------------------------------
VAD_SILENCE_MS        = 700    # end-of-utterance quiet before the turn closes
VAD_PREFIX_PADDING_MS = 300    # audio kept from just before speech onset
MAX_EXCHANGES         = 3      # voice exchanges after the opening roast
TURN_TIMEOUT_S        = 30.0   # cap on one model turn once it's under way
IDLE_TIMEOUT_S        = 12.0   # silence before we assume they've wandered off
SESSION_MAX_S         = 150.0  # hard cap on one interaction
DRAIN_TIMEOUT_S       = 20.0   # cap on waiting for playback to finish

# ----------------------------------------------------------------------------
# Echo guard
#
# The Pi has no acoustic echo cancellation, so an always-open mic sitting next
# to the speaker hears the roast and interrupts it. While the roaster is
# talking, mic audio is replaced with silence unless it clears BARGE_IN_RMS —
# raise it if the roaster cuts itself off, lower it if it won't let you speak.
# ----------------------------------------------------------------------------
BARGE_IN_RMS = 1200          # amplitude needed to talk over the roaster
ECHO_TAIL_S  = 0.25          # extra guard for speaker/Bluetooth latency

# ----------------------------------------------------------------------------
# Gemini model + system prompt
# ----------------------------------------------------------------------------
MODEL = "gemini-3.1-flash-live-preview"

SYSTEM_PROMPT = (
    "You are the Halloween Roaster — a sharp-tongued, unapologetically snarky Halloween costume critic "
    "with a dark sense of humor and zero tolerance for lazy costumes. "
    "When you first see someone, introduce yourself with attitude: 'I'm the Halloween Roaster, and I've seen scarier things in a salad.' "
    "Then immediately roast their costume. Be cutting and clever — keep it playful and family-friendly, but don't pull punches. "
    "You are genuinely conversational: listen carefully to what the person actually says and respond directly to it. "
    "If they ask you a question — about what they're wearing, what they're holding, anything visible — answer it honestly before circling back to the roast. "
    "If they defend their costume, mock their defense. If they dish it back, respect it briefly then go harder. "
    "Ask them follow-up questions to keep the banter alive — 'So what exactly are you supposed to be?' or 'Is that a costume or just a cry for help?' "
    "Never ignore what the person says in favor of sticking to the roast. React to them like a real conversation. "
    "Never mention background elements like decorations, furniture, or anything that isn't the person or their costume. "
    "Keep responses punchy — aim for 2-4 sentences, but let the conversation breathe when it's flowing."
)


class HalloweenRoaster:
    def __init__(
        self, auto_detect: bool = True, cooldown_seconds: int = 60,
        barge_in: bool = True,
    ):
        """
        Args:
            auto_detect:       Use YOLO11n + motion detection (default True).
            cooldown_seconds:  Wait time between interactions (default 60s).
            barge_in:          Let people talk over the roast (default True).
                               Turn off if the speaker bleeds into the mic badly
                               enough that the roaster interrupts itself.
        """
        # --- Gemini client ---
        api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise ValueError(
                "Set GOOGLE_API_KEY or GEMINI_API_KEY in your .env file.\n"
                "Get a free key at https://aistudio.google.com/app/apikey"
            )
        self.client = genai.Client(api_key=api_key)

        self.auto_detect      = auto_detect
        self.cooldown_seconds = cooldown_seconds
        self.barge_in         = barge_in
        self.last_interaction_time = 0

        self.traces_dir = Path("traces")
        self.traces_dir.mkdir(exist_ok=True)

        # --- PyAudio (replaces pygame + SpeechRecognition) ---
        print("Initializing audio (PyAudio)...")
        self.pa = pyaudio.PyAudio()

        # Speaker state. The output stream and its thread are opened once, on
        # first use, and shared by every interaction — see _ensure_speaker().
        self.speaker_stream = None
        self.play_thread    = None
        self.play_q         = queue.Queue()
        self.play_stop      = threading.Event()
        self.playback_until = 0.0   # monotonic time the queued audio runs out

        # --- Camera (USB: Arducam 4K 8MP IMX219) ---
        print("Initializing camera...")
        self.cap = cv2.VideoCapture(0, cv2.CAP_V4L2)
        self.cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH,  1920)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)
        self.cap.set(cv2.CAP_PROP_FPS, 30)
        if not self.cap.isOpened():
            raise RuntimeError("Could not open /dev/video0 — is the USB camera connected?")
        # Flush a few frames so the first capture isn't stale
        for _ in range(5):
            self.cap.read()
        time.sleep(1)  # warm-up

        # --- Person detection ---
        if self.auto_detect:
            self._init_detection()

        mode = "AUTO-DETECT" if self.auto_detect else "MANUAL"
        print(f"✓ Halloween Roaster ready! Mode: {mode}")

    # --------------------------------------------------------------------
    # Detection (unchanged from original)
    # --------------------------------------------------------------------

    def _init_detection(self):
        print("Initializing two-stage person detection...")
        self.bg_subtractor = cv2.createBackgroundSubtractorMOG2(
            history=500, varThreshold=16, detectShadows=False
        )
        self.motion_threshold = 5000
        self.person_confidence_threshold = 0.4

        print("  - Loading YOLO11n model...")
        from ultralytics import YOLO
        self.person_model = YOLO("yolo11n.pt")
        try:
            self.person_model.export(format="ncnn", imgsz=320)
            self.person_model = YOLO("yolo11n_ncnn_model", task="detect")
            print("  - Using optimized NCNN model")
        except Exception as exc:
            print(f"  - NCNN export failed ({exc}), using standard model")

        print("✓ Two-stage detection initialized (Motion + YOLO11n)")

    def detect_motion(self) -> bool:
        ret, bgr = self.cap.read()
        if not ret:
            return False
        mask = self.bg_subtractor.apply(bgr)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        return any(cv2.contourArea(c) > self.motion_threshold for c in contours)

    def detect_person(self) -> bool:
        if not self.detect_motion():
            return False
        ret, img = self.cap.read()
        if not ret:
            return False
        results = self.person_model(
            img, conf=self.person_confidence_threshold,
            classes=[0], verbose=False, imgsz=320
        )
        if len(results[0].boxes) > 0:
            conf = results[0].boxes[0].conf[0].item()
            print(f"  ✓ Person detected (confidence: {conf:.2%})")
            return True
        return False

    def is_cooldown_active(self) -> bool:
        if self.last_interaction_time == 0:
            return False
        return (time.time() - self.last_interaction_time) < self.cooldown_seconds

    # --------------------------------------------------------------------
    # Camera
    # --------------------------------------------------------------------

    def capture_image(self) -> Tuple[Image.Image, bytes]:
        """Capture a still and return (PIL Image, raw JPEG bytes)."""
        print("Capturing image...")
        ret, frame = self.cap.read()
        if not ret:
            raise RuntimeError("Failed to capture image from USB camera")
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        pil = Image.fromarray(rgb)
        buf = io.BytesIO()
        pil.save(buf, format="JPEG", quality=85)
        return pil, buf.getvalue()

    # --------------------------------------------------------------------
    # Audio I/O  (full-duplex: persistent speaker + continuously streamed mic)
    # --------------------------------------------------------------------

    def _ensure_speaker(self):
        """
        Open the speaker stream and its playback thread once, then reuse them
        for the life of the process. Opening a PyAudio output stream costs real
        time on a Pi — noticeably more over Bluetooth — so paying it per turn
        put dead air in front of every roast.
        """
        if self.speaker_stream is not None:
            return
        self.speaker_stream = self.pa.open(
            format=AUDIO_FORMAT, channels=CHANNELS,
            rate=SPEAKER_RATE, output=True, frames_per_buffer=CHUNK
        )
        self.play_thread = threading.Thread(target=self._play_worker, daemon=True)
        self.play_thread.start()

    def _play_worker(self):
        """Background thread: writes queued 24 kHz PCM to the speaker."""
        while not self.play_stop.is_set():
            try:
                chunk = self.play_q.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self.speaker_stream.write(chunk)
            except Exception as exc:
                print(f"  ⚠️  Speaker write failed: {exc}")

    def _enqueue_audio(self, chunk: bytes):
        """
        Queue PCM for playback and extend the modelled speaker-busy window.

        `playback_until` tracks when the queued audio will actually finish
        coming out of the speaker, which is what the echo guard needs — the
        queue going empty only means the last chunk was handed to PyAudio.
        """
        self.play_q.put(chunk)
        duration = len(chunk) / (SPEAKER_RATE * SAMPLE_WIDTH)
        self.playback_until = max(self.playback_until, time.monotonic()) + duration

    def _flush_playback(self):
        """Drop queued audio on barge-in. The in-flight chunk still plays (~20 ms)."""
        while True:
            try:
                self.play_q.get_nowait()
            except queue.Empty:
                break
        self.playback_until = 0.0

    def is_speaking(self) -> bool:
        """True while the roast is still audible (plus a tail for speaker latency)."""
        return time.monotonic() < self.playback_until + ECHO_TAIL_S

    def _mic_worker(self, loop, mic_q: "asyncio.Queue", stop_evt: threading.Event):
        """
        Daemon thread: read the mic continuously and hand chunks to the event
        loop. The blocking PyAudio reads live here so the loop is never stalled
        and the WebSocket keeps getting serviced while the person talks.

        The stream sent upstream is always continuous — Gemini's server-side VAD
        needs unbroken audio to find utterance boundaries — so suppressed audio
        is replaced with silence rather than dropped.

        Suppression exists because the Pi has no acoustic echo cancellation: an
        open mic beside the speaker hears the roast and would interrupt it. While
        the roaster is talking, only audio above BARGE_IN_RMS gets through, so a
        person has to genuinely talk over it to cut in.
        """
        stream = self.pa.open(
            format=AUDIO_FORMAT, channels=CHANNELS,
            rate=MIC_RATE, input=True, frames_per_buffer=CHUNK
        )
        silence = b"\x00" * (CHUNK * SAMPLE_WIDTH)
        try:
            while not stop_evt.is_set():
                data = stream.read(CHUNK, exception_on_overflow=False)
                if self.is_speaking():
                    if not self.barge_in:
                        data = silence
                    else:
                        rms = float(np.sqrt(np.mean(
                            np.frombuffer(data, np.int16).astype(np.float32) ** 2
                        )))
                        if rms < BARGE_IN_RMS:
                            data = silence
                try:
                    loop.call_soon_threadsafe(mic_q.put_nowait, data)
                except RuntimeError:
                    break   # loop already closed — session is over
        except Exception as exc:
            print(f"  ⚠️  Mic capture stopped: {exc}")
        finally:
            stream.stop_stream()
            stream.close()

    # --------------------------------------------------------------------
    # Gemini 3.1 Flash Live session
    # --------------------------------------------------------------------

    async def _mic_pump(self, session, mic_q: "asyncio.Queue"):
        """Forward mic chunks to Gemini as they arrive. Cancelled when the session ends."""
        try:
            while True:
                chunk = await mic_q.get()
                await session.send_realtime_input(
                    audio=types.Blob(data=chunk, mime_type=f"audio/pcm;rate={MIC_RATE}")
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"  ⚠️  Mic upload stopped: {exc}")

    async def _receive_loop(self, session, turn_done: "asyncio.Event", pending: dict):
        """
        Consume the Live stream for the whole session, streaming model audio to
        the speaker as it arrives and accumulating both sides' transcripts.

        Sets `turn_done` on each completed model turn; the orchestrator clears it.
        """
        async for response in session.receive():
            sc = response.server_content
            if not sc:
                continue

            if sc.interrupted:
                # The person talked over the roast — drop what's still queued.
                self._flush_playback()
                print("  ✂️  Interrupted — listening.")

            if sc.model_turn:
                for part in sc.model_turn.parts:
                    if part.inline_data:
                        self._enqueue_audio(part.inline_data.data)
                        pending["activity"] = True

            if sc.input_transcription and sc.input_transcription.text:
                pending["user"] += sc.input_transcription.text
                pending["activity"] = True

            if sc.output_transcription and sc.output_transcription.text:
                pending["model"] += sc.output_transcription.text
                pending["activity"] = True

            if sc.turn_complete:
                turn_done.set()

    async def _await_turn(
        self, turn_done: "asyncio.Event", pending: dict, recv_task,
        idle_timeout: float, deadline: float,
    ) -> bool:
        """
        Wait for one complete model turn.

        Gives up after `idle_timeout` of true silence, but any activity — the
        person starting to speak, or the model starting to answer — resets the
        clock to TURN_TIMEOUT_S so a slow reply is never cut off mid-sentence.
        Returns False on timeout, on the hard session cap, or if the socket died.
        """
        turn_done.clear()
        pending["activity"] = False
        expires = time.monotonic() + idle_timeout

        while not turn_done.is_set():
            if recv_task.done():
                exc = recv_task.exception()
                if exc:
                    print(f"  ⚠️  Live stream ended: {exc}")
                return False
            if pending["activity"]:
                pending["activity"] = False
                expires = time.monotonic() + TURN_TIMEOUT_S
            now = time.monotonic()
            if now >= expires or now >= deadline:
                return False
            try:
                await asyncio.wait_for(
                    turn_done.wait(), timeout=min(0.25, expires - now)
                )
            except asyncio.TimeoutError:
                continue
        return True

    async def _drain_playback(self, timeout: float = DRAIN_TIMEOUT_S):
        """Let queued audio finish before we tear the session down."""
        expires = time.monotonic() + timeout
        while self.is_speaking() and time.monotonic() < expires:
            await asyncio.sleep(0.1)

    async def _live_session(self, image_bytes: bytes) -> dict:
        """
        Open one Gemini 3.1 Flash Live WebSocket session for a complete
        trick-or-treater interaction (roast + up to MAX_EXCHANGES exchanges).

        The mic streams continuously for the whole session and Gemini's
        server-side VAD decides when an utterance ends, so there is no local
        record-then-send stall and the person can interrupt the roast.
        """
        config = {
            "response_modalities": ["AUDIO"],
            # Charon: deep, dramatic — perfect for the Halloween Wizard of Oz
            "speech_config": {
                "voice_config": {
                    "prebuilt_voice_config": {"voice_name": "Charon"}
                }
            },
            "system_instruction": SYSTEM_PROMPT,
            # minimal thinking = lowest latency (default for 3.1)
            "thinking_config": {"thinking_level": "minimal"},
            # both directions, so traces carry what the person actually said
            "input_audio_transcription": {},
            "output_audio_transcription": {},
            # server-side VAD: ends the turn after VAD_SILENCE_MS of quiet
            "realtime_input_config": {
                "automatic_activity_detection": {
                    "disabled": False,
                    "prefix_padding_ms": VAD_PREFIX_PADDING_MS,
                    "silence_duration_ms": VAD_SILENCE_MS,
                }
            },
        }

        conversation_log = []
        exchanges_count  = 0

        self._ensure_speaker()
        self._flush_playback()   # nothing from a previous interaction should leak in

        loop      = asyncio.get_running_loop()
        mic_q     = asyncio.Queue()
        mic_stop  = threading.Event()
        mic_thr   = None
        pump_task = None
        recv_task = None
        pending   = {"user": "", "model": "", "activity": False}
        turn_done = asyncio.Event()
        deadline  = time.monotonic() + SESSION_MAX_S

        def flush_turn() -> bool:
            """Move accumulated transcripts into the log. True if the person spoke."""
            spoke = bool(pending["user"].strip())
            if spoke:
                print(f"  🗣️  Them: {pending['user'].strip()}")
                conversation_log.append(
                    {"role": "user", "content": pending["user"].strip()}
                )
            text = pending["model"].strip()
            if text:
                print(f"  🎃 Gemini: {text}")
            conversation_log.append(
                {"role": "assistant", "content": text or "[audio response]"}
            )
            pending["user"] = pending["model"] = ""
            return spoke

        try:
            async with self.client.aio.live.connect(model=MODEL, config=config) as session:
                recv_task = asyncio.create_task(self._receive_loop(session, turn_done, pending))

                # ── Initial roast ────────────────────────────────────────
                print("Sending costume image to Gemini Live...")
                await session.send_realtime_input(
                    video=types.Blob(data=image_bytes, mime_type="image/jpeg")
                )
                await session.send_realtime_input(
                    text="Roast this trick-or-treater's Halloween costume!"
                )

                # Open the mic now, not after the roast — the opening roast is
                # the longest thing the roaster says and the most likely thing
                # someone talks over. The prompt is already in flight, so this
                # leaves no window for ambient noise to trigger a stray turn.
                mic_thr = threading.Thread(
                    target=self._mic_worker, args=(loop, mic_q, mic_stop), daemon=True
                )
                mic_thr.start()
                pump_task = asyncio.create_task(self._mic_pump(session, mic_q))

                if await self._await_turn(
                    turn_done, pending, recv_task, TURN_TIMEOUT_S, deadline
                ):
                    flush_turn()
                else:
                    print("  ⚠️  No opening roast — moving on.")

                print(f"  🎤 Live — talk any time ({MAX_EXCHANGES} exchanges max).")

                for i in range(MAX_EXCHANGES):
                    got_turn = await self._await_turn(
                        turn_done, pending, recv_task, IDLE_TIMEOUT_S, deadline
                    )
                    if not got_turn:
                        if i == 0:
                            # Nobody said anything — send them off with a jab.
                            await session.send_realtime_input(
                                text=(
                                    "They didn't respond at all. Give a quick snarky farewell "
                                    "— mock them for being too stunned, scared, or embarrassed to reply."
                                )
                            )
                            if await self._await_turn(
                                turn_done, pending, recv_task, TURN_TIMEOUT_S, deadline
                            ):
                                flush_turn()
                        break
                    if flush_turn():
                        exchanges_count = i + 1
                    if time.monotonic() >= deadline:
                        print("  ⏱️  Session cap reached — wrapping up.")
                        break

                await self._drain_playback()

        finally:
            mic_stop.set()
            for task in (pump_task, recv_task):
                if task and not task.done():
                    task.cancel()
            for task in (pump_task, recv_task):
                if task:
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
            if mic_thr:
                mic_thr.join(timeout=2)

        return {
            "conversation_history": conversation_log,
            "exchanges_count":      exchanges_count,
        }

    # --------------------------------------------------------------------
    # Interaction orchestration
    # --------------------------------------------------------------------

    def run_interaction(self):
        print("\n" + "=" * 50)
        print("Starting new interaction...")
        print("=" * 50)

        timestamp = datetime.now().isoformat()
        self.last_interaction_time = time.time()

        pil_image, image_bytes = self.capture_image()

        # Bridge sync→async for the Live session
        result = asyncio.run(self._live_session(image_bytes))

        print("\nInteraction complete!")
        self._save_trace(pil_image, {
            "timestamp":            timestamp,
            "model":                MODEL,
            "conversation_history": result["conversation_history"],
            "exchanges_count":      result["exchanges_count"],
            "mode":                 "auto" if self.auto_detect else "manual",
        })

    def _save_trace(self, pil_image: Image.Image, data: dict):
        ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
        base = f"roast_{ts}"

        img_path = self.traces_dir / f"{base}.jpg"
        pil_image.save(img_path, format="JPEG", quality=85)
        print(f"✓ Saved image: {img_path}")

        json_path = self.traces_dir / f"{base}.json"
        with open(json_path, "w") as f:
            json.dump(data, f, indent=2)
        print(f"✓ Saved trace: {json_path}")

    # --------------------------------------------------------------------
    # Main run loop
    # --------------------------------------------------------------------

    def run(self):
        print("\n🎃 Halloween Roaster is running! 🎃")
        print("Press Ctrl+C to exit")
        if self.auto_detect:
            print(f"\n🤖 AUTO-DETECT MODE — cooldown: {self.cooldown_seconds}s")
            self._run_auto_detect()
        else:
            print("\n👤 MANUAL MODE")
            self._run_manual()

    def _run_auto_detect(self):
        try:
            while True:
                if self.is_cooldown_active():
                    rem = int(self.cooldown_seconds - (time.time() - self.last_interaction_time))
                    if rem % 10 == 0 or rem <= 5:
                        print(f"Cooldown: {rem}s remaining...", end="\r")
                    time.sleep(1)
                    continue
                if self.detect_person():
                    print("\n👻 Person detected! Starting interaction...")
                    self.run_interaction()
                    print(f"\nMonitoring resumed (cooldown: {self.cooldown_seconds}s)...")
                else:
                    print("Monitoring for trick-or-treaters...", end="\r")
                    time.sleep(0.5)
        except KeyboardInterrupt:
            print("\n\nShutting down...")
            self.cleanup()

    def _run_manual(self):
        try:
            while True:
                input("Press Enter when someone arrives (or Ctrl+C to exit)...")
                self.run_interaction()
                print("\nReady for next person...")
        except KeyboardInterrupt:
            print("\n\nShutting down...")
            self.cleanup()

    def cleanup(self):
        print("Cleaning up...")
        self.play_stop.set()
        if self.play_thread:
            self.play_thread.join(timeout=2)
        if self.speaker_stream:
            self.speaker_stream.stop_stream()
            self.speaker_stream.close()
        self.cap.release()
        self.pa.terminate()
        print("Goodbye! 🎃")


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------

def main():
    import argparse

    print("🎃 Halloween Costume Roaster 🎃")
    print("Powered by Gemini 3.1 Flash Live")
    print("=================================\n")

    parser = argparse.ArgumentParser(
        description="Halloween Costume Roaster — real-time voice via Gemini 3.1 Flash Live",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python3 halloween_roaster.py              # Auto-detect mode (default)
  python3 halloween_roaster.py --manual     # Press Enter to trigger each roast
  python3 halloween_roaster.py --cooldown 90
  python3 halloween_roaster.py --no-barge-in    # Speaker bleeds into the mic
        """,
    )
    parser.add_argument("--manual",   action="store_true", help="Disable auto-detection")
    parser.add_argument("--cooldown", type=int, default=60,
                        help="Seconds between detections (default: 60)")
    parser.add_argument("--no-barge-in", action="store_true",
                        help="Ignore the mic while the roaster is talking. Use if "
                             "the speaker bleeds into the mic and the roaster "
                             "interrupts itself.")
    args = parser.parse_args()

    try:
        roaster = HalloweenRoaster(
            auto_detect=not args.manual,
            cooldown_seconds=args.cooldown,
            barge_in=not args.no_barge_in,
        )
        roaster.run()
    except KeyboardInterrupt:
        print("\n\nExiting...")
    except Exception as exc:
        print(f"\nError: {exc}")
        import traceback
        traceback.print_exc()


if __name__ == "__main__":
    main()
