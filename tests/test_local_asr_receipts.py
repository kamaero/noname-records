"""Локальный режим не выходит в облако, приём не доказывает покрытие."""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db import Base
from app.models import BotUpload, Character, ScriptBook, ScriptChapter
from app.services import asr_gigaam, asr_run, asr_audit
from app.services.recording_receipts import book_recording_receipts, chapter_index
from app.services.role_identity import book_roles


@pytest.mark.parametrize('name,index', [('BOOK_Chapter04_Role.wav', 4), ('BOOK_Ch04_Role.wav', 4),
    ('BOOK_Chapter04-05_Role.wav', None), ('BOOK_Chapter04 and 05_Role.wav', None),
    ('BOOK_Whole_Role.wav', None), ('take.wav', None)])
def test_single_chapter_only(name,index):
    assert chapter_index(name) == index


def test_receipt_checks_cast_and_deduplicates_roles(monkeypatch):
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        book=ScriptBook(id='book',title='Example Book',source_filename='example.txt',source_format='txt')
        chapter=ScriptChapter(id='chapter',book_id='book',chapter_index=4,chapter_title='Chapter 4',status='published')
        character=Character(id='role',book_id='book',name='Character A',actor_name='Example Actor')
        db.add_all([book,chapter,character]);db.flush()
        for uid in ('first','second'):
            db.add(BotUpload(id=uid,telegram_user_id='1',file_id='file',kind='document',
                character_id='role',actor_name='Example Actor',role_name='Character A',book_id='book',
                purpose='take',state='failed',file_name='BOOK_Chapter04_Role.wav'))
        db.flush()
        def receipts():
            return book_recording_receipts(db,'book',[chapter],{'chapter':{'Character A':1}},book_roles(db,'book',with_cast=True))
        assert len(receipts()['chapter']) == 1
        assert receipts()['chapter'][0]['state'] == 'error'
        from app.services import chapter_delivery
        monkeypatch.setattr(chapter_delivery, 'book_role_counts_by_chapter', lambda *args, **kwargs: {'chapter': {'Character A': 1}})
        summary = chapter_delivery.book_recording_status(db, 'book')['chapters'][0]
        assert summary['received_roles'] == 1 and summary['recorded_roles'] == 0
        assert summary['ready'] is False and summary['asr_coverage'] is None
        character.actor_name='Another Actor';db.flush()
        assert receipts() == {}


def test_old_provider_cannot_escape_local_mode(monkeypatch):
    monkeypatch.setattr(asr_gigaam.settings,'asr_provider','gigaam')
    monkeypatch.setattr(asr_gigaam,'transcribe',lambda path: {'text':'local','segments':[]})
    assert asr_run._transcribe_with_service('input.wav',provider='routerai',model='old',language='ru')['text']=='local'
    assert asr_audit._transcribe_fresh('input.wav',model='old',phrases=[],language='ru')[1]==0
    with pytest.raises(asr_audit.AsrAuditError,match='local_asr_cloud_audit_disabled'):
        asr_audit.default_judge_ask('system','user',{})
    with pytest.raises(asr_audit.AsrAuditError,match='local_asr_cloud_audit_disabled'):
        asr_audit.run_asr_audit(None,'chapter')
    with pytest.raises(asr_run.AsrRunError,match='gigaam_language_unsupported'):
        asr_run._transcribe_with_service('input.wav',provider='openai',model='old',language='en')


def test_cloud_defaults_unchanged(monkeypatch):
    monkeypatch.setattr(asr_gigaam.settings,'asr_provider','openai')
    assert asr_gigaam.select('routerai','existing-model') == ('routerai','existing-model')


def test_local_failure_is_sanitized(monkeypatch):
    monkeypatch.setenv('GIGAAM_SSH_CONFIG','/tmp/example-config')
    monkeypatch.setenv('GIGAAM_SSH_HOST','example-host')
    def fail(*args,**kwargs):
        raise OSError('private transport diagnostic')
    with pytest.raises(asr_gigaam.GigaAMError,match='^gigaam_unavailable$'):
        asr_gigaam.transcribe('input.wav',run=fail)


def test_ssh_profile_permissions(tmp_path, monkeypatch):
    profile = tmp_path / "ssh_config"
    profile.touch()
    profile.chmod(0o644)
    link = tmp_path / "link"
    link.symlink_to(profile)
    monkeypatch.setenv("GIGAAM_SSH_HOST", "test-host")
    for path in (profile, link):
        monkeypatch.setenv("GIGAAM_SSH_CONFIG", str(path))
        with pytest.raises(asr_gigaam.GigaAMError, match="ssh_config_invalid"):
            asr_gigaam.transcribe("ignored", run=lambda *a, **k: pytest.fail("внешний вызов"))
