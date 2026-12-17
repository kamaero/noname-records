"""Офлайн STT. На входе только PCM16LE 16 кГц, без имён, путей и метаданных студии."""
import hashlib
import json
import os
from pathlib import Path
import sys

REVISION = "9fe3ebf50c9e0cce5eed60d546938632238b6a96"
SOURCE_SHA = "dc0b2b56e98c55dddcce2ec6400ea8df3958883a700c153a869577bcf4f52db8"
MAX_BYTES = 32000 * 6 * 3600


def main():
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    path = Path(sys.argv[1]) / "snapshots" / REVISION
    # Transformers исполняет реализацию модели. Разрешаем только проверенный снимок.
    if hashlib.sha256((path / "modeling_gigaam.py").read_bytes()).hexdigest() != SOURCE_SHA:
        raise ValueError("gigaam_revision")
    pcm = sys.stdin.buffer.read(MAX_BYTES + 1)
    if not pcm or len(pcm) % 2 or len(pcm) > MAX_BYTES:
        raise ValueError("gigaam_pcm")
    import numpy as np
    import torch
    from transformers import AutoModel

    audio = torch.from_numpy(np.frombuffer(pcm, dtype="<i2").astype("float32")).div_(32768)
    model = AutoModel.from_pretrained(str(path), trust_remote_code=True,
                                      local_files_only=True).eval().to("cuda")
    # Процесс одноразовый. Штатный VAD получает уже декодированный поток без второго ffmpeg.
    sys.modules[model.__class__.__module__].load_audio = lambda *args, **kwargs: audio
    with torch.inference_mode():
        heads = model.transcribe_longform("stdin", word_timestamps=True, language="ru",
                                         fr_batch_size=4, vad_batch_size=8)
    result = heads["e2e"]
    segments = [{"text": s.text, "start": s.start, "end": s.end,
                 "words": [{"word": w.text, "start": w.start, "end": w.end} for w in s.words or []]}
                for s in result.segments if s.text.strip()]
    json.dump({"model": "gigaam-v4", "revision": REVISION, "samples": len(audio),
               "sha256": hashlib.sha256(pcm).hexdigest(), "segments": segments,
               "raw": " ".join(s.text for s in heads["raw"].segments)},
              sys.stdout, ensure_ascii=False, allow_nan=False)


if __name__ == "__main__":
    main()
