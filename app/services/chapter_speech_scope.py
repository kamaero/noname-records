"""Сданные главы и озвученные книги не запускают новые проверки; история остаётся."""
import json
import math
from pathlib import PurePosixPath

import sqlalchemy as sa
from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException
from xml.etree.ElementTree import ParseError

from app.models import ScriptBook, ScriptChapter


class ScopeExcluded(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _saved_session(publication):
    if not isinstance(publication, dict):
        return False
    key, location = publication.get("key"), publication.get("location")
    if not isinstance(key, str) or PurePosixPath(key).suffix.lower() != ".sesx":
        return False
    try:
        if location == "nas":
            from app.services import nas_health
            online = nas_health.nas_online()
            if online is False or online is None and not nas_health.reachable_now(timeout=3.0):
                return False
        from app.services.chapter_speech_media import _member
        with _member(location, key, key.rsplit("/", 1)[-1]) as source:
            data = source.read(16 * 1024 * 1024 + 1)
        if len(data) > 16 * 1024 * 1024:
            return False
        root = fromstring(data.decode("utf-8-sig"))
        session = root.find("session")
        rate = float(session.get("sampleRate", "0")) if session is not None else 0.
        return root.tag == "sesx" and math.isfinite(rate) and rate > 0
    except (OSError, RuntimeError, ValueError, TypeError, UnicodeError, ParseError, DefusedXmlException):
        return False


def exclusion_reason(db, chapter_id, *, publication=None):
    # Долгий воркер не использует старые объекты identity map: сдачу главы или
    # закрытие книги нужно заметить до следующего распознавания и уведомления.
    row = db.execute(sa.select(ScriptChapter.released_at, ScriptBook.voiced_at,
        ScriptChapter.session_key, ScriptChapter.session_location,
        ScriptChapter.session_archived_at, ScriptChapter.chapter_index,
        ScriptChapter.chapter_title, ScriptBook.title)
        .join(ScriptBook, ScriptBook.id == ScriptChapter.book_id)
        .where(ScriptChapter.id == chapter_id)).first()
    if row is None:
        return "chapter_not_found"
    if row.released_at is not None:
        return "chapter_released"
    if row.voiced_at is not None:
        return "book_voiced"
    if _saved_session(publication):
        return ""
    if row.session_key:
        return "" if _saved_session({"key":row.session_key,"location":row.session_location or "local"}) else "session_not_assembled"
    from app.services.chapter_speech_tables import reports
    if sa.inspect(db.connection()).has_table(reports.name):
        raw=db.scalar(sa.select(reports.c.snapshot).where(reports.c.chapter_id==chapter_id)
                      .order_by(reports.c.created_at.desc(),reports.c.id.desc()).limit(1))
        if raw is not None:
            try:
                value=json.loads(raw)
                return "" if isinstance(value,dict) and _saved_session(value.get("publication")) else "session_not_assembled"
            except (TypeError,ValueError):
                return "session_not_assembled"
    if row.session_archived_at is not None:
        # Старая полная сборка сохраняла фиксированное имя на NAS без session_key.
        # Одного времени архивации недостаточно: файл обязан реально существовать.
        from app.services.audio_naming import book_token
        from app.services.audio_uploads import derive_book_code
        from app.services.audio_mirror import chapter_folder
        from app.services.chapter_delivery import _chapter_label
        chapter = db.get(ScriptChapter, chapter_id)
        code = book_token(derive_book_code(row.title)) or "BOOK"
        key = f"{code}/{chapter_folder(_chapter_label(chapter))}/{code}_Ch{int(row.chapter_index or 0):02d}.sesx"
        if _saved_session({"key": key, "location": "nas"}):
            return ""
    return "session_not_assembled"


def require_eligible(db, chapter_id, *, publication=None):
    reason = exclusion_reason(db, chapter_id, publication=publication)
    if reason:
        raise ScopeExcluded(reason)
