"""Строгая проверка рассказчика собранной главы.

Когда глава собралась, владелец хочет знать, дословно ли рассказчик прочитал Сценарий:
пропуски слов, предложений, абзацев — недопустимы; перестановка слов и актёрские
приёмы голосом (смешки, кряхтения, вздохи) — допустимы. Боевая сверка (`asr_align`)
для этого не годится: она построчная, нечёткая и ловит реплики, а не слова. Bake-off
2026-11-06 (проверка точности) показал второе:
услышанное любой моделью — не дословно, а с перефразами («зовется»→«называется»,
«не уверен»→«неуверен») и фонетическими искажениями имён. Поэтому судья — LLM со
сценарием и глоссарием имён в контексте, а обвинять рассказчика можно только после
подтверждения находки второй моделью: иначе письмо о «пропуске» сказало бы диктору
неправду об его работе и отправило бы перезаписывать уже сданное.

Короткие нейтральные указания говорящего можно опустить целиком; произнесённые
проверяются на замены слов и форм. События и составные ремарки обязательны.
Титулы глав может читать другой диктор.
"""
from __future__ import annotations

from app.services import asr_gigaam

import json
import logging
import os
import re
import tempfile
import math
import hashlib
from difflib import SequenceMatcher
from types import SimpleNamespace


from app.config import settings
from app.services.asr_run import _role_pieces_in_segments, _transcribe_retrying, book_phrases
from app.services.asr_transcribe import compress_for_asr, transcribe_file
from app.services.chapter_speech_scope import exclusion_reason, require_eligible, ScopeExcluded
from app.services.shared_runtime import is_narrator_name
from app.time_utils import iso_utc, utcnow_naive

logger = logging.getLogger(__name__)

#: Сколько строк сценария за один вызов судьи. Глава на 100+ строк — 4–5 вызовов,
#: каждый с полным контекстом своих строк: расширять батч дешевле, чем резать точность.
JUDGE_BATCH = 30
#: Окно подтверждения, секунды от краёв найденного фрагмента. Пропущенное слово
#: обычно слито с соседним, а не вырезано чисто: запас нужен, чтобы второй слух
#: услышал спорное место целиком, и меньше окно — тем чаще он услышит обрыв.
CONFIRM_PAD_SECONDS = 12

#: Версия правил хранится отдельно от входа: неизвестный платный исход нельзя
#: обойти простым обновлением политики проверки.
AUDIT_POLICY_VERSION = "narrator-text-v2"

#: Исключение разрешает только отсутствие короткого нейтрального указания роли.
#: Действия («осклабился», «отшвырнул») и составные ремарки сохраняют смысл сцены,
#: поэтому прежний широкий список глаголов скрывал реальные ошибки диктора.
_TAG_VERBS = frozenset({
    "сказал", "сказала", "сказали", "произнес", "произнесла", "произнесли",
    "спросил", "спросила", "спросили", "ответил", "ответила", "ответили",
    "молвил", "молвила", "промолвил", "промолвила", "добавил", "добавила",
    "переспросил", "переспросила", "шепнул", "шепнула", "прошептал", "прошептала",
    "пробормотал", "пробормотала", "буркнул", "буркнула", "пролепетал", "пролепетала",
    "воскликнул", "воскликнула", "прошипел", "прошипела", "рыкнул", "рыкнула",
    "уточнил", "уточнила", "пояснил", "пояснила", "повторил", "повторила",
    "отозвался", "отозвалась", "поинтересовался", "поинтересовалась",
    "осведомился", "осведомилась", "хмыкнул", "хмыкнула", "фыркнул", "фыркнула",
    "усмехнулся", "усмехнулась", "вздохнул", "вздохнула",
})
_TAG_SUBJECTS = frozenset({"он", "она", "они", "я", "мы", "ты", "вы", "герой", "героиня", "епископ",
                           "демон", "человек", "девушка", "мужчина", "женщина"})
_TAG_MANNERS = frozenset({"тихо", "громко", "спокойно", "тихонько", "негромко",
    "хрипло", "сдавленно", "недовольно", "насмешливо", "иронично", "сухо", "тише",
    "уверенно", "неуверенно", "осторожно", "задумчиво", "удивленно", "глухо"})
_TITLE_RE = re.compile(r"^\s*(глава|chapter)\s+\d", re.IGNORECASE)


class AsrAuditError(RuntimeError):
    """Аудит не запустился. Текст — код для лога, не фраза для человека."""


def classify_narrator_line(text: str, *, language: str = "ru") -> str:
    """Нейтральную ремарку можно опустить; события и действия обязательны.

    Консервативный разбор не пытается угадать сюжет по одному глаголу: разрешены
    лишь короткие указания говорящего без второй клаузы или добавочного действия.
    """
    raw = str(text or "").strip()
    if language == "en":
        if re.match(r"^(?:chapter|part|book)\s+(?:\d+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten)\b", raw, re.I) or re.fullmatch(r"(?:prologue|epilogue|interlude)[.!:]?", raw, re.I):
            return "title"
        # Только простая реприза: событийные и неоднозначные фразы оставляем чтецу.
        body = raw.strip("-–— ,.!?\"")
        if re.fullmatch(r"(?:(?:he|she|they|[A-Z][\w’'-]*)\s+(?:said|asked|replied|answered|whispered)|(?:said|asked|replied|answered|whispered)\s+(?:he|she|they|[A-Z][\w’'-]*))", body):
            return "tag"
        return "required"
    if _TITLE_RE.match(raw):
        return "title"
    if not raw.startswith(("-", "–", "—")):
        return "required"
    body = raw.lstrip("-–— ").rstrip("-–— ").strip().rstrip(".!?…")
    words = re.findall(r"[а-яёА-ЯЁa-zA-Z0-9]+", body)
    tokens = [word.lower().replace("ё", "е") for word in words]
    if not 2 <= len(tokens) <= 5 or re.search(r"[,;:.!?…]", body):
        return "required"
    if sum(token in _TAG_VERBS for token in tokens) != 1:
        return "required"
    subjects = 0
    for word, token in zip(words, tokens):
        if token in _TAG_VERBS or token in _TAG_MANNERS:
            continue
        if token in _TAG_SUBJECTS or word[0].isupper():
            subjects += 1
        else:
            return "required"
    return "tag" if 1 <= subjects <= 2 else "required"


def narrator_lines(db, chapter_id: str) -> dict:
    """Строки рассказчика главы, классифицированные для аудита.

    Тот же источник, что у `expected_lines` (`_role_pieces_in_segments`): куски
    атрибуции в порядке сценария. Индексы в ответе — индексы в полном списке кусков,
    чтобы находки связывались со сценарием по адресу сегмента, а не по номеру строки
    (вставка реплики выше сдвигает номер, но не адрес).
    """
    narrator, pieces = _role_pieces_in_segments(db, chapter_id, "Рассказчик")
    if not narrator:
        raise AsrAuditError("narrator_role_not_found")
    out = {"required": [], "tags": [], "titles": []}
    from app.services.asr_run import chapter_language
    language = chapter_language(db, chapter_id)
    for index, (text, segment_id) in enumerate(pieces):
        kind = classify_narrator_line(text, language=language)
        out[{"tag": "tags", "title": "titles"}.get(kind, "required")].append(
            {"index": index, "segment_id": str(segment_id), "text": text}
        )
    return out


def latest_narrator_take(db, chapter) -> "object | None":
    """Свежайший дубль рассказчика главы — по `uploaded_at`, как решил владелец.

    Проверяем именно роль строки: рассказчик книги — «Рассказчик», но имя файла
    и строка роли связаны через `is_narrator_name`, чтобы «Автор»/«От автора»
    не проскочили мимо.
    """
    from app.services.role_identity import book_roles
    identities = book_roles(db, chapter.book_id)
    from app.models import AudioFile, ScriptBook, ScriptChapter
    from app.services.audio_uploads import TAKE, derive_book_code

    book = db.get(ScriptBook, str(chapter.book_id))

    if book is None:
        raise AsrAuditError("chapter_book_not_found")
    from app.services.audio_naming import book_token
    code = book_token(derive_book_code(str(book.title or "")))
    # В старой схеме файлы не связаны с книгой и главой по ID. Совпадение
    # кодов делает источник неоднозначным: запрещаем платный запуск.
    books = db.query(ScriptBook).all()
    if not identities.typed and (not code or sum(book_token(derive_book_code(str(b.title or ""))) == code for b in books) != 1):
        raise AsrAuditError("ambiguous_book_code")
    label = str(chapter.chapter_title or "").strip() or f"Глава {chapter.chapter_index}"
    chapters = db.query(ScriptChapter).filter(ScriptChapter.book_id == book.id).all()
    if sum((str(item.chapter_title or "").strip() or f"Глава {item.chapter_index}") == label for item in chapters) != 1:
        raise AsrAuditError("ambiguous_chapter_label")
    takes = (
        db.query(AudioFile)
        .filter(AudioFile.kind == TAKE, AudioFile.chapter == label,
                (AudioFile.role_book_id == book.id if identities.typed else AudioFile.book_code == derive_book_code(str(book.title or ""))))
        .order_by(AudioFile.uploaded_at.desc())
        .all()
    )
    from app.services.narrator_recording import eligible_takes, order_key
    takes = sorted(eligible_takes(db, chapter, takes), key=order_key, reverse=True)
    for take in takes:
        if not identities.owns_audio(take):
            continue
        if identities.is_narrator(str(take.role or ""), getattr(take, "role_ref", "")):
            return take
    return None


def _narrator_snapshot(db, chapter_id: str) -> dict:
    from app.services.role_identity import chapter_roles
    identities = chapter_roles(db, chapter_id)
    from app.models import AudioFile, AsrJob
    # Явная старая джоба этой главы с чужим исходником — признак повреждённой
    # привязки. Не оплачиваем аудит оставшейся части под видом полной сборки.
    bound = db.query(AudioFile).join(AsrJob, AsrJob.audio_file_id == AudioFile.id).filter(
        AsrJob.chapter_id == chapter_id, AsrJob.status == "done", AudioFile.kind == "take").all()
    for audio in bound:
        if not identities.owns_audio(audio):
            raise AsrAuditError(f"narrator_source_scope_mismatch:{audio.id}")
    from app.services.chapter_delivery import _script_layout
    from app.services.asr_run import chapter_replicas

    lines = narrator_lines(db, chapter_id)
    layout = _script_layout(db, chapter_id, relative=True, metadata_only=True)
    if layout is None:
        raise AsrAuditError("chapter_not_found")
    replicas = [row for row in chapter_replicas(db, chapter_id) if identities.is_narrator(row["role"], row.get("role_ref", ""))]
    return _snapshot_from_parts(lines, replicas, layout[3], layout[1],
                                lambda source_id: db.get(AudioFile, source_id), identities=identities)


def _snapshot_from_parts(lines, replicas, placed, book, audio_source, *, identities=None) -> dict:
    from app.services.author_profile import normalize_name
    from app.services.audio_uploads import derive_book_code
    from app.services.audio_naming import book_token
    from app.services.asr_run import ALIGNMENT_VERSION, asr_language
    language = asr_language(getattr(book, "language", "ru"))

    all_lines = sorted([r for rows in lines.values() for r in rows], key=lambda r: r["index"])
    indices = {row["index"] for row in all_lines}
    addresses = {(normalize_name(row["role"]), row["role_index"], row["segment_id"]): i
                 for i, row in enumerate(replicas)}
    clips, sources = [], {}
    is_narrator = identities.is_narrator if identities else is_narrator_name
    for role, clip in placed:
        if not is_narrator(role):
            continue
        role_index = getattr(clip, "role_index", None)
        index = addresses.get((normalize_name(role), role_index, clip.segment_id))
        if role_index is None:
            candidates = [r["index"] for r in all_lines if r["segment_id"] == clip.segment_id
                          and clip.name.startswith(r["text"][:80])]
            if len(candidates) != 1:
                raise AsrAuditError("ambiguous_narrator_clip")
            index = candidates[0]
        if index is None or index not in indices:
            raise AsrAuditError("unknown_narrator_clip_index")
        source_id = str(clip.audio_file_id)
        audio = audio_source(source_id)
        if audio is None:
            raise AsrAuditError("narrator_source_not_found")
        # Старые записи ищутся и по заголовку главы, который повторяется в разных
        # книгах. Такой кандидат может попасть в саму раскладку; оплачивать и
        # обвинять чужую книгу при этом нельзя.
        if not identities.owns_audio(audio):
            raise AsrAuditError(f"narrator_source_scope_mismatch:{source_id}")
        sources[source_id] = {key: getattr(audio, key) for key in
            ("id", "stored_key", "location", "actor_name", "role", "uploaded_at", "md5", "size_bytes", "verify_state")}
        sources[source_id]["notice_filename"] = (getattr(audio, "canonical_filename", "") or
                                                     getattr(audio, "original_filename", ""))
        clips.append({"index": int(index), "role": role, "role_index": role_index,
                      "segment_id": str(clip.segment_id),
                      "source_audio_file_id": source_id, "start": float(clip.source_in),
                      "end": float(clip.source_out)})
    signature = {"lines": lines, "clips": clips, "sources": [
        {"id": key, "uploaded_at": str(item["uploaded_at"] or ""),
         "md5": str(item["md5"] or ""), "size_bytes": int(item["size_bytes"] or 0),
         "stored_key": str(item["stored_key"] or ""), "location": str(item["location"] or "local")}
        for key, item in sorted(sources.items())]}
    signature.update(language=language, normalizer_version=ALIGNMENT_VERSION)
    if identities and identities.typed:
        signature["role_identity_mode"] = "typed_v1"
    fingerprint = hashlib.sha256(json.dumps(signature, ensure_ascii=False, sort_keys=True,
                                           separators=(",", ":")).encode()).hexdigest()
    return {"lines": lines, "clips": clips, "sources": sources, "fingerprint": fingerprint, "language": language}


def narrator_input_fingerprint(db, chapter_id: str) -> str:
    """Отпечаток звука рассказчика не зависит от сдвигов таймлайна других ролей."""
    return _narrator_snapshot(db, chapter_id)["fingerprint"]


def _narrator_fingerprints(db, chapter_ids: list[str], *, identities_by_book=None, chapters_by_id=None) -> dict[str, str]:
    """Таблица ASR проверяет главы одним чтением входов, без полной сборки каждой.

    Кэш живёт только в этом вызове: правка сценария или выравнивания должна сразу
    погасить старый результат. Границы звука по-прежнему считает сборщик сессии,
    включая заимствованные реплики и соседнюю речь у краёв клипа.
    """
    from app.models import AsrJob, AudioFile, ScriptBook, ScriptChapter
    from app.services.asr_run import _replicas_from_segments
    from app.services.audio_uploads import TAKE
    from app.services.chapter_delivery import _chapter_label, _lines_from_jobs, _place_by_script
    from app.v2.models import V2Segment
    from app.v2.reader import effective_attributions

    if not chapter_ids:
        return {}
    # Таблица записи уже загрузила главы. Переиспользуем только её локальный
    # снимок; самостоятельному вызову и неполной карте дочитываем всё одним SELECT.
    requested_chapters = set(chapter_ids)
    chapters_by_id = {cid: chapter for cid, chapter in (chapters_by_id or {}).items() if cid in requested_chapters}
    missing_chapters = requested_chapters - chapters_by_id.keys()
    if missing_chapters:
        chapters_by_id.update({chapter.id: chapter for chapter in db.query(ScriptChapter).filter(
            ScriptChapter.id.in_(missing_chapters)).all()})
    chapters = list(chapters_by_id.values())
    if not chapters:
        return {}
    books = {bid: identities._book for bid, identities in (identities_by_book or {}).items() if identities._book is not None}
    missing_books = {chapter.book_id for chapter in chapters} - books.keys()
    if missing_books:
        books.update({book.id: book for book in db.query(ScriptBook).filter(ScriptBook.id.in_(missing_books)).all()})
    segments = db.query(V2Segment).filter(V2Segment.chapter_id.in_(chapter_ids)).order_by(
        V2Segment.ordinal.asc()).all()
    attributions = effective_attributions(db, [segment.id for segment in segments])
    segments_by_chapter = {}
    for segment in segments:
        segments_by_chapter.setdefault(segment.chapter_id, []).append(segment)
    audio_files = db.query(AudioFile).filter(
        AudioFile.kind == TAKE, AudioFile.chapter.in_({_chapter_label(chapter) for chapter in chapters})
    ).order_by(AudioFile.uploaded_at.asc()).all()
    files_by_label = {}
    for item in audio_files:
        files_by_label.setdefault(item.chapter, []).append(item)
    jobs_by_audio = {}
    if audio_files:
        for job in db.query(AsrJob).filter(
            AsrJob.audio_file_id.in_([item.id for item in audio_files]), AsrJob.status == "done"
        ).all():
            jobs_by_audio.setdefault(str(job.audio_file_id), []).append(job)
    from app.services.role_identity import book_roles
    identities_by_book = {bid: (identities_by_book or {}).get(bid) or book_roles(db, bid) for bid in books}
    from app.models import BotUpload
    from app.services.narrator_recording import eligible_takes, clean_alignment, allowed_sources
    intents = db.query(BotUpload).filter(BotUpload.book_id.in_(books), BotUpload.purpose == "take",
        BotUpload.correction_mode == "full", BotUpload.state != "cancelled").all()
    out = {}
    for chapter in chapters:
        try:
            identities = identities_by_book[chapter.book_id]
            replicas = _replicas_from_segments(segments_by_chapter.get(chapter.id, []), attributions, identities=identities)
            narrator = [row for row in replicas if identities.is_narrator(row["role"], row.get("role_ref", ""))]
            lines = {"required": [], "tags": [], "titles": []}
            for index, row in enumerate(narrator):
                kind = classify_narrator_line(row["text"], language=books[chapter.book_id].language)
                lines[{"tag": "tags", "title": "titles"}.get(kind, "required")].append(
                    {"index": index, "segment_id": row["segment_id"], "text": row["text"]})
            candidates = files_by_label.get(_chapter_label(chapter), [])
            if any(not identities.owns_audio(item) and any(str(job.chapter_id) == str(chapter.id)
                   for job in jobs_by_audio.get(str(item.id), [])) for item in candidates):
                raise AsrAuditError("narrator_source_scope_mismatch")
            files = eligible_takes(db, chapter, [item for item in candidates if identities.owns_audio(item)],
                identities=identities, intents=intents)
            by_role = {}
            for item in files:
                by_role.setdefault(identities.name(getattr(item, "role_ref", ""), item.role), []).append(item)
            by_id = {str(item.id): item for item in files}
            chapter_heard = _lines_from_jobs([job for key in by_id for job in jobs_by_audio.get(key, [])
                                               if not job.chapter_id or str(job.chapter_id) == str(chapter.id)])
            chapter_heard = {str(item.id): clean_alignment({"lines": chapter_heard.get(str(item.id), [])},
                allowed_sources(db, chapter, files, item, identities=identities))["lines"] for item in files}
            placed = _place_by_script(replicas, by_role, chapter_heard, relative=False, files_by_id=by_id)
            out[str(chapter.id)] = _snapshot_from_parts(
                lines, narrator, placed, books[chapter.book_id], by_id.get, identities=identities)["fingerprint"]
        except Exception:
            # Повреждение одной главы не скрывает актуальные результаты остальных.
            logger.debug("Не удалось проверить актуальность аудита главы %s", chapter.id, exc_info=True)
    return out


def _preflight_sources(sources: dict, source_paths: dict) -> dict:
    from app.services import audio_integrity, nas_health

    if any(sources[key]["location"] == "nas" for key in source_paths):
        if not nas_health.reachable_now():
            raise AsrAuditError("narrator_storage_unavailable")
    evidence = {}
    # Проверяем весь набор до первого списания: иначе целый исходник уже оплачен,
    # а следующий отсутствующий фикс делает проверку главы незавершимой.
    for key, path in source_paths.items():
        item = sources[key]
        if item.get("verify_state") in {audio_integrity.MISSING, audio_integrity.MISMATCH}:
            raise AsrAuditError(f"narrator_source_integrity_failed:{key}")
        try:
            size = os.path.getsize(path)
            if size <= 0 or (item["size_bytes"] and size != int(item["size_bytes"])):
                raise AsrAuditError(f"narrator_source_size_mismatch:{key}")
            with open(path, "rb") as handle:
                handle.read(1)
            actual_md5 = audio_integrity.file_digest(path)
            if item.get("md5") and actual_md5 != item["md5"]:
                raise AsrAuditError(f"narrator_source_checksum_mismatch:{key}")
            evidence[key] = (size, actual_md5)
        except OSError as exc:
            raise AsrAuditError(f"narrator_source_unreadable:{key}") from exc
    return evidence


def _audit_lines(snapshot: dict) -> list[dict]:
    """Прочитанную необязательную ремарку проверяем, сохраняя адрес сценария."""
    placed = {clip["index"] for clip in snapshot["clips"]}
    return sorted([*snapshot["lines"]["required"],
                   *({**line, "omission_optional": True}
                     for line in snapshot["lines"]["tags"] if line["index"] in placed)],
                  key=lambda line: line["index"])


def _assembled_transcript(snapshot: dict, transcripts: dict) -> tuple[dict, dict]:
    from app.services.asr_align import word_stream

    segments, clock = [], 0.0
    by_index = {}
    for clip in snapshot["clips"]:
        window = {**clip, "audit_start": clock}
        by_index.setdefault(clip["index"], []).append(window)
        source = transcripts.get(clip["source_audio_file_id"], {})
        words = [{"word": word, "start": clock + max(0., start - clip["start"]),
                  "end": clock + min(clip["end"], end) - clip["start"]}
                 for word, start, end in word_stream(source.get("segments") or [], language=snapshot.get("language", "ru"))
                 if start >= clip["start"] and end <= clip["end"]]
        duration = max(0., clip["end"] - clip["start"])
        segments.append({"text": " ".join(w["word"] for w in words), "start": clock,
                         "end": clock + duration, "words": words})
        clock += duration + .35
    alignment = {"lines": []}
    for item in _audit_lines(snapshot):
        windows = by_index.get(item["index"], [])
        alignment["lines"].append({"index": item["index"], "matched": bool(windows),
            "start": windows[0]["audit_start"] if windows else None,
            "end": windows[-1]["audit_start"] + windows[-1]["end"] - windows[-1]["start"] if windows else None,
            "windows": windows})
    return {"text": " ".join(s["text"] for s in segments), "segments": segments,
            "sources": transcripts}, alignment


def validated_resume(db, chapter_id: str, parent_id: str, *, snapshot=None) -> dict:
    """Продолжаем только точный оплаченный вход, без нового полного STT."""
    from app.models import AsrAudit
    from app.services.asr_run import ALIGNMENT_VERSION

    try:
        parent = db.get(AsrAudit, parent_id)
        snapshot = snapshot if snapshot is not None else _narrator_snapshot(db, chapter_id)
        if parent is None or parent.chapter_id != chapter_id or parent.status != "failed":
            raise ValueError("parent")
        meta = json.loads(parent.lines_json or "{}")
        heard = json.loads(parent.transcript_json or "{}")
        if (not isinstance(meta, dict) or not isinstance(heard, dict)
                or meta.get("audit_policy_version") != AUDIT_POLICY_VERSION
                or meta.get("narrator_input_fingerprint") != snapshot["fingerprint"]
                or not str(parent.model or "").strip()
                or parent.language != snapshot.get("language", "ru")
                or meta.get("language") != snapshot.get("language", "ru")
                or meta.get("normalizer_version") != ALIGNMENT_VERSION):
            raise ValueError("input")
        selected = {row["index"] for row in _audit_lines(snapshot)}
        expected = {clip["source_audio_file_id"] for clip in snapshot["clips"] if clip["index"] in selected}
        saved_ids = meta.get("source_audio_file_ids")
        transcripts = heard.get("sources")
        if (not expected or not isinstance(saved_ids, list) or len(saved_ids) != len(set(saved_ids))
                or set(saved_ids) != set(snapshot["sources"])
                or not isinstance(transcripts, dict) or set(transcripts) != expected):
            raise ValueError("sources")
        for payload in transcripts.values():
            if not isinstance(payload, dict) or not isinstance(payload.get("segments"), list):
                raise ValueError("transcript")
            words, timed_words = 0, 0
            for segment in payload["segments"]:
                if not isinstance(segment, dict) or not isinstance(segment.get("words"), list):
                    raise ValueError("timestamps")
                for word in segment["words"]:
                    if not isinstance(word, dict) or not isinstance(word.get("word"), str) or not word["word"].strip():
                        raise ValueError("word")
                    start, end = word.get("start"), word.get("end")
                    if (type(start) not in (int, float) or type(end) not in (int, float)
                            or not math.isfinite(start) or not math.isfinite(end) or start < 0 or end < start):
                        raise ValueError("timestamps")
                    words += 1
                    timed_words += end > start
            from app.services.asr_align import word_stream
            if not words or not timed_words or not word_stream(payload["segments"], language=snapshot.get("language", "ru")):
                raise ValueError("timestamps")
        return {"parent_id": str(parent.id), "model": parent.model, "transcripts": transcripts,
                "judge_checkpoint": meta.get("judge_checkpoint")}
    except (ValueError, TypeError, KeyError, AttributeError, AsrAuditError) as exc:
        raise AsrAuditError("resume_unavailable") from exc


def _attach_source_windows(flags: list, alignment: dict) -> None:
    for flag in flags:
        line = next(r for r in alignment["lines"] if r["index"] == flag["index"])
        windows = line.get("windows") or []
        flag["source_windows"] = windows
        flag["source_audio_file_id"] = windows[0]["source_audio_file_id"] if windows else ""
        mapped_anchors = []
        for anchor in flag.get("word_anchors") or []:
            window = next((w for w in windows if w["audit_start"] <= anchor["start"] <=
                           w["audit_start"] + w["end"] - w["start"]), None)
            if window:
                anchor["source_audio_file_id"] = window["source_audio_file_id"]
                anchor["start"] += window["start"] - window["audit_start"]
                anchor["end"] = min(window["end"], anchor["end"] + window["start"] - window["audit_start"])
                mapped_anchors.append(anchor)
        flag["word_anchors"] = mapped_anchors
        # Позиции пропусков приблизительны; таймкод исходника нельзя путать с
        # координатой проекта или выдавать отсутствующему слову точное время.
        if windows:
            flag["anchor"] = {"start": windows[0]["start"], "end": windows[0]["end"], "approximate": True,
                              "source_audio_file_id": windows[0]["source_audio_file_id"]}
        else:
            flag["anchor"] = None


def _transcribe_fresh(path: str, *, model: str, phrases: list[str], language: str = "ru") -> "tuple[dict, float | None]":
    """Свежий платный прогон аудит-моделью. Своя обёртка, а не `_transcribe_with_service`:
    нужен `usage.cost` ответа для цены прогона в отчёте владельцу."""
    if asr_gigaam.enabled():
        if language != "ru":
            raise AsrAuditError("gigaam_language_unsupported")
        return asr_gigaam.transcribe(path), 0.0
    from app.services.asr_run import OPENAI_BASE_URL
    from app.services.provider_keys import provider_key
    from app.services import spend
    from app.services.audio_probe import probe_audio_file

    descriptor, compressed = tempfile.mkstemp(prefix="asr-audit-", suffix=".mp3")
    os.close(descriptor)
    try:
        compress_for_asr(path, compressed)
        seconds = float(probe_audio_file(compressed).get("duration_seconds") or 0)
        if not math.isfinite(seconds) or seconds < 0:
            seconds = 0
        try:
            payload = transcribe_file(
                compressed,
                api_key=provider_key("routerai"),
                base_url=settings.routerai_base_url or OPENAI_BASE_URL,
                model=model,
                language=language,
                prompt=settings.asr_prompt or ", ".join((phrases or [])[:80]),
            )
        except Exception:
            spend.record_call("routerai", model, unit="seconds", input_units=math.ceil(seconds), estimated=True)
            raise
        cost = _usage_cost_rub(payload.get("usage") or {})
        spend.record_call("routerai", model, unit="seconds", input_units=math.ceil(seconds),
                          estimated=cost is None, actual_rub=cost)
    finally:
        if os.path.exists(compressed):
            os.remove(compressed)
    usage = payload.get("usage") or {}
    cost = _usage_cost_rub(usage)
    return payload, cost


def _cut_window(source: str, start: float, end: float, target: str, bounds: dict | None = None) -> str:
    """Вырез окна из исходного файла для подтверждения находки второй моделью."""
    import subprocess

    pad = float(CONFIRM_PAD_SECONDS)
    at = max(0.0, float(start) - pad)
    until = float(end) + pad
    if bounds:
        at = max(at, float(bounds["start"]))
        until = min(until, float(bounds["end"]))
    duration = max(.01, until - at)
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-ss", f"{at:.2f}", "-t", f"{duration:.2f}",
         "-i", str(source), "-ac", "1", "-ar", "16000", "-b:a", "32k", str(target)],
        capture_output=True, timeout=600, check=False,
    )
    if result.returncode != 0 or not os.path.isfile(target) or os.path.getsize(target) == 0:
        raise AsrAuditError("window_cut_failed")
    return str(target)


def default_judge_ask(system: str, user: str, schema: dict, *, model: str | None = None) -> dict:
    """Тот же путь к модели, что у консилиума: RouterAI + строгий JSON."""
    if asr_gigaam.enabled():
        raise AsrAuditError("local_asr_cloud_audit_disabled")
    from app.pipeline.llm_client import _resolve_provider, call_chat

    api_key, base_url, mode = _resolve_provider("routerai")
    if not api_key:
        raise RuntimeError("ROUTERAI_API_KEY is not configured")
    out = call_chat(base_url, api_key, model or settings.llm_audit_model, system, user,
                    mode=mode, force_json=True, json_schema=schema)
    content = (out or {}).get("content") if isinstance(out, dict) else out
    if isinstance(content, str):
        content = json.loads(content.strip() or "{}")
    return content or {}


_VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "status": {"type": "string", "enum": ["ok", "missing", "partial"]},
                    "missing_words": {"type": "array", "items": {"type": "string"}},
                    "note": {"type": "string"},
                },
                "required": ["index", "status", "missing_words", "note"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdicts"],
    "additionalProperties": False,
}

_CONFIRM_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "confirmed": {"type": "boolean"},
                    "note": {"type": "string"},
                },
                "required": ["index", "confirmed", "note"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["results"],
    "additionalProperties": False,
}

_JUDGE_SYSTEM = """Ты — редактор аудиокниги. Проверяешь, дословно ли рассказчик прочитал строки сценария. Тебе дают строки сценария и фрагменты расшифровки записи, найденные по таймкодам.

Правила:
- Перестановка слов допустима — не отмечать.
- Звуки без слов (смешки, кряхтения, вздохи) в расшифровке помечены тегами вроде [смеется] — они всегда допустимы.
- Имена сверяй с глоссарием: фонетически близкое написание допустимо, но пропуск имени недопустим.
- Каждое слово с содержанием строки должно прозвучать в той же лексеме и той же форме. Пропуск слова, замена синонимом, другая грамматическая форма («получала» вместо «получила» и наоборот) — отметка partial с этими словами в missing_words.
- «осклабился» и «оскалился» — разные слова: замена недопустима, отметь partial и ожидаемое слово в missing_words.
- Пометка «можно опустить» разрешает отсутствие всей короткой нейтральной ремарки. Если она прочитана, проверяй замены слов и грамматических форм как обычно; сюжетные действия и составные ремарки обязательны.
- «missing» — только если фрагмента записи нет или в нём нет текста строки совсем.
- Если у строки несколько подходов, достаточно одного полностью прочитанного подхода. Слова из разных неполных подходов не склеивай в воображаемую полную реплику.
Вердикт строго по схеме, по каждой строке из запроса."""

_CONFIRM_SYSTEM = """Ты — редактор аудиокниги. По свежей расшифровке проблемного места записи решаешь, подтверждается ли ранее отмеченное расхождение с текстом: пропуск, лексическая замена или ошибка формы. «Осклабился» и «оскалился» — разные слова: замена подтверждается только если слышна и во второй расшифровке. Перестановка слов допустима, имена допустимы любым фонетически близким написанием, звуки без слов ([смеется], вздохи) допустимы. Слова из missing_words в той же форме присутствуют — расхождение НЕ подтверждено. Синоним или другая форма не оправдывают замену. Ремарку с пометкой «можно опустить» можно не произносить целиком; произнесённую проверяй на замены. Отвечай строго по схеме."""


def _quote(text: str, limit: int = 120) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _judge_user_prompt(required: list[dict], excerpts: dict[int, str], glossary: list[str]) -> str:
    lines_out = [f"Глоссарий имён: {', '.join(glossary[:80])}" if glossary else "Глоссарий имён: —", "", "Строки сценария:"]
    for item in required:
        lines_out.append(f"[{item['index']}] {item['text']}"
                         + (" (можно опустить целиком; произнесённые слова проверять)"
                            if item.get("omission_optional") else ""))
    lines_out += ["", "Расшифровка записи по строкам:"]
    for item in required:
        excerpt = excerpts.get(item["index"])
        lines_out.append(f"[{item['index']}] {excerpt if excerpt else '<не найдена в записи>'}")
    return "\n".join(lines_out)


def _valid_cost(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        cost = float(value)
    except (TypeError, ValueError):
        return None
    return cost if math.isfinite(cost) and cost >= 0 else None


def _usage_cost_rub(usage) -> float | None:
    # Поле cost само по себе не задаёт валюту: нельзя подписывать доллары рублями.
    if not isinstance(usage, dict) or str(usage.get("currency") or usage.get("cost_currency") or "").upper() != "RUB":
        return None
    return _valid_cost(usage.get("cost"))


def _transcription_result(result) -> tuple[dict, float | None]:
    if isinstance(result, tuple) and len(result) == 2:
        payload, cost = result
    else:
        payload = result
        cost = _usage_cost_rub(payload.get("usage")) if isinstance(payload, dict) else None
    if not isinstance(payload, dict):
        raise AsrAuditError("invalid_transcription_response")
    return payload, _valid_cost(cost)


def _verdicts(answer, key: str, expected: set[int], *, confirmation=False) -> dict[int, dict]:
    # Строгая схема провайдера не заменяет проверку: неполный ответ не означает,
    # что пропусков нет, а чужой индекс не подтверждает нашу строку.
    if not isinstance(answer, dict) or not isinstance(answer.get(key), list):
        raise AsrAuditError("invalid_judge_response")
    by_index = {}
    for verdict in answer[key]:
        if not isinstance(verdict, dict) or type(verdict.get("index")) is not int:
            raise AsrAuditError("invalid_judge_index")
        index = verdict["index"]
        if index not in expected or index in by_index:
            raise AsrAuditError("uncorrelated_judge_response")
        if not isinstance(verdict.get("note"), str):
            raise AsrAuditError("invalid_judge_note")
        if confirmation:
            if type(verdict.get("confirmed")) is not bool:
                raise AsrAuditError("invalid_confirmation")
        elif (verdict.get("status") not in {"ok", "missing", "partial"}
              or not isinstance(verdict.get("missing_words"), list)
              or any(not isinstance(w, str) or not w.strip() for w in verdict["missing_words"])):
            raise AsrAuditError("invalid_judge_verdict")
        by_index[index] = verdict
    if set(by_index) != expected:
        raise AsrAuditError("incomplete_judge_response")
    return by_index


def _build_excerpts(alignment_lines: list[dict], stream: list[tuple[str, float, float]]) -> dict[int, str]:
    out = {}
    alignment = {"lines": alignment_lines}
    for line in alignment_lines:
        windows = line.get("windows")
        if windows:
            out[line["index"]] = "\n".join(
                f"Подход {number}: " + " ".join(word for word, start, end in stream
                    if start >= window["audit_start"] and end <= window["audit_start"] + window["end"] - window["start"])
                for number, window in enumerate(windows, 1))
            continue
        anchor = _anchor_of(alignment, line["index"], stream=stream)
        if anchor:
            out[line["index"]] = " ".join(w for w, start, end in stream
                if end >= anchor["start"] - 2 and start <= anchor["end"] + 2)
    return out


def _anchor_of(alignment: dict, index: int, *, stream=None) -> dict | None:
    lines = alignment.get("lines") or []
    position = next((i for i, line in enumerate(lines) if line.get("index") == index), None)
    if position is None:
        return None
    line = lines[position]
    if line.get("matched") and line.get("start") is not None and line.get("end") is not None:
        return {"start": float(line["start"]), "end": float(line["end"])}
    before = next((r for r in reversed(lines[:position]) if r.get("matched")), None)
    after = next((r for r in lines[position + 1:] if r.get("matched")), None)
    if before is None and after is None:
        return None
    start = float(before["end"]) if before else 0.0
    end = float(after["start"]) if after else max((e for _, _, e in (stream or [])), default=start)
    return {"start": start, "end": max(start, end), "approximate": True}


def _word_anchors(text: str, missing_words: list[str], anchor: dict | None, stream: list,
                  *, language: str = "ru") -> list[dict]:
    from app.services.asr_align import normalize_words

    if not anchor or not missing_words:
        return []
    heard = [(token, start, end) for word, start, end in stream
             if end >= anchor["start"] and start <= anchor["end"]
             for token in normalize_words(word, language=language)]
    expected = normalize_words(text, language=language)
    matching = SequenceMatcher(None, expected, [w for w, _, _ in heard], autojunk=False)
    positions = {i + step: j + step for i, j, size in matching.get_matching_blocks() for step in range(size)}
    missing = {word for phrase in missing_words for word in normalize_words(phrase, language=language)}
    output = []
    for i, word in enumerate(expected):
        if word not in missing:
            continue
        before = next((positions[j] for j in range(i - 1, -1, -1) if j in positions), None)
        after = next((positions[j] for j in range(i + 1, len(expected)) if j in positions), None)
        if before is None and after is None:
            continue
        start = heard[before][2] if before is not None else heard[after][1]
        end = heard[after][1] if after is not None else start
        output.append({"word": word, "start": start, "end": max(start, end), "approximate": True})
    return output


def _judge_required(*, required: list[dict], alignment: dict, heard: dict,
                    glossary: list[str], judge, checkpoint=None, save_checkpoint=None, judge_model="", language: str = "ru") -> list[dict]:
    from app.services.asr_align import word_stream

    stream = word_stream(heard.get("segments") or [], language=language)
    excerpts = _build_excerpts(alignment.get("lines") or [], stream)
    system = _JUDGE_SYSTEM + ("\nThe book is in English. Compare its English wording and contractions; return all notes in English." if language == "en" else "")
    signature = hashlib.sha256(json.dumps({"policy": AUDIT_POLICY_VERSION, "system": system, "language": language,
        "schema": _VERDICT_SCHEMA, "required": required, "excerpts": excerpts,
        "glossary": glossary, "judge_model": judge_model}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    expected = {item["index"] for item in required}
    cached = {}
    if isinstance(checkpoint, dict) and checkpoint.get("signature") == signature:
        try:
            rows = checkpoint.get("verdicts")
            indices = {row["index"] for row in rows}
            if not indices.issubset(expected):
                raise AsrAuditError("uncorrelated_judge_response")
            cached = _verdicts({"verdicts": rows}, "verdicts", indices)
        except (AsrAuditError, TypeError, KeyError, AttributeError):
            cached = {}
    if save_checkpoint is not None:
        save_checkpoint({"signature": signature, "verdicts": list(cached.values())})
    flags = []
    missing = [item for item in required if item["index"] not in cached]
    for offset in range(0, len(missing), JUDGE_BATCH):
        batch = missing[offset:offset + JUDGE_BATCH]
        answer = judge(system, _judge_user_prompt(batch, excerpts, glossary), _VERDICT_SCHEMA)
        batch_expected = {item["index"] for item in batch}
        valid, error, seen, duplicates = {}, None, set(), set()
        if not isinstance(answer, dict) or not isinstance(answer.get("verdicts"), list):
            raise AsrAuditError("invalid_judge_response")
        for row in answer["verdicts"]:
            try:
                index = row.get("index") if isinstance(row, dict) else None
                if type(index) is int and index in seen:
                    duplicates.add(index)
                    valid.pop(index, None)
                    raise AsrAuditError("uncorrelated_judge_response")
                if type(index) is not int or index not in batch_expected:
                    raise AsrAuditError("uncorrelated_judge_response")
                seen.add(index)
                valid.update(_verdicts({"verdicts": [row]}, "verdicts", {index}))
            except AsrAuditError as exc:
                error = exc
        for index in duplicates:
            valid.pop(index, None)
        cached.update(valid)
        # Часть строгого ответа уже оплачена: фиксируем её до остановки.
        if save_checkpoint is not None:
            save_checkpoint({"signature": signature, "verdicts": list(cached.values())})
        if error is not None:
            raise error
        if set(valid) != batch_expected:
            raise AsrAuditError("incomplete_judge_response")
    for item in required:
        verdict = cached[item["index"]]
        aligned = next((line for line in alignment.get("lines") or []
                        if line.get("index") == item["index"]), {})
        if aligned.get("windows") == []:
            # Нейросеть не может оправдать строку, для которой в проекте нет
            # клипа: соседнее похожее предложение не звучит вместо неё.
            verdict = {"status": "missing", "missing_words": [],
                       "note": "required line is not placed in the assembled chapter"}
        if verdict["status"] == "ok" or (item.get("omission_optional") and verdict["status"] == "missing"):
            continue
        anchor = _anchor_of(alignment, item["index"], stream=stream)
        flags.append({**item, "status": verdict["status"],
                      "missing_words": verdict["missing_words"], "note": verdict["note"],
                      "anchor": anchor,
                      "word_anchors": _word_anchors(item["text"], verdict["missing_words"], anchor, stream, language=language),
                      "confirmed": False, "confirm_note": ""})
    return flags


def _confirm_flags(*, flags: list[dict], source_path: str = "", judge,
                   confirm_transcribe, record_cost=None, source_paths=None, source_transcripts=None, language: str = "ru", before_call=None) -> list[dict]:
    from app.services.asr_align import normalize_words

    from app.services.asr_error_evidence import omission_only, primary_window

    confirmed = []
    for flag in flags:
        flag["confirmation_evidence"] = []
        windows = flag.get("source_windows")
        if windows is None:
            windows = [flag["anchor"]] if flag.get("anchor") else []
        if not windows:
            flag["confirm_note"] = "line is not placed in the assembled chapter"
            continue
        all_confirmed = True
        notes = []
        for number, anchor in enumerate(windows, 1):
            source_id = str(anchor.get("source_audio_file_id") or "")
            primary = primary_window((source_transcripts or {}).get(source_id) or {},
                                     anchor["start"], anchor["end"], language=language)
            if (flag.get("omission_optional") and source_transcripts is not None
                    and source_id in source_transcripts
                    and omission_only(flag["text"], primary["text"], language=language)):
                all_confirmed = False
                notes.append("optional dialogue tag is wholly or partly omitted without substitutions")
                break
            descriptor, window = tempfile.mkstemp(prefix="asr-audit-win-", suffix=".mp3")
            os.close(descriptor)
            billed = False
            try:
                path = (source_paths or {}).get(anchor.get("source_audio_file_id"), source_path)
                # Подтверждаем только звук, который вошёл в проект: соседний фикс
                # вне клипа не может оправдать обрезанный при сборке пропуск.
                _cut_window(path, anchor["start"], anchor["end"], window,
                            anchor if flag.get("source_windows") else None)
                if before_call:
                    before_call()
                billed = True
                fresh, cost = _transcription_result(confirm_transcribe(window))
                if record_cost:
                    record_cost(cost)
                billed = False
                transcript = str(fresh.get("text") or "").strip()
                spoken_words = normalize_words(transcript, language=language)
                if not spoken_words:
                    raise AsrAuditError("empty_confirmation_transcript")
                answer = judge(
                    _CONFIRM_SYSTEM + ("\nThe book is in English. Compare its English wording and contractions; return all notes in English." if language == "en" else ""),
                    f"Индекс строки: {flag['index']}\nСтрока сценария: {flag['text']}\n"
                    f"Ранее отмечено расхождение с текстом: {flag['status']}\n"
                    + ("Ремарку можно опустить целиком, но замены слов недопустимы.\n"
                       if flag.get("omission_optional") else "") +
                    f"Слова: {', '.join(flag['missing_words'])}\nСвежая расшифровка места: {transcript}",
                    _CONFIRM_SCHEMA,
                )
                verdict = _verdicts(answer, "results", {flag["index"]}, confirmation=True)[flag["index"]]
                suspect_words = normalize_words(" ".join(flag["missing_words"]) or flag["text"], language=language)
                words_present = bool(suspect_words) and not (set(suspect_words) - set(spoken_words))
                accepted = verdict["confirmed"] and not words_present
                notes.append(f"Подход {number}: " + ("the disputed words are present in the second transcript" if words_present else verdict["note"]))
                flag["confirmation_evidence"].append({
                    "source_audio_file_id": source_id, "start": anchor["start"], "end": anchor["end"],
                    "primary_text": primary["text"], "primary_words": primary["words"],
                    "secondary_text": transcript, "confirmed": accepted,
                })
                all_confirmed = all_confirmed and accepted
                if not accepted:
                    break
            except ScopeExcluded:
                raise
            except Exception as exc:
                if billed and record_cost:
                    record_cost(None)
                logger.warning("Подтверждение флага %s не вышло: %s", flag["index"], exc)
                notes.append(f"confirmation incomplete: {exc}"[:200])
                all_confirmed = False
                break
            finally:
                if os.path.exists(window):
                    os.remove(window)
        flag["confirmed"] = all_confirmed
        flag["confirm_note"] = "; ".join(notes)
        if all_confirmed:
            confirmed.append(flag)
    return confirmed


def run_asr_audit(db, chapter_id: str, *, transcribe=None, judge=None,
                  confirm_transcribe=None, expected_narrator_fingerprint: str = "",
                  language: str | None = None, notify_result=None, notify_narrator: bool = True, resume_audit_id: str = "") -> "object":
    """Снимок входа и результат фиксируются короткими транзакциями.

    Платные вызовы могут идти минуты: незакрытый flush на SQLite блокировал бы
    загрузки дикторов и heartbeat воркера всё это время.
    """
    if asr_gigaam.enabled() and judge is None:
        raise AsrAuditError("local_asr_cloud_audit_disabled")
    from app.models import AsrAudit, ScriptBook, ScriptChapter
    from app.services import audio_storage
    from app.services.asr_run import ALIGNMENT_VERSION, asr_language, chapter_language

    chapter_row = db.get(ScriptChapter, str(chapter_id or "").strip())
    if chapter_row is None:
        raise AsrAuditError("chapter_not_found")
    reason = exclusion_reason(db, chapter_row.id)
    if reason:
        audit = AsrAudit(chapter_id=chapter_row.id, status="skipped", error_message=reason,
                         lines_json=json.dumps({"stt_calls": 0}), stt_cost_rub=0)
        db.add(audit)
        db.commit()
        return audit
    language = asr_language(language) if language is not None else chapter_language(db, chapter_row.id)
    chapter = SimpleNamespace(id=str(chapter_row.id), book_id=str(chapter_row.book_id),
                              chapter_title=str(chapter_row.chapter_title or ""))
    try:
        snapshot = _narrator_snapshot(db, chapter.id)
        snapshot_error = None
    except Exception as exc:
        snapshot = None
        snapshot_error = exc
    resume = validated_resume(db, chapter.id, resume_audit_id, snapshot=snapshot) if resume_audit_id else None
    audit = AsrAudit(chapter_id=chapter.id, status="running", model=resume["model"] if resume else settings.asr_audit_model,
                     confirm_model=settings.asr_audit_confirm_model, judge_model=settings.llm_audit_model,
                     language=language)
    db.add(audit)
    if snapshot and (snapshot["language"] != language or (expected_narrator_fingerprint
            and snapshot["fingerprint"] != expected_narrator_fingerprint)):
        audit.status = "skipped"
        audit.error_message = "narrator_input_changed"
        db.commit()
        return audit
    take_row = latest_narrator_take(db, chapter_row)
    if take_row is None and not (snapshot or {}).get("sources"):
        audit.status = "skipped"
        audit.error_message = "no_narrator_take"
        db.commit()
        return audit
    if snapshot and snapshot["sources"]:
        chosen = max(snapshot["sources"].values(), key=lambda row: str(row["uploaded_at"] or ""))
        take = SimpleNamespace(**chosen)
    else:
        take = SimpleNamespace(**{key: getattr(take_row, key) for key in
            ("id", "uploaded_at", "stored_key", "location", "actor_name", "role")})
    audit.audio_file_id = str(take.id)
    model, confirm_model, judge_model = audit.model, audit.confirm_model, audit.judge_model
    book_row = db.get(ScriptBook, chapter.book_id)
    book = SimpleNamespace(title=str(getattr(book_row, "title", "") or ""), language=language)
    lines = {"required": [], "tags": [], "titles": []}
    flags, confirmed = [], []
    meta = {"audit_policy_version": AUDIT_POLICY_VERSION, "take_id": str(take.id), "take_uploaded_at": str(take.uploaded_at or ""),
            "classified_at": iso_utc(utcnow_naive()), "cost_complete": True,
            "cost_scope": "stt_only", "stt_calls": 0, "language": language,
            "normalizer_version": ALIGNMENT_VERSION}
    if resume:
        meta.update(resume_from=resume["parent_id"], reused_stt=True)
    costs = []

    def record_cost(cost):
        meta["stt_calls"] += 1
        if cost is None:
            meta["cost_complete"] = False
        else:
            costs.append(cost)

    def scope_guard():
        # После сетевого вызова прежний WAL-снимок больше не описывает сдачу главы.
        db.commit()
        require_eligible(db, chapter.id)
        db.commit()

    try:
        if snapshot_error:
            raise snapshot_error
        lines = snapshot["lines"]
        meta["narrator_input_fingerprint"] = snapshot["fingerprint"]
        meta["source_audio_file_ids"] = list(snapshot["sources"])
        meta["counts"] = {kind: len(items) for kind, items in lines.items()}
        meta["lines"] = lines
        audit.lines_json = json.dumps(meta, ensure_ascii=False)
        glossary = book_phrases(db, chapter.book_id)
        db.commit()
        selected = _audit_lines(snapshot)
        if not selected:
            raise AsrAuditError("no_required_lines")
        if not snapshot["clips"]:
            raise AsrAuditError("no_assembled_narrator_clips")
        required_indexes = {item["index"] for item in selected}
        required_sources = {clip["source_audio_file_id"] for clip in snapshot["clips"]
                            if clip["index"] in required_indexes}
        source_paths = {key: audio_storage.resolve_path(str(item["stored_key"] or ""),
                       location=str(item["location"] or "local")) for key, item in snapshot["sources"].items()
                       if key in required_sources}
        source_evidence = _preflight_sources(snapshot["sources"], source_paths)
        # Ошибки шлюза и таймауты не доказывают, что провайдер не списал деньги.
        transcribe_call = transcribe or (lambda path: _transcribe_retrying(
            lambda: (scope_guard(), _transcribe_fresh(path, model=model, phrases=glossary,
                                      **({"language": language} if language != "ru" else {})))[1], retry_errors={"asr_http_429"}))
        transcripts = dict(resume["transcripts"]) if resume else {}
        for source_id, source in ([] if resume else source_paths.items()):
            scope_guard()
            try:
                payload, cost = _transcription_result(transcribe_call(source))
            except ScopeExcluded:
                raise
            except Exception:
                record_cost(None)
                raise
            record_cost(cost)
            transcripts[source_id] = payload
            audit.transcript_json = json.dumps({"sources": transcripts}, ensure_ascii=False)
            audit.stt_cost_rub = sum(costs)
            audit.lines_json = json.dumps(meta, ensure_ascii=False)
            db.commit()
            from app.services.asr_align import word_stream
            if not word_stream(payload.get("segments") or [], language=language):
                raise AsrAuditError("audit_transcript_has_no_word_timestamps")
        heard, alignment = _assembled_transcript(snapshot, transcripts)
        audit.transcript_json = json.dumps(heard, ensure_ascii=False)
        db.commit()
        actual_judge = judge or (lambda system, user, schema: default_judge_ask(system, user, schema, model=judge_model))
        def judge_call(*args):
            scope_guard()
            return actual_judge(*args)
        def save_checkpoint(checkpoint):
            meta["judge_checkpoint"] = checkpoint
            audit.lines_json = json.dumps(meta, ensure_ascii=False)
            db.commit()

        flags = _judge_required(required=selected, alignment=alignment, heard=heard,
                                glossary=glossary, judge=judge_call, language=language, judge_model=judge_model,
                                checkpoint=resume.get("judge_checkpoint") if resume else None,
                                save_checkpoint=save_checkpoint)
        _attach_source_windows(flags, alignment)
        confirm_call = confirm_transcribe or (lambda path: _transcribe_retrying(
            lambda: (scope_guard(), _transcribe_fresh(path, model=confirm_model, phrases=glossary,
                                      **({"language": language} if language != "ru" else {})))[1], retry_errors={"asr_http_429"}))
        confirmed = _confirm_flags(flags=flags, source_paths=source_paths, judge=judge_call,
                                   confirm_transcribe=confirm_call, record_cost=record_cost,
                                   source_transcripts=transcripts, language=language, before_call=scope_guard)
        # Пока модели слушали, редактор мог заменить фикс или текст. Оплаченное
        # сохраняем, но старые выводы не должны обвинить уже исправившегося диктора.
        if _preflight_sources(snapshot["sources"], source_paths) != source_evidence:
            raise AsrAuditError("narrator_source_changed_after_payment")
        db.commit()
        # Физические байты проверены выше без writer. Метаданные читаются заново
        # под коротким writer: между сверкой и сохранением done редактор не успеет
        # заменить исходник и получить устаревшее обвинение рассказчика.
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        db.expire_all()
        current_fingerprint = narrator_input_fingerprint(db, chapter.id)
        require_eligible(db, chapter.id)
        audit.status = "done" if current_fingerprint == snapshot["fingerprint"] else "skipped"
        if audit.status == "skipped":
            audit.error_message = "narrator_input_changed_after_payment"
    except ScopeExcluded as exc:
        audit.status = "skipped"
        audit.error_message = exc.reason
    except Exception as exc:
        db.rollback()
        db.add(audit)
        audit.status = "failed"
        audit.error_message = str(exc)[:255]
        logger.warning("Аудит главы %s не завершён: %s", chapter.id, exc)
    completed = audit.status == "done"
    audit.stt_cost_rub = sum(costs)
    audit.lines_json = json.dumps(meta, ensure_ascii=False)
    audit.findings_json = json.dumps({"flags": flags, "confirmed": len(confirmed)}, ensure_ascii=False)
    db.commit()
    if completed:
        try:
            from app.services.chapter_delivery import mark_session_outdated
            # Чистый повтор тоже меняет проект: старые подтверждённые метки
            # должны исчезнуть, иначе архив продолжит обвинять уже оправданную строку.
            mark_session_outdated(db, chapter.id)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Не отмечена устаревшая сессия главы %s", chapter.id)
    # Снимок не открывает новую read-транзакцию до сетевой отправки.
    notice_audit = SimpleNamespace(status=audit.status, error_message=audit.error_message,
                                  stt_cost_rub=audit.stt_cost_rub, lines_json=audit.lines_json)
    db.commit()
    if exclusion_reason(db, chapter.id):
        db.commit()
        return audit
    source_names = {key: item.get("notice_filename", "") for key, item in (snapshot or {}).get("sources", {}).items()}
    try:
        _notify_owner(db, chapter=chapter, book=book, audit=notice_audit, lines=lines,
                      flags=flags, confirmed=confirmed, source_names=source_names, before_send=scope_guard, **({"notify_result": notify_result} if notify_result is not None else {}))
        db.commit()
    except ScopeExcluded:
        db.rollback()
        return audit
    except Exception:
        db.rollback()
        logger.exception("Не отправлен отчёт владельцу по главе %s", chapter.id)
    from app.services.asr_error_evidence import confirmed_error_items
    if confirmed and completed and notify_narrator:
        recipients = {}
        for flag in confirmed:
            source_ids = {item["source_audio_file_id"] for item in confirmed_error_items([flag], language=language)}
            for source_id in source_ids:
                person = snapshot["sources"][source_id]
                actor = str(person["actor_name"] or "")
                entry = recipients.setdefault(actor, {"take": SimpleNamespace(**person), "flags": [], "source_ids": set()})
                entry["source_ids"].add(source_id)
                if flag not in entry["flags"]:
                    entry["flags"].append(flag)
        for entry in recipients.values():
            try:
                scope_guard()
                entry["take"].role = "Рассказчик"
                _notify_narrator(db, chapter=chapter, book=book, take=entry["take"], confirmed=entry["flags"],
                                 allowed_source_ids=entry["source_ids"], source_names=source_names)
                db.commit()
            except ScopeExcluded:
                db.rollback()
                break
            except Exception:
                db.rollback()
                logger.exception("Не отправлен отчёт рассказчику по главе %s", chapter.id)
    return audit


def _audit_findings(audit) -> "tuple[list[dict], int]":
    try:
        payload = json.loads(audit.findings_json or "{}") or {}
    except ValueError:
        return [], 0
    return list(payload.get("flags") or []), int(payload.get("confirmed") or 0)


def _chapter_link(book_id: str, chapter_id: str) -> str:
    from urllib.parse import quote

    base = (settings.app_base_url or "").strip().rstrip("/")
    if not base:
        return ""
    return f"{base}/app/recording?book_id={quote(str(book_id))}&chapter_id={quote(str(chapter_id))}"


def _notify_owner(db, *, chapter, book, audit, lines: dict, flags: list[dict],
                  confirmed: list[dict], notify_result=None, source_names=None, before_send=None) -> None:
    """Чистый результат закрывает проверку; сданная глава новых писем не получает."""
    from app.services.telegram import send_telegram_message

    header = f"🔍 Strict narrator check: {getattr(book, 'title', '') or ''} · {chapter.chapter_title}".strip(" ·")
    try:
        meta = json.loads(audit.lines_json or "{}")
    except (TypeError, ValueError):
        meta = {}
    price = f"{audit.stt_cost_rub:.2f} ₽" if meta.get("cost_complete", True) else "unconfirmed"
    from app.services.asr_error_evidence import confirmed_error_items
    from app.services.asr_notice import audit_findings_messages

    language = getattr(book, "language", "ru")
    items = (confirmed_error_items(confirmed, source_names=source_names, language=language)
             if audit.status == "done" else [])
    other = sum(1 for flag in confirmed if not confirmed_error_items([flag], language=language))
    counts = (f"Lines checked: {len(lines['required'])} · confirmed spoken errors: {len(items)} "
              f"· other confirmed differences: {other} · STT cost {price} (excluding LLM)")
    if audit.status == "failed":
        counts = f"Check incomplete: {audit.error_message} · STT cost {price} (excluding LLM)"
    elif audit.status == "skipped":
        counts = f"Stale result: narrator inputs changed during the check · STT cost {price} (excluding LLM)"
    messages = audit_findings_messages(role="Narrator", chapter=chapter.chapter_title,
                                      book_title=getattr(book, "title", ""), items=items,
                                      link=_chapter_link(str(chapter.book_id), str(chapter.id)),
                                      summary=header + "\n" + counts)
    for message in messages:
        if before_send:
            before_send()
        sent = (send_telegram_message(db, message) if notify_result is None else notify_result(message))
        if sent is False or sent == 0:
            break


def _notify_narrator(db, *, chapter, book, take, confirmed: list[dict],
                     allowed_source_ids=None, source_names=None) -> dict | None:
    """Письмо рассказчику только о доказанных произнесённых заменах.

    Неподтверждённый флаг — это пока обвинение без второго свидетеля; диктору о нём
    не пишут, смотрит владелец. Письмо своё (`audit_findings_notice`), а не боевое
    «не нашлось реплик»: та — про целые реплики, эта — про дословность чтения.
    """
    from app.services import asr_notice
    from app.services.asr_error_evidence import confirmed_error_items

    items = confirmed_error_items(confirmed, source_names=source_names,
                                  allowed_source_ids=allowed_source_ids,
                                  language=getattr(book, "language", "ru"))
    return asr_notice.notify_audit_findings(
        db,
        actor_name=str(take.actor_name or ""),
        role=str(take.role or ""),
        chapter=str(chapter.chapter_title or ""),
        book_title=str(getattr(book, "title", "") or ""),
        book_id=str(chapter.book_id),
        items=items,
    )


def latest_audits(db, chapter_ids: list[str], *, identities_by_book=None, chapters_by_id=None) -> "dict[str, dict]":
    """Последний прогон аудита на каждую главу — для бейджа на экране `/asr`."""
    from app.models import AsrAudit, BackgroundRun

    ids = [str(cid) for cid in (chapter_ids or []) if str(cid or "").strip()]
    if not ids:
        return {}
    rows = (
        db.query(AsrAudit)
        .filter(AsrAudit.chapter_id.in_(ids))
        .order_by(AsrAudit.created_at.asc())
        .all()
    )
    latest: dict[str, object] = {}
    for row in rows:
        latest[str(row.chapter_id)] = row
    check_ids = []
    for cid, row in latest.items():
        if row.status != "done":
            continue
        try:
            metadata = json.loads(row.lines_json or "{}")
            if isinstance(metadata, dict) and metadata.get("narrator_input_fingerprint"):
                check_ids.append(cid)
        except (TypeError, ValueError):
            pass
    try:
        fingerprints = _narrator_fingerprints(
            db, check_ids, identities_by_book=identities_by_book, chapters_by_id=chapters_by_id)
    except Exception:
        logger.debug("Не удалось загрузить входы аудитов", exc_info=True)
        fingerprints = {}
    out: dict[str, dict] = {}
    for cid, row in latest.items():
        flags, confirmed = _audit_findings(row)
        try:
            metadata = json.loads(row.lines_json or "{}")
            cost_complete = metadata.get("cost_complete", True)
        except (ValueError, AttributeError):
            metadata = {}
            cost_complete = False
        audit_status = str(row.status or "")
        if audit_status == "done":
            try:
                saved = str(metadata.get("narrator_input_fingerprint") or "")
                if (metadata.get("audit_policy_version") != AUDIT_POLICY_VERSION
                        or not saved or saved != fingerprints.get(cid)):
                    audit_status = "stale"
            except Exception:
                # Нельзя выдавать прошлые находки за текущие, если сравнение входа
                # не удалось: редактор мог изменить сценарий или исходный дубль.
                logger.debug("Не удалось проверить актуальность аудита главы %s", cid, exc_info=True)
                audit_status = "stale"
        out[cid] = {
            "status": audit_status,
            "audit_id": str(row.id),
            "resume_available": False,
            "flags": len(flags),
            "confirmed": confirmed,
            "model": str(row.model or ""),
            "stt_cost_rub": round(float(row.stt_cost_rub or 0.0), 2) if cost_complete else None,
            "updated_at": iso_utc(row.updated_at) or "",
            "error_message": str(row.error_message or ""),
        }
        if audit_status == "failed":
            try:
                validated_resume(db, cid, str(row.id))
                out[cid]["resume_available"] = True
            except Exception:
                pass
    runs = db.query(BackgroundRun).filter(BackgroundRun.job_kind == "asr_audit",
        BackgroundRun.entity_id.in_(ids)).order_by(BackgroundRun.created_at.asc()).all()
    latest_runs = {str(run.entity_id): run for run in runs}
    for cid, run in latest_runs.items():
        previous = latest.get(cid)
        if previous is not None and previous.created_at >= run.created_at and run.status not in {"queued", "running"}:
            continue
        error = str(run.error_message or "")
        status = "unknown" if error.startswith("queue_outcome_unknown") else str(run.status)
        if status == "done":
            status = "unknown"
            error = "The check result was not saved; owner review is required"
        out[cid] = {"status": status, "audit_id": "", "resume_available": False, "flags": 0, "confirmed": 0, "model": "",
                    "stt_cost_rub": None, "updated_at": iso_utc(run.updated_at) or "",
                    "error_message": error}
    return out


def needs_run(db, chapter_id: str) -> bool:
    from app.models import AsrAudit

    last = db.query(AsrAudit).filter(AsrAudit.chapter_id == str(chapter_id)).order_by(AsrAudit.created_at.desc()).first()
    if last is None or last.status == "failed":
        return True
    try:
        meta = json.loads(last.lines_json or "{}")
        return (meta.get("audit_policy_version") != AUDIT_POLICY_VERSION
                or meta.get("narrator_input_fingerprint") != narrator_input_fingerprint(db, chapter_id))
    except (ValueError, AsrAuditError):
        return True


def enqueue_asr_audit_if_due(db, chapter_id: str) -> str | None:
    """Платный прогон допускается только по зафиксированной полной сборке."""
    return enqueue_asr_audit(chapter_id)


def enqueue_asr_audit(chapter_id: str, *, force: bool = False, initiator_id: str = "", resume_audit_id: str = "") -> str | None:
    from app.services.asr_audit_lifecycle import enqueue_audit

    return enqueue_audit(chapter_id, force=force, **({"initiator_id": initiator_id} if initiator_id else {}),
                         **({"resume_audit_id": resume_audit_id} if resume_audit_id else {}))
