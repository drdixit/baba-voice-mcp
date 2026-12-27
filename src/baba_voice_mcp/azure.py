"""Everything that talks to Azure Speech: list voices, speak a line, hear when each word was said."""

import contextlib
import html
import http.client
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from functools import lru_cache
from xml.sax.saxutils import escape, quoteattr

from azure.cognitiveservices import speech
from mcp.server.mcpserver.exceptions import ToolError

from .timing import EMOJI, Heard

log = logging.getLogger(__name__)  # goes to stderr, stdout belongs to MCP

SAMPLE_RATE = 48_000
BYTES_PER_SECOND = SAMPLE_RATE * 2  # 16-bit mono
RETRY_WAITS = (2, 5, 15, 30)  # the free tier counts calls per minute, so the waits add up to almost one
# Seconds to speak one line, all tries together, and the same again to listen. Two is normal. On a dead
# connection the SDK needs up to 20 more to close it.
TIMEOUT = 120
SHORTEST_TRY = 5
SILENCE = 30  # seconds without any answer before the next try; the first sound comes in about one (measured)
LEAD_IN = 1  # seconds of silence before the audio when listening, or Azure misses quiet first words
RECOGNITION_LAG = 0.05  # speech recognition marks words about this much late (measured)
BUSY = {
    # A busy Azure answers 401 to a good key now and then. A bad key never gets this far: get_voices fails first.
    speech.CancellationErrorCode.AuthenticationFailure,
    speech.CancellationErrorCode.TooManyRequests,
    speech.CancellationErrorCode.ServiceUnavailable,
    speech.CancellationErrorCode.ServiceTimeout,
    speech.CancellationErrorCode.ServiceError,
    speech.CancellationErrorCode.ConnectionFailure,
}
BAD_KEY = (
    "Azure refused the key. Check that AZURE_SPEECH_KEY and AZURE_SPEECH_REGION are from the same resource. "
    "Azure also says this when it is busy, so if they are right, try again."
)


def _tries() -> Iterator[float]:
    """Give the seconds left for each try, with a longer wait before each one, until TIMEOUT is used up."""
    end = time.monotonic() + TIMEOUT
    yield TIMEOUT
    for wait in RETRY_WAITS:
        if time.monotonic() + wait + SHORTEST_TRY > end:
            return
        time.sleep(wait)
        left = end - time.monotonic()
        if left < 1:  # the PC was asleep
            return
        yield left


def _credentials() -> tuple[str, str]:
    key = os.environ.get("AZURE_SPEECH_KEY", "").strip()
    region = os.environ.get("AZURE_SPEECH_REGION", "").strip().lower()
    if not key or not region:
        raise ToolError(
            "Set AZURE_SPEECH_KEY and AZURE_SPEECH_REGION (see the README), then restart the server."
        )
    if not re.fullmatch(r"[!-~]+", key):  # a broken key would show up in Python's own error text
        raise ToolError("AZURE_SPEECH_KEY has a space or a strange character in it. Copy it again.")
    if not re.fullmatch(r"[a-z0-9]+", region):
        raise ToolError("AZURE_SPEECH_REGION must be a short name like centralindia, not a URL.")
    return key, region


def _config() -> speech.SpeechConfig:
    key, region = _credentials()
    return speech.SpeechConfig(subscription=key, region=region)


@lru_cache(maxsize=1)
def get_voices() -> dict[str, dict]:
    """All voices of the region by name. Fetched once, then kept until the server restarts."""
    key, region = _credentials()
    request = urllib.request.Request(
        f"https://{region}.tts.speech.microsoft.com/cognitiveservices/voices/list",
        headers={"Ocp-Apim-Subscription-Key": key},
    )
    problem = ""
    offline = 0
    for seconds in _tries():
        try:
            with urllib.request.urlopen(request, timeout=min(20, seconds)) as response:
                return {voice["ShortName"]: voice for voice in json.load(response)}
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise ToolError(BAD_KEY) from None
            problem = f"Azure could not list voices (HTTP {error.code})."
            if error.code != 429 and error.code < 500:
                break
        except (OSError, http.client.HTTPException, ValueError):
            problem = "Could not reach Azure. Check the internet and AZURE_SPEECH_REGION."
            offline += 1
            if offline == 2:  # one more try is enough, a wrong region never works
                break
    raise ToolError(problem)


def is_classic(voice: str) -> bool:
    """Classic voices report correct word times. Newer ones ("name:model") report none, or wrong ones."""
    return ":" not in voice


def build_ssml(text: str, voice: str, locale: str, emotion: str | None, speed: int) -> str:
    text = re.sub(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", "", text)  # not legal in XML
    text = EMOJI.sub(" ", text)
    if not is_classic(voice):
        # These voices read the Hindi full stop out loud as "dot".
        text = re.sub(r"\s*[।॥]+", ".", text)
    body = escape(text)
    if speed:
        body = f"<prosody rate='{speed:+d}%'>{body}</prosody>"
    if emotion:
        body = f"<mstts:express-as style={quoteattr(emotion)}>{body}</mstts:express-as>"
    return (
        "<speak version='1.0' xmlns='http://www.w3.org/2001/10/synthesis' "
        f"xmlns:mstts='https://www.w3.org/2001/mstts' xml:lang={quoteattr(locale)}>"
        f"<voice name={quoteattr(voice)}>{body}</voice></speak>"
    )


class _Failed(Exception):
    def __init__(self, message: str, *, retry: bool):
        super().__init__(message)
        self.retry = retry


def _failure(code: speech.CancellationErrorCode, details: str) -> _Failed:
    reason = (details or code.name).splitlines()[0].split(" USP state")[0]
    if "(403)" in reason:
        return _Failed(f"Not allowed, or the free quota is used up. {reason}", retry=False)
    if code == speech.CancellationErrorCode.AuthenticationFailure:
        reason = BAD_KEY
    return _Failed(reason, retry=code in BUSY)


def speak(ssml: str) -> tuple[bytes, list[Heard]]:
    """Return raw 48 kHz 16-bit mono audio, and the word times if the voice reports them."""
    for seconds in _tries():
        try:
            return _speak_once(ssml, seconds)
        except RuntimeError as error:  # how the SDK reports its own failures
            failure = _Failed(str(error), retry=True)
        except _Failed as error:
            failure = error
            if not error.retry:
                break
    raise ToolError(f"Azure could not speak this line: {failure}")


def _speak_once(ssml: str, seconds: float) -> tuple[bytes, list[Heard]]:
    config = _config()
    config.set_speech_synthesis_output_format(speech.SpeechSynthesisOutputFormat.Raw48Khz16BitMonoPcm)
    synthesizer = speech.SpeechSynthesizer(speech_config=config, audio_config=None)
    words: list[Heard] = []
    all_sent = threading.Event()  # the last word times can arrive just after the audio
    done = threading.Event()
    too_long = threading.Event()
    arriving = threading.Event()

    def on_word(event):
        if event.boundary_type != speech.SpeechSynthesisBoundaryType.Word:
            return
        # Azure sometimes joins words around a symbol: "&amp; सब". Share the time between them.
        texts = html.unescape(event.text).split()
        start = event.audio_offset / 1e7
        each = event.duration.total_seconds() / max(1, len(texts))
        words.extend(Heard(t, start + i * each, start + (i + 1) * each) for i, t in enumerate(texts))

    def give_up():  # the SDK itself would wait for weeks
        if done.wait(min(seconds, SILENCE)) or (arriving.is_set() and done.wait(max(0, seconds - SILENCE))):
            return
        too_long.set()
        stops = []
        while True:  # the SDK can miss a stop that comes just before the start, so repeat it
            with contextlib.suppress(RuntimeError):
                stops.append(synthesizer.stop_speaking_async())
            if done.wait(1):
                break
        for stop in stops:
            with contextlib.suppress(RuntimeError):
                stop.get()  # gives its memory back; it can block, but here nobody waits for it

    synthesizer.synthesis_word_boundary.connect(on_word)
    synthesizer.synthesizing.connect(lambda _: arriving.set())
    synthesizer.synthesis_completed.connect(lambda _: all_sent.set())
    threading.Thread(target=give_up, daemon=True).start()
    try:
        result = synthesizer.speak_ssml_async(ssml).get()
    finally:
        done.set()
    if result.reason == speech.ResultReason.SynthesizingAudioCompleted and result.audio_data:
        all_sent.wait(2)
        return result.audio_data, list(words)
    # Once sound has arrived, there is no new try: it could be billed again.
    if too_long.is_set():
        if not arriving.is_set():
            raise _Failed("no answer in time.", retry=True)
        raise _Failed(f"it did not finish in {TIMEOUT} seconds.", retry=False)
    details = result.cancellation_details
    if not details:
        raise _Failed("it returned no audio.", retry=False)
    failure = _failure(details.error_code, details.error_details)
    failure.retry &= not arriving.is_set()
    raise failure


def listen(audio: bytes, locale: str) -> tuple[list[Heard], _Failed | None]:
    """Run the audio through speech recognition to learn when each word was said.

    The audio is already paid for, so this never raises. If Azure keeps failing it returns what was heard
    so far, maybe nothing, and the problem. The caller estimates the rest.
    """
    best: list[Heard] = []
    problem = None
    for seconds in _tries():
        try:
            words, latest = _listen_once(audio, locale, seconds)
        except RuntimeError as error:  # how the SDK reports its own failures
            words, latest = [], _Failed(str(error), retry=True)
        # Too many calls at once can end with no error but words missing, so hearing nothing, or less than
        # a try that was cut short, is worth a retry.
        if words and not latest and len(words) >= len(best):
            return words, None
        best = max(best, words, key=len)
        if latest:
            problem = latest
            log.warning("recognition stopped: %s", problem)
            if not problem.retry:
                break
    return best, problem


def _listen_once(audio: bytes, locale: str, seconds: float) -> tuple[list[Heard], _Failed | None]:
    """Return the words, and the problem if Azure did not listen to the end."""
    config = _config()
    config.speech_recognition_language = locale
    config.request_word_level_timestamps()
    config.set_profanity(speech.ProfanityOption.Raw)
    stream = speech.audio.PushAudioInputStream(
        speech.audio.AudioStreamFormat(samples_per_second=SAMPLE_RATE, bits_per_sample=16, channels=1)
    )
    recognizer = speech.SpeechRecognizer(config, speech.audio.AudioConfig(stream=stream))
    words: list[Heard] = []
    problems: list[_Failed] = []
    stopped = threading.Event()
    explained = threading.Event()  # "canceled" says why it stopped, and can come after "session stopped"

    def on_result(event):
        for best in (json.loads(event.result.json or "{}").get("NBest") or [])[:1]:
            for word in best.get("Words") or []:
                start = max(0.0, word["Offset"] / 1e7 - LEAD_IN - RECOGNITION_LAG)
                words.append(Heard(word["Word"], start, start + word["Duration"] / 1e7))

    def on_cancel(event):
        details = event.cancellation_details
        if details.reason == speech.CancellationReason.Error:
            problems.append(_failure(details.code, details.error_details))
        explained.set()
        stopped.set()

    def stop():
        with contextlib.suppress(RuntimeError):  # the words are already here
            recognizer.stop_continuous_recognition_async().get()

    recognizer.recognized.connect(on_result)
    recognizer.canceled.connect(on_cancel)
    recognizer.session_stopped.connect(lambda _: stopped.set())
    recognizer.start_continuous_recognition_async().get()
    try:
        stream.write(bytes(LEAD_IN * BYTES_PER_SECOND))
        stream.write(audio)
        stream.write(bytes(BYTES_PER_SECOND // 2))  # half a second of silence closes the last word
        stream.close()
        # Listening takes about half as long as the audio (measured).
        if not (stopped.wait(min(seconds, SILENCE + len(audio) / BYTES_PER_SECOND)) and explained.wait(2)):
            problems.append(_Failed("no answer in time", retry=True))
    finally:
        # Only if it still runs: stopping it twice, or on a dead connection, takes the SDK 10 more seconds.
        if not stopped.is_set():
            threading.Thread(target=stop, daemon=True).start()
    return list(words), problems[0] if problems else None
