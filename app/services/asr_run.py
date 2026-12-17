"""Распознать дубль и сверить его со сценарием.

Три шага, каждый из которых умеет проверяться отдельно: что диктор должен был сказать,
что он сказал на самом деле, и что из этого совпало. Здесь они сходятся.

Реплика в v2 — не строка текста, а отрезок внутри абзаца: `text[span_start:span_end]`.
Один абзац несёт и слова рассказчика, и реплику героя, поэтому «реплики роли» — это
выборка отрезков, а не выборка абзацев. Порядок не украшение: на нём стоит всё
выравнивание.
"""
from __future__ import annotations

from app.services import asr_gigaam

import json
import logging
import time

from app.services.asr_azure import transcribe_file_azure
from app.services.asr_transcribe import OPENAI_BASE_URL, compress_for_asr, transcribe_file
from app.services.author_profile import normalize_name
from app.services.shared_runtime import is_narrator_name
from app.services.speech_parts import speech_and_narration
from app.v2.reader import effective_attributions
from app.v2.store import load_chapter_segments

logger = logging.getLogger(__name__)
ALIGNMENT_VERSION = "language-profiles-v2"


def asr_language(value: str | None) -> str:
    language = str(value or "ru").strip().lower()
    if language not in {"ru", "en"}:
        raise AsrRunError("unsupported_book_language")
    return language


def chapter_language(db, chapter_id: str) -> str:
    from app.models import ScriptBook, ScriptChapter

    chapter = db.get(ScriptChapter, str(chapter_id or ""))
    book = db.get(ScriptBook, chapter.book_id) if chapter is not None else None
    return asr_language(getattr(book, "language", "ru"))


def chapter_replicas(db, chapter_id: str) -> list[dict]:
    """Все реплики главы в порядке текста — то есть в порядке звучания.

    `expected_lines` отвечает на вопрос диктора «что мне читать»; этот — на вопрос
    монтажёра «что за чем идёт». Без него сессию не собрать черновиком: каждый актёр
    писал отдельно и начинал с нуля, и только сценарий знает, чья очередь.

    `role_index` — номер реплики внутри своей роли. Выравнивание считает реплики
    именно так, и это единственное, чем связать место в главе с местом в файле.
    """
    segments = load_chapter_segments(db, chapter_id=str(chapter_id or "").strip())
    if not segments:
        return []
    rows_by_segment = effective_attributions(db, [segment.id for segment in segments])
    from app.services.chapter_titles import recording_rows
    rows_by_segment = recording_rows(db, segments, rows_by_segment)

    from app.services.role_identity import chapter_roles
    return _replicas_from_segments(segments, rows_by_segment, identities=chapter_roles(db, chapter_id))


def _replicas_from_segments(segments, rows_by_segment, *, identities=None) -> list[dict]:
    """Общий порядок реплик для одиночной главы и пакетной проверки аудитов."""

    out: list[dict] = []
    seen: dict[str, int] = {}
    for segment in segments:
        for row in rows_by_segment.get(segment.id, []):
            speaker = identities.name(getattr(row, "role_ref", ""), row.speaker) if identities else str(row.speaker or "").strip()
            text = str(segment.text or "")[int(row.span_start or 0):int(row.span_end or 0)].strip()
            if not speaker or not text:
                continue
            key = normalize_name(speaker)
            out.append({
                "order": len(out),
                "role": speaker,
                **({"role_ref": identities.ref(speaker), "role_kind": identities.kind(speaker)} if identities and identities.typed else {}),
                "role_index": seen.get(key, 0),
                "text": text,
                "segment_id": str(segment.id),
                "span_start": int(row.span_start or 0),
                "span_end": int(row.span_end or 0),
            })
            seen[key] = seen.get(key, 0) + 1
    return out


def _role_pieces(db, chapter_id: str, role: str) -> "tuple[bool, list[str]]":
    """Куски роли в этой главе, в порядке сценария, вместе с признаком рассказчика.

    Общий обход для `expected_lines` и `narration_only_lines`: обе функции смотрят
    на одни и те же куски, различаясь только тем, что делают с разбором каждого.
    """
    narrator, pieces = _role_pieces_in_segments(db, chapter_id, role)
    return narrator, [text for text, _ in pieces]


def _role_pieces_in_segments(db, chapter_id: str, role: str) -> "tuple[bool, list[tuple[str, str]]]":
    """То же, что `_role_pieces`, но каждый кусок — с id своего абзаца (сегмента).

    Реплика — абзац, а сверка идёт по кускам: слова автора режут реплику на два-три
    куска. Кто показывает диктору «сколько реплик», должен сложить куски обратно в
    абзацы (`expected_line_segments`), иначе его числа разойдутся с Читалкой.
    """
    from app.services.role_identity import chapter_roles
    identities = chapter_roles(db, chapter_id)
    wanted = normalize_name(str(role or "").strip())
    if not wanted:
        return False, []
    from app.services.chapter_titles import TITLE_ROLE
    narrator = identities.is_narrator(role) or role == TITLE_ROLE
    segments = load_chapter_segments(db, chapter_id=str(chapter_id or "").strip())
    if not segments:
        return narrator, []
    rows_by_segment = effective_attributions(db, [segment.id for segment in segments])
    from app.services.chapter_titles import recording_rows
    rows_by_segment = recording_rows(db, segments, rows_by_segment)

    pieces: list[tuple[str, str]] = []
    for segment in segments:
        for row in rows_by_segment.get(segment.id, []):
            speaker = identities.name(getattr(row, "role_ref", ""), row.speaker) if identities else str(row.speaker or "").strip()
            same = identities.same(speaker, role, left_ref=getattr(row, "role_ref", "")) if identities.typed else (is_narrator_name(speaker) if narrator else normalize_name(speaker) == wanted)
            if not same:
                continue
            text = str(segment.text or "")[int(row.span_start or 0):int(row.span_end or 0)].strip()
            if text:
                pieces.append((text, str(segment.id)))
    return narrator, pieces


def expected_line_segments(db, chapter_id: str, role: str, *, language: str | None = None) -> list[str]:
    """Абзац (id сегмента) каждой строки `expected_lines` — тем же отбором, в том же порядке.

    По нему куски сверки складываются в реплики-абзацы: абзац найден, только если
    найдены все его куски (сторож — `tests/test_v2_line_count_is_paragraphs.py`).
    """
    narrator, pieces = _role_pieces_in_segments(db, chapter_id, role)
    if narrator:
        return [segment_id for _, segment_id in pieces]
    language = asr_language(language) if language is not None else chapter_language(db, chapter_id)
    return [segment_id for text, segment_id in pieces if speech_and_narration(text, language=language)[0]]


def expected_lines(db, chapter_id: str, role: str, *, language: str | None = None) -> list[str]:
    """Речь роли в этой главе, по одной строке на кусок, в порядке сценария.

    От актёра ожидается только речь: авторские слова внутри куска читает рассказчик,
    а кусок без речи вовсе — ошибка разметки, и его место в отчёте владельцу (см.
    `narration_only_lines`), а не в письме диктору о пропусках.

    Рассказчику разбор не применяется: авторские слова и есть его работа, поэтому
    в список идёт кусок целиком.
    """
    narrator, pieces = _role_pieces(db, chapter_id, role)
    if narrator:
        return pieces
    language = asr_language(language) if language is not None else chapter_language(db, chapter_id)
    lines: list[str] = []
    for text in pieces:
        speech, _ = speech_and_narration(text, language=language)
        if speech:
            lines.append(speech)
    return lines


def narration_only_lines(db, chapter_id: str, role: str, *, language: str | None = None) -> list[str]:
    """Куски роли, в которых нет ни слова прямой речи.

    Это не пропуск диктора, а сигнал о разметке: повествование приписано
    персонажу. Показывается владельцу, чинится в сценарии.

    Для рассказчика всегда пуст: авторские слова — его работа, и здесь нечему
    быть сигналом.
    """
    narrator, pieces = _role_pieces(db, chapter_id, role)
    if narrator:
        return []
    language = asr_language(language) if language is not None else chapter_language(db, chapter_id)
    lines: list[str] = []
    for text in pieces:
        speech, _ = speech_and_narration(text, language=language)
        if not speech:
            lines.append(text)
    return lines


#: Ответы «сервис занят»: такой запрос не исполнен, и спросить ещё раз — бесплатно.
#: Таймаута здесь нет нарочно: ответ мог не дойти, а распознавание — пройти и списаться.
RETRY_ERRORS = frozenset({"asr_http_429", "asr_http_502", "asr_http_503", "asr_http_504"})
#: паузы перед второй и третьей попыткой, секунды
RETRY_DELAYS = (30, 120)
#: подменяется в тестах — ждать по-настоящему им незачем
_sleep = time.sleep


def _transcribe_retrying(call, *, retry_errors=None):
    """Вызвать распознавание, переждав «сервис занят». До 23.10 одного 503 хватало, чтобы
    дубль навсегда остался «failed»: сессия клала его целым куском в начало главы."""
    for delay in (*RETRY_DELAYS, None):
        try:
            return call()
        except Exception as exc:  # noqa: BLE001 — решаем по коду, остальное летит дальше
            if delay is None or str(exc) not in (RETRY_ERRORS if retry_errors is None else retry_errors):
                raise
            logger.warning("Распознавание ответило %s — повтор через %s с", exc, delay)
            _sleep(delay)
    raise AssertionError("unreachable")


class AsrRunError(RuntimeError):
    """Распознавать нечего или не за чем. Текст — код для лога, не фраза для человека."""


def find_chapter_for_take(db, audio) -> "ScriptChapter | None":
    """Глава, к которой диктор привязал этот дубль.

    Новые typed-дубли привязаны к книге по ID. Старые сохраняют поиск через
    название главы и код книги, выведенный из её заголовка.
    """
    from app.models import ScriptBook, ScriptChapter
    from app.services.audio_naming import book_token
    from app.services.audio_uploads import derive_book_code

    label = str(getattr(audio, "chapter", "") or "").strip()
    owner = str(getattr(audio, "role_book_id", "") or "")
    if owner:
        matches = db.query(ScriptChapter).filter(
            ScriptChapter.book_id == owner, ScriptChapter.chapter_title == label).all()
        if len(matches) != 1:
            from app.services.role_identity import RoleIdentityError
            raise RoleIdentityError("ambiguous_chapter_label")
        return matches[0]
    wanted = book_token(str(getattr(audio, "book_code", "") or ""))
    if not label or not wanted:
        return None
    candidates = [book for book in db.query(ScriptBook).all()
                  if book_token(derive_book_code(str(book.title or ""))) == wanted]
    if not candidates:
        return None
    from app.services.role_identity import RoleIdentityError, book_roles
    if len(candidates) != 1:
        raise RoleIdentityError("ambiguous_book_code")
    book = candidates[0]
    if not book_roles(db, book.id).owns_audio(audio):
        raise RoleIdentityError("audio_book_scope_mismatch")
    chapters = db.query(ScriptChapter).filter(
        ScriptChapter.book_id == book.id, ScriptChapter.chapter_title == label).all()
    if len(chapters) > 1:
        raise RoleIdentityError("ambiguous_chapter_label")
    return chapters[0] if chapters else None


def book_phrases(db, book_id: str) -> list[str]:
    """Имена и прозвища персонажей книги — подсказка распознаванию, каких слов ждать.

    «Бимькмолепус», «Бдеукс», «Полумрак» не встречаются нигде, кроме этой книги, и
    услышать их без подсказки почти нельзя. А неуслышанное имя — это не косметика:
    выравнивание объявит реплику пропущенной, и диктора зря отправят её перезаписывать.
    """
    from app.models import Character
    from app.v2.cast_ops import split_aliases

    out: list[str] = []
    for name, aliases in db.query(Character.name, Character.aliases).filter(Character.book_id == str(book_id or "")).all():
        for item in [str(name or ""), *split_aliases(aliases)]:
            text = " ".join(str(item or "").split())
            if text and text not in out:
                out.append(text)
    return out


def _transcribe_with_service(path: str, *, phrases: list[str] | None = None,
                             provider: str | None = None, model: str | None = None,
                             language: str | None = None) -> dict:
    """Настоящий путь: сжать и отправить тому, кто выбран в настройках.

    Сжатие нужно обоим: у whisper это условие приёма (25 МБ), у Azure — экономия
    времени на отправке. Модели всё равно слушают шестнадцать килогерц.
    """
    import os
    import tempfile

    from app.config import settings
    from app.services.provider_keys import provider_key

    language = asr_language(language) if language is not None else asr_language(settings.asr_language)

    # Модель и ключ — до сжатия: без ключа сжимать нечего, а ошибка должна сказать, куда идти.
    if provider is None or model is None:
        from app.services.step_models import step_model

        provider, model = step_model("asr")
    provider, model = asr_gigaam.select(provider, model)
    if provider == asr_gigaam.PROVIDER:
        if language != "ru":
            raise AsrRunError("gigaam_language_unsupported")
        return asr_gigaam.transcribe(path)
    asr_model = model
    provider = str(provider or "").strip().lower()
    from app.services.step_models import PROVIDER_LABELS

    if not provider_key(provider if provider in ("azure", "routerai") else "openai"):
        raise AsrRunError(f"Recording checks require a {PROVIDER_LABELS.get(provider, provider)} API key; "
                          "add it under Settings → AI services.")
    compressed = os.path.join(tempfile.gettempdir(), f"asr-{os.path.basename(path)}.mp3")
    try:
        compress_for_asr(path, compressed)
        if provider == "azure":
            return transcribe_file_azure(
                compressed,
                key=provider_key("azure"),
                endpoint=settings.azure_speech_endpoint,
                locale=(settings.azure_speech_locale if str(settings.azure_speech_locale).lower().startswith(language + "-")
                        else {"ru": "ru-RU", "en": "en-US"}[language]),
                phrases=phrases or [],
            )
        # RouterAI совместим с OpenAI по формату — отличаются адрес, ключ и имена моделей
        routerai = provider == "routerai"
        return transcribe_file(
            compressed,
            api_key=provider_key("routerai") if routerai else provider_key("openai"),
            base_url=settings.routerai_base_url if routerai else OPENAI_BASE_URL,
            model=asr_model,
            language=language,
            # подсказка одной строкой: у OpenAI-формата список фраз называется `prompt`
            prompt=settings.asr_prompt or ", ".join((phrases or [])[:80]),
        )
    finally:
        if os.path.exists(compressed):
            os.remove(compressed)


def notify_take_missing(db, job) -> dict | None:
    """Письмо диктору о пропусках одной джобы — по её сверке в эту минуту.

    Отдельно от распознавания, чтобы прогон главы мог сначала поискать реплики у соседних
    ролей того же актёра (`asr_borrow`) и только потом писать: иначе диктору ушло бы письмо
    о реплике, которая лежит в его же соседнем файле.
    """
    from app.models import AudioFile, ScriptBook, ScriptChapter
    from app.services import asr_notice

    alignment = json.loads(job.alignment_json or "{}")
    if not alignment.get("missing"):
        return None
    audio = db.get(AudioFile, str(job.audio_file_id))
    chapter = db.get(ScriptChapter, str(job.chapter_id))
    if audio is None or chapter is None:
        return None
    book = db.get(ScriptBook, chapter.book_id)
    from app.services.role_identity import chapter_roles
    return asr_notice.notify_missing_lines(
        db,
        actor_name=str(audio.actor_name or ""),
        role=str(audio.role or ""),
        chapter=str(chapter.chapter_title or ""),
        book_title=str(getattr(book, "title", "") or ""),
        book_id=str(chapter.book_id),
        lines=alignment["lines"],
        language=asr_language(getattr(job, "language", None) or getattr(book, "language", "ru")),
        narrator=chapter_roles(db, chapter.id).is_narrator(str(audio.role or ""), getattr(audio, "role_ref", "")),
    )


def run_asr_for_take(db, audio_file_id: str, *, transcribe=None, notify: bool = True,
                     language: str | None = None) -> "AsrJob":
    """Распознать дубль, сверить со сценарием и записать, что вышло.

    Неудача — тоже результат: она ложится в ту же строку со своей причиной. Молча
    потерянное задание выглядит как «ещё не считали» и ждёт вечно.

    `notify=False` — для прогонов по нашей инициативе (перераспознать архив, когда
    поменялись правила). Диктору о пропусках в таком прогоне не пишут: он прислал этот
    дубль недели назад и письмо получил тогда же, а второе сказало бы ему неправду о
    его работе и отправило перезаписывать уже сданное. Умолчание — сообщать: обычный
    приём дубля обязан успеть предупредить, пока диктор ещё у микрофона.
    """
    from app.models import AsrJob, AudioFile
    from app.config import settings
    from app.services import audio_storage
    from app.services.asr_align import align_transcript
    from app.time_utils import utcnow_naive

    audio = db.get(AudioFile, str(audio_file_id or "").strip())
    if audio is None:
        raise AsrRunError("audio_not_found")
    if str(audio.kind or "take") != "take":
        # У пробы нет главы, с которой её сверять: она заявка на роль, а не запись.
        raise AsrRunError("not_a_take")
    chapter = find_chapter_for_take(db, audio)
    if chapter is None:
        raise AsrRunError("chapter_not_found")
    language = asr_language(language) if language is not None else chapter_language(db, chapter.id)

    from app.services.role_identity import chapter_roles
    role_identities = chapter_roles(db, chapter.id)
    if not role_identities.owns_audio(audio):
        from app.services.role_identity import RoleIdentityError
        raise RoleIdentityError("audio_book_scope_mismatch")
    if role_identities.typed:
        if not role_identities.known_ref(str(audio.role_ref or "")):
            from app.services.role_identity import RoleIdentityError
            raise RoleIdentityError("unknown_role_identity")
        # До платного STT: запись с неоднозначной подписью сначала разбирает редактор.
        role_identities.ref(role_identities.name(getattr(audio, "role_ref", ""), audio.role))
    job = (
        db.query(AsrJob).filter(AsrJob.audio_file_id == audio.id).one_or_none()
        or AsrJob(audio_file_id=audio.id)
    )
    if job.chapter_id and str(job.chapter_id) != str(chapter.id):
        raise AsrRunError("cached_asr_scope_mismatch")
    if str(job.heard_json or "").strip():
        # Неудачный платный повтор не меняет язык прежнего оплаченного текста:
        # бесплатная сверка должна суметь прочитать сохранённый транскрипт и после него.
        previous = json.loads(job.alignment_json or "{}")
        if isinstance(previous, dict):
            previous.setdefault("language", asr_language(job.language))
            job.alignment_json = json.dumps(previous, ensure_ascii=False)
    job.chapter_id = str(chapter.id)
    job.language = language
    from app.services.step_models import step_model

    job.provider, job.model = asr_gigaam.select(*step_model("asr"))  # что на самом деле распознаёт этот дубль
    from app.services.role_identity import chapter_roles
    identities = chapter_roles(db, chapter.id)
    job.role_ref = str(getattr(audio, "role_ref", "") or "")
    job.expected_role = identities.name(job.role_ref, audio.role)
    job.expected_chapter_index = int(chapter.chapter_index or 0)
    job.status = "running"
    job.error_message = ""
    job.updated_at = utcnow_naive()
    db.add(job)
    # commit, а не flush: распознавание — минуты сети, и всё это время открытая транзакция
    # держала бы запись SQLite — и сайту, и журналу трат, который пишет своей сессией.
    db.commit()

    try:
        location = str(audio.location or "local")
        if location == "nas":
            # Старая запись на NAS: воркер не знает, жив ли он, — спрашиваем разово и
            # с таймаутом. Иначе мёртвое монтирование держит очередь распознавания.
            from app.services import nas_health

            if not nas_health.reachable_now():
                raise AsrRunError("storage_unavailable: the recording is on NAS, which is unavailable")
        source = audio_storage.resolve_path(str(audio.stored_key or ""), location=location)
        phrases = None if transcribe else book_phrases(db, str(chapter.book_id))
        heard = _transcribe_retrying(
            (lambda: transcribe(source)) if transcribe
            else (lambda: _transcribe_with_service(
                source, phrases=phrases, provider=job.provider, model=job.model,
                language=language,
            ))
        )
        if not transcribe and job.provider != asr_gigaam.PROVIDER:
            from app.services import spend

            # распознавание оплачивается по длине записи
            spend.record_call(job.provider, job.model, unit="seconds", input_units=int(audio.duration_seconds or 0),
                              step="asr", book_id=str(chapter.book_id), chapter_id=str(chapter.id))
    except Exception as exc:  # noqa: BLE001 — причина уходит в строку задания, а не в небо
        job.status = "failed"
        job.error_message = str(exc)[:255]
        job.coverage = 0.0
        db.flush()
        return job

    expected = expected_lines(db, chapter.id, job.expected_role, language=language)
    from app.services.chapter_titles import TITLE_ROLE
    if job.expected_role == TITLE_ROLE:
        from app.services.chapter_title_intake import alignment as title_alignment
        alignment = title_alignment(db, job.chapter_id, heard, language=language, duration=audio.duration_seconds)
    else:
        alignment = align_transcript(expected, heard.get("segments") or [], language=language)
    from app.services.asr_acceptance import apply_approval
    alignment = apply_approval(db, audio, chapter.id, str(audio.role or ""), expected, alignment, heard)
    alignment.update(language=language, normalizer_version=ALIGNMENT_VERSION)
    job.status = "done"
    job.transcript_text = str(heard.get("text") or "")
    # Услышанное целиком, а не только его расшифровка текстом: сверку пересчитывают из
    # сегментов со словными таймингами, и без них переиграть её нечем (см. `heard_json`
    # в `app/models.py`).
    job.heard_json = json.dumps(heard, ensure_ascii=False)
    store_alignment(job, alignment)
    db.flush()
    if notify:
        # Диктору сообщают сразу: перезаписывать надо, пока он ещё у микрофона.
        notify_take_missing(db, job)
    return job


def store_alignment(job, alignment: dict) -> None:
    """Положить итог сверки в джобу — одним местом для прогона и для пересчёта.

    Вынесено затем, чтобы пересчёт из сохранённого (`app/services/asr_replay.py`) не
    считал покрытие и сходство по своей копии формул: разъехавшись, две копии дали бы
    джобы, у которых `coverage` значит разное в зависимости от того, кто его записал.
    """
    lines = alignment.get("lines") or []
    job.alignment_json = json.dumps(alignment, ensure_ascii=False)
    job.coverage = float(alignment["coverage"])
    job.similarity = float(sum(line["score"] for line in lines) / len(lines)) if lines else 0.0


def takes_fingerprint(take_ids) -> str:
    """Отпечаток состава по готовому списку идентификаторов дублей.

    Идентификаторы, а не суммы файлов: сверка смотрит на состав главы, а
    целостность самих файлов стережёт отдельная проверка контрольных сумм.
    Значит перезапись файла под тем же идентификатором нового отчёта не вызовет
    — и это осознанно.

    Отдельная функция, а не тело `chapter_take_fingerprint`, потому что у отчёта
    и у вопроса «каков состав главы сейчас» источники списка разные: прогону
    нужен отпечаток ровно того состава, который он разобрал.
    """
    from hashlib import sha1

    ids = sorted({str(item or "").strip() for item in (take_ids or []) if str(item or "").strip()})
    if not ids:
        return ""
    return sha1("\n".join(ids).encode("utf-8")).hexdigest()


def chapter_take_fingerprint(db, chapter_id: str) -> str:
    """Отпечаток состава дублей главы — того, что лежит в базе сейчас."""
    from app.models import AudioFile, ScriptChapter
    from app.services.audio_uploads import TAKE

    chapter = db.get(ScriptChapter, str(chapter_id or "").strip())
    if chapter is None:
        return ""
    label = str(chapter.chapter_title or "").strip()
    from app.services.role_identity import chapter_roles
    identities = chapter_roles(db, chapter.id)
    from app.services.narrator_recording import chapter_takes
    return takes_fingerprint(item.id for item in chapter_takes(db, chapter))


def run_asr_for_chapter(db, chapter_id: str, *, transcribe=None, force: bool = False,
                        language: str | None = None, notify_result=None) -> dict:
    """Распознать дубли главы. Один упавший файл не отменяет остальные.

    Распознавание платное и невоспроизводимое (см. память `project_asr_heard_replay`):
    дубль, у которого уже есть готовая джоба с сохранённым `heard_json`, не отправляется
    в него заново, а пересчитывается бесплатно из уже услышанного (`asr_replay.realign_job`).
    Иначе фикс в одну реплику заново оплачивал бы распознавание всего хора уже сданной
    главы. Платит только тот, кого ещё не слышали, — новый или присланный впервые файл.

    `force=True` — кнопка «Распознать» в редакторе: владелец сознательно платит за то,
    чтобы все дубли главы услышали заново, и пересчёт из старого услышанного его не заменяет.
    В итоге `done` — распознано в этом прогоне, `realigned` — пересчитано бесплатно.
    """
    from app.models import AsrJob, AudioFile, ScriptChapter
    from app.services.asr_replay import realign_job
    from app.services.audio_uploads import TAKE

    chapter = db.get(ScriptChapter, str(chapter_id or "").strip())
    if chapter is None:
        raise AsrRunError("chapter_not_found")
    language = asr_language(language) if language is not None else chapter_language(db, chapter.id)
    label = str(chapter.chapter_title or "").strip()
    takes = (
        db.query(AudioFile)
        .filter(AudioFile.kind == TAKE, AudioFile.chapter == label)
        .order_by(AudioFile.uploaded_at.asc())
        .all()
    )
    from app.services.role_identity import chapter_roles
    identities = chapter_roles(db, chapter.id)
    from app.services.narrator_recording import eligible_takes
    takes = eligible_takes(db, chapter, [take for take in takes if identities.owns_audio(take)])
    if identities.typed:
        # Проверяем весь набор до первой платной операции.
        for take in takes:
            if not identities.known_ref(str(take.role_ref or "")):
                from app.services.role_identity import RoleIdentityError
                raise RoleIdentityError("unknown_role_identity")
            identities.ref(identities.name(take.role_ref, take.role))
    # Уже распознанные дубли главы — с готовой джобой и непустым `heard_json`.
    recognised_jobs: dict[str, AsrJob] = {}
    if takes and not force:
        recognised_jobs = {
            str(job.audio_file_id): job
            for job in db.query(AsrJob).filter(
                AsrJob.audio_file_id.in_([take.id for take in takes]), AsrJob.status.in_(["done", "failed"]),
            ).all()
            if str(job.heard_json or "").strip()
        }
    done, realigned, failed = 0, 0, 0
    # Дубли, упавшие до того, как появилась строка `AsrJob`: по базе они
    # неотличимы от нераспознанных вовсе, и отчёт, который читает только
    # `AsrJob`, промолчал бы о них. Причину прогон знает здесь — и только здесь.
    lost_takes: list[dict] = []
    # Только джобы, распознанные ИМЕННО в этом прогоне: письма о пропусках идут по ним
    # ниже, а пересчитанным заново старым джобам письмо уже ушло, когда их приняли
    # впервые — второе сказало бы диктору неправду о его работе (см. `asr_replay.py`).
    done_jobs: list = []
    for take in takes:
        recognised = recognised_jobs.get(str(take.id))
        if recognised is not None:
            if str(recognised.chapter_id or "") != str(chapter.id):
                failed += 1
                lost_takes.append({"role": str(take.role or ""), "error": "cached_asr_scope_mismatch"})
                continue
            # Своим `try`: испорченный сохранённый JSON одной старой джобы не должен
            # обрывать прогон всей главы. Платить за такой дубль заново не идём —
            # только в журнал; услышать его заново можно кнопкой «Распознать».
            try:
                realign_job(db, recognised.id)
            except Exception:
                logger.exception("Не удалось пересчитать сверку джобы %s, дубль %s", recognised.id, take.id)
                continue
            realigned += 1
            continue
        try:
            job = run_asr_for_take(db, take.id, transcribe=transcribe, notify=False, language=language)
        except AsrRunError as exc:
            failed += 1
            lost_takes.append({"role": str(take.role or "").strip(), "error": str(exc)[:255]})
            continue
        if job.status == "done":
            done += 1
            done_jobs.append(job)
        else:
            failed += 1
    # Письма диктору — после поиска у соседних ролей (он внутри `after_new_takes`):
    # реплику, перенесённую к другой роли того же актёра, он найдёт в соседнем файле,
    # и письма о ней не будет.
    after_new_takes(
        db, chapter, take_ids=[str(take.id) for take in takes], lost_takes=lost_takes,
        outdated=bool(done_jobs), notify_result=notify_result,
    )
    for job in done_jobs:
        try:
            notify_take_missing(db, job)
        except Exception:
            logger.exception("Не удалось написать диктору о пропусках, джоба %s", job.id)
    return {
        "chapter_id": str(chapter.id), "takes": len(takes),
        "done": done, "realigned": realigned, "failed": failed,
    }


def after_new_takes(db, chapter, *, take_ids, lost_takes=None, outdated: bool = True, notify_result=None) -> None:
    """Всё, что глава делает, когда в ней появились распознанные дубли, — кроме писем диктору.

    Общая часть для прогона главы (`run_asr_for_chapter`) и для дубля из бота
    (`bot_takes.process`): поиск реплик у соседних ролей, пометка сессии устаревшей,
    отчёт владельцу, если глава собралась. Письма о пропусках сюда не входят нарочно:
    прогон главы пишет их сам, а бот заменяет их одним общим отчётом по файлу —
    иначе диктор колбасы на 14 глав получил бы 14 писем.

    `take_ids` — состав главы, который разобран (см. `_report_chapter_if_assembled`),
    `outdated` — появилось ли в главе новое услышанное: пересчёт без новых джоб сессию
    не меняет.

    Каждый шаг — в своём `try`: распознавание уже сделано и оплачено и не должно
    откатиться, если второстепенный шаг бросит исключение. Единственный `db.commit()`
    живёт у вызывающего (`perform_asr_chapter_task` в `app/worker_tasks.py`, `process`
    в боте) — упавший здесь `build_chapter_report`, `render_chapter_report` или
    `send_telegram_message` долетел бы туда и откатил бы все распознанные дубли главы,
    а задание ушло бы в упавшие с ложной причиной.
    """
    try:
        from app.services.asr_borrow import borrow_across_roles

        borrow_across_roles(db, str(chapter.id))
    except Exception:
        logger.exception("Не удалось поискать реплики у соседних ролей, глава %s", chapter.id)
    # Новый дубль в архивной главе — сессия могла поменяться; решит отпечаток.
    if outdated:
        try:
            from app.services.chapter_delivery import mark_session_outdated

            mark_session_outdated(db, str(chapter.id))
        except Exception:
            logger.exception("Не удалось пометить сессию главы устаревшей, глава %s", chapter.id)
    # Отчёт владельцу — здесь, а не в ручке приёма: там распознавание ещё не
    # начиналось, и отчитываться было бы не о чем.
    try:
        _report_chapter_if_assembled(db, chapter, take_ids=take_ids, lost_takes=lost_takes, notify_result=notify_result)
    except Exception:
        logger.exception("Не удалось отправить отчёт по главе %s", chapter.id)


def _report_chapter_if_assembled(db, chapter, *, take_ids, lost_takes=None, notify_result=None) -> bool:
    """Отправить владельцу отчёт, если глава собралась и по этому составу его не было.

    `take_ids` — идентификаторы тех дублей, которые прогон действительно разобрал,
    а не свежий запрос «что в главе сейчас». Разница принципиальная: состав
    снимается в начале прогона, а прогон перераспознаёт все дубли главы заново,
    то есть идёт минуты. Дубль, загруженный в это окно, свежим запросом попал бы и
    в «глава собралась», и в отпечаток — при том что распознан он не был и в отчёт
    не попал. Отметка по такому составу закрывала бы тему навсегда: следующий
    прогон увидел бы совпавший отпечаток и промолчал. Считая отпечаток по
    разобранному списку, мы оставляем пришедший в середине дубль новым составом —
    и следующий прогон отчитается по нему честно.
    """
    from app.config import settings
    from app.services.audio_integrity import chapter_is_ready
    from app.services.chapter_coverage_report import build_chapter_report, render_chapter_report
    from app.services.telegram import send_telegram_message
    from app.time_utils import utcnow_naive

    if not chapter_is_ready(db, str(chapter.id)):
        return False
    fingerprint = takes_fingerprint(take_ids)
    if not fingerprint or (notify_result is None and fingerprint == str(chapter.coverage_reported_takes or "")):
        return False
    text = render_chapter_report(build_chapter_report(db, str(chapter.id), lost_takes=lost_takes))
    if not text:
        return False
    if notify_result is not None:
        # Ручной повтор принадлежит инициатору: общий маркер относится к письму
        # владельцу и не должен ни глушить этот отчёт, ни считаться его доставкой.
        notify_result(text)
        return True
    # Без `direct`: в этом режиме `send_telegram_message` нарочно подменяет
    # адресата владельцем — ровно то, что здесь нужно.
    delivered = send_telegram_message(db, text)
    # Отметка о составе — обещание «отчёт по нему уже ушёл», и второго шанса у
    # состава нет. Поэтому её ставит только факт доставки: сетевые отказы
    # `send_telegram_message` гасит внутри и возвращает ноль отправленных чатов,
    # а разовая ошибка сети в паре с однократностью превратилась бы в вечное
    # молчание по этой главе.
    #
    # Выключенный настройкой канал — не отказ доставки, а сознательно закрытая
    # дверь: адресата нет вовсе, и ждать его появления бессмысленно. Отчёт при
    # этом собирается заново на каждую загрузку, а «есть что сказать» решается
    # только после сборки — поэтому такой состав отмечается отправленным, чтобы
    # выключенные уведомления не оборачивались бесконечной работой впустую.
    if not delivered and settings.telegram_notify_enabled:
        return False
    chapter.coverage_reported_takes = fingerprint
    chapter.coverage_reported_at = utcnow_naive()
    db.flush()
    return True


def enqueue_asr_for_chapter(chapter_id: str) -> str | None:
    """Поставить главу в очередь на распознавание. Повторный вызов не плодит заданий.

    Зовётся сразу после загрузки: к тому времени, как владелец откроет экран, всё уже
    посчитано, а диктор уже знает про свои пропуски.
    """
    from app.db import SessionLocal
    from app.models import BackgroundRun
    from app.workers.launcher import enqueue_tracked_task

    chapter_id = str(chapter_id or "").strip()
    if not chapter_id:
        return None
    with SessionLocal() as db:
        language = chapter_language(db, chapter_id)
    return enqueue_tracked_task(
        queue_name="high",
        func_ref="app.worker_tasks.perform_asr_chapter_task",
        session_factory=SessionLocal,
        background_run_cls=BackgroundRun,
        job_kind="asr_chapter",
        entity_type="script_chapter",
        entity_id=chapter_id,
        run_key=f"asr:{chapter_id}",
        meta={"chapter_id": chapter_id, "language": language},
        chapter_id=chapter_id,
        language=language,
    )
