# 🎃 Halloween Costume Roaster

A fun Raspberry Pi 5 project that uses computer vision and AI to recognize Halloween costumes, roast trick-or-treaters with witty comments, and engage in playful banter through voice interaction.

## Features

- **Automatic Person Detection**: Uses OpenCV computer vision to continuously monitor for trick-or-treaters (~2 FPS)
- **Intelligent Cooldown System**: Prevents re-roasting the same person (default 60s, configurable)
- **Dual Operating Modes**: Auto-detect (default) or manual trigger mode
- **Costume Recognition**: Uses GPT-4o mini with vision capabilities to identify and analyze costumes
- **Witty Roasts**: Generates funny, family-friendly roasts about costumes
- **Voice Interaction**: Listens for responses and engages in back-and-forth conversation
- **Audio Output**: Speaks responses through a Bluetooth speaker
- **Camera Integration**: Captures photos using Raspberry Pi Camera Module
- **Trace File Generation**: Automatically saves interaction logs (image + conversation JSON) locally for offline analysis

## Hardware Requirements

- Raspberry Pi 5
- Raspberry Pi Camera Module (v2 or v3 recommended)
- USB Microphone or compatible microphone
- Bluetooth Speaker (paired with Raspberry Pi)
- Power supply for Raspberry Pi

## Software Requirements

- Raspberry Pi OS (64-bit recommended)
- Python 3.9 or higher
- OpenCV 4.8 or higher (for person detection)
- Active internet connection (for LLM API calls and speech recognition)
- OpenAI API key

## Setup Instructions

### 1. Hardware Setup

**Camera Module:**
```bash
# Enable camera interface
sudo raspi-config
# Navigate to Interface Options > Camera > Enable

# Verify camera is detected
libcamera-hello --list-cameras
```

**Bluetooth Speaker:**
```bash
# Pair Bluetooth speaker
bluetoothctl
# In bluetoothctl:
# - scan on
# - pair <SPEAKER_MAC_ADDRESS>
# - connect <SPEAKER_MAC_ADDRESS>
# - trust <SPEAKER_MAC_ADDRESS>
# - exit

# Set as default audio output
pactl set-default-sink <SPEAKER_NAME>
```

**Microphone:**
```bash
# List audio devices
arecord -l

# Test microphone
arecord -d 5 test.wav
aplay test.wav
```

### 2. Software Installation

**Update System:**
```bash
sudo apt update && sudo apt upgrade -y
```

**Install System Dependencies:**
```bash
# Install required system packages
sudo apt install -y python3-pip python3-picamera2 \
    portaudio19-dev python3-pyaudio \
    libcamera-dev libatlas-base-dev \
    ffmpeg libopencv-dev python3-opencv

# Install additional audio dependencies
sudo apt install -y pulseaudio pulseaudio-utils
```

**Install Python Dependencies:**
```bash
# Navigate to project directory
cd /path/to/Halloween

# Install Python packages
pip3 install -r requirements.txt
```

### 3. Configuration

**Set up API Key:**
```bash
# Add to ~/.bashrc or ~/.profile
echo 'export OPENAI_API_KEY="your-api-key-here"' >> ~/.bashrc
source ~/.bashrc

# Or create a .env file in the project directory
echo 'OPENAI_API_KEY=your-api-key-here' > .env
```

**Get OpenAI API Key:**
1. Sign up at https://platform.openai.com/
2. Navigate to API Keys section
3. Create a new API key
4. Copy and use in the configuration above

### 4. Test Components

**Test Camera:**
```bash
libcamera-still -o test.jpg
```

**Test Microphone:**
```bash
python3 -c "import speech_recognition as sr; r = sr.Recognizer(); m = sr.Microphone(); print('Microphone initialized successfully')"
```

**Test Speaker:**
```bash
python3 -c "from gtts import gTTS; import pygame; pygame.mixer.init(); tts = gTTS('Testing speaker'); tts.save('test.mp3'); pygame.mixer.music.load('test.mp3'); pygame.mixer.music.play(); import time; time.sleep(2)"
```

## Usage

### Running the Program

**Auto-Detect Mode (Default):**
```bash
# Automatically detects when people arrive
python3 halloween_roaster.py

# With custom cooldown (default is 60 seconds)
python3 halloween_roaster.py --cooldown 90
```

**Manual Mode:**
```bash
# Press Enter to trigger roasts manually
python3 halloween_roaster.py --manual
```

**View All Options:**
```bash
python3 halloween_roaster.py --help
```

### How It Works

**Auto-Detect Mode (Default):**
1. **Start the program** - System initializes camera, microphone, speaker, and person detection
2. **Continuous monitoring** - OpenCV monitors camera feed at ~2 FPS for people
3. **Person detected** - When someone enters the frame AND cooldown has expired:
   - **Camera captures** a high-resolution photo of their costume
   - **AI analyzes** the costume and generates a witty roast
   - **Roast is spoken** through the Bluetooth speaker
   - **System listens** for a response (8 second timeout)
   - **If they respond**, the AI generates a comeback and banter continues (up to 3 exchanges)
   - **Trace files saved** - Image and conversation log stored locally in `traces/` directory
4. **Cooldown starts** - 60-second timer prevents re-roasting the same person
5. **Resume monitoring** - System returns to watching for the next trick-or-treater

**Manual Mode:**
1. **Start the program** - System initializes camera, microphone, and speaker
2. **Press Enter** when a trick-or-treater arrives
3. **Same interaction flow** as auto-detect (capture, analyze, roast, converse, save traces)
4. **Repeat** - Press Enter for the next person (no cooldown enforced)

### Example Interaction

```
Trick-or-treater: *arrives in skeleton costume*
System: "Oh look, a skeleton! Did you raid your biology classroom or just give up on creativity?
         At least your costume has more personality than you do!"

Trick-or-treater: "Hey, skeletons are classic!"
System: "Classic? Sure, if by classic you mean the same thing every third kid is wearing tonight!
         But hey, at least you'll blend in with the other 47 skeletons I'll see tonight!"
```

## Troubleshooting

### Camera Issues
```bash
# Check camera connection
vcgencmd get_camera

# Ensure camera is enabled in config
sudo raspi-config
```

### Audio Issues
```bash
# Check audio devices
aplay -l
pactl list sinks

# Restart pulseaudio
pulseaudio -k
pulseaudio --start
```

### Microphone Not Working
```bash
# Test with alsa
arecord -l
arecord -D hw:1,0 -d 5 -f cd test.wav

# Adjust microphone levels
alsamixer
```

### API Errors
- Verify API key is set correctly: `echo $OPENAI_API_KEY`
- Check internet connection
- Verify API credits at https://platform.openai.com/usage

### Speech Recognition Errors
- Ensure internet connection (Google Speech Recognition requires internet)
- Check microphone sensitivity in `alsamixer`
- Adjust ambient noise calibration in code if needed

## Customization

### Person Detection Sensitivity

Edit detection parameters in `halloween_roaster.py` (lines 122-127):

```python
# Adjust these values in the detect_person() method
people = cascade.detectMultiScale(
    gray,
    scaleFactor=1.1,      # Lower = more sensitive (1.05-1.3)
    minNeighbors=3,       # Lower = more detections (2-5)
    minSize=(100, 100)    # Minimum person size in pixels
)
```

### Cooldown Duration

```bash
# Via command line (recommended)
python3 halloween_roaster.py --cooldown 90  # 90 seconds

# Or edit default in code (halloween_roaster.py, line ~50)
```

### Adjust Roast Style

Edit the prompts in `halloween_roaster.py`:

```python
# Line ~158 - Initial roast prompt
"text": "You are a snarky, witty Halloween costume critic..."

# Line ~206 - Conversation prompt
system_prompt = """You are a snarky, witty Halloween character..."""
```

### Change Conversation Length

Edit the constants block near the top of `halloween_roaster.py`:
```python
MAX_EXCHANGES = 3      # voice exchanges after the opening roast
SESSION_MAX_S = 150.0  # hard cap on one interaction
```

### Adjust Turn-Taking and Listening

Gemini's server-side VAD decides when someone has finished talking — there is no
local recording timeout to tune. The knobs are:
```python
VAD_SILENCE_MS = 700    # quiet before Gemini closes the turn (snappiness)
IDLE_TIMEOUT_S = 12.0   # silence before assuming they wandered off
TURN_TIMEOUT_S = 30.0   # cap on one model turn once it is under way
```

### Barge-In and Echo

The person can talk over the roast. Because the Pi has no acoustic echo
cancellation, the mic is gated while the roaster is speaking:
```python
BARGE_IN_RMS = 1200   # how loud you must be to cut in
ECHO_TAIL_S  = 0.25   # extra guard for speaker/Bluetooth latency
```
Raise `BARGE_IN_RMS` if the roaster interrupts itself; lower it if it won't let
you cut in. If your speaker bleeds into the mic badly, run with `--no-barge-in`
to make it fully deaf while talking.

## Trace Files and Cloud Storage

### What Are Trace Files?

After each interaction, the system automatically saves detailed logs for offline analysis:

**Files Generated:**
- **Image**: `roast_YYYYMMDD_HHMMSS.jpg` (~400 KB)
  - 1920x1080 JPEG of the trick-or-treater
  - 85% quality (good balance of size/quality)

- **JSON Log**: `roast_YYYYMMDD_HHMMSS.json` (~3 KB)
  - Timestamp (ISO 8601 format)
  - Costume description from vision API
  - Complete conversation history
  - Number of exchanges
  - Operating mode (auto/manual)

**Total storage: ~500 KB per trick-or-treater**

### Storage Options

**1. Local Storage (Default)**
```bash
# Files saved to traces/ directory
python3 halloween_roaster.py
```
- Files remain on Raspberry Pi
- Must manually manage storage
- Good for testing or when internet is unavailable

**2. Manual Backup (Recommended)**

After Halloween, copy the traces folder to another device:
```bash
# From your computer, copy all trace files
scp -r pi@raspberrypi.local:~/halloween-costume-roaster/traces ./halloween-2025-traces

# Or zip and transfer
zip -r traces.zip traces/
```

## Advanced Configuration

### Auto-start on Boot

Create a systemd service:
```bash
sudo nano /etc/systemd/system/halloween-roaster.service
```

Add:
```ini
[Unit]
Description=Halloween Costume Roaster
After=network.target sound.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/Halloween
Environment="OPENAI_API_KEY=your-key-here"
ExecStart=/usr/bin/python3 /home/pi/Halloween/halloween_roaster.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

Enable:
```bash
sudo systemctl enable halloween-roaster
sudo systemctl start halloween-roaster
```

## Cost Considerations

- OpenAI GPT-4o mini API calls are very cost-effective
- Each interaction uses approximately 2-4 API calls
- Image analysis: ~$0.0002-0.0005 per image
- Text generation: ~$0.0001-0.0002 per response
- Budget approximately $0.0007 per trick-or-treater (~$0.07 for 100 people)
- **95% cheaper than Claude 3.5 Sonnet**

## Safety and Privacy

- Images are sent to OpenAI's API for analysis
- Consider adding a privacy notice for visitors
- **Trace files**: Images and conversation logs are saved locally
  - Stored in `traces/` directory (~500 KB per visitor)
  - Contains: Photo, timestamp, costume description, conversation
  - Backup manually after Halloween
- Speech is processed by Google's Speech Recognition API
- **Privacy considerations**: Inform visitors about photo capture and data storage

## License

This project is provided as-is for educational and entertainment purposes.

## Credits

- Built with OpenAI's GPT-4o mini
- Uses Google Speech Recognition
- Text-to-speech via gTTS

## Support

For issues or questions:
1. Check the troubleshooting section above
2. Review Raspberry Pi camera documentation
3. Check OpenAI API documentation

Happy Halloween! 🎃👻
