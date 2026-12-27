"""Paid speech, kept for a day.

If a run fails, or the user changes one line of a story, the other lines come from here: the same sound, not billed
again. One file per line of the script, in the temp folder.
"""

import contextlib
import hashlib
import json
import tempfile
import time
import uuid
from pathlib import Path

from .timing import Heard

FOLDER = Path(tempfile.gettempdir()) / "baba-voice-mcp"
ONE_DAY = 24 * 60 * 60


def _file(ssml: str) -> Path:
    return FOLDER / f"{hashlib.sha256(ssml.encode()).hexdigest()}.speech"


def load(ssml: str) -> tuple[bytes, list[Heard]] | None:
    try:
        words, audio = _file(ssml).read_bytes().split(b"\n", 1)
        kept = audio, [Heard(*word) for word in json.loads(words)]
    except (OSError, ValueError, TypeError):
        return None
    with contextlib.suppress(OSError):
        _file(ssml).touch()  # it is deleted a day after its last use
    return kept


def store(ssml: str, audio: bytes, words: list[Heard]) -> None:
    """Keeping is only a help, so a full disk is no reason to fail."""
    file = _file(ssml)
    part = file.with_suffix(f".{uuid.uuid4().hex}")
    with contextlib.suppress(OSError):
        FOLDER.mkdir(exist_ok=True)
        part.write_bytes(json.dumps(words).encode() + b"\n" + audio)
        part.replace(file)
    with contextlib.suppress(OSError):  # Windows refuses to replace a file that another run is reading
        part.unlink(missing_ok=True)


def drop_old() -> None:
    with contextlib.suppress(OSError):
        for file in FOLDER.iterdir():
            with contextlib.suppress(OSError):
                if time.time() - file.stat().st_mtime > ONE_DAY:
                    file.unlink()
