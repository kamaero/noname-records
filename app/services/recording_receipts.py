"""Приём Telegram не зависит от успешного распознавания и не заменяет готовность сборки."""
import re
from pathlib import Path

from app.models import BotUpload
from app.services.assembly_cast import _actor_matcher
from app.time_utils import iso_utc
from app.v2.cast_ops import approved_actor
from app.v2.reader import _narrator_actor


def chapter_index(filename):
    stem = Path(filename).stem
    pattern = r"(?:^|[\s_.-])(?:chapter|ch|глава)[ _.-]*([0-9]{1,4})(?![0-9])"
    hits = list(re.finditer(pattern, stem, re.I))
    if len(hits) != 1 or re.search(r"whole|entire|all|вся[ _-]*роль", stem, re.I):
        return None
    if re.match(r"[ _]*[-–—+,;&]+[ _]*[0-9]|[ _]+(?:and|и)?[ _]*[0-9]", stem[hits[0].end():], re.I):
        return None
    return int(hits[0][1])


def book_recording_receipts(db, book_id, chapters, counts, identities, uploads=None):
    if uploads is None:
        uploads = db.query(BotUpload).filter_by(book_id=book_id, purpose="take").order_by(BotUpload.created_at, BotUpload.id).all()
    if not uploads:
        return {}
    matches = _actor_matcher(db)
    narrator = approved_actor(_narrator_actor(db, book_id, list(identities.characters)))
    out = {}
    latest = {}
    for row in uploads:
        if row.state not in {"queued", "processing", "failed", "unsorted"} or not row.file_id:
            continue
        character = identities.by_id.get(row.character_id)
        if character is None or row.role_name != character.name:
            continue
        actor = narrator if identities.is_narrator(character.name, identities.character_ref(character)) else approved_actor(character.actor_name)
        if not actor or not matches(row.actor_name, actor):
            continue
        index = chapter_index(row.file_name)
        targets = [chapter for chapter in chapters if chapter.chapter_index == index]
        if len(targets) != 1 or targets[0].status != "published":
            continue
        cid = str(targets[0].id)
        if character.name not in counts.get(cid, {}):
            continue
        latest[cid, character.name] = {"role": character.name, "actor_name": row.actor_name,
            "state": "error" if row.state in {"failed", "unsorted"} else "processed" if row.state == "done" else "processing",
            "status": row.state, "source": "telegram", "error_code": "", "received_at": iso_utc(row.created_at)}
    for (cid, role), receipt in latest.items():
        out.setdefault(cid, []).append(receipt)
    return out
