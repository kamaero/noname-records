"""Проверяем доказательства и отказ от ложных координат и обвинений."""
import importlib.util
import hashlib
import json
from pathlib import Path
import wave

import pytest

from app.services.chapter_speech_analysis import analyze_clip, acoustic_stress_evidence


def clip(text, role="Рассказчик", stress=None):
    return {"text": text, "role": role, "actor": "Актёр", "key": "clip-1",
            "source_in": 100., "source_out": 120., "stress": stress or []}


def primary(text, *, times=True, track=None):
    words = text.split()
    result = {"text": text, "segments": [{"text": text, "start": 0., "end": 10.}]}
    if times:
        result["words"] = [{"word": word, "start": float(i), "end": i + .8} for i, word in enumerate(words)]
    if track is not None:
        result["stress_track"] = track
    return result


def track(raw, *, start=0., step=.04):
    return {"status": "ok", "model": "test-acoustic-only", "characters": [
        {"text": char, "start": start + i * step, "end": start + (i + 1) * step}
        for i, char in enumerate(raw)]}


def test_infinitive_spelling_disagreement_has_no_lexical_evidence():
    from app.services.chapter_speech_analysis import analyze_clip
    clip = {"text": "не поджариться самому", "source_in": 0, "source_out": 3, "stress": []}
    first = primary("не поджарится самому")
    assert analyze_clip(clip, first, "не поджариться самому", None) == []
    assert analyze_clip(clip, {"text":clip["text"]}, "не поджарится самому", None) == []
    assert analyze_clip(clip, first, first["text"], None) == []
    clip["stress"] = [{"start":3, "end":14, "word":"поджариться", "form":"поджа́риться", "source":"reader"}]
    results = analyze_clip(clip, first, first["text"], None)
    assert [(r["kind"], r["status"]) for r in results] == [("stress", "review")]
    clip["stress"] = []
    assert analyze_clip(clip, first, "не сгореть самому", None)


def test_two_independent_replacements_and_relative_word_timing():
    result = analyze_clip(clip("Он осклабился и выбрал древо"),
                          primary("Он оскалился и выбрал дерево"), "Он оскалился и выбрал дерево", "unused.wav")
    assert [(row["expected"], row["heard"], row["status"], row["start"], row["end"]) for row in result] == [
        ("осклабился", "оскалился", "confirmed", 1., 1.8),
        ("древо", "дерево", "confirmed", 4., 4.8)]
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("secondary", ["Он осклабился", "Он улыбнулся", ""])
def test_disagreement_never_confirms(secondary):
    rows = analyze_clip(clip("Он осклабился"), primary("Он оскалился"), secondary, "unused.wav")
    assert all(row["status"] == "review" for row in rows)


@pytest.mark.parametrize("text,heard", [
    ("Ёжик сказал!", "ежик СКАЗАЛ"),
    ("Ему шестьдесят семь лет", "Ему 67 лет"),
    ("Игу́менья ушла", "Игуменья ушла"),
    ("Он вздохнул", "[вздох] Он вздохнул"),
])
def test_typography_numbers_and_nonverbal_sounds_do_not_accuse(text, heard):
    assert analyze_clip(clip(text), primary(heard), heard, "unused.wav") == []


@pytest.mark.parametrize("heard", ["", "сказал", "он", "сказал он"])
def test_neutral_narrator_direction_is_optional(heard):
    assert analyze_clip(clip("— сказал он."), primary(heard), heard, "unused.wav") == []


def test_character_neutral_words_and_narrator_actions_are_required():
    for value in (clip("— сказал он.", role="Персонаж"), clip("— осклабился он.")):
        assert analyze_clip(value, primary(""), "", "unused.wav")


def test_read_neutral_direction_is_checked_for_replacement():
    rows = analyze_clip(clip("— сказал он."), primary("сказала она"), "сказала она", "unused.wav")
    assert rows and rows[0]["expected"] == "сказал он"


@pytest.mark.parametrize("text,heard", [
    ("он ушел он ушел", "он ушел"),
    ("он выбрал цвет", "цвет он выбрал"),
    ("он тихо сказал", "он сказал"),
    ("он сказал", "он тихо сказал"),
])
def test_repetition_order_gaps_and_additions_are_review(text, heard):
    rows = analyze_clip(clip(text), primary(heard), heard, "unused.wav")
    assert rows and all(row["status"] == "review" for row in rows)


def test_secondary_presence_elsewhere_protects_omission():
    rows = analyze_clip(clip("он тихо сказал и ушел"), primary("он сказал и ушел"),
                        "тихо он сказал и ушел", "unused.wav")
    assert rows and all(row["status"] == "review" for row in rows)


@pytest.mark.parametrize("mutation", [
    lambda p: p.pop("words"),
    lambda p: p["words"][1].update(start=float("nan")),
    lambda p: p["words"][1].update(end=99),
    lambda p: p["words"][1].update(word="другое"),
    lambda p: p["words"][1].update(start=-1),
    lambda p: p["words"][1].update(start=.1),
])
def test_uncertain_timestamps_are_never_interpolated(mutation):
    value = primary("Он оскалился")
    mutation(value)
    row = analyze_clip(clip("Он осклабился"), value, "Он оскалился", "unused.wav")[0]
    assert row["status"] == "review" and row["start"] is None and row["end"] is None


def test_segment_word_timestamps_supported_without_interpolation():
    value = primary("Он оскалился")
    value["segments"][0]["words"] = value.pop("words")
    row = analyze_clip(clip("Он осклабился"), value, "Он оскалился", "unused.wav")[0]
    assert row["status"] == "confirmed" and row["start"] == 1.


def test_one_mark_per_repeated_occurrence_and_ctc_vowel_comparison(tmp_path):
    text = "игуменья и игуменья"
    marks = [{"word": "игуменья", "form": "игу́менья", "start": i, "end": i + 8,
              "source": "operator", "conflict": False} for i in (0, 11)]
    acoustic = track("игум+енья и иг+уменья", step=.14)
    path = bound_wav(tmp_path, acoustic)
    rows = analyze_clip(clip(text, stress=marks), primary(text, track=acoustic), text, path)
    assert len(rows) == 1
    assert [row["start"] for row in rows] == [0.]
    assert [row["heard"] for row in rows] == ["игуме́нья"]
    assert all(row["kind"] == "stress" and row["status"] == "review" for row in rows)
    assert rows[0]["evidence"]["acoustic"]["agrees_with_expected"] is False


def test_acoustic_agreement_with_expected_does_not_create_a_finding(tmp_path):
    marks = [{"word": "факелов", "form": "фа́келов", "start": 0, "end": 7, "source": "book"}]
    acoustic = track("ф+акелов")
    path = bound_wav(tmp_path, acoustic)
    rows = analyze_clip(clip("факелов", stress=marks), primary("факелов", track=acoustic), "факелов", path)
    assert rows == []


@pytest.mark.parametrize("acoustic,reason", [
    (None, "acoustic_track_unavailable"),
    (track("игуменья"), "ambiguous_acoustic_word_alignment"),
    (track("гум+ен"), "ambiguous_acoustic_word_alignment"),
    (track("игум+енья", start=5), "ambiguous_acoustic_word_alignment"),
    ({"status": "ok", "characters": [{"text": "и", "start": float("inf"), "end": 2}]}, "invalid_acoustic_track"),
])
def test_no_stress_assertion_from_plain_text_partial_word_or_neighbor(acoustic, reason):
    row = acoustic_stress_evidence(acoustic, 0., .8, "игу́менья")
    assert row["status"] == "unavailable" and row["heard_form"] is None and row["reason"] == reason


@pytest.mark.parametrize("mutation,reason", [
    (lambda mark: mark.update(conflict=True), "reference_conflict"),
    (lambda mark: mark.update(start=10, end=18), "word_alignment_unavailable"),
    (lambda mark: mark.update(word="сосед"), "word_alignment_unavailable"),
])
def test_reference_conflict_and_bad_offsets_exclude_acoustic_assertions(mutation, reason):
    mark = {"word": "игуменья", "form": "игу́менья", "start": 0, "end": 8, "source": "operator"}
    mutation(mark)
    row = analyze_clip(clip("игуменья", stress=[mark]), primary("игуменья", track=track("игум+енья")), "игуменья", "unused.wav")[0]
    assert row["status"] == "review" and row["heard"] == ""
    assert row["evidence"]["acoustic"]["reason"] == reason


@pytest.fixture
def decoder():
    path = Path(__file__).parents[1] / "scripts" / "chapter_speech_stress.py"
    spec = importlib.util.spec_from_file_location("chapter_stress_decoder", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_wav(path, duration=2, rate=16000):
    with wave.open(str(path), "wb") as target:
        target.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        target.writeframes(b"\0\0" * int(duration * rate))


def test_decoder_does_not_load_or_download_models_without_explicit_configuration(decoder, monkeypatch):
    monkeypatch.delenv("CHAPTER_SPEECH_STRESS_MODEL_DIR", raising=False)
    assert decoder.decode_stress_track("missing.wav")["reason"] == "acoustic_model_not_configured"


def test_decoder_uses_only_audio_and_returns_actual_relative_ctc_tokens(decoder, monkeypatch, tmp_path):
    path = tmp_path / "audio.wav"
    write_wav(path)
    monkeypatch.setenv("CHAPTER_SPEECH_STRESS_MODEL_DIR", "/operator/model")
    def decode(samples, directory):
        assert len(samples) == 32000 and directory == "/operator/model"
        return [{"text": "и", "start": -.02, "end": .04}, {"text": "+у", "start": .5, "end": .6}]
    monkeypatch.setattr(decoder, "_ctc_decode", decode)
    result = decoder.decode_stress_track(path)
    assert result["status"] == "ok" and result["decoded"] == "и+у"
    assert result["characters"][0]["start"] == 0.
    assert len(result["audio_sha256"]) == 64
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("duration,rate,reason", [(26, 16000, "acoustic_window_over_25_seconds"), (1, 8000, "unsupported_pcm")])
def test_decoder_abstains_for_long_or_noncanonical_pcm(decoder, monkeypatch, tmp_path, duration, rate, reason):
    path = tmp_path / "audio.wav"
    write_wav(path, duration, rate)
    monkeypatch.setenv("CHAPTER_SPEECH_STRESS_MODEL_DIR", "/operator/model")
    assert decoder.decode_stress_track(path)["reason"] == reason


def bound_wav(tmp_path, acoustic):
    path = tmp_path / "bound.wav"
    write_wav(path, 4)
    acoustic["audio_sha256"] = hashlib.sha256(b"\0\0" * 64000).hexdigest()
    return path


@pytest.mark.parametrize("hash_value,reason", [(None, "acoustic_audio_fingerprint_missing"), ("0" * 64, "acoustic_audio_fingerprint_mismatch")])
def test_stale_or_unbound_ctc_cannot_describe_a_different_recording(tmp_path, hash_value, reason):
    acoustic = track("игум+енья")
    path = bound_wav(tmp_path, acoustic)
    acoustic["audio_sha256"] = hash_value
    mark = {"word": "игуменья", "form": "игу́менья", "start": 0, "end": 8, "source": "operator"}
    row = analyze_clip(clip("игуменья", stress=[mark]), primary("игуменья", track=acoustic), "игуменья", path)[0]
    assert row["heard"] == "" and row["evidence"]["acoustic"]["reason"] == reason


def test_lexical_and_stress_signals_for_one_occurrence_share_a_card():
    mark = {"word": "игуменья", "form": "игу́менья", "start": 0, "end": 8, "source": "operator"}
    rows = analyze_clip(clip("игуменья", stress=[mark]), primary("игуменьи"), "игуменьи", "unused.wav")
    assert len(rows) == 1 and rows[0]["kind"] == "lexical"
    assert rows[0]["evidence"]["stress_checks"][0]["reference"] == mark


def test_secondary_complete_words_suppress_primary_false_omission():
    assert analyze_clip(clip("он тихо сказал"), primary("он сказал"), "он тихо сказал", "unused.wav") == []


def test_real_single_token_segments_supply_exact_timing_without_word_array():
    value = {"text": "Он оскалился", "segments": [
        {"text": "Он", "start": .1, "end": .4}, {"text": "оскалился", "start": .5, "end": .9}]}
    row = analyze_clip(clip("Он осклабился"), value, "Он оскалился", "unused.wav")[0]
    assert row["status"] == "confirmed" and (row["start"], row["end"]) == (.5, .9)
    assert row["evidence"]["timing"] == "single_token_segment"


def test_mixed_segments_preserve_true_single_word_intervals_without_inventing_others():
    value = {"text": "Он оскалился и выбрал дерево", "segments": [
        {"text": "Он оскалился", "start": .1, "end": .9},
        {"text": "и выбрал", "start": 1., "end": 2.},
        {"text": "дерево", "start": 2.1, "end": 2.9}]}
    rows = analyze_clip(clip("Он осклабился и выбрал древо"), value, "Он оскалился и выбрал дерево", "unused.wav")
    assert rows[0]["start"] is None and rows[0]["status"] == "review"
    assert rows[1]["start"] == 2.1 and rows[1]["status"] == "confirmed"


def test_single_token_segment_order_and_transcript_must_match():
    for value in (
        {"text": "Он оскалился", "segments": [{"text": "Он", "start": 1., "end": 2.}, {"text": "оскалился", "start": .1, "end": .9}]},
        {"text": "Он оскалился", "segments": [{"text": "чужое", "start": .1, "end": .4}, {"text": "оскалился", "start": .5, "end": .9}]},
    ):
        row = analyze_clip(clip("Он осклабился"), value, "Он оскалился", "unused.wav")[0]
        assert row["start"] is None and row["status"] == "review"


def test_multiword_segment_time_order_is_checked_even_without_word_timing():
    value = {"text": "Он выбрал дерево", "segments": [
        {"text": "Он выбрал", "start": 5., "end": 6.}, {"text": "дерево", "start": 2., "end": 3.}]}
    row = analyze_clip(clip("Он выбрал древо"), value, "Он выбрал дерево", "unused.wav")[0]
    assert row["start"] is None and row["status"] == "review"


def test_numeric_json_ctc_times_are_normalized_before_word_comparison():
    value = track("игум+енья")
    for character in value["characters"]:
        character["start"] = str(character["start"])
        character["end"] = str(character["end"])
    result = acoustic_stress_evidence(value, 0., .8, "игу́менья")
    assert result["status"] == "hypothesis" and result["heard_form"] == "игуме́нья"


def test_missing_repeated_stress_word_cannot_borrow_neighbor_occurrence_timing(tmp_path):
    text="игуменья и игуменья"
    marks=[{"word":"игуменья","form":"игу́менья","start":i,"end":i+8,"source":"operator"} for i in (0,11)]
    acoustic=track("игум+енья")
    path=bound_wav(tmp_path,acoustic)
    rows=analyze_clip(clip(text,stress=marks),primary("игуменья",track=acoustic),"игуменья",path)
    stress_checks=[row for row in rows if row["kind"] == "stress"]
    assert stress_checks and all(row["start"] is None and row["heard"] == "" for row in stress_checks)


@pytest.mark.parametrize("raw,agrees",[("с+естры",True),("сестр+ы",False)])
def test_yo_spelling_does_not_change_acoustic_stress_position(raw,agrees):
    result=acoustic_stress_evidence(track(raw),0.,.8,"сё́стры")
    assert result["status"] == "hypothesis"
    assert result["agrees_with_expected"] is agrees


def test_matching_stress_with_yo_written_as_e_creates_no_finding(tmp_path):
    acoustic=track("с+естры")
    path=bound_wav(tmp_path,acoustic)
    mark={"word":"сёстры","form":"сё́стры","start":0,"end":6,"source":"operator"}
    assert analyze_clip(clip("сёстры",stress=[mark]),primary("сестры",track=acoustic),"сестры",path) == []
