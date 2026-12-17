"""Локальное распознавание. Старое назначение провайдера не разрешает выход в облако."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import subprocess
import tempfile

from app.config import settings

PROVIDER = "gigaam"
MODEL = "gigaam-v4"
REVISION = "9fe3ebf50c9e0cce5eed60d546938632238b6a96"


class GigaAMError(RuntimeError):
    """Только коды причин, без путей, содержимого записи и диагностики SSH."""


def enabled():
    return settings.asr_provider.strip().lower() == PROVIDER


def select(provider, model):
    if enabled() or str(provider).strip().lower() == PROVIDER:
        return PROVIDER, MODEL
    return provider, model


def _result(payload, size, digest):
    if (payload["model"] != MODEL or payload["revision"] != REVISION or
            payload["samples"] * 2 != size or payload["sha256"] != digest):
        raise GigaAMError("gigaam_source_mismatch")
    segments = payload["segments"]
    if not isinstance(segments, list) or not segments:
        raise GigaAMError("gigaam_no_speech")
    duration = size / 32000
    last = -1
    for segment in segments:
        start, end = segment["start"], segment["end"]
        if not (0 <= start < end <= duration + 0.1 and segment["text"].strip()
                and isinstance(segment["words"], list) and segment["words"]):
            raise GigaAMError("gigaam_bad_segment")
        # На границах VAD соседние слова иногда перекрываются на несколько мс.
        for word in segment["words"]:
            a, b = word["start"], word["end"]
            if not (word["word"].strip() and math.isfinite(a) and math.isfinite(b)
                    and 0 <= a < b <= duration + 0.1 and last <= a
                    and start - 0.1 <= a and b <= end + 0.1):
                raise GigaAMError("gigaam_bad_word")
            last = a
    return {"text": " ".join(s["text"] for s in segments), "segments": segments}


def transcribe(path, *, run=subprocess.run, both=False):
    config = os.getenv("GIGAAM_SSH_CONFIG", "")
    host = os.getenv("GIGAAM_SSH_HOST", "")
    if not os.path.isabs(config) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host):
        raise GigaAMError("gigaam_not_configured")
    try:
        # SSH допускает команды в конфигурации. Чужой файл и ссылку не читаем.
        info = os.lstat(config)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise GigaAMError("gigaam_ssh_config_invalid")
        # Без потерь и без имён файлов на удалённой стороне. Проверка длины и SHA
        # запрещает принять расшифровку оборванного потока даже при коде выхода 0.
        with tempfile.TemporaryFile() as pcm:
            run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
                 "-i", os.path.abspath(path), "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                stdout=pcm, stderr=subprocess.DEVNULL, check=True, timeout=300)
            size = pcm.tell()
            if not size or size % 2 or size > 32000 * 6 * 3600:
                raise GigaAMError("gigaam_invalid_size")
            pcm.seek(0)
            digest = hashlib.file_digest(pcm, "sha256").hexdigest()
            pcm.seek(0)
            reply = run(["ssh", "-T", "-F", config, "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
                         "-oClearAllForwardings=yes", host, MODEL], stdin=pcm,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=1200)
        payload = json.loads(reply.stdout)
        primary = _result(payload, size, digest)
        if both:
            primary["shared_encoder"] = True
            return primary, payload["raw"].strip()
        return primary
    except (OSError, subprocess.SubprocessError):
        raise GigaAMError("gigaam_unavailable") from None
    except (AttributeError, ValueError, TypeError, KeyError, OverflowError):
        raise GigaAMError("gigaam_bad_response") from None
