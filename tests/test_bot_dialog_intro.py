from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.db import Base
from app.models import BotIntro, TelegramAuthAccount, User
from app.services import bot_intro, onboarding
from app.services.bot_dialog import handle_update

NOW = datetime(2026, 10, 1, 12, 0, 0)


@pytest.fixture(autouse=True)
def _clean_reach_cache():
    onboarding._cache.clear()
    yield
    onboarding._cache.clear()


@pytest.fixture()
def db(monkeypatch):
    monkeypatch.setattr(settings, "owner_telegram_id", "900000100")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, autoflush=False)() as session:
        yield session


def _msg(text, tid="42"):
    return {"update_id": 1, "message": {"message_id": 5, "from": {"id": int(tid)},
                                        "chat": {"id": int(tid), "type": "private"}, "text": text}}


def _texts(out):
    return [o.payload.get("text", "") for o in out if o.method == "sendMessage"]


def test_start_dictor_asks_the_name(db):
    out = handle_update(db, _msg("/start dictor"), now=NOW)
    assert "What is your name" in _texts(out)[0]
    assert bot_intro.intro_state(db, "42", now=NOW) == "fresh"


def test_plain_start_does_not_ask(db):
    out = handle_update(db, _msg("/start"), now=NOW)
    assert "not open yet" in _texts(out)[0] and db.query(BotIntro).count() == 0


def _press(db, data, tid=None, chat_id=None):
    tid = tid or settings.owner_telegram_id
    return handle_update(db, {"callback_query": {"id": "p", "data": data, "from": {"id": int(tid)},
        "message": {"chat": {"id": int(chat_id or tid), "type": "private"}}}}, now=NOW)


def _submit(db):
    handle_update(db, _msg("/start dictor"), now=NOW)
    update = _msg("Sample Actor")
    update["message"]["from"]["first_name"] = "Sample @impostor"
    update["message"]["from"]["username"] = "sample_actor"
    out = handle_update(db, update, now=NOW)
    db.commit()
    card = next(o.payload for o in out if o.payload.get("chat_id") == settings.owner_telegram_id)
    assert "Sample Actor" in card["text"] and "42" not in card["text"]
    assert "Profile name · Sample @impostor\nTelegram username · @sample_actor" in card["text"]
    assert db.query(User).count() == db.query(TelegramAuthAccount).count() == 0
    assert all(o.method == "sendMessage" for o in out)
    assert handle_update(db, _msg("/requests", settings.owner_telegram_id), now=NOW)[0].payload == card
    return [b["callback_data"] for b in card["reply_markup"]["inline_keyboard"][0]]


def test_removed_alias_is_not_shown_in_pending_card_or_report(db):
    from app.services import bot_contacts
    from app.models import BotContact

    _submit(db)
    update = _msg("/start")
    update["message"]["from"]["first_name"] = "Sample\n@impostor"
    handle_update(db, update, now=NOW)
    card = handle_update(db, _msg("/requests", settings.owner_telegram_id), now=NOW)[0]
    report = bot_contacts.summary(db, contacts=[db.get(BotContact, "42")], since=NOW)
    for text in (card.payload["text"], report):
        assert "Profile name · Sample @impostor\nTelegram username · not set" in text
        assert "@sample_actor" not in text and "42" not in text


def test_only_owner_in_private_chat_can_approve_once(db):
    from app.services.bot_dialog import BUTTON_TEXT, PENDING, WELCOME
    yes, no = _submit(db)
    for text in ("/start dictor", "Another Name", BUTTON_TEXT):
        assert _texts(handle_update(db, _msg(text), now=NOW)) == [PENDING]
    for tid, chat in (("42", "42"), ("42", settings.owner_telegram_id), (settings.owner_telegram_id, "42")):
        assert len(_press(db, yes, tid, chat)) == 1
        assert db.query(User).count() == db.query(TelegramAuthAccount).count() == 0
    out = _press(db, yes)
    db.commit()
    assert WELCOME in _texts(out)
    assert [o.payload for o in out if o.method == "enqueue_intro"] == [{"telegram_user_id": "42"}]
    user = db.query(User).filter_by(login="tg_42").one()
    assert user.display_name == "Sample Actor" and db.query(TelegramAuthAccount).one().user_id == user.id
    assert all(o.method != "enqueue_intro" for o in _press(db, no) + _press(db, yes))
    assert db.query(User).count() == 1 and bot_intro.oldest_pending(db) is None


def test_decline_survives_restart_and_old_approve(db):
    from app.services.bot_dialog import BUTTON_TEXT, CLOSED
    yes, no = _submit(db)
    _press(db, no)
    db.commit()
    db.expire_all()
    _press(db, yes)
    for text in ("/start dictor", "Sample Actor", BUTTON_TEXT):
        assert _texts(handle_update(db, _msg(text), now=NOW)) == [CLOSED]
    assert db.query(User).count() == db.query(TelegramAuthAccount).count() == 0


def test_approval_preserves_access_revoked_while_pending(db):
    yes, _ = _submit(db)
    db.add(TelegramAuthAccount(telegram_user_id="42", is_active="false", role="dictor"))
    db.commit()
    _press(db, yes)
    assert db.query(User).count() == 0 and db.query(TelegramAuthAccount).one().is_active == "false"


def test_absent_owner_keeps_access_closed(db, monkeypatch):
    monkeypatch.setattr(settings, "owner_telegram_id", "")
    handle_update(db, _msg("/start dictor"), now=NOW)
    out = handle_update(db, _msg("Sample Actor"), now=NOW)
    assert db.query(User).count() == db.query(TelegramAuthAccount).count() == 0
    assert len(out) == 1 and bot_intro.oldest_pending(db) is None


def test_a_bad_answer_asks_again_and_makes_nothing(db):
    handle_update(db, _msg("/start dictor"), now=NOW)
    out = handle_update(db, _msg("Оля"), now=NOW)
    assert "I could not read that name" in _texts(out)[0] and db.query(User).count() == 0


def test_a_stale_question_sends_back_to_the_link(db):
    handle_update(db, _msg("/start dictor"), now=NOW - timedelta(days=2))
    out = handle_update(db, _msg("Ветрова Ольга"), now=NOW)
    assert "invitation link" in _texts(out)[0] and db.query(User).count() == 0


def test_text_without_a_question_makes_no_account(db):
    out = handle_update(db, _msg("Ветрова Ольга"), now=NOW)
    assert "I send assignments" in _texts(out)[0] and db.query(User).count() == 0


def test_an_account_made_meanwhile_is_not_doubled(db):
    handle_update(db, _msg("/start dictor"), now=NOW)
    db.add(User(id="imp", login="tg_42", password_hash="x", display_name="Импорт Ольга", is_active="true"))
    db.commit()
    handle_update(db, _msg("Ветрова Ольга"), now=NOW)
    assert db.query(User).filter_by(login="tg_42").count() == 1


def test_a_switched_off_row_is_not_asked(db):
    db.add(TelegramAuthAccount(telegram_user_id="42", role="dictor", access_scope="full", display_name="", is_active="false"))
    db.commit()
    out = handle_update(db, _msg("/start dictor"), now=NOW)
    assert "not open yet" in _texts(out)[0] and db.query(BotIntro).count() == 0


def test_a_namesake_goes_to_the_owner(db):
    db.add(User(id="old", login="olga", password_hash="x", display_name="Ольга Ветрова", is_active="true"))
    db.commit()
    handle_update(db, _msg("/start dictor"), now=NOW)
    out = handle_update(db, _msg("Ветрова Ольга"), now=NOW)
    to_owner = [o.payload["text"] for o in out if o.method == "sendMessage" and o.payload["chat_id"] == "900000100"]
    assert len(to_owner) == 1 and "Similar accounts" in to_owner[0] and "Ольга Ветрова" in to_owner[0]


def _book_with_cast(db, actor="Ветрова Ольга", narrator=""):
    from app.models import BookBudget, Character, ScriptBook
    db.add(ScriptBook(id="b1", title="Карта", display_title="Карта", source_filename="x.docx", source_format="docx",
                      total_chars=0, author_sheets_x1000=0, chapter_count=1, has_chapters="true", status="processing"))
    db.add(Character(id="c1", book_id="b1", name="Дгарнин", aliases="", character_color="", actor_name=actor))
    if narrator:
        db.add(BookBudget(book_id="b1", narrator_actor_name=narrator))
    db.commit()


def test_a_cast_match_goes_to_the_owner(db):
    # Ревью 01.10: права диктора идут по имени — владелец должен знать, чьи роли человек получил.
    _book_with_cast(db)
    handle_update(db, _msg("/start dictor"), now=NOW)
    out = handle_update(db, _msg("Ольга Ветрова"), now=NOW)
    to_owner = [o.payload["text"] for o in out if o.method == "sendMessage" and o.payload["chat_id"] == "900000100"]
    assert len(to_owner) == 1 and "Дгарнин" in to_owner[0] and "Карта" in to_owner[0]
