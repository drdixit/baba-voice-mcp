"""The MCP server: two tools, list_voices and make_voiceover."""

import contextlib
import json
import os
import wave
from pathlib import Path
from typing import Annotated, NamedTuple, TypedDict

import anyio
import anyio.to_thread
from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from . import azure, kept
from .timing import split_words, time_words

DEFAULT_VOICE = "hi-IN-Kavya:MAI-Voice-2.1"
SRT_WORDS = 4  # words per subtitle in the .srt file
NOT_SAVED = (
    "Nothing was saved. Try again, without new_take: lines that were already spoken are kept "
    "and not billed twice."
)

INSTRUCTIONS = """\
Turns a script into one voiceover file with the exact time of every word.

How to use it well:
- Send one sentence, or one emotional beat, per line. Each line can have its own emotion and voice.
- Hinglish: write Hindi words in Devanagari and English words in English letters ("मेरा phone बजा").
  To show other words on screen, such as Roman Hindi, put them in `caption`.
- The default voice is Hindi. For another language, pick a voice with list_voices first.
- To hear a voice first, call make_voiceover with a single short line.
- To change one line, send the whole script again with overwrite. For a day, lines that are the same as before
  keep their sound and cost nothing. To hear a line spoken in a new way, set `new_take` on it, and
  remove `new_take` again in the next call.
- Always read `warnings` in the result. If one names most words of a line as guesses, set `new_take` on that line once.
"""

# Azure drops speech recognition without an error when too many calls run together.
slots = anyio.CapacityLimiter(2)

one_at_a_time = anyio.Lock()  # two voiceovers may share a kept line or a file

server = MCPServer("baba-voice", version="0.1.0", instructions=INSTRUCTIONS)


class Line(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(
        min_length=1,
        max_length=500,
        description="What the voice says. Write Hindi words in Devanagari, also in Hinglish, and money as ₹500.",
    )
    emotion: str | None = Field(None, description="A style of this voice from list_voices, like 'fearful'.")
    voice: str | None = Field(None, description="Voice for this line only. Default: the main voice.")
    speed: int | None = Field(None, ge=-50, le=100, description="Percent for this line only. 20 is faster.")
    pause_after: float = Field(0.25, ge=0, le=10, description="Seconds of silence before the next line.")
    caption: str | None = Field(
        None,
        description="Words to show instead of `text`, like Roman Hindi. Both need the same number of words, "
        'counted by spaces. "₹ 500" is one word and "गया।फिर" is two. A lone emoji, dash or % does not count, '
        "but a lone & + = @ or currency sign does.",
    )
    new_take: bool = Field(
        False,
        description="Speak and pay for this line again, instead of using its sound from the last day. "
        "Every call with new_take pays again, so remove it in the next call. Identical lines change together.",
    )


class Voice(TypedDict):
    name: str
    gender: str
    locale: str
    emotions: list[str]
    preview: bool


class LineTime(TypedDict):
    text: str
    start: Annotated[float, Field(description="Seconds.")]
    end: Annotated[float, Field(description="Seconds.")]


class Voiceover(TypedDict):
    audio: str
    words: str
    remotion_captions: str
    srt: str
    duration: Annotated[float, Field(description="Seconds.")]
    lines: list[LineTime]
    warnings: Annotated[list[str], Field(description="Lines to check. Tell the user about them.")]


class _Job(NamedTuple):
    """One checked line, ready to speak."""

    number: int
    ssml: str
    voice: str
    locale: str
    spoken: list[str]
    shown: list[str]
    pause: float
    new_take: bool


class _Spoken(NamedTuple):
    audio: bytes
    times: list[tuple[float, float]]
    warning: str | None


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
def list_voices(
    language: Annotated[str, Field(description="Like hi-IN, en-IN, gu-IN, or just hi.")] = "hi-IN",
) -> list[Voice]:
    """List the Azure voices for a language and the emotions of each. Voices with most emotions come first."""
    wanted = language.lower()
    found = [
        Voice(
            name=name,
            gender=voice.get("Gender", ""),
            locale=voice["Locale"],
            emotions=_emotions(voice),
            preview=voice.get("Status") == "Preview",
        )
        for name, voice in azure.get_voices().items()
        if voice["Locale"].lower() == wanted or voice["Locale"].lower().startswith(wanted + "-")
    ]
    if not found:
        raise ToolError(f"No voices for {language!r}. Use a code like hi-IN or en-IN.")
    return sorted(found, key=lambda voice: (-len(voice["emotions"]), voice["name"]))


@server.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True
    )
)
async def make_voiceover(
    lines: Annotated[list[Line], Field(min_length=1, max_length=200)],
    output: Annotated[str, Field(description="Full path of the .wav file to create.")],
    ctx: Context,
    voice: Annotated[
        str, Field(description="From list_voices. The default is a Hindi woman's voice.")
    ] = DEFAULT_VOICE,
    speed: Annotated[int, Field(ge=-50, le=100, description="Percent. 0 is normal, 20 is faster.")] = 0,
    overwrite: Annotated[bool, Field(description="Replace files from an earlier run.")] = False,
) -> Voiceover:
    """Speak the script and save one audio file plus the start and end time of every word.

    Next to story.wav it writes:
    - story.words.json: [{id, text, start, end, line}] in seconds, for HyperFrames or any other tool
    - story.captions.json: captions for Remotion (@remotion/captions), in milliseconds
    - story.srt: short subtitles for Premiere Pro and other editors
    """
    voices = await anyio.to_thread.run_sync(azure.get_voices)
    jobs = [_check(number, line, voice, speed, voices) for number, line in enumerate(lines, 1)]
    async with one_at_a_time:
        files = _output_files(output, overwrite)  # in here, so a request that is sent twice is not paid twice
        return await _make(jobs, files, overwrite, ctx)


async def _make(jobs: list[_Job], files: dict[str, Path], overwrite: bool, ctx: Context) -> Voiceover:
    await anyio.to_thread.run_sync(kept.drop_old)

    results: dict[str, _Spoken] = {}
    different: dict[str, _Job] = {}  # a line that comes twice is spoken, and billed, once
    for job in jobs:
        if job.new_take or job.ssml not in different:
            different[job.ssml] = job

    async def run(job: _Job) -> None:
        results[job.ssml] = await anyio.to_thread.run_sync(_speak_line, job, limiter=slots)
        done, total = len(results), len(different)
        await ctx.report_progress(done, total, f"{done} of {total} lines done")

    failure = None
    try:
        async with anyio.create_task_group() as group:
            for job in different.values():
                group.start_soon(run, job)
    except* ToolError as errors:
        failure = errors.exceptions[0]
    if failure:  # raised out here because an error raised inside `except*` gets wrapped and loses its message
        raise ToolError(f"{failure} {NOT_SAVED}")

    audio = bytearray()
    words, line_times, warnings = [], [], []
    for job in jobs:
        sound, times, warning = results[job.ssml]
        offset = len(audio) / azure.BYTES_PER_SECOND
        spans = [(round(offset + start, 3), round(offset + end, 3)) for start, end in times]
        for text, (start, end) in zip(job.shown, spans, strict=True):
            words.append(
                {"id": f"w{len(words)}", "text": text, "start": start, "end": end, "line": job.number}
            )
        line_times.append(LineTime(text=" ".join(job.shown), start=spans[0][0], end=spans[-1][1]))
        if warning:
            warnings.append(f"Line {job.number}: {warning}")
        audio += sound
        if job is not jobs[-1]:
            audio += bytes(int(job.pause * azure.SAMPLE_RATE) * 2)

    await anyio.to_thread.run_sync(_save, files, bytes(audio), words, overwrite)
    return Voiceover(
        audio=str(files["audio"]),
        words=str(files["words"]),
        remotion_captions=str(files["captions"]),
        srt=str(files["srt"]),
        duration=round(len(audio) / azure.BYTES_PER_SECOND, 3),
        lines=line_times,
        warnings=warnings,
    )


def _emotions(voice: dict) -> list[str]:
    return sorted(voice.get("StyleList") or [])


def _check(number: int, line: Line, voice: str, speed: int, voices: dict[str, dict]) -> _Job:
    """Find every mistake in a line before any paid call is made."""
    name = line.voice or voice
    if name not in voices:
        raise ToolError(f"Line {number}: no voice named {name!r} in this Azure region. Use list_voices.")
    emotions = _emotions(voices[name])
    if line.emotion and line.emotion not in emotions:
        can = ", ".join(emotions) or "no emotions"
        raise ToolError(f"Line {number}: {name} cannot speak as {line.emotion!r}. It has: {can}.")
    spoken = split_words(line.text)
    if not spoken:
        raise ToolError(f"Line {number}: there are no words to speak.")
    shown = spoken if line.caption is None else split_words(line.caption)
    if len(shown) != len(spoken):
        raise ToolError(
            f"Line {number}: number of words in `caption` is {len(shown)}, but in `text` it is {len(spoken)}. "
            "They must match."
        )
    locale = voices[name]["Locale"]
    pace = speed if line.speed is None else line.speed
    ssml = azure.build_ssml(" ".join(spoken), name, locale, line.emotion, pace)
    return _Job(number, ssml, name, locale, spoken, shown, line.pause_after, line.new_take)


def _speak_line(job: _Job) -> _Spoken:
    before = None if job.new_take else kept.load(job.ssml)
    if before:
        audio, heard = before
    else:
        try:
            audio, heard = azure.speak(job.ssml)
        except ToolError as error:
            raise ToolError(f"Line {job.number}: {error}") from None
        if not azure.is_classic(job.voice):
            heard = []
        kept.store(job.ssml, audio, heard)
    problem = None
    if not heard:
        heard, problem = azure.listen(audio, job.locale)
        if not problem:
            kept.store(job.ssml, audio, heard)

    known = job.locale.startswith(("hi", "en"))
    timed = time_words(job.spoken, heard, len(audio) / azure.BYTES_PER_SECOND, check_numbers=known)
    notes = []
    if problem:
        notes.append(f"Azure stopped listening: {str(problem).rstrip('.')}")
    if not heard:
        notes.append("Azure could not hear this line, so all its word times are guesses")
    elif timed.guessed:
        guessed = " ".join(job.spoken[i] for i in timed.guessed)
        notes.append(f"not heard clearly, so the time is a guess: {guessed}")
    if timed.extra:
        notes.append(f"the voice may have added words at the end: {' '.join(timed.extra)}")
    if before and not heard and not problem:
        notes.append("Listening again did not help, so set new_take on this line, which is billed again")
    elif problem or not heard:
        notes.append(
            "Run it again with overwrite and without new_take to listen again, the speech is not billed twice"
        )
    return _Spoken(audio, timed.words, "; ".join(notes) or None)


def _output_files(output: str, overwrite: bool) -> dict[str, Path]:
    path = Path(output).expanduser()
    if not path.is_absolute() or path.suffix.lower() != ".wav":
        raise ToolError("`output` must be a full path that ends in .wav, like C:/Videos/story.wav.")
    if set(path.name) & set('<>:"|?*'):
        raise ToolError(f"The file name {path.name!r} has a character that Windows does not allow.")
    files = {
        "audio": path,
        "words": path.with_suffix(".words.json"),
        "captions": path.with_suffix(".captions.json"),
        "srt": path.with_suffix(".srt"),
    }
    _refuse_taken(files, overwrite)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        test = _part(files["captions"])  # the longest name
        test.touch()
        test.unlink()
    except OSError as error:
        raise ToolError(f"Cannot save {path.name!r} in {path.parent}: {error.strerror}.") from None
    return files


def _refuse_taken(files: dict[str, Path], overwrite: bool) -> None:
    for file in files.values():
        if file.is_dir():
            raise ToolError(f"{file.name} is a folder. Pick another name.")
        if file.exists() and not os.access(file, os.W_OK):
            raise ToolError(f"{file.name} is read-only. Pick another name.")
        if file.exists() and overwrite:
            try:
                os.replace(file, file)  # changes nothing, but fails if a program like Premiere has it open
            except OSError:
                raise ToolError(f"{file.name} is open in another program. Close it there first.") from None
        if _before(file).exists():
            raise ToolError(f"{_before(file).name} holds an older copy. Move or delete it first.")
    taken = [file.name for file in files.values() if file.exists()]
    if taken and not overwrite:
        raise ToolError(f"Already there: {', '.join(taken)}. Pick another name, or set overwrite to true.")


def _part(file: Path) -> Path:
    """Where a new file is written before it is put in place."""
    return file.with_name(file.name + ".baba-part")


def _before(file: Path) -> Path:
    """Where the old file waits while the new one is put in place."""
    return file.with_name(file.name + ".before")


def _save(files: dict[str, Path], audio: bytes, words: list[dict], overwrite: bool) -> None:
    """Save all four files or none. If anything goes wrong, the old files come back and are never deleted."""
    new = {name: _part(file) for name, file in files.items()}
    undo: list[tuple[Path, Path]] = []  # (where the old file is now, where it belongs)
    placed: list[Path] = []
    try:
        with wave.open(str(new["audio"]), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(azure.SAMPLE_RATE)
            out.writeframes(audio)
        new["words"].write_text(json.dumps(words, ensure_ascii=False, indent=1), encoding="utf-8")
        new["captions"].write_text(
            json.dumps(_remotion(words), ensure_ascii=False, indent=1), encoding="utf-8"
        )
        new["srt"].write_text(_srt(words), encoding="utf-8-sig")  # so Premiere on Windows reads Hindi right
        _refuse_taken(files, overwrite)
        for file in files.values():
            if file.exists():  # moving it fails if another program has it open
                os.replace(file, _before(file))
                undo.append((_before(file), file))
        for name, file in files.items():
            os.replace(new[name], file)
            placed.append(file)
    except (OSError, ToolError) as error:
        for file in placed:
            with contextlib.suppress(OSError):
                file.unlink()
        for old, file in undo:
            with contextlib.suppress(OSError):
                os.replace(old, file)
        if stuck := [old.name for old, _ in undo if old.exists()]:
            raise ToolError(
                f"Could not save. Your old files are safe, but named {', '.join(stuck)}."
            ) from None
        if isinstance(error, ToolError):
            raise ToolError(f"{error} {NOT_SAVED}") from None
        raise ToolError(
            f"Could not save in {files['audio'].parent}: {error.strerror}. Is one of the files open? {NOT_SAVED}"
        ) from None
    else:
        for old, _ in undo:
            with contextlib.suppress(OSError):
                old.unlink()
    finally:
        for file in new.values():
            with contextlib.suppress(OSError):
                file.unlink(missing_ok=True)


def _remotion(words: list[dict]) -> list[dict]:
    """The Caption type of @remotion/captions. Its page builder expects a space before each word."""
    captions = []
    for i, word in enumerate(words):
        start, end = round(word["start"] * 1000), round(word["end"] * 1000)
        caption = {
            "text": " " + word["text"],
            "startMs": start,
            "endMs": end,
            "timestampMs": (start + end) // 2,
            "confidence": None,
        }
        if i + 1 < len(words) and words[i + 1]["line"] != word["line"]:
            caption["pageBreakAfter"] = True
        captions.append(caption)
    return captions


def _srt(words: list[dict]) -> str:
    groups: list[list[dict]] = []
    for word in words:
        if groups and len(groups[-1]) < SRT_WORDS and groups[-1][-1]["line"] == word["line"]:
            groups[-1].append(word)
        else:
            groups.append([word])
    return "\n".join(
        f"{i}\n{_clock(g[0]['start'])} --> {_clock(g[-1]['end'])}\n{' '.join(w['text'] for w in g)}\n"
        for i, g in enumerate(groups, 1)
    )


def _clock(seconds: float) -> str:
    ms = round(seconds * 1000)
    return f"{ms // 3_600_000:02}:{ms // 60_000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def main() -> None:
    load_dotenv(Path.cwd() / ".env")  # settings from the MCP client win over this file
    server.run()


if __name__ == "__main__":
    main()
