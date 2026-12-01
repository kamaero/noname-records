"""Акустический CTC на Spark: только локальные веса, только исходный звук."""
from __future__ import annotations

from functools import lru_cache
import hashlib
import os
from pathlib import Path
import wave

ACOUSTIC_MODEL = "speech-multitask/whisper_multitask_en_ru_zh_preview"
ACOUSTIC_REVISION = "c3fb2bf39ecc7c29a8bfd52d7559fb9aa8769bcc"

@lru_cache(maxsize=1)
def _load_ctc(model_dir):
    """Веса устанавливает оператор; аудит не скачивает и не исполняет удалённый код."""
    import json
    import torch
    from torch import nn
    from safetensors import safe_open
    from transformers import WhisperConfig, WhisperFeatureExtractor
    from transformers.models.whisper.modeling_whisper import WhisperEncoder, WhisperEncoderLayer

    directory = Path(model_dir)
    config = WhisperConfig.from_pretrained(directory, local_files_only=True)
    config._attn_implementation = "sdpa"
    extractor = WhisperFeatureExtractor.from_pretrained(directory, local_files_only=True)
    vocab = {i: token for token, i in json.loads((directory / "vocab.json").read_text()).items()}
    encoder = WhisperEncoder(config)
    layers = nn.ModuleList([WhisperEncoderLayer(config) for _ in range(config.ctc_char_layers)])
    norm, head = nn.LayerNorm(config.d_model), nn.Linear(config.d_model, config.ctc_char_vocab_size)
    with safe_open(directory / "model.safetensors", framework="pt", device="cpu") as weights:
        for prefix, module in [("model.encoder.", encoder), ("ctc_char_layers.", layers),
                               ("ctc_char_layer_norm.", norm), ("ctc_char_lm_head.", head)]:
            module.load_state_dict({key[len(prefix):]: weights.get_tensor(key) for key in weights.keys()
                                    if key.startswith(prefix)}, strict=True, assign=True)
            module.eval().to("cpu", dtype=torch.bfloat16)
    return config, extractor, vocab, encoder, layers, norm, head


def _ctc_decode(samples, model_dir):
    import numpy as np
    import torch

    config, extractor, vocab, encoder, layers, norm, head = _load_ctc(model_dir)
    audio = np.pad(samples, (8000, 8000))
    features = extractor(audio, sampling_rate=16000, return_tensors="pt").input_features.to(dtype=torch.bfloat16)
    with torch.inference_mode():
        hidden = encoder(features, output_hidden_states=True).hidden_states[config.ctc_char_hidden_layer]
        for layer in layers:
            output = layer(hidden, attention_mask=None, layer_head_mask=None)
            hidden = output[0] if isinstance(output, tuple) else output
        ids = head(norm(hidden))[0, :round(len(audio) / 320) + 4].argmax(dim=-1).tolist()
    characters = []
    previous = None
    for frame, token in enumerate(ids):
        if token > 3 and token != previous:
            characters.append({"text": vocab[token], "start": frame * .02 - .5,
                               "end": (frame + 1) * .02 - .5})
        elif token > 3 and characters and token == previous:
            characters[-1]["end"] = (frame + 1) * .02 - .5
        previous = token
    return characters



def decode_stress_track(wav_path):
    """Времена CTC относятся к клипу; плюс отмечает следующую ударную гласную.

    Длинный клип требует отдельного разбиения по паузам: стык без контекста
    нельзя выдавать за надёжное произнесение. Никаких скачиваний при запуске.
    """
    result = {"status": "unavailable", "method": "whisper-ctc-char", "model": ACOUSTIC_MODEL,
              "pilot_revision": ACOUSTIC_REVISION, "characters": [], "decoded": ""}
    model_dir = os.environ.get("CHAPTER_SPEECH_STRESS_MODEL_DIR", "")
    if not model_dir:
        result["reason"] = "acoustic_model_not_configured"
        return result
    try:
        import numpy as np
        with wave.open(str(wav_path), "rb") as source:
            if (source.getframerate(), source.getnchannels(), source.getsampwidth(), source.getcomptype()) != (16000, 1, 2, "NONE"):
                result["reason"] = "unsupported_pcm"
                return result
            duration = source.getnframes() / 16000
            if not 0 < duration <= 25:
                result["reason"] = "acoustic_window_over_25_seconds" if duration > 25 else "empty_audio"
                return result
            pcm = source.readframes(source.getnframes())
        result.update(audio_sha256=hashlib.sha256(pcm).hexdigest(), duration=duration)
        characters = _ctc_decode(np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768, model_dir)
        characters = [dict(char, start=max(0., char["start"]), end=min(duration, char["end"]))
                      for char in characters if char["end"] > 0 and char["start"] < duration]
        result.update(status="ok", characters=characters, decoded="".join(char["text"] for char in characters))
    except (ImportError, OSError, ValueError, RuntimeError, KeyError, AttributeError, EOFError) as error:
        result.update(reason="acoustic_inference_unavailable", error_type=type(error).__name__)
    return result
