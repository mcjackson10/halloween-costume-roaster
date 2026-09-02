# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

A Raspberry Pi 5 project that uses computer vision and AI to recognize Halloween costumes, roast trick-or-treaters with witty comments, and engage in real-time voice banter. Features two-stage automatic person detection (motion + YOLO11n) and supports both manual and autonomous modes. Uses **Google Gemini 3.1 Flash Live** for vision analysis, conversation generation, and real-time audio streaming. Saves interaction traces (images + conversation logs) locally for offline analysis.

## Development Commands

### Setup
```bash
# Initial setup (Raspberry Pi)
./setup.sh

# Or manual virtual environment setup
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### Running the Application
```bash
# Auto-detect mode (default) - automatically detects people
python3 halloween_roaster.py

# Manual mode - press Enter to trigger
python3 halloween_roaster.py --manual

# Custom cooldown (seconds between detections)
python3 halloween_roaster.py --cooldown 90

# Disable barge-in if the speaker bleeds into the mic and the roaster
# interrupts itself (no acoustic echo cancellation on the Pi)
python3 halloween_roaster.py --no-barge-in

# View all options
python3 halloween_roaster.py --help
```

### Testing
```bash
# Test all components
python3 test_components.py

# Test person detection logic (unit tests, no hardware required)
python3 test_person_detection.py

# Test the full-duplex audio pipeline (no hardware, no API key, no network)
python3 test_audio_pipeline.py

# Test individual hardware components
arecord -d 5 test.wav                # Test microphone
aplay test.wav                       # Test speaker
```

### Configuration
```bash
# Set API key (required) — get a free key at https://aistudio.google.com/app/apikey
export GOOGLE_API_KEY="your-key-here"

# Or create .env file (either variable name works)
echo 'GOOGLE_API_KEY=your-key-here' > .env
# Alternative:
echo 'GEMINI_API_KEY=your-key-here' > .env
```

## Architecture

### Single-Class Design
The entire application is contained in the `HalloweenRoaster` class (halloween_roaster.py:67-468). This monolithic design was chosen for simplicity and ease of deployment on a Raspberry Pi.

### Module-Level Constants (halloween_roaster.py:38-64)

```python
MIC_RATE     = 16000   # Gemini Live expects 16 kHz PCM input
SPEAKER_RATE = 24000   # Gemini Live outputs 24 kHz PCM
AUDIO_FORMAT = pyaudio.paInt16
CHANNELS     = 1
CHUNK        = 1024
MODEL        = "gemini-3.1-flash-live-preview"
SYSTEM_PROMPT = "..."  # ~1200-char personality prompt
```

### Core Components

1. **Constructor / Initialization** (halloween_roaster.py:68-113)
   - Loads `GOOGLE_API_KEY` or `GEMINI_API_KEY` from `.env`
   - Creates `genai.Client` for Gemini API
   - Initializes PyAudio for audio I/O
   - Opens USB camera via OpenCV `VideoCapture(0, CAP_V4L2)` at 1920x1080/30fps (MJPEG)
   - Flushes 5 warm-up frames and waits 1s before use
   - Conditionally initializes two-stage person detection

2. **Two-Stage Person Detection** (halloween_roaster.py:119-161)
   - Stage 1 — Motion (`detect_motion`, line 139): MOG2 background subtractor; triggers if any contour area > 5000 px
   - Stage 2 — Person (`detect_person`, line 147): YOLO11n with confidence threshold 0.4, class filter `[0]` (person), imgsz 320
   - Initialization (`_init_detection`, line 119): Attempts NCNN export of YOLO11n for faster CPU inference; falls back to standard PyTorch model on failure

3. **Cooldown System** (halloween_roaster.py:163-166)
   - `is_cooldown_active()` checks elapsed time since `last_interaction_time`
   - Default 60 seconds, configurable via `--cooldown` flag
   - Countdown printed every 10s and during final 5s

4. **Camera Capture** (halloween_roaster.py:172-182)
   - `capture_image()` reads a frame from the OpenCV capture
   - Converts BGR → RGB → PIL Image → JPEG bytes (quality=85)
   - Returns `(PIL Image, raw JPEG bytes)` tuple

5. **Audio I/O with PyAudio — full duplex** (halloween_roaster.py:229-326)
   - **Speaker** (`_ensure_speaker`, line 229): Opens the 24 kHz output stream and its playback thread **once** for the life of the process; every interaction reuses them. `_play_worker` (line 245) drains `self.play_q` to the stream.
   - **Playback window** (`_enqueue_audio`, line 257): Tracks `playback_until` — the monotonic time queued audio will actually finish sounding — so the echo guard knows when the roaster is still audible. `_flush_playback` (line 269) drops queued audio on barge-in.
   - **Mic** (`_mic_worker`, line 282): Daemon thread reading 16 kHz PCM continuously and handing chunks to the event loop via `call_soon_threadsafe`. Blocking reads live here so the WebSocket keeps being serviced while the person talks. There is no local record-then-send stall and no local VAD.
   - **Echo guard**: the Pi has no acoustic echo cancellation, so while `is_speaking()` is true the mic is replaced with *silence* (never dropped — server VAD needs a continuous stream) unless it clears `BARGE_IN_RMS`. `--no-barge-in` makes it fully deaf while talking.

6. **Gemini Live Session** (halloween_roaster.py:253-379)
   - **`_mic_pump(session, mic_q)`** (line 328, async): Forwards mic chunks to Gemini as they arrive.
   - **`_receive_loop(session, ...)`** (line 341, async): Runs for the whole session. Streams model audio to the speaker, accumulates **both** transcripts, flushes playback on `interrupted`, and sets an event on each `turn_complete`.
   - **`_await_turn(...)`** (line 375, async): Waits for one completed model turn. Gives up after `IDLE_TIMEOUT_S` of true silence, but any activity resets the clock to `TURN_TIMEOUT_S` so a slow reply is never cut off. Returns False if the receive loop dies or the session cap is hit.
   - **`_live_session(image_bytes)`** (line 417, async): Opens one WebSocket via `client.aio.live.connect()`, sends the costume image + trigger text, then opens the mic for the rest of the session. Gemini's **server-side VAD** decides turn boundaries — no `audio_stream_end` signal.

7. **Interaction Orchestration** (halloween_roaster.py:559-596)
   - `run_interaction()` (line 559): Captures image, bridges sync→async with `asyncio.run(_live_session(...))`, saves trace
   - `_save_trace()` (line 581): Writes `traces/roast_YYYYMMDD_HHMMSS.jpg` and `traces/roast_YYYYMMDD_HHMMSS.json`

8. **Main Loop** (halloween_roaster.py:598-650)
   - `run()` (line 598): Delegates to `_run_auto_detect()` or `_run_manual()`
   - `_run_auto_detect()` (line 608): Polls with 0.5s sleep; detects person after cooldown expires; triggers `run_interaction()`
   - `_run_manual()` (line 628): Blocks on `input()` waiting for Enter; no cooldown enforced
   - `cleanup()` (line 638): Stops the playback thread, closes the speaker stream, releases OpenCV capture, terminates PyAudio

### Interaction Flow

**Auto-Detect Mode** (default):
1. Continuous camera monitoring (0.5s poll interval)
2. When cooldown has expired and a person is detected:
   - Capture 1920x1080 JPEG
   - Open Gemini Live WebSocket session
   - Send image + trigger text → stream roast audio back and play it as it arrives
   - Open the mic for the rest of the session. It streams continuously; Gemini's
     server-side VAD finds the utterance boundaries. Up to `MAX_EXCHANGES` comebacks.
   - The person can talk over the roast — barge-in flushes queued audio and Gemini
     starts a new turn
   - If nobody speaks for `IDLE_TIMEOUT_S` on the first exchange: send snarky
     farewell prompt → play farewell
3. Save trace files; start cooldown timer; resume monitoring

**Manual Mode** (`--manual` flag):
1. Wait for user to press Enter
2. Same interaction flow as auto-detect
3. No cooldown enforced

### Gemini Live Session Configuration

```python
config = {
    "response_modalities": ["AUDIO"],
    "speech_config": {
        "voice_config": {
            "prebuilt_voice_config": {"voice_name": "Charon"}  # deep/dramatic
        }
    },
    "system_instruction": SYSTEM_PROMPT,
    "thinking_config": {"thinking_level": "minimal"},  # lowest latency
    # both directions, so traces carry what the person actually said
    "input_audio_transcription": {},
    "output_audio_transcription": {},
    # server-side VAD ends the turn after VAD_SILENCE_MS of quiet, replacing
    # the old local record-then-send loop and its 2000 ms stall
    "realtime_input_config": {
        "automatic_activity_detection": {
            "disabled": False,
            "prefix_padding_ms": VAD_PREFIX_PADDING_MS,
            "silence_duration_ms": VAD_SILENCE_MS,
        }
    },
}
```

### Trace File Generation (halloween_roaster.py:581-596)

After each interaction, two files are written to `traces/`:

**`roast_YYYYMMDD_HHMMSS.jpg`** (~400 KB)
- 1920x1080 JPEG at 85% quality

**`roast_YYYYMMDD_HHMMSS.json`** (~3 KB)
```json
{
  "timestamp": "2024-10-31T20:15:30.123456",
  "model": "gemini-3.1-flash-live-preview",
  "conversation_history": [
    {"role": "assistant", "content": "roast text or [audio roast]"},
    {"role": "user",      "content": "what the person actually said"},
    {"role": "assistant", "content": "comeback text or [audio comeback]"}
  ],
  "exchanges_count": 1,
  "mode": "auto"
}
```

## Key Implementation Details

### API Usage
- **Model**: `gemini-3.1-flash-live-preview` for vision, conversation, STT, and TTS
- **Single connection per interaction**: one WebSocket session handles everything
- **Audio format in**: 16 kHz, 16-bit, mono PCM (`audio/pcm;rate=16000`)
- **Audio format out**: 24 kHz, 16-bit, mono PCM
- **No separate STT step**: raw mic audio goes directly to Gemini
- **No separate TTS step**: Gemini streams audio back in real time

### Hardware Dependencies
- **Camera**: USB camera via OpenCV `VideoCapture` (not Picamera2/CSI)
  - Tested with Arducam 4K 8MP IMX219 USB
  - Opens as `/dev/video0` with `CAP_V4L2` backend and `MJPG` codec
- **Person Detection**: OpenCV MOG2 + YOLO11n (via `ultralytics`)
- **Microphone**: Direct PyAudio stream at 16 kHz
- **Speaker**: Direct PyAudio stream at 24 kHz

### State Management
- `self.client`: Gemini API client (persistent across interactions)
- `self.cap`: OpenCV VideoCapture (persistent)
- `self.pa`: PyAudio instance (persistent)
- `self.speaker_stream`, `self.play_thread`, `self.play_q`, `self.play_stop`: speaker output, opened once and shared by every interaction
- `self.playback_until`: monotonic time the queued audio stops sounding — drives `is_speaking()` and the echo guard
- `self.barge_in`: whether the mic is live while the roaster talks
- `self.auto_detect`: Boolean for mode selection
- `self.cooldown_seconds`: Configurable cooldown duration
- `self.last_interaction_time`: Timestamp for cooldown tracking
- `self.traces_dir`: `Path("traces")` for output files
- `self.bg_subtractor`, `self.person_model`: Detection objects (auto-detect only)
- Conversation history is **local to each `_live_session()` call** — no instance-level conversation state persists between interactions

### Error Handling
- Missing API key: raises `ValueError` at init
- Camera not found: raises `RuntimeError` at init
- Gemini response timeout: prints warning, moves on (30s limit per turn)
- No user speech detected: `_await_turn()` returns False after `IDLE_TIMEOUT_S`; triggers farewell on first exchange, ends the session otherwise
- Live stream dies mid-session: `_await_turn()` notices the dead receive task and returns instead of blocking
- Mic or speaker stream fails: the worker prints a warning and the session degrades rather than crashing
- YOLO11n NCNN export failure: falls back to standard model silently

## Customization Points

### Person Detection Sensitivity
- Motion threshold: `self.motion_threshold = 5000` (halloween_roaster.py:124) — lower to detect smaller motion
- YOLO11n confidence: `self.person_confidence_threshold = 0.4` (halloween_roaster.py:125) — lower for more detections
- YOLO11n input size: `imgsz=320` in `detect_person()` (halloween_roaster.py:154) — higher for accuracy, lower for speed

### Roast Personality
- System prompt: `SYSTEM_PROMPT` constant (halloween_roaster.py:52-64)
- Voice: `"voice_name": "Charon"` in `_live_session()` (halloween_roaster.py:311) — other options: Puck, Kore, Fenrir, Aoede, etc.

### Conversation Length
- `MAX_EXCHANGES` (halloween_roaster.py:56) — voice exchanges after the opening roast

### Timeouts
All in the constants block at halloween_roaster.py:54-71:
- `VAD_SILENCE_MS = 700` — end-of-utterance quiet before Gemini closes the turn. This is the main knob for perceived snappiness.
- `VAD_PREFIX_PADDING_MS = 300` — audio kept from just before speech onset
- `TURN_TIMEOUT_S = 30.0` — cap on one model turn once it is under way
- `IDLE_TIMEOUT_S = 12.0` — silence before assuming they've wandered off
- `SESSION_MAX_S = 150.0` — hard cap on one interaction
- `BARGE_IN_RMS = 1200` — how loud you must be to talk over the roaster. Raise it if the roaster interrupts itself; lower it if it won't let you cut in.
- `ECHO_TAIL_S = 0.25` — extra echo guard for speaker/Bluetooth latency

### Cooldown Duration
- Default: 60 seconds
- Command line: `--cooldown <seconds>`

### Operating Mode
- Auto-detect (default): Continuous monitoring with YOLO11n
- Manual mode: `--manual` flag for Enter key trigger

## Testing Strategy

**`test_components.py`** tests each subsystem independently:
1. Package imports
2. API key configuration (checks for `GOOGLE_API_KEY` / `GEMINI_API_KEY`)
3. Camera (hardware test)
4. Microphone availability
5. Audio output and TTS
6. Gemini API connectivity

**`test_person_detection.py`** runs logic-only unit tests (no hardware required):
1. Cooldown timing logic
2. Mode selection (auto vs manual)
3. Detection parameter validation

**`test_audio_pipeline.py`** tests the full-duplex audio path with no hardware,
API key, or network. It stubs PyAudio/OpenCV/PIL/dotenv/google-genai in
`sys.modules` and drives the *real* functions against a fake Live session:
1. Speaker stream is opened once, not per turn
2. Playback-window accounting and barge-in flush
3. Echo guard — suppresses speaker bleed, passes genuine interruptions, never gaps the stream
4. Turn deadline extends on activity, gives up on silence, detects a dead stream
5. Session config enables both transcriptions and server-side VAD
6. Conversation log carries both sides; mic is streamed, not buffered

Run `test_components.py` before deploying to catch configuration issues early.

## Raspberry Pi Specific Notes

- USB camera connects as `/dev/video0`; confirm with `ls /dev/video*`
- Bluetooth speaker pairs via `bluetoothctl`; PulseAudio routes audio
- YOLO11n NCNN export speeds up inference on CPU — requires `ultralytics` package
- System dependencies installed via apt (see setup.sh)
- OpenCV requires system libraries (`libopencv-dev`, `python3-opencv`)
- Virtual environment recommended to avoid system Python conflicts
- Systemd service file (`halloween-roaster.service`) available for auto-start on boot

## API Key Security

- Never commit API keys to repository
- Use environment variables or `.env` file
- Both `GOOGLE_API_KEY` and `GEMINI_API_KEY` are accepted (halloween_roaster.py:75)
- Get a free key at https://aistudio.google.com/app/apikey
