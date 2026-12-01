#!/usr/bin/env python3
"""Приватный прогретый STT worker: JSONL по SSH stdin/stdout, без TCP listener.

Пример запуска: python chapter_speech_gigaam.py --serve. На машине модели задать
CHAPTER_SPEECH_GIGAAM_MODEL (локальный проверенный snapshot), *_REVISION,
CHAPTER_SPEECH_PRIMARY_URL, *_PRIMARY_MODEL и *_PRIMARY_API_KEY. Ключ держать в
закрытом окружении процесса, не в аргументах SSH. HF работает только offline.
"""
from __future__ import annotations

import argparse
import array
import base64
import contextlib
import io
import json
import math
import os
import re
import signal
import sys
import tempfile
import wave
from pathlib import Path
from urllib.parse import urlparse

RATE = 16000
MAX_SAMPLES = 25 * RATE
MAX_AUDIO_BYTES = 600 * RATE * 2
MAX_REQUEST_BYTES = (MAX_AUDIO_BYTES + 1024) * 4 // 3 + 4096
PROTOCOL = "chapter-speech-pcm16-v1"


class WorkerError(RuntimeError):
    def __init__(self, reason, state="uncertain"):
        super().__init__(reason)
        self.reason, self.state = reason, state
        self.partial = {}


def signature():
    revisions = [os.getenv(f"CHAPTER_SPEECH_{kind}_REVISION", "").strip()
                 for kind in ("PRIMARY", "SECONDARY")]
    if not all(revisions):
        raise WorkerError("stt_model_revision_missing", "waiting")
    stress = os.getenv("CHAPTER_SPEECH_STRESS_REVISION", "").strip()
    return json.dumps([PROTOCOL, *revisions, *([stress] if stress else [])], separators=(",", ":"))


def read_pcm(data):
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth(), wav.getcomptype()) != (RATE, 1, 2, "NONE"):
                raise WorkerError("stt_audio_invalid")
            count = wav.getnframes()
            if count <= 0 or count * 2 > MAX_AUDIO_BYTES:
                raise WorkerError("stt_audio_size_invalid")
            frames = wav.readframes(count)
            if len(frames) != count * 2:
                raise WorkerError("stt_audio_truncated")
            return frames
    except (wave.Error, EOFError) as exc:
        raise WorkerError("stt_audio_invalid") from exc


def quiet_windows(frames, boundary_choice=0):
    """Срез строго в паузе; ни один исходный сэмпл не пропадает и не повторяется."""
    samples = array.array("h", frames)
    if sys.byteorder != "little":
        samples.byteswap()
    total, start, windows = len(samples), 0, []
    block = RATE // 50
    while total - start > MAX_SAMPLES:
        quiet, candidates = 0, []
        limit = min(total, start + MAX_SAMPLES)
        for pos in range(start + RATE * 8, limit, block):
            chunk = samples[pos:min(pos + block, limit)]
            rms = math.sqrt(sum(x * x for x in chunk) / max(1, len(chunk)))
            if rms <= 180 and max(map(abs, chunk), default=0) <= 900:
                quiet += len(chunk)
            else:
                if quiet >= RATE * 0.16:
                    candidates.append(pos - quiet // 2)
                quiet = 0
        if quiet >= RATE * 0.16:
            candidates.append(limit - quiet // 2)
        if not candidates:
            raise WorkerError("stt_no_quiet_boundary")
        split = candidates[max(0, len(candidates) - 1 - boundary_choice)]
        windows.append((start, split))
        start = split
    windows.append((start, total))
    return windows


def _tokens(text):
    # Лексические формы сохраняются: ё/е и древо/дерево не отождествляются.
    return re.findall(r"[^\W_]+", text.lower(), re.UNICODE)


def seam_matches(left, right, bridge):
    """Повторное окно должно соединять оба края без пропуска/дублирования слов."""
    a, b, middle = _tokens(left), _tokens(right), _tokens(bridge)
    if not middle:
        return not a and not b
    for cut in range(1, len(middle)):
        prefix, suffix = middle[:cut], middle[cut:]
        if a[-len(prefix):] == prefix and b[:len(suffix)] == suffix:
            return True
    return False


def _wav(path, frames):
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        wav.writeframes(frames)


class Recognizer:
    def __init__(self):
        self.model = None

    def secondary(self, frames):
        plans = []
        for choice in range(3):
            try:
                windows = quiet_windows(frames, choice)
            except WorkerError:
                continue
            if windows not in plans:
                plans.append(windows)
        if not plans:
            raise WorkerError("stt_no_quiet_boundary")
        if self.model is None:
            model_path = os.getenv("CHAPTER_SPEECH_GIGAAM_MODEL", "")
            if not model_path or not Path(model_path).is_dir():
                raise WorkerError("stt_secondary_not_configured", "waiting")
            os.environ["HF_HUB_OFFLINE"] = "1"
            os.environ["TRANSFORMERS_OFFLINE"] = "1"
            from transformers import AutoModel
            self.model = AutoModel.from_pretrained(
                model_path, trust_remote_code=True, local_files_only=True,
            ).to(os.getenv("CHAPTER_SPEECH_GIGAAM_DEVICE", "cuda")).eval()
        with tempfile.TemporaryDirectory(prefix="chapter-speech-") as temp:
            path = Path(temp) / "window.wav"
            transcribed = {}
            def transcribe(start, end):
                key = (start, end)
                if key not in transcribed:
                    _wav(path, frames[start * 2:end * 2])
                    text = self.model.transcribe(str(path))
                    if not isinstance(text, str):
                        raise WorkerError("stt_secondary_invalid")
                    transcribed[key] = text.strip()
                return transcribed[key]
            for windows in plans:
                texts = [transcribe(start, end) for start, end in windows]
                valid = True
                for index in range(len(windows) - 1):
                    seam = windows[index][1]
                    start = max(windows[index][0], seam - 4 * RATE)
                    end = min(windows[index + 1][1], seam + 4 * RATE)
                    if not seam_matches(texts[index], texts[index + 1], transcribe(start, end)):
                        valid = False
                        break
                if valid:
                    return " ".join(texts)
                # Смена реальной паузы даёт независимый контекст; лексическую
                # разницу вроде вставленного «ну» нельзя списывать на типографику.
            raise WorkerError("stt_seam_uncertain")

    def primary(self, wav_bytes):
        import requests
        url = os.getenv("CHAPTER_SPEECH_PRIMARY_URL", "")
        parsed = urlparse(url)
        # Запрещаем случайную отправку ключа и голоса по незашифрованной внешней сети.
        if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}):
            raise WorkerError("stt_primary_endpoint_invalid", "waiting")
        key = os.getenv("CHAPTER_SPEECH_PRIMARY_API_KEY", "")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        session = requests.Session()
        session.trust_env = False
        response = session.post(url, headers=headers,
            files={"file": ("clip.wav", wav_bytes, "audio/wav")},
            data={"model": os.getenv("CHAPTER_SPEECH_PRIMARY_MODEL", "whisper-1"),
                  "language": "ru", "response_format": "verbose_json",
                  "timestamp_granularities[]": ["segment", "word"]},
            timeout=(10, 160), allow_redirects=False)
        if response.status_code != 200:
            raise WorkerError("stt_primary_unavailable", "waiting")
        value = response.json()
        if not isinstance(value, dict):
            raise WorkerError("stt_primary_invalid")
        if os.getenv("CHAPTER_SPEECH_STRESS_MODEL_DIR"):
            try:
                if not os.getenv("CHAPTER_SPEECH_STRESS_REVISION"):
                    raise ValueError
                from chapter_speech_stress import decode_stress_track
                with tempfile.TemporaryDirectory(prefix="chapter-stress-") as temp:
                    path = Path(temp) / "clip.wav"
                    path.write_bytes(wav_bytes)
                    value["stress_track"] = decode_stress_track(str(path))
            except Exception:
                value["stress_track"] = {"state": "uncertain", "reason": "stress_model_unavailable"}
        return value

    def handle(self, request):
        current = signature()
        if request.get("protocol") != PROTOCOL or request.get("signature") != current:
            raise WorkerError("stt_model_revision_mismatch")
        mode = request.get("mode")
        if mode not in {"both", "primary", "secondary"}:
            raise WorkerError("stt_mode_invalid")
        try:
            data = base64.b64decode(request["wav"], validate=True)
        except (ValueError, KeyError, TypeError) as exc:
            raise WorkerError("stt_audio_invalid") from exc
        frames = read_pcm(data)
        result = {"signature": current}
        if mode in {"both", "primary"}:
            result["primary"] = self.primary(data)
        if mode in {"both", "secondary"}:
            try:
                result["secondary"] = self.secondary(frames)
            except WorkerError as exc:
                exc.partial = result
                raise
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", action="store_true", required=True)
    parser.parse_args()
    try:
        timeout = float(os.getenv("CHAPTER_SPEECH_WORKER_TIMEOUT", "230"))
    except ValueError:
        raise SystemExit("stt_worker_timeout_invalid") from None
    if not math.isfinite(timeout) or not 1 <= timeout <= 1800:
        raise SystemExit("stt_worker_timeout_invalid")
    # SSH-клиент может исчезнуть, пока CUDA исполняет C-код. Дефолтный SIGALRM
    # завершает процесс ядром; Python-обработчик ждал бы возврата из модели.
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    recognizer = Recognizer()
    output = sys.stdout
    while True:
        line = sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 1)
        if not line:
            return
        if len(line) > MAX_REQUEST_BYTES or not line.endswith(b"\n"):
            return
        request = None
        signal.setitimer(signal.ITIMER_REAL, timeout)
        try:
            # Модели печатают прогресс; stdout принадлежит только протоколу.
            with contextlib.redirect_stdout(sys.stderr):
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise WorkerError("stt_request_invalid")
                result = recognizer.handle(request)
        except WorkerError as exc:
            result = {"signature": request.get("signature", "") if isinstance(locals().get("request"), dict) else "",
                      "error": exc.reason, "state": exc.state, **exc.partial}
        except Exception:
            # Ни URL, ни ключ, ни приватные пути не возвращаются вызывающему.
            result = {"signature": request.get("signature", "") if isinstance(locals().get("request"), dict) else "",
                      "error": "stt_worker_failed", "state": "waiting"}
        output.write(json.dumps(result, ensure_ascii=False) + "\n")
        output.flush()
        signal.setitimer(signal.ITIMER_REAL, 0)


if __name__ == "__main__":
    main()
