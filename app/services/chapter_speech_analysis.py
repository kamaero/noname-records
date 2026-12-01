"""Две независимые расшифровки и отдельная акустическая гипотеза ударения.

Время здесь всегда относительно переданного клипа. Отсутствие пословной
привязки не заменяется равномерным делением сегмента: это создало бы ложные метки.
"""
from __future__ import annotations

from collections import Counter
from difflib import SequenceMatcher
import hashlib
import math
import re
import wave

from app.services.asr_align import normalize_words
from app.services.asr_audit import classify_narrator_line

_VOWELS = frozenset("аеёиоуыэюя")
_NONVERBAL = re.compile(r"\[(?:смех|сме[её]тся|вздох|вздыхает|кашель|кашляет|тишина|музыка|аплодисменты)\]", re.I)


def _tokens(text):
    return normalize_words(_NONVERBAL.sub(" ", str(text or "")).replace("\u0301", "").replace("+", ""))


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _duration(clip):
    start, end = _number(clip.get("source_in")), _number(clip.get("source_out"))
    return end - start if start is not None and end is not None and end > start else None


def _transcript(value):
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    if isinstance(value.get("text"), str):
        return value["text"]
    segments = value.get("segments") or []
    if not isinstance(segments, list):
        return ""
    return " ".join(str(row.get("text") or "") for row in segments if isinstance(row, dict))


def _word_times(primary, tokens, duration):
    """Только настоящие word timestamps, в том же порядке, что полный текст."""
    if not isinstance(primary, dict):
        return [None] * len(tokens)
    rows = primary.get("words")
    if not isinstance(rows, list) or not rows:
        segments = primary.get("segments") or []
        if not isinstance(segments, list):
            return [None] * len(tokens)
        rows = []
        for segment in segments:
            if not isinstance(segment, dict):
                continue
            if isinstance(segment.get("words"), list) and segment["words"]:
                rows.extend(segment["words"])
            else:
                # VoiceStudio иногда возвращает слово как отдельный сегмент.
                # Его целые границы пригодны, но многословный сегмент не делим.
                rows.append({"text": segment.get("text", ""),
                             "start": segment.get("start"), "end": segment.get("end")})
    words, bounds = [], []
    row_previous = -1.
    for row in rows:
        if not isinstance(row, dict):
            continue
        parts = _tokens(row.get("word", row.get("text", "")))
        start, end = _number(row.get("start")), _number(row.get("end"))
        row_valid = (start is not None and end is not None and 0 <= start < end
                     and (duration is None or end <= duration + 0.001))
        if row_valid:
            if start < row_previous - .001:
                return [None] * len(tokens)
            row_previous = end
        valid = len(parts) == 1 and row_valid
        words.extend(parts)
        bounds.extend([(start, end) if valid else None] * len(parts))
    if words != tokens:
        return [None] * len(tokens)
    previous = -1.0
    for bound in bounds:
        if bound is not None:
            if bound[0] < previous - 0.001:
                return [None] * len(tokens)
            previous = bound[1]
    return bounds


def _timing_provenance(primary):
    if primary.get("words"):
        return "word"
    if any(segment.get("words") for segment in primary.get("segments", []) if isinstance(segment, dict)):
        return "word_or_single_token_segment"
    return "single_token_segment"


def _span(bounds, start, end):
    if start >= end or not all(bounds[start:end]):
        return None
    return bounds[start][0], bounds[end - 1][1]


def _spoken_words(words):
    # В «поджариться / поджарится» мягкий знак нельзя проверить по слуху.
    # Храним исходные слова в доказательствах, а ударение проверяем отдельно.
    return [word.removesuffix("ться") + "тся" if word.endswith("ться") else word for word in words]


def _edits(expected, heard):
    alignment = SequenceMatcher(None, _spoken_words(expected), _spoken_words(heard), autojunk=False)
    return {(i, j): (tag, tuple(heard[k:l]), k, l)
            for tag, i, j, k, l in alignment.get_opcodes()
            if tag != "equal"}


def _mapping(expected, heard):
    result = {}
    for tag, i, j, k, l in SequenceMatcher(None, expected, heard, autojunk=False).get_opcodes():
        if tag == "equal":
            result.update(zip(range(i, j), range(k, l)))
    return result


def _optional_absence(clip, expected, p, s):
    if str(clip.get("role", "")).casefold() not in {"рассказчик", "narrator"}:
        return False
    if classify_narrator_line(clip.get("text", ""), language=clip.get("language", "ru")) != "tag":
        return False
    # Разрешён только пропуск без подмены прочитанных слов.
    return all(not (Counter(words) - Counter(expected)) and
               sum(block.size for block in SequenceMatcher(None, expected, words, autojunk=False).get_matching_blocks()) == len(words)
               for words in (p, s))


def _lexical(clip, primary, secondary):
    expected = _tokens(clip.get("text"))
    p, s = _tokens(_transcript(primary)), _tokens(_transcript(secondary))
    if p == expected and s == expected or _optional_absence(clip, expected, p, s):
        return []
    p_edits, s_edits = _edits(expected, p), _edits(expected, s)
    bounds = _word_times(primary, p, _duration(clip))
    results = []
    for i, j in sorted(p_edits.keys() | s_edits.keys()):
        first, second = p_edits.get((i, j)), s_edits.get((i, j))
        edit = first or second
        tag, replacement, k, l = edit
        other = s if first else p
        if tag == "delete" and all(Counter(other)[word] >= Counter(expected)[word] for word in set(expected[i:j])):
            continue
        timing = _span(bounds, k, l) if first else None
        agrees = bool(first and second and first[:2] == second[:2])
        order_only = bool(p and s and (Counter(p) == Counter(expected) or Counter(s) == Counter(expected)))
        repeated = any(expected.count(word) > 1 for word in expected[i:j])
        # Слова, найденные второй моделью в другом месте, исключают обвинение
        # в пропуске: это может быть повтор или перестановка при чтении.
        found_elsewhere = bool(expected[i:j] and not (Counter(expected[i:j]) - Counter(s)))
        confirmed = bool(agrees and p and s and timing and not order_only and not repeated
                         and not found_elsewhere and tag == "replace" and j - i == l - k)
        reasons = []
        if not agrees:
            reasons.append("Independent transcriptions disagree.")
        if not timing:
            reasons.append("Precise word alignment is unavailable.")
        if order_only or found_elsewhere:
            reasons.append("The disputed words were found; review their order and context.")
        if repeated:
            reasons.append("A repeated word requires review of this occurrence.")
        if tag in {"delete", "insert"}:
            reasons.append("An omission or addition requires listening to the boundaries.")
        if not reasons:
            reasons.append("Both independent models recognized the same lexical substitution.")
        evidence = {"operation": tag, "expected_token_span": [i, j],
                    "primary": {"text": _transcript(primary), "heard": " ".join(first[1]) if first else None},
                    "secondary": {"text": _transcript(secondary), "heard": " ".join(second[1]) if second else None},
                    "independent_agreement": agrees, "timing": _timing_provenance(primary) if timing else "unavailable"}
        results.append({"kind": "lexical", "status": "confirmed" if confirmed else "review",
                        "expected": " ".join(expected[i:j]), "heard": " ".join(replacement),
                        "note": " ".join(reasons), "start": timing[0] if timing else None,
                        "end": timing[1] if timing else None, "evidence": evidence})
    return results


def _stress_form(raw):
    """Плюс из акустической CTC-головы относится к следующей гласной."""
    if raw.count("+") != 1:
        return None
    index = raw.index("+")
    if index + 1 >= len(raw) or raw[index + 1].lower() not in _VOWELS:
        return None
    return raw[:index] + raw[index + 1] + "\u0301" + raw[index + 2:]


def acoustic_stress_evidence(track, start, end, expected):
    """Сопоставляем конкретное слово с временными CTC-токенами исходного звука."""
    result = {"method": "whisper-ctc-char", "status": "unavailable", "heard_form": None,
              "automatic_confirmation": False}
    if not isinstance(track, dict) or track.get("status") != "ok":
        result["reason"] = track.get("reason", "acoustic_track_unavailable") if isinstance(track, dict) else "acoustic_track_unavailable"
        return result
    for key in ("model", "pilot_revision", "audio_sha256"):
        if key in track:
            result[key] = track[key]
    characters = track.get("characters")
    if not isinstance(characters, list):
        result["reason"] = "invalid_acoustic_track"
        return result
    decoded, offset_chars = "", []
    previous = -1.
    for char in characters:
        if not isinstance(char, dict) or not isinstance(char.get("text"), str):
            result["reason"] = "invalid_acoustic_track"
            return result
        first, last = _number(char.get("start")), _number(char.get("end"))
        if first is None or last is None or not 0 <= first < last or first < previous:
            result["reason"] = "invalid_acoustic_track"
            return result
        previous = first
        decoded += char["text"]
        offset_chars.extend([{**char, "start": first, "end": last}] * len(char["text"]))
    result["decoded"] = decoded
    candidates = []
    for match in re.finditer(r"[а-яёА-ЯЁ+]+", decoded):
        raw = match.group()
        if _tokens(raw) != _tokens(expected):
            continue
        first, last = offset_chars[match.start()]["start"], offset_chars[match.end() - 1]["end"]
        form = _stress_form(raw)
        if form and min(last, end) > max(first, start):
            candidates.append({"form": form, "start": first, "end": last})
    result["candidates"] = candidates
    if len(candidates) == 1:
        result.update(status="hypothesis", heard_form=candidates[0]["form"],
                      agrees_with_expected=candidates[0]["form"].casefold().replace("ё", "е") == expected.casefold().replace("ё", "е"))
    else:
        result["reason"] = "ambiguous_acoustic_word_alignment"
    return result


def _bound_track(primary, wav_path):
    """Кэш или ответ Spark не может перенести гипотезу на другое произнесение."""
    track = primary.get("stress_track") if isinstance(primary, dict) else None
    if not isinstance(track, dict) or track.get("status") != "ok":
        return track
    expected_hash = track.get("audio_sha256")
    if not isinstance(expected_hash, str) or not re.fullmatch("[0-9a-f]{64}", expected_hash):
        return {"status": "unavailable", "reason": "acoustic_audio_fingerprint_missing"}
    try:
        digest = hashlib.sha256()
        with wave.open(str(wav_path), "rb") as source:
            if (source.getframerate(), source.getnchannels(), source.getsampwidth(), source.getcomptype()) != (16000, 1, 2, "NONE"):
                return {"status": "unavailable", "reason": "unsupported_pcm"}
            while pcm := source.readframes(65536):
                digest.update(pcm)
        if digest.hexdigest() != expected_hash:
            return {"status": "unavailable", "reason": "acoustic_audio_fingerprint_mismatch"}
    except (OSError, EOFError, wave.Error):
        return {"status": "unavailable", "reason": "acoustic_audio_unavailable"}
    return track


def _stress(clip, primary, secondary, wav_path):
    text = str(clip.get("text") or "")
    expected = _tokens(text)
    p, s = _tokens(_transcript(primary)), _tokens(_transcript(secondary))
    mapping, second_mapping = _mapping(expected, p), _mapping(expected, s)
    bounds = _word_times(primary, p, _duration(clip))
    results, seen = [], set()
    track = _bound_track(primary, wav_path)
    for mark in clip.get("stress") or []:
        if not isinstance(mark, dict):
            continue
        start, end = mark.get("start"), mark.get("end")
        form = str(mark.get("form") or "")
        address = (start, end, form)
        if address in seen:
            continue
        seen.add(address)
        valid_offset = (isinstance(start, int) and not isinstance(start, bool) and isinstance(end, int)
                        and 0 <= start < end <= len(text) and _tokens(text[start:end]) == _tokens(mark.get("word") or form))
        index = len(_tokens(text[:start])) if valid_offset else None
        aligned = (index is not None and index < len(expected) and index in mapping and index in second_mapping)
        if aligned and expected.count(expected[index]) > 1:
            count = expected.count(expected[index])
            aligned = p.count(expected[index]) == count and s.count(expected[index]) == count
        timing = bounds[mapping[index]] if aligned else None
        conflict = bool(mark.get("conflict"))
        if timing and not conflict:
            acoustic = acoustic_stress_evidence(track, *timing, form)
        else:
            acoustic = {"status": "unavailable", "reason": "reference_conflict" if conflict else "word_alignment_unavailable",
                        "automatic_confirmation": False, "heard_form": None}
        if acoustic.get("status") == "hypothesis" and acoustic.get("agrees_with_expected") is True:
            continue
        if conflict:
            note = "Reference stress marks conflict; an actor finding is excluded until the owner resolves them."
        elif acoustic.get("status") == "hypothesis":
            note = "The acoustic model proposed a stress; the owner must listen."
        else:
            note = "Acoustic stress could not be evaluated reliably; the owner must listen."
        results.append({"kind": "stress", "status": "review", "expected": form,
                        "heard": acoustic.get("heard_form") or "", "note": note,
                        "start": timing[0] if timing else None, "end": timing[1] if timing else None,
                        "evidence": {"reference": dict(mark), "expected_token_index": index,
                                     "acoustic": acoustic, "primary_text": _transcript(primary),
                                     "secondary_text": _transcript(secondary)}})
    return results


def analyze_clip(clip, primary, secondary, wav_path):
    """Возвращаем JSON-совместимые находки, не меняя запись, сценарий и базу."""
    lexical = _lexical(clip, primary, secondary)
    results = list(lexical)
    for stress in _stress(clip, primary, secondary, wav_path):
        index = stress["evidence"]["expected_token_index"]
        overlap = next((row for row in lexical if index is not None and
                        row["evidence"]["expected_token_span"][0] <= index < row["evidence"]["expected_token_span"][1]), None)
        if overlap is not None:
            overlap["evidence"].setdefault("stress_checks", []).append(stress["evidence"])
        else:
            results.append(stress)
    return results
