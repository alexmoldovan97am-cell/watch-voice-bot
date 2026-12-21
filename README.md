# watch-voice-bot — a voice assistant on your smartwatch, on your own server

A Wear OS watch app that records one spoken phrase and sends it to **your own
Python server**. The server transcribes it (ASR), asks an LLM for a short answer
and speaks the answer back — the watch plays the audio on its speaker.

```
Watch ("Voce Bot") ──POST /transcribe, WAV 16 kHz──▶ your server ──▶ JSON {text, reply, audio_b64}
                                                (ASR -> chat -> TTS)
```

This is the smartwatch path of a voice assistant bot (agent-bot / `metro-deva-voice`,
which normally talks over Mumble) extracted into a standalone server + app:
**no Mumble server, no phone, only the watch app**. Each user runs their own
server with their own API keys.

---

## 1. What you need

- **your own Linux VPS** (any provider — Hetzner, DigitalOcean, Contabo, …;
  CPU-only, no GPU, no local models: 1 vCPU / 512 MB is plenty) with
  Python 3.10–3.12 and `ffmpeg`, plus internet access
- API keys (all through HTTPS, nothing runs locally):
  - **Pollinations** — one key covers ASR, chat and the TTS fallback (`POLLINATIONS_API_KEY`)
  - **Groq** (optional) — fallback for ASR and chat
  - **Cartesia** (optional) — primary TTS (sonic-3); without it the Pollinations voice speaks
- a Wear OS watch (Android 8+, minSdk 26) that can reach your VPS on TCP 9010
  (public IP + open port, or a VPN your watch supports — note that Wear OS watches
  cannot run the Tailscale app, so a public IP with the port firewalled to your
  watch's network is the practical path)
- `adb` on your computer (to install the APK and set the server address)

---

## 2. Your own server on a VPS — step by step

Everything below runs on **your** VPS: each user sets up their own server; there
is no shared or central server.

### 2.0 Deploy on your VPS

```bash
ssh root@<VPS_IP>
apt update && apt install -y git
ufw allow 22/tcp && ufw allow 9010/tcp     # firewall on the VPS
# and in your provider's dashboard: allow inbound TCP 9010 in the security group
git clone <REPO_URL> /opt/watch-voice-bot
```

### 2.1 Install

One-shot script (system packages, venv, requirements, `config.yml`, `--check`):

```bash
bash install.sh
```

The manual steps the script runs:

```bash
apt install -y python3.12 python3.12-venv ffmpeg
cd server
python3.12 -m venv venv
venv/bin/pip install -r requirements.txt        # requests, PyYAML
```

`server/requirements.txt`:

| package | why |
|---|---|
| `requests` | HTTP calls to the ASR / chat / TTS APIs |
| `PyYAML` | reads `config.yml` |

`ffmpeg` (system package) decodes the uploaded audio to 16 kHz mono PCM and
converts the Pollinations TTS mp3 to PCM.

### 2.2 Keys and config

Secrets stay in files next to `config.yml` (they are git-ignored):

```bash
cd /opt/watch-voice-bot/server
cp config.example.yml config.yml
echo 'POLLINATIONS_API_KEY=your-pollinations-key > .env   # recommended: fills all three chains
echo 'your_groq_key'      > groq.key        # optional, Groq fallback
echo 'your_cartesia_key'  > cartesia.key    # optional, Cartesia TTS primary
chmod 600 .env groq.key cartesia.key
venv/bin/python watch_bot.py -c config.yml --check
```

`--check` prints one `ok` / `FAIL` line per requirement (keys, ffmpeg, config)
and runs a small local self-check of the text/audio helpers.

What `config.yml` controls — the defaults are the values tested in agent-bot:

| block | meaning |
|---|---|
| `watch_upload.host/port` | where the app uploads (`0.0.0.0:9010`; use `127.0.0.1` behind a tunnel) |
| `asr` | Pollinations MAI transcribe primary (`POLLINATIONS_API_KEY`), Groq whisper fallback (`groq_key_file`) |
| `voice_chat.providers` | list of OpenAI-compatible `/chat/completions` endpoints; keys tried in order, a 401/403/422/429/5xx or a refusal moves to the next key/model/provider; `key_env` reads an env var, `key_files` reads files |
| `voice_chat.history` | messages kept as context between turns (default 12) |
| `tts` | Cartesia sonic-3 primary (`cartesia_key_file` + `cartesia_voice`), Pollinations voice fallback (`tts.model` + `tts.voice`); `gain` amplifies the PCM before downsampling to 16 kHz; empty `cartesia_voice` = Pollinations only |
| `persona` | system prompt for every spoken answer (a short-reply hint is appended in code) |

Example `.env` file:

```bash
POLLINATIONS_API_KEY=your-pollinations-key
```

### 2.3 Run

Manual (for a first test):

```bash
cd /opt/watch-voice-bot/server
set -a; . ./.env; set +a
venv/bin/python watch_bot.py -c config.yml
# log: watch voice bot listening on 0.0.0.0:9010 (POST /transcribe)
```

As a service (unit assumes the repo is at `/opt/watch-voice-bot`):

```bash
cp server/watch-bot.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now watch-voice-bot
journalctl -u watch-voice-bot -f
# POST /transcribe   -> 200 {"text": ..., "reply": ..., "audio_b64": ..., "rate": 16000}
#                    -> 409 {"error": "busy"}      one phrase at a time, retry
#                    -> 422 {"error": ...}         too short / undecodable audio
```

The unit loads `server/.env` with `EnvironmentFile=` so `POLLINATIONS_API_KEY`
is in the environment.

---

## 3. The smartwatch app ("Voce Bot")

APK: download it from the GitHub release, or use the copy in the repo
(`apk/watch-voice-bot.apk`).

```bash
adb install -r -g apk/watch-voice-bot.apk
# point the app at YOUR server once (saved in its preferences, no rebuild needed):
adb shell am start -n app.watchvoice/.MainActivity --es url http://<YOUR_SERVER_IP>:9010/transcribe
```

Or build from source and change `DEFAULT_URL` in
`android/app/src/main/java/app/watchvoice/ListenService.java`:

```bash
cd android
ANDROID_HOME=/path/to/android-sdk gradle assembleDebug
# -> app/build/outputs/apk/debug/app-debug.apk
```

### Usage

1. Open **Voce Bot** on the watch.
2. Press **Porneste** and grant the microphone + notifications permissions.
3. Talk close to the watch. When the level passes the threshold, the app
   records the phrase, shows `Trimit...`, then the reply text, and plays the
   reply **on the watch speaker**. The slider (`prag`) adjusts how loud speech
   must be to trigger — raise it if the watch triggers on ambient noise.
4. The status line stays `Ascult...` between phrases.

The app keeps a foreground service with a partial wake lock, so it works with
the screen off. Wear OS may still kill background apps aggressively: make sure
the app is not "restricted" in the watch's battery settings.

---

## 4. End-to-end test (no watch before you try it)

```bash
# talk into your computer's microphone, or use any speech WAV/MP3/m4a file
curl -s --data-binary @speech.wav -H 'Content-Type: audio/wav' \
     http://127.0.0.1:9010/transcribe | python3 -m json.tool
```

Expect `{"text": "...", "reply": "...", "audio_b64": "...", "rate": 16000}`.
`audio_b64` is base64 PCM s16le 16 kHz mono: decode and play it to check the voice:

```bash
curl -s --data-binary @speech.wav http://127.0.0.1:9010/transcribe \
 | python3 -c 'import sys,json,base64; open("reply.pcm","wb").write(base64.b64decode(json.load(sys.stdin)["audio_b64"]))'
ffplay -f s16le -ar 16000 -ac 1 reply.pcm
```

---

## 5. How it works

`server/watch_bot.py`:

- `POST /transcribe` (any path): body = audio bytes, any format `ffmpeg` reads
  (the watch sends a 44-byte-header WAV, 16 kHz mono).
- `ffmpeg` -> PCM s16le 16 kHz mono, minimum 0.3 s.
- ASR: Pollinations `/v1/audio/transcriptions` with `asr.pollinations_model`
  (MAI transcribe auto-detects the language; it rejects `language`/`temperature`
  parameters), else Groq whisper with `asr.groq_key_file`.
- Chat: `voice_chat.providers` in order, OpenAI-compatible `/chat/completions`,
  the `persona` as system prompt plus the last `history` messages; the answer
  is kept as context for the next phrase. `/new` is not a special command here —
  restart the service to clear the history.
- TTS: Cartesia sonic-3 (48 kHz PCM) primary, Pollinations voice fallback, split
  into <=220-char pieces synthesized in parallel; markdown/symbols stripped
  before speaking; `tts.gain` amplification; downsample 48 -> 16 kHz by
  averaging every 3 samples (a third of the bytes for the watch).
- Reply JSON: `text`, `reply`, `audio_b64`, `rate: 16000`.
- One request at a time: a second concurrent upload gets `409 {"error": "busy"}`.
  `GET /healthz` answers `{"ok": true}`.

`android/` (plain Views, no AndroidX, minSdk 26):

- `ListenService`: continuous `AudioRecord` (16 kHz mono, 48 kHz fallback),
  RMS gate + 3-frame onset + 700 ms hang, 200 ms preroll, 0.4–20 s phrases;
  one WAV POST to the configured URL; plays `audio_b64` with `AudioTrack`.
- `MainActivity`: status, live level, threshold slider, start/stop toggle; reads
  the server URL from `SharedPreferences` (`url`), set by the adb command above.

```
server/watch_bot.py          the whole server (HTTP -> ASR -> chat -> TTS)
server/config.example.yml    example configuration (defaults = agent-bot's)
server/requirements.txt      Python dependencies
server/watch-bot.service     systemd unit
android/                     the watch app (Voce Bot)
apk/watch-voice-bot.apk      prebuilt debug APK
install.sh                   one-shot server installer
```

---

## 6. Troubleshooting

| symptom | cause / fix |
|---|---|
| `--check` prints `FAIL ASR` / `FAIL chat` / `FAIL TTS` | the keys are missing: put `POLLINATIONS_API_KEY=your-pollinations-key in `server/.env`, or add `groq.key` / `cartesia.key` |
| `FAIL ffmpeg on PATH` | `apt install -y ffmpeg` |
| watch says `Retea: ConnectException` / timeout | wrong IP/port in the app (`--es url`), firewall / provider security group on 9010, or the watch has no network route to the VPS (public IP needed — the watch cannot use Tailscale) |
| watch says `Eroare 422` | audio too short or silent — talk closer to the watch / lower the `prag` slider |
| watch says `Eroare 409` | the previous phrase is still being answered (ASR + TTS takes a few seconds); wait and retry |
| `Eroare 502` | every provider failed — read `journalctl -u watch-voice-bot`; usually a key quota (401/429) or a wrong model name |
| no sound on the watch | check the watch media volume; the watch plays `audio_b64` with `AudioTrack` — the reply text still shows on screen |
| serves nothing / wrong port | `ss -ltnp | grep 9010`; restart with `systemctl restart watch-voice-bot` |
| slow answers | each answer is ASR + LLM + TTS over the network (typically ~3–15 s); Groq + Cartesia are the fast combination |
| TTS voice falls back every time | read the log: `Cartesia failed (…); falling back to Pollinations` — Cartesia key/plan issue, the fallback voice still works |

**Security note:** anyone who can reach port 9010 can spend your API keys. Keep
the port closed except for your watch's IP/network, or put the server behind a
VPN/tunnel and set `watch_upload.host: 127.0.0.1`.

---

## 7. What is not included

- Mumble (`pymumble`) and the multi-speaker room logic — this repo is the
  watch-only path; no Mumble server is needed.
- The phone apps from the original setup: `Tap Bot` (shake-to-record, text on
  screen) and `Ascult Bot` (listen-only TCP :9001 speaker stream).
- Local ASR models (GigaAM) or local LLMs — the server uses the hosted APIs.
- `/new` session reset — restarting the service clears the chat history.
