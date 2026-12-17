"""Локальные STT не молча теряют слова у паузы и не отправляют сырой дубль."""
import array
import base64
import importlib.util
import io
import json
from pathlib import Path
import sys
import wave

import pytest

from app.services import chapter_speech_stt as stt

_spec = importlib.util.spec_from_file_location("chapter_speech_gigaam", Path(__file__).parents[1] / "scripts/chapter_speech_gigaam.py")
worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(worker)


def wav_bytes(frames=b"\0\0" * 16000, rate=16000, channels=1):
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(frames)
    return out.getvalue()


@pytest.fixture
def revisions(monkeypatch):
    monkeypatch.setenv("CHAPTER_SPEECH_PRIMARY_REVISION", "primary-v1")
    monkeypatch.setenv("CHAPTER_SPEECH_SECONDARY_REVISION", "secondary-v1")
    monkeypatch.delenv("CHAPTER_SPEECH_STRESS_REVISION", raising=False)


def test_signature_pins_both_models_and_optional_acoustic(monkeypatch, revisions):
    first = stt.model_signature()
    assert first == worker.signature()
    monkeypatch.setenv("CHAPTER_SPEECH_SECONDARY_REVISION", "secondary-v2")
    assert first != stt.model_signature()
    monkeypatch.setenv("CHAPTER_SPEECH_STRESS_REVISION", "acoustic-v1")
    assert "acoustic-v1" in stt.model_signature()
    assert stt.model_signature() == worker.signature()
    monkeypatch.delenv("CHAPTER_SPEECH_PRIMARY_REVISION")
    with pytest.raises(stt.SpeechSttError, match="revision_missing"):
        stt.model_signature()


def test_canonical_keeps_every_clipped_sample(tmp_path):
    frames = array.array("h", range(-16000, 16000)).tobytes()
    path = tmp_path / "clip.wav"
    path.write_bytes(wav_bytes(frames))
    assert worker.read_pcm(stt.canonical_audio(path)) == frames


@pytest.mark.parametrize("data", [b"bad", wav_bytes(rate=48000), wav_bytes(channels=2), wav_bytes(b"")])
def test_invalid_audio_never_reaches_transport(tmp_path, monkeypatch, data):
    path = tmp_path / "clip.wav"
    path.write_bytes(data)
    monkeypatch.setattr(stt._remote, "request", lambda *a: pytest.fail("must not send"))
    with pytest.raises(stt.SpeechSttError) as error:
        stt.recognize(path)
    assert error.value.state == "uncertain"


def test_both_recognizers_receive_identical_pcm(monkeypatch, revisions):
    wav = wav_bytes()
    recognizer = worker.Recognizer()
    monkeypatch.setattr(recognizer, "primary", lambda data: {"seen": worker.read_pcm(data)})
    monkeypatch.setattr(recognizer, "secondary", lambda frames: frames)
    result = recognizer.handle({"protocol": worker.PROTOCOL, "signature": stt.model_signature(), "mode": "both", "wav": base64.b64encode(wav).decode()})
    assert result["primary"]["seen"] == result["secondary"] == worker.read_pcm(wav)


def test_primary_can_be_cached_without_starting_secondary(monkeypatch, revisions):
    recognizer = worker.Recognizer()
    monkeypatch.setattr(recognizer, "primary", lambda data: {"text": "готово"})
    monkeypatch.setattr(recognizer, "secondary", lambda frames: pytest.fail("secondary invoked"))
    result = recognizer.handle({"protocol": worker.PROTOCOL, "signature": stt.model_signature(), "mode": "primary", "wav": base64.b64encode(wav_bytes()).decode()})
    assert result["primary"]["text"] == "готово"


def test_split_keeps_exact_sample_continuity():
    frames = array.array("h", [2000] * (61 * 16000))
    frames[23 * 16000:24 * 16000] = array.array("h", [0] * 16000)
    frames[46 * 16000:47 * 16000] = array.array("h", [0] * 16000)
    raw = frames.tobytes()
    windows = worker.quiet_windows(raw)
    assert len(windows) == 3
    assert all(0 < end - start <= 25 * 16000 for start, end in windows)
    assert b"".join(raw[start * 2:end * 2] for start, end in windows) == raw
    assert all(windows[i][1] == windows[i + 1][0] for i in range(len(windows) - 1))


def test_no_pause_becomes_uncertain_instead_of_truncation():
    with pytest.raises(worker.WorkerError, match="no_quiet_boundary") as error:
        worker.quiet_windows(array.array("h", [2000] * (26 * 16000)).tobytes())
    assert error.value.state == "uncertain"


@pytest.mark.parametrize("bridge, expected", [("древо стояло рядом", True), ("дерево стояло рядом", False), ("древо рядом", False), ("древо стояло стояло рядом", False)])
def test_seam_requires_both_edges_without_lexical_rewrite(bridge, expected):
    assert worker.seam_matches("он видел древо", "стояло рядом с домом", bridge) is expected


def test_secondary_keeps_model_warm_and_checks_seam(monkeypatch):
    class Model:
        def __init__(self):
            self.responses = iter(["он видел древо", "стояло рядом", "древо стояло", "ещё фраза"])
            self.calls = []
        def transcribe(self, path):
            with wave.open(path, "rb") as wav:
                self.calls.append(wav.getnframes())
            return next(self.responses)
    recognizer = worker.Recognizer()
    recognizer.model = Model()
    raw = array.array("h", [1000] * (30 * 16000))
    raw[23 * 16000:24 * 16000] = array.array("h", [0] * 16000)
    assert recognizer.secondary(raw.tobytes()) == "он видел древо стояло рядом"
    assert recognizer.secondary(b"\0\0" * 16000) == "ещё фраза"
    assert len(recognizer.model.calls) == 4
    assert max(recognizer.model.calls) <= 25 * 16000


@pytest.mark.parametrize("segments", [[], [{"start": float("nan"), "end": 1, "text": "а"}], [{"start": 0, "end": 5, "text": "а"}], [{"start": True, "end": 1, "text": "а"}]])
def test_primary_requires_real_finite_in_clip_timing(segments):
    with pytest.raises(stt.SpeechSttError):
        stt.validate_primary({"text": "а", "segments": segments}, 1)


def test_invalid_transport_config_is_bounded(monkeypatch, revisions):
    monkeypatch.setenv("CHAPTER_SPEECH_SSH_HOST", "-oProxyCommand=bad")
    monkeypatch.setenv("CHAPTER_SPEECH_SSH_COMMAND", '["python", "worker.py"]')
    with pytest.raises(stt.SpeechSttError, match="transport_not_configured"):
        stt._Remote().request(wav_bytes(), "both")


def test_primary_forbids_plain_http_key_leak_and_redirect(monkeypatch):
    monkeypatch.setenv("CHAPTER_SPEECH_PRIMARY_URL", "http://remote.invalid/transcribe")
    with pytest.raises(worker.WorkerError, match="endpoint_invalid"):
        worker.Recognizer().primary(wav_bytes())


def test_primary_local_request_has_explicit_format_and_no_proxy_or_redirect(monkeypatch):
    seen = {}
    class Session:
        def post(self, url, **kwargs):
            seen.update(url=url, trust_env=self.trust_env, **kwargs)
            return type("Response", (), {"status_code": 200, "json": lambda self: {"text": "а", "segments": []}})()
    import requests
    monkeypatch.setattr(requests, "Session", Session)
    monkeypatch.setenv("CHAPTER_SPEECH_PRIMARY_URL", "http://127.0.0.1:1234/v1/audio/transcriptions")
    monkeypatch.setenv("CHAPTER_SPEECH_PRIMARY_API_KEY", "private-key")
    monkeypatch.delenv("CHAPTER_SPEECH_STRESS_MODEL_DIR", raising=False)
    data = wav_bytes()
    worker.Recognizer().primary(data)
    assert seen["files"]["file"][1] == data
    assert seen["trust_env"] is False
    assert seen["allow_redirects"] is False
    assert seen["data"]["response_format"] == "verbose_json"
    assert seen["data"]["timestamp_granularities[]"] == ["segment", "word"]


def test_transport_persistent_process_and_bounded_timeout(monkeypatch, revisions):
    import subprocess
    actual_popen = subprocess.Popen
    commands = []
    def launch(argv, **kwargs):
        commands.append(argv)
        script = "import sys,json,time\nfor line in sys.stdin:\n r=json.loads(line)\n if r['mode']=='secondary': time.sleep(3)\n print(json.dumps({'signature':r['signature'],'primary':{'text':'готово','segments':[]}}),flush=True)"
        return actual_popen([sys.executable, "-u", "-c", script], **kwargs)
    monkeypatch.setattr(stt.subprocess, "Popen", launch)
    monkeypatch.setenv("CHAPTER_SPEECH_SSH_HOST", "local-model")
    monkeypatch.setenv("CHAPTER_SPEECH_SSH_COMMAND", '["python", "/fixed worker.py", "--serve"]')
    monkeypatch.setenv("CHAPTER_SPEECH_TIMEOUT", "1")
    remote = stt._Remote()
    assert remote.request(wav_bytes(), "primary")["primary"]["text"] == "готово"
    assert remote.request(wav_bytes(), "primary")["primary"]["text"] == "готово"
    assert len(commands) == 1
    assert commands[0][-1] == "python '/fixed worker.py' --serve"
    assert "StrictHostKeyChecking=yes" in commands[0]
    with pytest.raises(stt.SpeechSttError, match="worker_unavailable") as error:
        remote.request(wav_bytes(), "secondary")
    assert error.value.state == "waiting"
    assert remote.process is None


def test_failed_seam_never_returns_joined_transcript():
    class Model:
        def __init__(self):
            self.responses = iter(["он видел древо", "стояло рядом", "дерево стояло"])
        def transcribe(self, path):
            return next(self.responses)
    recognizer = worker.Recognizer()
    recognizer.model = Model()
    raw = array.array("h", [1000] * (30 * 16000))
    raw[23 * 16000:24 * 16000] = array.array("h", [0] * 16000)
    with pytest.raises(worker.WorkerError, match="seam_uncertain"):
        recognizer.secondary(raw.tobytes())


def test_acoustic_uncertainty_keeps_primary_lexical_result(monkeypatch):
    import requests
    import types
    class Session:
        def post(self, url, **kwargs):
            return type("Response", (), {"status_code": 200, "json": lambda self: {"text": "готово", "segments": []}})()
    def fail(_):
        raise RuntimeError("private path must not escape")
    monkeypatch.setattr(requests, "Session", Session)
    monkeypatch.setitem(sys.modules, "chapter_speech_stress", types.SimpleNamespace(decode_stress_track=fail))
    monkeypatch.setenv("CHAPTER_SPEECH_PRIMARY_URL", "http://127.0.0.1/transcriptions")
    monkeypatch.setenv("CHAPTER_SPEECH_STRESS_MODEL_DIR", "/operator/model")
    monkeypatch.setenv("CHAPTER_SPEECH_STRESS_REVISION", "v1")
    result = worker.Recognizer().primary(wav_bytes())
    assert result["text"] == "готово"
    assert result["stress_track"] == {"state": "uncertain", "reason": "stress_model_unavailable"}


def test_failed_secondary_preserves_paid_work_for_independent_cache(monkeypatch, revisions):
    recognizer = worker.Recognizer()
    primary = {"text": "готово", "segments": [{"start": 0, "end": 1, "text": "готово"}]}
    monkeypatch.setattr(recognizer, "primary", lambda data: primary)
    def uncertain(frames):
        raise worker.WorkerError("stt_seam_uncertain")
    monkeypatch.setattr(recognizer, "secondary", uncertain)
    with pytest.raises(worker.WorkerError) as error:
        recognizer.handle({"protocol": worker.PROTOCOL, "signature": stt.model_signature(), "mode": "both", "wav": base64.b64encode(wav_bytes()).decode()})
    assert error.value.partial["primary"] == primary


def test_failed_bridge_tries_distinct_pause_without_relaxing_words():
    class Model:
        def __init__(self):
            self.responses = iter(["он видел древо", "стояло рядом", "древо ну стояло",
                                   "он видел", "древо стояло рядом", "видел древо"])
            self.calls = 0
        def transcribe(self, path):
            self.calls += 1
            return next(self.responses)
    recognizer = worker.Recognizer()
    recognizer.model = Model()
    raw = array.array("h", [1000] * (30 * 16000))
    for pos in [12, 23]:
        raw[pos * 16000:(pos + 1) * 16000] = array.array("h", [0] * 16000)
    first, fallback = worker.quiet_windows(raw.tobytes()), worker.quiet_windows(raw.tobytes(), 1)
    assert first != fallback
    assert recognizer.secondary(raw.tobytes()) == "он видел древо стояло рядом"
    assert recognizer.model.calls == 6


def test_remote_hard_deadline_kills_a_stalled_native_request(monkeypatch):
    import signal
    import subprocess
    script = Path(__file__).parents[1] / "scripts/chapter_speech_gigaam.py"
    harness = "import runpy,time,sys\ng=runpy.run_path(sys.argv[1])\ng['Recognizer'].handle=lambda self,request:time.sleep(10)\nsys.argv=[sys.argv[1],'--serve']\ng['main']()"
    env = dict(__import__('os').environ, CHAPTER_SPEECH_WORKER_TIMEOUT="1")
    result = subprocess.run([sys.executable,"-c",harness,str(script)],input='{}\n',text=True,
                            capture_output=True,env=env,timeout=3)
    assert result.returncode == -signal.SIGALRM
    assert result.stdout == ""


def test_private_ssh_config_is_explicit_and_never_uses_untrusted_file(tmp_path, monkeypatch, revisions):
    monkeypatch.setenv("CHAPTER_SPEECH_SSH_HOST", "local-model")
    monkeypatch.setenv("CHAPTER_SPEECH_SSH_COMMAND", '["python", "worker.py"]')
    path = tmp_path / "ssh.conf"
    path.write_text("Host local-model\n  StrictHostKeyChecking yes\n")
    path.chmod(0o644)
    monkeypatch.setenv("CHAPTER_SPEECH_SSH_CONFIG",str(path))
    with pytest.raises(stt.SpeechSttError,match="ssh_config_invalid"):
        stt._Remote().request(wav_bytes(),"primary")
    path.chmod(0o600)
    commands=[]
    def launch(argv,**kwargs):
        commands.append(argv)
        raise OSError
    monkeypatch.setattr(stt.subprocess,"Popen",launch)
    with pytest.raises(stt.SpeechSttError,match="worker_unavailable"):
        stt._Remote().request(wav_bytes(),"primary")
    assert commands[0][2:4] == ["-F",str(path)]
    link=tmp_path/'link.conf';link.symlink_to(path)
    monkeypatch.setenv("CHAPTER_SPEECH_SSH_CONFIG",str(link))
    with pytest.raises(stt.SpeechSttError,match="ssh_config_invalid"):
        stt._Remote().request(wav_bytes(),"primary")


@pytest.mark.parametrize("error_type",["RuntimeError","AcceleratorError"])
def test_remote_resource_failure_waits_without_fabricated_speech(error_type):
    import subprocess
    script = Path(__file__).parents[1] / "scripts/chapter_speech_gigaam.py"
    harness = "import runpy,sys\ng=runpy.run_path(sys.argv[1])\nclass AcceleratorError(Exception):pass\ndef fail(self,request):raise " + error_type + "('CUDA out of memory private path and key')\ng['Recognizer'].handle=fail\nsys.argv=[sys.argv[1],'--serve']\ng['main']()"
    result = subprocess.run([sys.executable,"-c",harness,str(script)],input='{"signature":"expected"}\n',
                            text=True,capture_output=True,timeout=3)
    response=json.loads(result.stdout)
    assert response == {"signature":"expected","error":"stt_worker_failed","state":"waiting"}
    assert "CUDA" not in result.stdout and "primary" not in response and "secondary" not in response
