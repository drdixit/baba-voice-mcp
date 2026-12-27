import contextlib
import io
import json
import os
import socket
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from baba_voice_mcp import azure, kept
from baba_voice_mcp.server import server
from baba_voice_mcp.timing import Heard, split_words

KAVYA = "hi-IN-Kavya:MAI-Voice-2.1"
VOICES = {
    KAVYA: {"Locale": "hi-IN", "Gender": "Female", "Status": "Preview", "StyleList": ["sad", "fearful"]},
    "hi-IN-MadhurNeural": {"Locale": "hi-IN", "Gender": "Male", "Status": "GA"},
    "en-US-AvaNeural": {"Locale": "en-US", "Gender": "Female", "Status": "GA"},
}
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def spoken(monkeypatch, tmp_path_factory):
    """A fake Azure: every line is one second of audio."""
    ssml_seen = []
    monkeypatch.setattr(kept, "FOLDER", tmp_path_factory.mktemp("kept"))

    def speak(ssml):
        ssml_seen.append(ssml)
        return bytes(azure.BYTES_PER_SECOND), [Heard("एक", 0.1, 0.4), Heard("दो", 0.5, 0.9)]

    monkeypatch.setattr(azure, "get_voices", lambda: VOICES)
    monkeypatch.setattr(azure, "speak", speak)
    monkeypatch.setattr(
        azure, "listen", lambda audio, locale: ([Heard("एक", 0.2, 0.4), Heard("दो", 0.6, 0.8)], None)
    )
    return ssml_seen


def read(path):
    return Path(path).read_text(encoding="utf-8")


async def call(name, **arguments):
    async with Client(server) as client:
        return await client.call_tool(name, arguments)


async def test_makes_all_four_files(spoken, tmp_path):
    lines = [
        {"text": "एक दो।", "emotion": "sad", "pause_after": 0.5, "caption": "ek do"},
        {"text": "एक दो", "voice": "hi-IN-MadhurNeural", "speed": 10},
    ]
    result = await call("make_voiceover", lines=lines, output=str(tmp_path / "new" / "story.wav"))
    assert not result.is_error, result.content
    data = result.structured_content
    assert data["duration"] == 2.5 and data["warnings"] == []

    with wave.open(data["audio"]) as audio:
        assert audio.getnframes() / audio.getframerate() == 2.5
    words = json.loads(read(data["words"]))
    assert words[0] == {"id": "w0", "text": "ek", "start": 0.2, "end": 0.4, "line": 1}
    assert [w["start"] for w in words] == [0.2, 0.6, 1.6, 2.0]  # the classic voice used its own times
    captions = json.loads(read(data["remotion_captions"]))
    assert captions[1] == {
        "text": " do",
        "startMs": 600,
        "endMs": 800,
        "timestampMs": 700,
        "confidence": None,
        "pageBreakAfter": True,
    }
    assert read(data["srt"]).startswith("\ufeff1\n00:00:00,200 --> 00:00:00,800\nek do\n\n2\n")
    assert len(list((tmp_path / "new").iterdir())) == 4


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"lines": [{"text": "एक", "emotion": "angry"}]}, "It has: fearful, sad."),
        ({"lines": [{"text": "एक", "voice": "nobody"}]}, "no voice named 'nobody'"),
        ({"lines": [{"text": "एक दो", "caption": "ek"}]}, "in `caption` is 1, but in `text` it is 2"),
        ({"lines": [{"text": "..."}]}, "no words to speak"),
        ({"lines": [{"text": "एक", "emotions": "sad"}]}, "emotions"),
        ({"output": "story.wav"}, "full path"),
        ({"output": "C:/story.mp3"}, "ends in .wav"),
        ({"output": "C:/kya hua?.wav"}, "does not allow"),
        ({"lines": [{"text": "एक", "caption": ""}]}, "in `caption` is 0"),
    ],
)
async def test_mistakes_are_explained_before_azure_is_called(spoken, tmp_path, change, message):
    arguments = {"lines": [{"text": "एक दो"}], "output": str(tmp_path / "a.wav")} | change
    result = await call("make_voiceover", **arguments)
    assert result.is_error and message in result.content[0].text
    assert spoken == []


async def test_never_overwrites_unless_asked(spoken, tmp_path):
    (tmp_path / "a.srt").write_text("mine")
    arguments = {"lines": [{"text": "एक दो"}], "output": str(tmp_path / "a.wav")}
    result = await call("make_voiceover", **arguments)
    assert result.is_error and "a.srt" in result.content[0].text
    assert not (await call("make_voiceover", **arguments, overwrite=True)).is_error


async def test_failed_run_saves_nothing_and_is_not_billed_twice(spoken, tmp_path, monkeypatch):
    works = azure.speak

    listened = []
    hear = azure.listen
    monkeypatch.setattr(azure, "listen", lambda *audio: listened.append(1) or hear(*audio))

    def fail_on_third(ssml):
        if "तीन" in ssml:
            raise azure.ToolError("Azure could not speak this line: boom.")
        return works(ssml)

    arguments = {
        "lines": [{"text": "एक"}, {"text": "दो"}, {"text": "तीन"}],
        "output": str(tmp_path / "a.wav"),
    }
    monkeypatch.setattr(azure, "speak", fail_on_third)
    result = await call("make_voiceover", **arguments)
    assert (
        result.is_error and "Line 3: Azure could not speak this line: boom. Nothing" in result.content[0].text
    )
    assert list(tmp_path.iterdir()) == []

    monkeypatch.setattr(azure, "speak", works)
    assert not (await call("make_voiceover", **arguments)).is_error
    assert (len(spoken), len(listened)) == (3, 3)


async def test_failed_save_brings_the_old_files_back(spoken, tmp_path, monkeypatch):
    arguments = {"lines": [{"text": "एक दो"}], "output": str(tmp_path / "a.wav"), "overwrite": True}
    await call("make_voiceover", **arguments)
    before = {file.name: file.read_bytes() for file in tmp_path.iterdir()}
    replace = os.replace

    # The old file was opened while the voice was made; the new one cannot be placed.
    for blocked in ("a.srt", "a.srt.baba-part"):

        def locked(source, target, blocked=blocked):
            if Path(source).name == blocked and source != target:
                raise PermissionError(13, "Access is denied")
            replace(source, target)

        monkeypatch.setattr(os, "replace", locked)
        result = await call("make_voiceover", **{**arguments, "lines": [{"text": "नया"}]})
        assert result.is_error and "Is one of the files open?" in result.content[0].text
        assert {file.name: file.read_bytes() for file in tmp_path.iterdir()} == before


async def test_old_files_survive_even_a_failed_undo(spoken, tmp_path, monkeypatch):
    arguments = {"lines": [{"text": "एक दो"}], "output": str(tmp_path / "a.wav"), "overwrite": True}
    await call("make_voiceover", **arguments)
    before = sorted(file.read_bytes() for file in tmp_path.iterdir())
    replace = os.replace

    def locked(source, target):
        if Path(source).name in ("a.srt.baba-part", "a.wav.before"):
            raise PermissionError(13, "Access is denied")
        replace(source, target)

    monkeypatch.setattr(os, "replace", locked)
    result = await call("make_voiceover", **{**arguments, "lines": [{"text": "नया"}]})
    assert result.is_error and "Your old files are safe, but named a.wav.before" in result.content[0].text
    assert sorted(file.read_bytes() for file in tmp_path.iterdir()) == before


async def test_a_read_only_file_is_refused_before_anything_is_paid(spoken, tmp_path):
    old = tmp_path / "a.wav"
    old.write_text("mine")
    old.chmod(0o444)
    result = await call("make_voiceover", lines=[{"text": "एक"}], output=str(old), overwrite=True)
    old.chmod(0o666)
    assert result.is_error and "a.wav is read-only" in result.content[0].text and spoken == []


@pytest.mark.skipif(os.name != "nt", reason="only Windows locks open files")
async def test_a_file_that_is_open_elsewhere_is_refused_before_anything_is_paid(spoken, tmp_path):
    old = tmp_path / "a.srt"
    old.write_text("mine")
    with old.open():
        result = await call(
            "make_voiceover", lines=[{"text": "एक"}], output=str(tmp_path / "a.wav"), overwrite=True
        )
    assert result.is_error and "a.srt is open in another program" in result.content[0].text
    assert spoken == [] and old.read_text() == "mine"


async def test_the_safe_copy_is_not_touched_by_the_next_run(spoken, tmp_path):
    (tmp_path / "a.wav.before").write_text("mine")
    result = await call(
        "make_voiceover", lines=[{"text": "एक"}], output=str(tmp_path / "a.wav"), overwrite=True
    )
    assert result.is_error and "a.wav.before holds an older copy" in result.content[0].text
    assert [file.read_text() for file in tmp_path.iterdir()] == ["mine"]
    assert spoken == []


async def test_a_line_that_azure_could_not_hear(spoken, tmp_path, monkeypatch):
    listened = []
    monkeypatch.setattr(azure, "listen", lambda audio, locale: listened.append(1) or ([], None))
    arguments = {"lines": [{"text": "एक दो"}], "output": str(tmp_path / "a.wav"), "overwrite": True}
    first = (await call("make_voiceover", **arguments)).structured_content["warnings"][0]
    second = (await call("make_voiceover", **arguments)).structured_content["warnings"][0]
    assert "Run it again" in first and "set new_take" not in first and "set new_take" in second
    assert (len(spoken), len(listened)) == (1, 2)


async def test_a_new_take_that_was_not_heard_is_not_billed_twice(spoken, tmp_path, monkeypatch):
    works = azure.listen
    monkeypatch.setattr(azure, "listen", lambda *audio: ([], None))
    arguments = {"output": str(tmp_path / "a.wav"), "overwrite": True}
    result = await call("make_voiceover", lines=[{"text": "एक दो", "new_take": True}], **arguments)
    assert "without new_take" in result.structured_content["warnings"][0]
    monkeypatch.setattr(azure, "listen", works)
    result = await call("make_voiceover", lines=[{"text": "एक दो"}], **arguments)
    assert result.structured_content["warnings"] == [] and len(spoken) == 1


async def test_changing_one_line_pays_only_for_that_line(spoken, tmp_path):
    def story(*lines):
        return call("make_voiceover", lines=lines, output=str(tmp_path / "a.wav"), overwrite=True)

    one, two, three = {"text": "एक"}, {"text": "दो"}, {"text": "तीन"}
    await story(one, two, three)
    assert len(spoken) == 3
    await story(one, {**two, "emotion": "sad"}, {**three, "caption": "teen", "pause_after": 1})
    assert len(spoken) == 4
    await story(one, two, {**three, "new_take": True})
    assert len(spoken) == 5
    await story(one, two, three)
    assert len(spoken) == 5


async def test_running_again_for_one_unheard_line_costs_nothing(spoken, tmp_path, monkeypatch):
    hear = azure.listen
    silent = [bytes(azure.BYTES_PER_SECOND)] * 2  # both copies of the repeated line are not heard
    monkeypatch.setattr(
        azure, "listen", lambda *audio: ([], None) if silent and silent.pop() else hear(*audio)
    )
    lines = [
        {"text": "एक दो"},
        {"text": "एक दो"},
        {"text": "एक दो", "speed": 5},
        {"text": "एक दो", "speed": 9},
    ]
    arguments = {"lines": lines, "output": str(tmp_path / "a.wav"), "overwrite": True}
    first = await call("make_voiceover", **arguments)
    assert "Run it again" in first.structured_content["warnings"][0]
    paid = len(spoken)
    second = await call("make_voiceover", **arguments)
    assert second.structured_content["warnings"] == [] and len(spoken) == paid
    assert all(file.suffix == ".speech" for file in kept.FOLDER.iterdir())  # no temp files stay behind


async def test_another_story_does_not_drop_kept_speech(spoken, tmp_path, monkeypatch):
    works = azure.speak

    def fail_on_two(ssml):
        if "दो" in ssml:
            raise azure.ToolError("boom.")
        return works(ssml)

    story = {"lines": [{"text": "एक"}, {"text": "दो"}], "output": str(tmp_path / "a.wav")}
    monkeypatch.setattr(azure, "speak", fail_on_two)
    assert (await call("make_voiceover", **story)).is_error
    await call("make_voiceover", lines=[{"text": "तीन"}], output=str(tmp_path / "b.wav"))
    monkeypatch.setattr(azure, "speak", works)
    assert not (await call("make_voiceover", **story)).is_error
    assert len(spoken) == 3


async def test_parallel_requests_share_the_azure_limit(spoken, tmp_path, monkeypatch):
    lock, running, most = threading.Lock(), 0, 0

    def listen(audio, locale):
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.02)
        with lock:
            running -= 1
        return [Heard("एक", 0.2, 0.4)], None

    monkeypatch.setattr(azure, "listen", listen)
    lines = [{"text": "एक", "speed": speed} for speed in range(4)]
    async with Client(server) as client, anyio.create_task_group() as group:
        for name in "abc":
            arguments = {"lines": lines, "output": str(tmp_path / f"{name}.wav")}
            group.start_soon(client.call_tool, "make_voiceover", arguments)
    assert most == 2
    assert len(list(tmp_path.glob("*.wav"))) == 3


async def test_a_line_that_comes_twice_is_billed_once(spoken, tmp_path):
    lines = [{"text": "एक दो"}, {"text": "एक दो", "caption": "ek do"}]
    result = await call("make_voiceover", lines=lines, output=str(tmp_path / "a.wav"))
    assert len(spoken) == 1
    assert [line["text"] for line in result.structured_content["lines"]] == ["एक दो", "ek do"]


async def test_the_same_request_sent_twice_is_paid_once(spoken, tmp_path):
    arguments = {"lines": [{"text": "एक दो"}], "output": str(tmp_path / "a.wav")}
    results = []

    async def send(client):
        results.append(await client.call_tool("make_voiceover", arguments))

    async with Client(server) as client, anyio.create_task_group() as group:
        group.start_soon(send, client)
        group.start_soon(send, client)
    assert sorted(result.is_error for result in results) == [False, True] and len(spoken) == 1


async def test_a_name_that_cannot_be_saved_is_refused_before_anything_is_paid(spoken, tmp_path):
    result = await call("make_voiceover", lines=[{"text": "एक"}], output=str(tmp_path / f"{'a' * 240}.wav"))
    assert result.is_error and "Cannot save" in result.content[0].text and spoken == []


async def test_a_missing_space_after_the_hindi_full_stop(spoken, tmp_path):
    lines = [{"text": text} for text in ("एक।₹5", "एक। ₹5", 'एक।"दो" बोला।"')]
    result = await call("make_voiceover", lines=lines, output=str(tmp_path / "b.wav"))
    texts = [line["text"] for line in result.structured_content["lines"]]
    assert texts == ["एक। ₹5", "एक। ₹5", 'एक। "दो" बोला।"'] and len(spoken) == 2
    spoken.clear()
    lines = [{"text": "एक।दो"}, {"text": "एक ।दो"}, {"text": "एक। दो"}]
    result = await call("make_voiceover", lines=lines, output=str(tmp_path / "a.wav"))
    assert [line["text"] for line in result.structured_content["lines"]] == ["एक। दो", "एक । दो", "एक। दो"]
    assert len(spoken) == 1


async def test_warns_when_words_were_not_heard(spoken, tmp_path, monkeypatch):
    monkeypatch.setattr(azure, "listen", lambda audio, locale: ([], None))
    result = await call("make_voiceover", lines=[{"text": "एक दो"}], output=str(tmp_path / "a.wav"))
    assert "Line 1: Azure could not hear this line" in result.structured_content["warnings"][0]


@pytest.mark.parametrize("heard", [[], [Heard("एक", 0.2, 0.4)]])
async def test_stopped_listening_says_why_and_is_not_billed_twice(spoken, tmp_path, monkeypatch, heard):
    works = azure.listen
    monkeypatch.setattr(azure, "listen", lambda *audio: (heard, azure._Failed("no quota", retry=False)))
    arguments = {"lines": [{"text": "एक दो"}], "output": str(tmp_path / "a.wav"), "overwrite": True}
    for _ in range(3):
        warning = (await call("make_voiceover", **arguments)).structured_content["warnings"][0]
        assert "Azure stopped listening: no quota" in warning and "Run it again" in warning
    monkeypatch.setattr(azure, "listen", works)
    assert (await call("make_voiceover", **arguments)).structured_content["warnings"] == []
    assert len(spoken) == 1


async def test_list_voices(spoken):
    names = [v["name"] for v in (await call("list_voices", language="hi")).structured_content["result"]]
    assert names == [KAVYA, "hi-IN-MadhurNeural"]
    assert (await call("list_voices", language="xx")).is_error


def test_ssml_is_escaped_and_hindi_full_stop_is_not_read_aloud():
    ssml = azure.build_ssml("a < b & c।\x00", KAVYA, "hi-IN", "sad", -10)
    assert "<prosody rate='-10%'>a &lt; b &amp; c.</prosody>" in ssml
    assert ">गया. फिर.<" in azure.build_ssml("गया। फिर ।", KAVYA, "hi-IN", None, 0)
    assert ">रुको   1   <" in azure.build_ssml(
        "रुको 😱❤️ 1️⃣ 👨\u200d👩\u200d👧🇮🇳", KAVYA, "hi-IN", None, 0
    )  # shown, not spoken
    assert "।" in azure.build_ssml("c।", "hi-IN-MadhurNeural", "hi-IN", None, 0)


@pytest.mark.parametrize("region", ["", "https://x.com", "a.b/"])
def test_bad_region(monkeypatch, region):
    monkeypatch.setenv("AZURE_SPEECH_KEY", "k")
    monkeypatch.setenv("AZURE_SPEECH_REGION", region)
    with pytest.raises(azure.ToolError):
        azure._credentials()


def test_listen_retries_a_cut_connection_and_keeps_the_best_result(monkeypatch):
    one, two = [Heard("एक", 0, 1)], [Heard("एक", 0, 1), Heard("दो", 1, 2)]
    cut, refused = azure._Failed("cut", retry=True), azure._Failed("no", retry=False)

    def listen_to(*answers):
        answers = list(answers)

        def once(audio, locale, seconds):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(azure, "_listen_once", once)
        return azure.listen(b"", "hi-IN"), len(answers)

    monkeypatch.setattr(azure.time, "sleep", lambda seconds: None)
    assert listen_to((one, cut), ([], None), (two, None)) == ((two, None), 0)
    assert listen_to((one, cut), RuntimeError("sdk"), *[([], cut)] * 3) == ((one, cut), 0)
    assert listen_to((one, refused), (two, None)) == ((one, refused), 1)
    assert listen_to((one, cut), *[([], None)] * 4) == ((one, cut), 0)  # nothing heard does not undo the cut
    assert listen_to((two, cut), (one, None), (two, None)) == ((two, None), 0)  # nor does hearing less
    assert listen_to((two, cut), *[(one, None)] * 4) == ((two, cut), 0)


@contextlib.contextmanager
def refuse(monkeypatch, code):
    """Let the real SDK talk to a local server that refuses every call."""

    class Refuse(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Refuse) as local:
        threading.Thread(target=local.serve_forever, daemon=True).start()
        address = f"ws://127.0.0.1:{local.server_address[1]}"
        monkeypatch.setattr(azure, "_config", lambda: azure.speech.SpeechConfig(host=address))
        try:
            yield
        finally:
            local.shutdown()


@pytest.mark.parametrize(("code", "retry"), [(401, True), (403, False), (429, True), (503, True)])
def test_a_refused_call_ends_at_once(monkeypatch, code, retry):
    with refuse(monkeypatch, code):
        start = time.monotonic()
        words, problem = azure._listen_once(bytes(azure.BYTES_PER_SECOND), "hi-IN", 20)
        with pytest.raises(azure._Failed) as error:
            azure._speak_once(azure.build_ssml("a", "hi-IN-MadhurNeural", "hi-IN", None, 0), 20)
        assert words == [] and problem.retry == error.value.retry == retry
        assert time.monotonic() - start < 6


def test_a_silent_server_is_asked_again(monkeypatch):
    calls = []
    with socket.create_server(("127.0.0.1", 0)) as silent:
        address = f"ws://127.0.0.1:{silent.getsockname()[1]}"

        def config():
            calls.append(1)
            return azure.speech.SpeechConfig(host=address)

        monkeypatch.setattr(azure, "_config", config)
        monkeypatch.setattr(azure, "SILENCE", 0.3)
        monkeypatch.setattr(azure, "RETRY_WAITS", (0, 0))
        with pytest.raises(ToolError, match="no answer in time"):
            azure.speak(azure.build_ssml("a", "hi-IN-MadhurNeural", "hi-IN", None, 0))
        assert len(calls) == 3


def test_speaking_stops_in_time_even_if_a_stop_fails(monkeypatch):
    works = azure.speech.SpeechSynthesizer.stop_speaking_async
    fails = [RuntimeError("sdk")]

    def stop(self):
        if fails:
            raise fails.pop()
        return works(self)

    monkeypatch.setattr(azure.speech.SpeechSynthesizer, "stop_speaking_async", stop)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        address = f"ws://127.0.0.1:{silent.getsockname()[1]}"
        monkeypatch.setattr(azure, "_config", lambda: azure.speech.SpeechConfig(host=address))
        with pytest.raises(azure._Failed, match="no answer"):
            azure._speak_once(azure.build_ssml("a", "hi-IN-MadhurNeural", "hi-IN", None, 0), 0.5)
    assert not fails


@pytest.mark.parametrize(
    ("answers", "calls", "problem"),
    [
        ([429, 500, b'[{"ShortName": "a"}]'], 3, None),
        ([401], 1, "refused the key"),
        ([403], 1, "HTTP 403"),
        ([OSError(), OSError()], 2, "Could not reach Azure"),
    ],
)
def test_the_voice_list_is_tried_again(monkeypatch, answers, calls, problem):
    made = []

    def urlopen(request, timeout):
        answer = answers[len(made)]
        made.append(request)
        if isinstance(answer, int):
            raise azure.urllib.error.HTTPError(request.full_url, answer, "", None, None)
        if isinstance(answer, OSError):
            raise answer
        return io.BytesIO(answer)

    monkeypatch.setenv("AZURE_SPEECH_KEY", "key")
    monkeypatch.setenv("AZURE_SPEECH_REGION", "centralindia")
    monkeypatch.setattr(azure.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(azure.urllib.request, "urlopen", urlopen)
    if problem:
        with pytest.raises(ToolError, match=problem):
            azure.get_voices.__wrapped__()
    else:
        assert list(azure.get_voices.__wrapped__()) == ["a"]
    assert len(made) == calls


def test_a_dead_connection_does_not_hold_up_listening(monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as silent:  # accepts the call, then never answers
        address = f"ws://127.0.0.1:{silent.getsockname()[1]}"
        monkeypatch.setattr(azure, "_config", lambda: azure.speech.SpeechConfig(host=address))
        start = time.monotonic()
        words, problem = azure._listen_once(bytes(azure.BYTES_PER_SECOND), "hi-IN", 0.5)
        assert (words, str(problem), problem.retry) == ([], "no answer in time", True)
        assert time.monotonic() - start < 4


def test_all_tries_together_stay_inside_the_time_limit(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(azure.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(azure.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))

    def slow(ssml, seconds):
        now[0] += min(50, seconds)
        raise azure._Failed("busy", retry=True)

    monkeypatch.setattr(azure, "_speak_once", slow)
    with pytest.raises(azure.ToolError, match="could not speak this line: busy"):
        azure.speak("")
    assert now[0] <= azure.TIMEOUT


def test_every_try_gets_enough_time_even_when_sleep_is_late(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(azure.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(azure.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds + 0.02))
    for used in range(1210):
        now[0] = 0.0
        tries = azure._tries()
        next(tries)
        now[0] = used / 10
        assert all(seconds > 4 for seconds in tries)


@pytest.mark.parametrize(("code", "retry"), [(401, True), (403, False)])
def test_a_busy_401_is_tried_again_but_a_403_is_not(code, retry):
    failure = azure._failure(
        azure.speech.CancellationErrorCode.AuthenticationFailure, f"Authentication error ({code})."
    )
    assert failure.retry is retry
    assert ("refused the key" in str(failure)) is retry


def test_kept_speech_survives_a_restart_and_broken_files(monkeypatch, tmp_path):
    monkeypatch.setattr(kept, "FOLDER", tmp_path / "kept")
    kept.store("a", b"\n\x00\n", [Heard("एक", 0, 1)])
    assert kept.load("a") == (b"\n\x00\n", [Heard("एक", 0, 1)])
    with monkeypatch.context() as locked:  # speech whose date cannot be changed is still used

        def touch(file):
            raise PermissionError

        locked.setattr(Path, "touch", touch)
        assert kept.load("a")
    file = next(kept.FOLDER.iterdir())
    os.utime(file, (0, 0))
    kept.drop_old()
    assert kept.load("a") is None
    file.write_bytes(b"broken")
    assert kept.load("a") is None


@pytest.mark.parametrize("key", ["", "abc\ndef", "abc def", "कुंजी"])
def test_bad_key_is_not_repeated_in_the_error(monkeypatch, key):
    monkeypatch.setenv("AZURE_SPEECH_KEY", key)
    monkeypatch.setenv("AZURE_SPEECH_REGION", "centralindia")
    with pytest.raises(azure.ToolError) as error:
        azure._credentials()
    assert not key or key not in str(error.value)


@pytest.mark.live
async def test_live(tmp_path):
    from dotenv import load_dotenv

    load_dotenv()
    text = "रात के बारह बजे थे, और मेरा phone अचानक बजने लगा।"
    lines = [{"text": text, "emotion": "fearful"}, {"text": text, "voice": "hi-IN-SwaraNeural"}]
    result = await call("make_voiceover", lines=lines, output=str(tmp_path / "live.wav"))
    assert not result.is_error, result.content
    assert result.structured_content["warnings"] == []
    words = json.loads((tmp_path / "live.words.json").read_text(encoding="utf-8"))
    assert [w["text"] for w in words] == split_words(text) * 2
    assert all(w["end"] > w["start"] for w in words)


def test_speak_tries_again_after_an_sdk_error(monkeypatch):
    answers = [RuntimeError("sdk"), (b"sound", [])]

    def once(ssml, seconds):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(azure, "_speak_once", once)
    monkeypatch.setattr(azure.time, "sleep", lambda seconds: None)
    assert azure.speak("") == (b"sound", [])
