"""Снимок проверяет слышимую сборку, не выбирая запасные дубли по имени."""
from dataclasses import replace
from datetime import datetime
import json
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import AsrJob, AudioFile, Character, ScriptBook, ScriptChapter
from app.services.audition_session import SessionClip, SessionTrack, build_session_xml
from app.services.chapter_delivery import _script_layout
from app.services.chapter_speech_snapshot import build_snapshot, remap_snapshot
from app.services.chapter_titles import TITLE_ROLE
from app.v2.models import V2Attribution, V2Segment, V2StressMark


@pytest.fixture()
def chapter():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        book = ScriptBook(id="book", title="Проверочная книга", source_filename="book.txt", source_format="txt",
                          chapter_title_actor_name="Диктор названий", pronunciation_notes="факел=фа́кел\nзамок=замо́к")
        db.add(book)
        db.add(ScriptChapter(id="chapter", book_id=book.id, chapter_index=1, chapter_title="Глава 1"))
        rows = [(TITLE_ROLE, "Глава первая", "Диктор названий"),
                ("Рассказчик", "  Факел и факелов. Замок.  ", "Диктор записи"),
                ("Герой", "— Факел погас.", "Голос героя"),
                ("Без записи", "— Реплика без записи.", "Голос без записи")]
        for i, (role, text, actor) in enumerate(rows):
            segment = V2Segment(id=f"chapter:{i:05d}", book_id=book.id, chapter_id="chapter", ordinal=i,
                                kind="heading" if i == 0 else "paragraph", text=text)
            db.add(segment)
            db.add(V2Attribution(id=f"at-{i}", segment_id=segment.id, span_start=0, span_end=len(text),
                                 speaker="Рассказчик" if i == 0 else role, version=1))
            db.add(Character(id=f"char-{i}", book_id=book.id, name=role, actor_name=actor if role == "Герой" else "Текущий каст"))
            if i == 3:
                continue
            audio = AudioFile(id=f"audio-{i}", role_book_id=book.id, book_code="test", chapter="Глава 1",
                              original_filename=f"voice-{i}.wav", canonical_filename=f"voice-{i}.wav", stored_key="never/read",
                              role=role, actor_name=actor, kind="take", size_bytes=100, mime_type="audio/wav",
                              duration_seconds=20, sample_rate=48000, location="local", uploaded_at=datetime(2026, 1, 1))
            db.add(audio)
            db.add(AsrJob(id=f"asr-{i}", audio_file_id=audio.id, status="done", coverage=1,
                         alignment_json=json.dumps({"lines": [{"text": text.strip(), "matched": True,
                                                               "start": 3, "end": 6}]})))
        stress_start = rows[1][1].index("Замок")
        db.add(V2StressMark(id="old", segment_id="chapter:00001", word_start=stress_start, word_end=stress_start + 5,
                            vowel_offset=1, version=1, source="operator"))
        # Пробелы обрезает проекция реплики, её метки остаются в координатах абзаца.
        db.add(V2StressMark(id="current", segment_id="chapter:00001", word_start=stress_start, word_end=stress_start + 5,
                            vowel_offset=3, version=2, source="operator"))
        db.commit()
        yield db, book
    engine.dispose()


def _export(db, *, extra=()):
    layout = _script_layout(db, "chapter", relative=True, metadata_only=True)
    files = {item.id: item for items in layout[2].values() for item in items}
    mapping = {item.canonical_filename: "Imported Files/" + item.canonical_filename for item in files.values()}
    receipts = {name: {"sha256": str(index + 1) * 64, "size": 100} for index, name in enumerate(mapping.values())}
    tracks = []
    for role, clip in layout[3]:
        source = files[clip.audio_file_id]
        tracks.append(SessionTrack(name=role, clips=[replace(clip, path=source.canonical_filename,
                                                            relative=mapping[source.canonical_filename])]))
    tracks.extend(extra)
    return build_session_xml(title="Глава", tracks=tracks, sample_rate=48000), mapping, receipts


def _edit(xml, change):
    # XML здесь создан фикстурой теста. Загружаем его тем же безопасным парсером, что SESX.
    from defusedxml.ElementTree import fromstring
    root = fromstring(xml.lstrip("\ufeff"))
    change(root)
    return ET.tostring(root, encoding="unicode")


def test_snapshot_contains_title_all_voices_actual_actor_hashes_and_missing(chapter):
    db, _ = chapter
    xml, mapping, receipts = _export(db)
    result = build_snapshot(db, "chapter", xml, mapping, receipts)
    assert [row["role"] for row in result["clips"]] == [TITLE_ROLE, "Рассказчик", "Герой"]
    assert [row["actor"] for row in result["clips"]] == ["Диктор названий", "Диктор записи", "Голос героя"]
    assert result["clips"][1]["cast_actor"] == "Текущий каст"
    assert result["missing"][0]["role"] == "Без записи"
    assert result["missing"][0]["reason"] == "not_assembled"
    for clip in result["clips"]:
        assert clip["source_name"].startswith("Imported Files/")
        assert clip["source_sha256"] == receipts[clip["source_name"]]["sha256"]
        assert clip["source_in"] < clip["source_out"]
        assert clip["key"]
    assert result == build_snapshot(db, "chapter", xml, mapping, receipts)
    assert "never/read" not in json.dumps(result, ensure_ascii=False)


def test_common_automatic_marks_follow_normal_reader_visibility():
    from types import SimpleNamespace
    from app.services.chapter_speech_snapshot import _stress, _book_forms
    replica = dict(text="даже", span_start=0, span_end=4)
    segment = SimpleNamespace(text="даже")
    mark = SimpleNamespace(word_start=0, word_end=4, vowel_offset=1, version=1, source="rule")
    assert _stress(replica, segment, [mark], {}) == []
    assert _stress(replica, segment, [mark], _book_forms("даже=да́же"))[0]["source"] == "book_dictionary"
    mark.source = "operator"
    assert _stress(replica, segment, [mark], {})[0]["source"] == "reader"


def test_effective_reader_stress_and_dictionary_use_exact_forms(chapter):
    db, _ = chapter
    xml, mapping, receipts = _export(db)
    result = build_snapshot(db, "chapter", xml, mapping, receipts)
    narrator = next(c for c in result["clips"] if c["role"] == "Рассказчик")
    marks = narrator["stress"]
    assert [(m["word"], m["form"], m["source"]) for m in marks] == [
        ("Факел", "Фа́кел", "book_dictionary"), ("Замок", "Замо́к", "reader")]
    assert marks[1]["version"] == 2 and marks[1]["conflict"] is False
    for mark in marks:
        assert narrator["text"][mark["start"]:mark["end"]] == mark["word"]


def test_reference_conflict_is_retained_and_changes_fingerprint(chapter):
    db, book = chapter
    xml, mapping, receipts = _export(db)
    before = build_snapshot(db, "chapter", xml, mapping, receipts)
    book.pronunciation_notes = "замок=за́мок"
    db.flush()
    after = build_snapshot(db, "chapter", xml, mapping, receipts)
    mark = next(c for c in after["clips"] if c["role"] == "Рассказчик")["stress"][0]
    assert mark["form"] == "Замо́к" and mark["conflict"] is True
    assert mark["dictionary_forms"] == ["За́мок"]
    assert before["fingerprint"] != after["fingerprint"]


def test_muted_track_clip_and_ambient_do_not_enter_speech(chapter):
    db, _ = chapter
    ambient = SessionTrack("Ambient 1", [SessionClip("noise", "noise.wav", 0, 0, 5, relative="noise.wav")])
    xml, mapping, receipts = _export(db, extra=[ambient])
    def mutate(root):
        tracks = root.findall("session/tracks/audioTrack")
        tracks[0].find("trackAudioParameters").set("mute", "true")
        clip = tracks[1].find("audioClip")
        component = clip.find("component[@id='clipMute']")
        ET.SubElement(component, "parameter", {"index": "0", "parameterValue": "1"})
    result = build_snapshot(db, "chapter", _edit(xml, mutate), mapping, receipts)
    assert [clip["role"] for clip in result["clips"]] == ["Герой"]
    assert {row["role"] for row in result["missing"]} == {TITLE_ROLE, "Рассказчик", "Без записи"}


def test_one_muted_clip_does_not_mute_other_clips_of_track(chapter):
    db, _ = chapter
    xml, mapping, receipts = _export(db)
    def mutate(root):
        track = root.find("session/tracks/audioTrack")
        from copy import deepcopy
        alternative = deepcopy(track.find("audioClip"))
        alternative.set("id", "alternative")
        alternative.set("muted", "true")
        track.append(alternative)
    result = build_snapshot(db, "chapter", _edit(xml, mutate), mapping, receipts)
    assert len(result["clips"]) == 3


@pytest.mark.parametrize("edit,reason", [
    (lambda c: c.set("stretchRatio", "1.1"), "unsupported_session_edit"),
    (lambda c: c.set("stretchRatio", "100"), "unsupported_session_edit"),
    (lambda c: c.set("playbackRate", "0"), "unsupported_session_edit"),
    (lambda c: c.set("endPoint", str(int(c.get("endPoint")) + 48000)), "unsupported_session_edit"),
    (lambda c: c.set("sourceOutPoint", str(int(c.get("sourceOutPoint")) - 48000)), "clip_not_in_session"),
])
def test_unsupported_stretch_or_edit_becomes_missing(chapter, edit, reason):
    db, _ = chapter
    xml, mapping, receipts = _export(db)
    result = build_snapshot(db, "chapter", _edit(xml, lambda root: edit(root.find("session/tracks/audioTrack/audioClip"))), mapping, receipts)
    assert len(result["clips"]) == 2
    assert next(row for row in result["missing"] if row["role"] == TITLE_ROLE)["reason"] == reason


def test_overlapping_alternatives_are_not_guessed(chapter):
    db, _ = chapter
    xml, mapping, receipts = _export(db)
    def mutate(root):
        from copy import deepcopy
        track = root.find("session/tracks/audioTrack")
        alternative = deepcopy(track.find("audioClip"))
        alternative.set("startPoint", str(int(alternative.get("startPoint")) + 100))
        alternative.set("endPoint", str(int(alternative.get("endPoint")) + 100))
        track.append(alternative)
    result = build_snapshot(db, "chapter", _edit(xml, mutate), mapping, receipts)
    assert next(row for row in result["missing"] if row["role"] == TITLE_ROLE)["reason"] == "overlapping_session_clips"


def test_receipt_is_required_and_source_scope_is_checked(chapter):
    db, _ = chapter
    xml, mapping, receipts = _export(db)
    del receipts[mapping["voice-0.wav"]]
    db.get(AudioFile, "audio-1").role_book_id = "other-book"
    db.flush()
    result = build_snapshot(db, "chapter", xml, mapping, receipts)
    assert {row["reason"] for row in result["missing"]} >= {"not_assembled", "unverified_export_source"}
    assert not any(row["source_id"] == "audio-1" for row in result["clips"])


def test_manual_move_remaps_only_session_coordinates(chapter):
    db, _ = chapter
    xml, mapping, receipts = _export(db)
    before = build_snapshot(db, "chapter", xml, mapping, receipts)
    def move(root):
        clip = root.find("session/tracks/audioTrack/audioClip")
        for key in ("startPoint", "endPoint"):
            clip.set(key, str(int(clip.get(key)) + 480000))
    edited = _edit(xml, move)
    after = remap_snapshot(before, edited)
    old = next(c for c in before["clips"] if c["role"] == TITLE_ROLE)
    new = next(c for c in after["clips"] if c["role"] == TITLE_ROLE)
    assert new["start"] == old["start"] + 10
    assert new["source_in"] == old["source_in"] and new["key"] == old["key"]
    assert after["parent_session_sha256"] == before["session_sha256"]
    assert before["fingerprint"] != after["fingerprint"]
    strict = build_snapshot(db, "chapter", edited, mapping, receipts)
    assert not any(c["role"] == TITLE_ROLE for c in strict["clips"])


def test_manual_rename_requires_same_audio_proof(chapter):
    db, _ = chapter
    xml, mapping, receipts = _export(db)
    before = build_snapshot(db, "chapter", xml, mapping, receipts)
    old = mapping["voice-0.wav"]
    new = "Audio/title.wav"
    def rename(root):
        next(f for f in root.findall("files/file") if f.get("relativePath") == old).set("relativePath", new)
    edited = _edit(xml, rename)
    denied = remap_snapshot(before, edited, {old: new})
    assert len(denied["clips"]) == 2
    accepted = remap_snapshot(before, edited, {old: new}, {new: receipts[old]})
    assert len(accepted["clips"]) == 3


def test_inline_stress_and_ambiguous_dictionary(chapter):
    db, book = chapter
    segment = db.get(V2Segment, "chapter:00002")
    segment.text = "— Фа́кел и замок."
    db.get(V2Attribution, "at-2").span_end = len(segment.text)
    job = db.get(AsrJob, "asr-2")
    alignment = json.loads(job.alignment_json)
    alignment["lines"][0]["text"] = segment.text
    job.alignment_json = json.dumps(alignment)
    book.pronunciation_notes = "замок=за́мок\nзамок=замо́к"
    db.flush()
    xml, mapping, receipts = _export(db)
    result = build_snapshot(db, "chapter", xml, mapping, receipts)
    marks = next(c for c in result["clips"] if c["role"] == "Герой")["stress"]
    assert len(marks) == 2 and marks[0]["source"] == "text" and marks[0]["form"] == "Фа́кел"
    assert marks[1]["word"] == "замок" and marks[1]["conflict"] is True
    assert marks[1]["dictionary_forms"] == ["за́мок", "замо́к"]


def test_effective_reader_conflict_with_explicit_text_is_preserved(chapter):
    db, _ = chapter
    segment = db.get(V2Segment, "chapter:00002")
    segment.text = "— Фа́кел погас."
    db.get(V2Attribution, "at-2").span_end = len(segment.text)
    db.add(V2StressMark(id="manual-conflict", segment_id=segment.id, word_start=2, word_end=8,
                        vowel_offset=4, version=1, source="operator"))
    db.flush()
    xml, mapping, receipts = _export(db)
    result = build_snapshot(db, "chapter", xml, mapping, receipts)
    mark = next(c for c in result["clips"] if c["role"] == "Герой")["stress"][0]
    assert mark["form"] == "Факе́л" and mark["source"] == "reader" and mark["conflict"] is True


def test_entities_and_external_xml_references_are_rejected(chapter):
    from defusedxml.common import DefusedXmlException
    db, _ = chapter
    xml = '<!DOCTYPE sesx [<!ENTITY x SYSTEM "file:///etc/passwd">]><sesx>&x;</sesx>'
    with pytest.raises(DefusedXmlException):
        build_snapshot(db, "chapter", xml, {}, {})


def test_each_audible_approach_is_a_separate_utterance(chapter):
    db, _ = chapter
    job = db.get(AsrJob, "asr-2")
    alignment = json.loads(job.alignment_json)
    alignment["lines"][0]["takes"] = [{"start": 3, "end": 6}, {"start": 8, "end": 11}]
    job.alignment_json = json.dumps(alignment)
    db.flush()
    xml, mapping, receipts = _export(db)
    result = build_snapshot(db, "chapter", xml, mapping, receipts)
    approaches = [clip for clip in result["clips"] if clip["role"] == "Герой"]
    assert len(approaches) == 2 and approaches[0]["key"] != approaches[1]["key"]
    assert approaches[0]["text"] == approaches[1]["text"]
    assert approaches[0]["source_out"] <= approaches[1]["source_in"]


def test_new_recording_uses_new_actor_and_stale_export_is_missing(chapter):
    db, _ = chapter
    stale_xml, old_mapping, old_receipts = _export(db)
    db.get(Character, "char-2").actor_name = "Новый исполнитель"
    db.add(AudioFile(id="hero-fix", role_book_id="book", book_code="test", chapter="Глава 1",
                     original_filename="hero-fix.wav", canonical_filename="hero-fix.wav", stored_key="never/read",
                     role="Герой", actor_name="Новый исполнитель", kind="take", size_bytes=100,
                     mime_type="audio/wav", duration_seconds=20, sample_rate=48000, location="local",
                     uploaded_at=datetime(2026, 1, 2)))
    db.add(AsrJob(id="hero-fix-asr", audio_file_id="hero-fix", status="done", coverage=1,
                 alignment_json=json.dumps({"lines": [{"text": "— Факел погас.", "matched": True, "start": 7, "end": 9}]})))
    db.flush()
    xml, mapping, receipts = _export(db)
    result = build_snapshot(db, "chapter", xml, mapping, receipts)
    hero = next(clip for clip in result["clips"] if clip["role"] == "Герой")
    assert hero["source_id"] == "hero-fix" and hero["actor"] == "Новый исполнитель"
    stale = build_snapshot(db, "chapter", stale_xml, old_mapping, old_receipts)
    assert not any(clip["role"] == "Герой" for clip in stale["clips"])
    assert any(row["role"] == "Герой" for row in stale["missing"])
