"""Локальные распознаватели через приватный SSH без опубликованного HTTP-порта.

Настройки транспорта не содержат адресов студии. Команда задаётся JSON-массивом
аргументов; на сервере ей нужен только доступ к собственным моделям и STT API.
"""
from __future__ import annotations

import atexit
import base64
import io
import json
import math
import os
import re
import selectors
import shlex
import stat
import subprocess
import threading
import time
import wave
from pathlib import Path

PROTOCOL = "chapter-speech-pcm16-v1"
MAX_AUDIO_BYTES = 16_000 * 2 * 600
MAX_RESPONSE_BYTES = 8_000_000


class SpeechSttError(RuntimeError):
    """Причина пригодна для отчёта, но не раскрывает stderr удалённого процесса."""

    def __init__(self, reason: str, *, state: str = "waiting"):
        super().__init__(reason)
        self.reason = reason
        self.state = state
        self.primary = None


def model_signature() -> str:
    revisions = [os.getenv(f"CHAPTER_SPEECH_{kind}_REVISION", "").strip()
                 for kind in ("PRIMARY", "SECONDARY")]
    if not all(revisions):
        raise SpeechSttError("stt_model_revision_missing")
    stress = os.getenv("CHAPTER_SPEECH_STRESS_REVISION", "").strip()
    return json.dumps([PROTOCOL, *revisions, *([stress] if stress else [])], ensure_ascii=True, separators=(",", ":"))


def canonical_audio(path: str | Path) -> bytes:
    """Вход уже обрезан монтажом: повторный ресэмплинг изменил бы доказательство."""
    try:
        with wave.open(str(path), "rb") as wav:
            if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth(), wav.getcomptype()) != (16000, 1, 2, "NONE"):
                raise SpeechSttError("stt_requires_pcm16_mono_16k", state="uncertain")
            count = wav.getnframes()
            if count <= 0 or count * 2 > MAX_AUDIO_BYTES:
                raise SpeechSttError("stt_audio_size_invalid", state="uncertain")
            frames = wav.readframes(count)
            if len(frames) != count * 2:
                raise SpeechSttError("stt_audio_truncated", state="uncertain")
    except (OSError, EOFError, wave.Error) as exc:
        raise SpeechSttError("stt_audio_invalid", state="uncertain") from exc
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(frames)
    return out.getvalue()


def validate_primary(value: object, duration: float) -> dict:
    if not isinstance(value, dict) or not isinstance(value.get("text"), str):
        raise SpeechSttError("stt_primary_invalid", state="uncertain")
    segments = value.get("segments")
    if not isinstance(segments, list) or (value["text"].strip() and not segments):
        raise SpeechSttError("stt_primary_timestamps_missing", state="uncertain")
    previous = 0.0
    for item in segments:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            raise SpeechSttError("stt_primary_segment_invalid", state="uncertain")
        start, end = item.get("start"), item.get("end")
        if (isinstance(start, bool) or isinstance(end, bool)
                or not isinstance(start, (int, float)) or not isinstance(end, (int, float))
                or not math.isfinite(start) or not math.isfinite(end)
                or start < previous or end <= start or end > duration + 0.05):
            raise SpeechSttError("stt_primary_timestamps_invalid", state="uncertain")
        previous = start
    return value


class _Remote:
    def __init__(self):
        self.process = None
        self.config = None
        self.lock = threading.Lock()

    def close(self):
        if self.process is not None:
            self.process.kill()
            self.process.wait(timeout=5)
            for pipe in (self.process.stdin, self.process.stdout):
                if pipe:
                    pipe.close()
        self.process = None

    def request(self, wav: bytes, mode: str):
        signature = model_signature()
        host = os.getenv("CHAPTER_SPEECH_SSH_HOST", "").strip()
        try:
            command = json.loads(os.getenv("CHAPTER_SPEECH_SSH_COMMAND", "[]"))
            timeout = float(os.getenv("CHAPTER_SPEECH_TIMEOUT", "240"))
        except (ValueError, TypeError) as exc:
            raise SpeechSttError("stt_transport_config_invalid") from exc
        if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.@-]*", host)
                or not isinstance(command, list) or not command
                or not all(isinstance(s, str) and s and "\x00" not in s for s in command)
                or not math.isfinite(timeout) or not 1 <= timeout <= 1800):
            raise SpeechSttError("stt_transport_not_configured")
        ssh_options = []
        config_path = os.getenv("CHAPTER_SPEECH_SSH_CONFIG", "").strip()
        config_identity = None
        if config_path:
            try:
                path = Path(config_path)
                info = path.lstat()
                if (not path.is_absolute() or not stat.S_ISREG(info.st_mode)
                        or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077):
                    raise ValueError
            except (OSError, ValueError) as exc:
                raise SpeechSttError("stt_ssh_config_invalid") from exc
            ssh_options = ["-F", config_path]
            config_identity = (config_path, info.st_mtime_ns, info.st_ino)
        config = (host, tuple(command), signature, config_identity)
        with self.lock:
            try:
                if self.process is None or self.process.poll() is not None or self.config != config:
                    self.close()
                    self.process = subprocess.Popen(
                        ["ssh", "-T", *ssh_options, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                         "-o", "StrictHostKeyChecking=yes", "--", host, shlex.join(command)],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        bufsize=0,
                    )
                    self.config = config
                # Один запрос на процесс; данные и ключи никогда не попадают в argv.
                payload = json.dumps({"protocol": PROTOCOL, "signature": signature,
                                      "mode": mode, "wav": base64.b64encode(wav).decode("ascii")}).encode() + b"\n"
                deadline = time.monotonic() + timeout
                with selectors.DefaultSelector() as selector:
                    selector.register(self.process.stdin, selectors.EVENT_WRITE)
                    offset = 0
                    while offset < len(payload):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise TimeoutError
                        offset += os.write(self.process.stdin.fileno(), payload[offset:offset + 65536])
                    selector.unregister(self.process.stdin)
                    selector.register(self.process.stdout, selectors.EVENT_READ)
                    response = bytearray()
                    while not response.endswith(b"\n"):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise TimeoutError
                        chunk = os.read(self.process.stdout.fileno(), 65536)
                        if not chunk:
                            raise OSError
                        response.extend(chunk)
                        if len(response) > MAX_RESPONSE_BYTES:
                            raise ValueError
                value = json.loads(response)
                if not isinstance(value, dict) or value.get("signature") != signature:
                    raise SpeechSttError("stt_model_revision_mismatch", state="uncertain")
                if value.get("error"):
                    reason = value["error"]
                    if not isinstance(reason, str) or not re.fullmatch(r"[a-z0-9_]{1,100}", reason):
                        reason = "stt_worker_failed"
                    error = SpeechSttError(reason, state="uncertain" if value.get("state") == "uncertain" else "waiting")
                    if "primary" in value:
                        error.primary = validate_primary(value["primary"], (len(wav) - 44) / 32000)
                    raise error
                return value
            except SpeechSttError:
                raise
            except (OSError, ValueError, TimeoutError) as exc:
                self.close()
                raise SpeechSttError("stt_worker_unavailable") from exc


_remote = _Remote()
atexit.register(_remote.close)


def recognize(path: str | Path) -> tuple[dict, str]:
    wav = canonical_audio(path)
    result = _remote.request(wav, "both")
    primary = validate_primary(result.get("primary"), (len(wav) - 44) / 32000)
    secondary = result.get("secondary")
    if not isinstance(secondary, str) or (primary["text"].strip() and not secondary.strip()):
        raise SpeechSttError("stt_secondary_empty", state="uncertain")
    return primary, secondary


def recognize_primary(path: str | Path) -> dict:
    """Отдельный вызов позволяет хранить удачный результат при отказе второй модели."""
    wav = canonical_audio(path)
    return validate_primary(_remote.request(wav, "primary").get("primary"), (len(wav) - 44) / 32000)


def recognize_secondary(path: str | Path) -> str:
    value = _remote.request(canonical_audio(path), "secondary").get("secondary")
    if not isinstance(value, str):
        raise SpeechSttError("stt_secondary_invalid", state="uncertain")
    return value
