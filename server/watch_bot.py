#!/usr/bin/env python3
"""watch-voice-bot server: the watch voice flow from agent-bot, without Mumble.

The smartwatch app (android/) records one phrase and POSTs it as WAV to
POST /transcribe. The server runs ffmpeg -> ASR -> chat -> TTS and answers JSON:

    {"text": ASR text, "reply": answer, "audio_b64": reply speech as PCM s16le
     16 kHz mono, "rate": 16000}

The ASR chain (Pollinations primary, Groq fallback), the chat provider list and
the TTS chain (Cartesia primary, Pollinations Ioana fallback) mirror
agent-bot's voice_config.yml.
"""
import argparse
import array
import base64
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import wave
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

import requests
import yaml

BASE = os.path.dirname(os.path.abspath(__file__))

log = logging.getLogger("watch-voice")
_h = logging.StreamHandler(sys.stdout)
_h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
log.addHandler(_h)
log.setLevel(logging.INFO)

_MD_PATTERNS = [
    (re.compile(r"```.*?```", re.S), " "),
    (re.compile(r"`([^`]*)`"), r"\1"),
    (re.compile(r"\*\*(.+?)\*\*", re.S), r"\1"),
    (re.compile(r"__(.+?)__", re.S), r"\1"),
    (re.compile(r"(?<!\w)[*](?!\s)(.+?)(?<!\s)[*](?!\w)", re.S), r"\1"),
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),
    (re.compile(r"^#{1,6}\s+", re.M), ""),
    (re.compile(r"^\s*[-*+]\s+", re.M), ""),
    (re.compile(r"^\s*\d+\.\s+", re.M), ""),
    (re.compile(r"^\s*>\s?", re.M), ""),
    (re.compile(r"^\s*[-=]{3,}\s*$", re.M), ""),
]
_STRIP_JUNK_RE = re.compile(r"(?:_|[^\w\s.!?,;:%\-()\"'])")
_WS_RE = re.compile(r"\s+")
_TTS_SPLIT_RE = re.compile(r"(?<=[.!?;:])\s+")
# refusal / content-filter answered with HTTP 200: try the next model/provider
_REFUSAL_RE = re.compile(
    r"^\s*(i'?m sorry|i am sorry|i can'?t|i cannot|sorry[,.! ]+(but )?i can|as an ai|i apologi|"
    r"nu pot|nu am voie|îmi pare rău|nu pot să|nu pot sa)\b", re.I)


def _path(p):
    """Config paths are relative to config.yml (absolute paths work too)."""
    return p if os.path.isabs(p) else os.path.join(BASE, p)


def strip_markup(text):
    """Remove markdown/symbol junk so the TTS reads only the words."""
    for pat, rep in _MD_PATTERNS:
        text = pat.sub(rep, text)
    return _WS_RE.sub(" ", _STRIP_JUNK_RE.sub("", text)).strip()


def _tts_pieces(text, limit=220):
    """Split text into small pieces: each piece goes into a URL path (Pollinations)."""
    text = " ".join(text.split())
    out, cur = [], ""
    for part in _TTS_SPLIT_RE.split(text):
        for w in part.split(" "):
            while len(w) > limit:
                out.append(w[:limit])
                w = w[limit:]
            if cur and len(cur) + len(w) + 1 > limit:
                out.append(cur)
                cur = ""
            cur = (cur + " " + w).strip()
    if cur:
        out.append(cur)
    return [p for p in out if p.strip()]


def _wav16k(pcm):
    with io.BytesIO() as buf:
        with wave.open(buf, "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            wav.writeframes(pcm)
        return buf.getvalue()


def _scale(pcm, gain):
    """int16 PCM * gain, saturating at int16 (no audioop: gone in Python 3.13)."""
    if gain == 1.0 or not pcm:
        return pcm
    a = array.array("h")
    a.frombytes(pcm[:len(pcm) // 2 * 2])
    for i, v in enumerate(a):
        s = int(v * gain)
        a[i] = 32767 if s > 32767 else (-32768 if s < -32768 else s)
    return a.tobytes()


def _downsample_equal(pcm, step):
    """48 kHz -> 16 kHz (step=3): average every `step` samples, like the watch app."""
    a = array.array("h")
    a.frombytes(pcm[:len(pcm) // 2 * 2])
    n = len(a) // step
    out = array.array("h", (sum(a[step * i:step * i + step]) // step for i in range(n)))
    return out.tobytes()


def ffmpeg_decode(data):
    """Any audio format ffmpeg reads -> PCM s16le 16 kHz mono."""
    p = subprocess.run(
        [shutil.which("ffmpeg") or "ffmpeg", "-v", "error", "-i", "pipe:0",
         "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"],
        input=data, capture_output=True, timeout=60)
    if p.returncode != 0 or not p.stdout:
        raise ValueError("ffmpeg: " + p.stderr.decode("utf-8", "replace")[:160])
    return p.stdout


class WatchBot:
    def __init__(self, config):
        self.config = config
        self._keys = {}
        self._tls = threading.local()
        self.history = deque(maxlen=int(config.get("voice_chat", {}).get("history", 12)))
        self.lock = threading.Lock()

    def _http(self):
        """Thread-local requests.Session for HTTP keep-alive."""
        s = getattr(self._tls, "http", None)
        if s is None:
            s = self._tls.http = requests.Session()
        return s

    def _key(self, path):
        k = self._keys.get(path)
        if k is None:
            with open(_path(path)) as f:
                k = f.read().strip()
            self._keys[path] = k
        return k

    # ------------------------------------------------------------------ ASR
    def _pollinations_asr(self, a, audio):
        """Pollinations /v1/audio/transcriptions; MAI 2 rejects language/temperature."""
        r = self._http().post(
            "https://gen.pollinations.ai/v1/audio/transcriptions",
            headers={"Authorization": "Bearer " + os.environ["POLLINATIONS_API_KEY"]},
            files={"file": ("command.wav", _wav16k(audio), "audio/wav")},
            data={"model": a.get("pollinations_model", "microsoft/mai-transcribe-2")},
            timeout=float(a.get("pollinations_timeout", 30)))
        r.raise_for_status()
        return (r.json().get("text") or "").strip()

    def _groq(self, a, audio):
        r = self._http().post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers={"Authorization": "Bearer " + self._key(a["groq_key_file"])},
            files={"file": ("command.wav", _wav16k(audio), "audio/wav")},
            data={"model": a["groq_model"], "language": a.get("language", "ro"),
                  "response_format": "json", "temperature": "0"},
            timeout=float(a.get("groq_timeout", 20)))
        r.raise_for_status()
        return (r.json().get("text") or "").strip()

    def asr_text(self, audio):
        a = self.config["asr"]
        last = None
        if os.environ.get("POLLINATIONS_API_KEY"):
            try:
                return self._pollinations_asr(a, audio)
            except (OSError, ValueError, KeyError, requests.RequestException) as exc:
                last = exc
                log.warning("Pollinations ASR failed (%s); falling back to Groq", exc)
        gp = a.get("groq_key_file")
        if gp and os.path.exists(_path(gp)):
            try:
                return self._groq(a, audio)
            except (OSError, ValueError, KeyError, requests.RequestException) as exc:
                last = exc
                log.warning("Groq ASR failed (%s)", exc)
        raise RuntimeError("no ASR engine answered (set POLLINATIONS_API_KEY or "
                           "asr.groq_key_file with a Groq key): %s" % (last or "none configured"))

    # ------------------------------------------------------------------ chat
    def _chat_keys(self, prov):
        if prov.get("key_env"):
            k = os.environ.get(prov["key_env"])
            return [k] if k else []
        return [self._key(p) for p in prov.get("key_files", []) if os.path.exists(_path(p))]

    def chat(self, text):
        vc = self.config["voice_chat"]
        timeout = float(vc.get("timeout", 30))
        hint = vc.get("reply_hint",
                      "Răspunde scurt și cald, în română, maximum două propoziții, fără emoji.")
        msgs = [{"role": "system", "content": self.config.get("persona", "").strip() + " " + hint}]
        msgs += list(self.history) + [{"role": "user", "content": text}]
        last = None
        for prov in vc.get("providers", []):
            keys = self._chat_keys(prov)
            for model in prov.get("models") or [prov.get("model")]:
                for key in keys:
                    try:
                        r = self._http().post(
                            prov["base_url"], headers={"Authorization": "Bearer " + key},
                            json={"model": model, "messages": msgs}, timeout=timeout)
                        if r.status_code in (401, 403, 422, 429) or r.status_code >= 500:
                            raise requests.HTTPError("HTTP %d" % r.status_code)
                        r.raise_for_status()
                        content = (r.json()["choices"][0]["message"].get("content") or "").strip()
                        if not content or _REFUSAL_RE.match(content):
                            raise ValueError("empty/refusal reply")
                        log.info("chat %s %s ok", prov.get("name", prov["base_url"]), model)
                        self.history.append({"role": "user", "content": text})
                        self.history.append({"role": "assistant", "content": content})
                        return content
                    except (requests.RequestException, KeyError, ValueError, TypeError) as exc:
                        last = exc
                        log.warning("chat %s %s failed (%s); trying next",
                                    prov.get("name", prov["base_url"]), model, exc)
        raise RuntimeError("chat: no provider answered: %s" % (last or "no provider/key configured"))

    # ------------------------------------------------------------------ TTS
    def _tts_cartesia(self, piece, t):
        """Cartesia sonic -> PCM s16le 48 kHz mono direct (no ffmpeg)."""
        key = self._key(t["cartesia_key_file"])
        body = {"model_id": t.get("cartesia_model", "sonic-3"), "transcript": piece,
                "voice": {"mode": "id", "id": t["cartesia_voice"]}, "language": t.get("cartesia_language", "ro"),
                "output_format": {"container": "raw", "encoding": "pcm_s16le",
                                  "sample_rate": 48000}}
        gen = {k: t["cartesia_" + k] for k in ("emotion", "speed") if t.get("cartesia_" + k)}
        if gen:
            body["generation_config"] = gen
        r = requests.post(
            "https://api.cartesia.ai/tts/bytes",
            headers={"X-API-Key": key, "Cartesia-Version": t.get("cartesia_version", "2025-04-16")},
            json=body, timeout=float(t.get("timeout", 30)))
        if not r.ok or not r.headers.get("Content-Type", "").startswith("audio/"):
            raise RuntimeError(f"Cartesia TTS: HTTP {r.status_code} {r.text[:120]}")
        return r.content

    def _tts_pollinations(self, piece, t):
        """Pollinations audio -> PCM s16le 48 kHz mono."""
        r = self._http().get(
            "https://gen.pollinations.ai/audio/" + quote(piece, safe=""),
            headers={"Authorization": "Bearer " + os.environ["POLLINATIONS_API_KEY"]},
            params={"model": t["model"], "voice": t["voice"]}, timeout=float(t.get("timeout", 30)))
        if not r.ok or not r.headers.get("Content-Type", "").startswith("audio/"):
            raise RuntimeError(f"Pollinations TTS: HTTP {r.status_code}, no audio")
        p = subprocess.run([shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error",
                            "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", "48000", "-"],
                           input=r.content, capture_output=True, timeout=60)
        if p.returncode != 0 or not p.stdout:
            raise RuntimeError("ffmpeg: " + p.stderr.decode("utf-8", "replace")[:160])
        return p.stdout

    def _tts_fetch(self, piece, t):
        """Cartesia primary; Pollinations Ioana on any error."""
        pcm = None
        if t.get("cartesia_voice") and t.get("cartesia_key_file") and os.path.exists(_path(t["cartesia_key_file"])):
            try:
                pcm = self._tts_cartesia(piece, t)
            except Exception as exc:
                log.warning("Cartesia failed (%s); falling back to Pollinations %s", exc, t["voice"])
        if pcm is None:
            pcm = self._tts_pollinations(piece, t)
        gain = float(t.get("gain", 1.0))
        if gain != 1.0:
            pcm = _scale(pcm, gain)
        return pcm

    def tts_text(self, text):
        """Reply text -> PCM s16le 48 kHz mono (markup stripped, pieces in parallel)."""
        t = self.config["tts"]
        pieces = _tts_pieces(strip_markup(text))
        if not pieces:
            return b""
        if len(pieces) == 1:
            return self._tts_fetch(pieces[0], t)
        out = []
        with ThreadPoolExecutor(max_workers=min(3, len(pieces))) as pool:
            futs = [pool.submit(self._tts_fetch, p, t) for p in pieces]
            for p, fut in zip(pieces, futs):
                try:
                    out.append(fut.result())
                except Exception as exc:
                    log.warning("TTS piece %r failed: %s", p[:40], exc)
        return b"".join(out)

    # ------------------------------------------------------------- transcribe
    def process(self, data):
        """Raw upload bytes -> response dict (caller holds self.lock)."""
        pcm = ffmpeg_decode(data)
        if len(pcm) < 9600:              # < 0.3 s at 16 kHz s16le
            raise ValueError("audio too short or undecodable")
        text = self.asr_text(pcm).strip()
        log.info("transcribe dur=%.1fs text=%r", len(pcm) / 32000.0, text)
        reply = self.chat(text) if text else ""
        pcm16 = b""
        if reply:
            pcm48 = self.tts_text(reply)
            if pcm48:
                # the watch speaker takes 16 kHz mono (48 kHz -> 16 kHz, a third of the bytes)
                pcm16 = _downsample_equal(pcm48, 3)
        return {"text": text, "reply": reply,
                "audio_b64": base64.b64encode(pcm16).decode(), "rate": 16000}


class Handler(BaseHTTPRequestHandler):
    bot = None

    def log_message(self, *args):
        pass

    def _reply(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") in ("", "/health", "/healthz"):
            self._reply(200, {"ok": True})
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 30_000_000:
            return self._reply(413, {"error": "empty or too large body"})
        data = self.rfile.read(n)
        if not self.bot.lock.acquire(timeout=40):
            return self._reply(409, {"error": "busy"})
        try:
            self._reply(200, self.bot.process(data))
        except ValueError as exc:
            self._reply(422, {"error": str(exc)[:200]})
        except Exception as exc:
            log.warning("transcribe failed: %s", exc)
            self._reply(502, {"error": str(exc)[:200]})
        finally:
            self.bot.lock.release()


def run_check(config):
    ok = True

    def need(cond, label):
        nonlocal ok
        print(("ok   " if cond else "FAIL ") + label)
        ok = ok and bool(cond)

    need(isinstance(config.get("watch_upload"), dict) and config["watch_upload"].get("port"),
         "config: watch_upload.port")
    need(shutil.which("ffmpeg"), "ffmpeg on PATH")
    a = config.get("asr", {})
    has_poll = bool(os.environ.get("POLLINATIONS_API_KEY"))
    gp = a.get("groq_key_file")
    has_groq = bool(gp) and os.path.exists(_path(gp))
    need(has_poll or has_groq, "ASR: POLLINATIONS_API_KEY or asr.groq_key_file")
    bot = WatchBot(config)
    need(any(bot._chat_keys(p) for p in config.get("voice_chat", {}).get("providers", [])),
         "chat: a provider with a key (key_env or key_files)")
    t = config.get("tts", {})
    ck = t.get("cartesia_key_file")
    has_cart = bool(ck) and os.path.exists(_path(ck)) and bool(t.get("cartesia_voice"))
    need(has_cart or has_poll, "TTS: cartesia_key_file+cartesia_voice or POLLINATIONS_API_KEY")

    # local self-check: markup, TTS splitting, 48k->16k downsample
    assert strip_markup("**Salut** _lume_ [x](http://y) `cod`") == "Salut lume x cod"
    assert _tts_pieces("Un. Doi. Trei.") == ["Un. Doi. Trei."]
    long_pieces = _tts_pieces(("propoziție lungă. " * 40).strip())
    assert len(long_pieces) > 1 and all(len(p) <= 220 for p in long_pieces), "TTS split over limit"
    pcm16 = _downsample_equal(b"\x10\x00" * 24000, 3)   # 0.5 s at 48 kHz
    assert len(pcm16) == 16000, len(pcm16)
    print("ok   local self-check (markup, TTS split, 48k->16k)")
    return ok


def main():
    global BASE
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--config",
                    default=os.environ.get("WATCH_CONFIG",
                                           os.path.join(BASE, "config.yml")))
    ap.add_argument("--check", action="store_true", help="validate config/keys and exit")
    args = ap.parse_args()
    BASE = os.path.dirname(os.path.abspath(args.config))
    with open(args.config) as f:
        config = yaml.safe_load(f)
    if args.check:
        sys.exit(0 if run_check(config) else 1)
    bot = WatchBot(config)
    Handler.bot = bot
    wu = config["watch_upload"]
    srv = ThreadingHTTPServer((wu.get("host", "0.0.0.0"), int(wu["port"])), Handler)
    log.info("watch voice bot listening on %s:%s (POST /transcribe)", wu.get("host", "0.0.0.0"), wu["port"])
    srv.serve_forever()


if __name__ == "__main__":
    main()
