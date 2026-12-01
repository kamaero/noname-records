"""Неизменяемый эталон речи связывает сценарий с действительно звучащими клипами SESX."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
from pathlib import PurePosixPath
import re

from defusedxml import ElementTree as SafeET

from app.models import AudioFile, Character
from app.services.asr_run import chapter_replicas
from app.services.chapter_delivery import _script_layout
from app.services.chapter_titles import TITLE_ROLE, title_actor
from app.v2.reader import effective_stress
from app.v2.store import load_chapter_segments
from app.v2.stress import ACUTE, VOWELS, author_map_from_notes, cyrillic_runs


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _name(value):
    value = str(value or "").replace("\\", "/")
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ":" in value or any(p in {"", ".", ".."} for p in value.split("/")):
        return ""
    return value


def _enabled(value):
    text = str(value or "").lower()
    if text in {"true", "yes", "on"}:
        return True
    try:
        return float(text) != 0
    except ValueError:
        return False


def _muted(node):
    if any(_enabled(node.get(key)) for key in ("mute", "muted", "offline", "disabled")):
        return True
    for component in node.iter("component"):
        if component.get("componentID") == "Audition.Mute" and component.get("powered") != "false":
            if any(_enabled(p.get("parameterValue")) for p in component.findall("parameter")):
                return True
    return False


def _number(value):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError("invalid_session_time")
    return number


def _unsupported(node):
    # Неизвестный алгоритм растяжения разрушает линейное соответствие исходнику.
    if _enabled(node.get("looped")) or _enabled(node.get("reversed")):
        return True
    for part in node.iter():
        if "stretch" in part.tag.lower() or "remap" in part.tag.lower():
            return True
        for key, value in part.attrib.items():
            key, value = key.lower(), str(value).lower()
            if "stretch" in key:
                if key in {"stretchenabled", "enablestretch"} and value in {"false", "0"}:
                    continue
                if key in {"stretchratio", "stretchfactor"} and value in {"1", "1.0"}:
                    continue
                return True
            if key in {"playbackrate", "speed"} and value not in {"1", "1.0"}:
                return True
            if key == "pitchshift":
                if value not in {"0", "0.0"}:
                    return True
    return False


def _session_clips(xml):
    root = SafeET.fromstring(xml.lstrip("\ufeff"))
    session = root.find("session")
    if session is None:
        raise ValueError("invalid_session")
    rate = _number(session.get("sampleRate"))
    if rate <= 0:
        raise ValueError("invalid_session_rate")
    files = {}
    for item in root.findall("files/file"):
        file_id = item.get("id")
        files[file_id] = "" if file_id in files else _name(item.get("relativePath"))
    tracks = session.findall("tracks/audioTrack")
    solo = any(_enabled(t.find("trackAudioParameters").get("solo"))
               for t in tracks if t.find("trackAudioParameters") is not None)
    master = session.find("tracks/masterTrack/trackAudioParameters")
    master_muted = master is not None and _muted(master)
    clips = []
    for track in tracks:
        parameters = track.find("trackAudioParameters")
        excluded = (master_muted or any(_enabled(track.get(key)) for key in ("mute", "muted", "disabled"))
                    or parameters is not None and _muted(parameters) or parameters is not None and solo
                    and not (_enabled(parameters.get("solo")) or _enabled(parameters.get("soloSafe"))))
        track_clips = []
        for clip in track.findall("audioClip"):
            if excluded or _muted(clip):
                continue
            row = {"source_name": files.get(clip.get("fileID"), ""),
                   "session_clip_id": str(clip.get("id") or ""),
                   "session_track": str(track.findtext("trackParameters/name") or ""),
                   "reason": ""}
            try:
                row.update(start=_number(clip.get("startPoint")) / rate,
                           source_in=_number(clip.get("sourceInPoint")) / rate,
                           source_out=_number(clip.get("sourceOutPoint")) / rate,
                           end=_number(clip.get("endPoint")) / rate)
                if row["source_out"] <= row["source_in"] or row["end"] <= row["start"]:
                    raise ValueError("invalid_session_time")
                if _unsupported(clip) or abs(row["end"] - row["start"] - row["source_out"] + row["source_in"]) > 1.1 / rate:
                    row["reason"] = "unsupported_session_edit"
            except (TypeError, ValueError):
                row["reason"] = "invalid_session_time"
            track_clips.append(row)
        # Audition выбирает наложенный клип по настройкам/zOrder. Без разбора
        # этих режимов ни один из двух нельзя выдавать за целую звучащую реплику.
        for index, row in enumerate(track_clips):
            if "end" not in row:
                continue
            for other in track_clips[index + 1:]:
                if "end" in other and min(row["end"], other["end"]) - max(row["start"], other["start"]) > 1.1 / rate:
                    row["reason"] = other["reason"] = "overlapping_session_clips"
        clips.extend(track_clips)
    return rate, clips


def _form(word, offset):
    plain = word.replace(ACUTE, "")
    return plain[:offset + 1] + ACUTE + plain[offset + 1:]


def _book_forms(notes):
    book_forms = {}
    from app.pronunciation import parse_pronunciation_notes
    for line in notes.splitlines():
        forms = parse_pronunciation_notes(line)
        for word, offset in author_map_from_notes(line).items():
            if forms[word].replace(ACUTE, "").lower() == word:
                book_forms.setdefault(word, set()).add(offset)
    return book_forms


def _stress(replica, segment, marks, book_forms):
    from app.v2.word_rarity import is_rare
    text = replica["text"]
    # chapter_replicas обрезает пробелы, тогда как метки Читалки адресуют абзац.
    left = int(replica["span_start"])
    raw = str(segment.text)[left:int(replica["span_end"])]
    left += len(raw) - len(raw.lstrip())
    out = []
    for start, end in cyrillic_runs(text):
        word = text[start:end]
        plain = word.replace(ACUTE, "")
        expected = []
        for mark in marks:
            if int(mark.word_start) == left + start and int(mark.word_end) == left + end:
                # Тот же отбор, что в обычном режиме «редкие» в Читалке.
                if mark.source not in {"operator", "book", "author", "text"} and not is_rare(word):
                    continue
                offset = int(mark.vowel_offset)
                if 0 <= offset < len(word) and word[offset].lower() in VOWELS:
                    offset -= word[:offset].count(ACUTE)
                    expected.append((offset, "reader", int(mark.version), str(mark.source)))
        if ACUTE in word:
            offset = word.index(ACUTE) - 1
            if offset >= 0 and word[offset].lower() in VOWELS:
                expected.append((offset, "text", None, "text"))
        dictionary = book_forms.get(plain.lower(), set())
        if not expected and len(dictionary) == 1:
            expected.append((next(iter(dictionary)), "book_dictionary", None, "book_dictionary"))
        elif not expected and len(dictionary) > 1:
            # Неоднозначный словарь остаётся редакторской задачей; conflict запрещает
            # превратить выбранное для показа написание в обвинение диктору.
            expected.append((min(dictionary), "book_dictionary", None, "book_dictionary"))
        if not expected:
            continue
        offset, source, version, annotation_source = expected[0]
        conflict = len({item[0] for item in expected}) > 1 or bool(dictionary and dictionary != {offset})
        out.append({"word": word, "form": _form(word, offset), "start": start, "end": end,
                    "source": source, "version": version, "annotation_source": annotation_source,
                    "conflict": conflict, "dictionary_forms": [_form(plain, n) for n in sorted(dictionary)]})
    return out


def _match(expected, actual, *, tolerance, moved=False):
    found = []
    for item in actual:
        if item["source_name"] != expected["source_name"]:
            continue
        if all(abs(item.get(key, -1) - expected[key]) <= tolerance for key in ("source_in", "source_out")):
            if moved or abs(item.get("start", -1) - expected["start"]) <= tolerance:
                found.append(item)
    if len(found) != 1:
        return None, "ambiguous_session_clip" if found else "clip_not_in_session"
    return found[0], found[0]["reason"]


def _finish(result):
    result["clips"].sort(key=lambda row: (row["start"], row["key"]))
    result["fingerprint"] = _digest({key: value for key, value in result.items() if key != "fingerprint"})
    return result


def build_snapshot(db, chapter_id, xml, file_mapping, receipts):
    """Снимок без сети и чтения WAV; SHA берётся из проверенной описи публикации.

    file_mapping: canonical_filename → относительный путь в экспорте.
    receipts: относительный путь → {sha256, size, ...}. Пути сервера не сохраняются.
    """
    from app.services.role_identity import chapter_roles
    identities = chapter_roles(db, chapter_id)
    layout = _script_layout(db, chapter_id, relative=True, metadata_only=True)
    if layout is None:
        raise ValueError("chapter_not_found")
    _status, book, by_role, placed, _starts, _end = layout
    rate, actual = _session_clips(xml)
    result = {"schema_version": 1, "language": str(book.language or "ru"), "chapter_id": str(chapter_id), "book_id": str(book.id),
              "session_sha256": hashlib.sha256(xml.encode()).hexdigest(), "sample_rate": rate,
              "clips": [], "missing": [], "stress_notes_sha256": hashlib.sha256((book.pronunciation_notes or "").encode()).hexdigest()}
    replicas = chapter_replicas(db, chapter_id)
    segments = {str(s.id): s for s in load_chapter_segments(db, chapter_id=str(chapter_id))}
    marks = effective_stress(db, segments)
    book_forms = _book_forms(book.pronunciation_notes or "")
    actors = {str(role): str(actor or "") for role, actor in db.query(Character.name, Character.actor_name)
              .filter(Character.book_id == book.id)}
    actors[TITLE_ROLE] = title_actor(book)
    sources = {str(item.id): item for items in by_role.values() for item in items}
    export_sources = {}
    for source in sources.values():
        export_sources.setdefault(_name(file_mapping.get(source.canonical_filename)), set()).add(str(source.id))
    addresses = {(r["role"], r["segment_id"], r["role_index"]): r for r in replicas}
    seen = set()
    for role, clip in placed:
        address = (role, str(clip.segment_id), clip.role_index)
        replica = addresses.get(address)
        if replica is None:
            result["missing"].append({"role": role, "text": "", "reason": "unknown_script_binding"})
            continue
        seen.add(address)
        base = {key: replica[key] for key in ("role", "role_index", "segment_id", "text")}
        source_id = str(clip.audio_file_id)
        source = sources.get(source_id) or db.get(AudioFile, source_id)
        reason = ""
        if source is None:
            reason = "source_not_found"
            name, sha = "", ""
        else:
            name = _name(file_mapping.get(source.canonical_filename, ""))
            sha = str((receipts.get(name) or {}).get("sha256") or "").lower()
            from app.services.chapter_delivery import _chapter_label
            from app.models import ScriptChapter
            chapter = db.get(ScriptChapter, str(chapter_id))
            if not identities.owns_audio(source) or source.chapter != _chapter_label(chapter):
                reason = "source_scope_mismatch"
            elif not name or not re.fullmatch(r"[0-9a-f]{64}", sha):
                reason = "unverified_export_source"
            elif len(export_sources.get(name, {source_id})) != 1:
                reason = "ambiguous_export_source"
        expected = dict(base, source_id=source_id, source_name=name, source_sha256=sha,
                        source_in=float(clip.source_in), source_out=float(clip.source_out), start=float(clip.start))
        actual_clip, match_reason = _match(expected, actual, tolerance=1.1 / rate)
        reason = reason or match_reason
        if reason:
            result["missing"].append(dict(expected, reason=reason))
            continue
        expected.update(language=str(book.language or "ru"), start=actual_clip["start"], source_in=actual_clip["source_in"], source_out=actual_clip["source_out"],
                        actor=str(source.actor_name or actors.get(role, "")), cast_actor=actors.get(role, ""),
                        session_clip_id=actual_clip["session_clip_id"], session_track=actual_clip["session_track"],
                        stress=_stress(replica, segments[replica["segment_id"]], marks.get(replica["segment_id"], []),
                                       book_forms))
        expected["key"] = _digest({k: expected[k] for k in ("role", "segment_id", "role_index", "source_id", "source_sha256", "source_in", "source_out", "start")})
        result["clips"].append(expected)
    for replica in replicas:
        if (replica["role"], replica["segment_id"], replica["role_index"]) not in seen:
            result["missing"].append(dict(replica, reason="not_assembled", actor=actors.get(replica["role"], "")))
    return _finish(result)


def remap_snapshot(snapshot, xml, file_mapping=None, receipts=None):
    """Переносит полный клип в сохранённой рабочей SESX; обрезки требуют новой сверки.

    file_mapping необязателен: старый относительный путь → новый относительный путь.
    При переименовании обязателен receipt с тем же SHA. Копии одной реплики допустимы
    лишь при единственной привязке; выбор между альтернативами здесь не угадывается.
    """
    result = deepcopy(snapshot)
    rate, actual = _session_clips(xml)
    result.update(parent_session_sha256=snapshot["session_sha256"],
                  session_sha256=hashlib.sha256(xml.encode()).hexdigest(), sample_rate=rate, clips=[])
    for row in snapshot["clips"]:
        item = deepcopy(row)
        original_name = item["source_name"]
        item["source_name"] = _name((file_mapping or {}).get(original_name, original_name))
        receipt = (receipts or {}).get(item["source_name"])
        if (receipt is not None and receipt.get("sha256") != item["source_sha256"]
                or item["source_name"] != original_name and receipt is None):
            result["missing"].append(dict(item, reason="unverified_export_source"))
            continue
        matched, reason = _match(item, actual, tolerance=1.1 / rate, moved=True)
        if reason:
            result["missing"].append(dict(item, reason=reason))
            continue
        item.update(start=matched["start"], session_clip_id=matched["session_clip_id"], session_track=matched["session_track"])
        result["clips"].append(item)
    return _finish(result)
