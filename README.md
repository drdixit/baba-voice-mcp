# baba-voice-mcp

An MCP server that turns a script into a voiceover. It uses Azure Speech, gives each line its own emotion, and
tells you when every word is spoken, so subtitles can light up word by word.

This server is developed inside [baba-video-generator](https://github.com/drdixit/baba-video-generator), in the folder
`mcp/baba-voice-mcp`. Both copies are always equal.

One call gives you four files:

| File | What it is for |
|---|---|
| `story.wav` | The whole voiceover (48 kHz) |
| `story.words.json` | `[{"id": "w0", "text": "रात", "start": 0.02, "end": 0.3, "line": 1}, ...]` in seconds, for HyperFrames or your own code |
| `story.captions.json` | The same words in the `Caption` format of `@remotion/captions` |
| `story.srt` | Subtitles of up to 4 words for Premiere Pro and other editors |

## Setup

You need [uv](https://docs.astral.sh/uv/) and an Azure Speech resource (Azure portal > create "Speech service" >
Keys and Endpoint). The emotional Hindi voices were tested in the `centralindia` region.

```
git clone https://github.com/drdixit/baba-voice-mcp
cd baba-voice-mcp
uv sync --no-dev
copy .env.example .env
```

(On Mac and Linux use `cp` for the last line.) Put your key and region in `.env`. Git ignores that file.

**Claude Code**

```
claude mcp add baba-voice -s user "--" uv --directory C:/path/to/baba-voice-mcp run --no-dev baba-voice-mcp
```

**Antigravity and other clients** (in their MCP config file)

```json
{
  "mcpServers": {
    "baba-voice": {
      "command": "uv",
      "args": ["--directory", "C:/path/to/baba-voice-mcp", "run", "--no-dev", "baba-voice-mcp"]
    }
  }
}
```

You can also set `AZURE_SPEECH_KEY` and `AZURE_SPEECH_REGION` in the client's `env` block. Those win over `.env`.

## Tools

**`list_voices(language)`** shows the voices of a language and their emotions.

**`make_voiceover(lines, output, voice, speed, overwrite)`** makes the files. A line looks like this:

```json
{"text": "मेरा phone अचानक बजने लगा।", "emotion": "fearful", "pause_after": 0.6, "caption": "Mera phone achanak bajne laga"}
```

Only `text` is required. A line can also have its own `voice` and `speed`. `caption` is what the viewer sees when it
should differ from what the voice reads. It needs the same number of words, counted by spaces. "₹ 500" is one word
and "गया।फिर" is two. A lone emoji, dash or % does not count, but a lone & + = @ or currency sign does.
Emojis are shown, but not spoken. Only the number of 1️⃣ is.

To change one line, make the voiceover again with `overwrite`. Every spoken line stays in your temp folder for a day
after its last use, so the lines you did not change sound the same and are not billed again. This also helps when a run
fails.

If you do not like how a line sounds, set `"new_take": true` on it. Remove it again in the next call, or that line is
spoken and billed once more.

## Good Hindi voices

| Voice | Emotions |
|---|---|
| `hi-IN-Kavya:MAI-Voice-2.1` (default), `hi-IN-Priya:MAI-Voice-2.1`, `hi-IN-Dhruv:MAI-Voice-2.1` | 18, such as fearful, whispering, shouting, excited, sad |
| the same names ending in `-Flash` | the same 18, cheaper |
| `hi-IN-SwaraNeural` | cheerful, empathetic, newscast |
| `hi-IN-MadhurNeural` | none |

The MAI voices are in preview at Azure, so they can change.

## How the word times work

Classic voices such as Swara report the time of each word, and the server uses that. The emotional voices report
nothing. For those, the server sends the finished audio through Azure speech recognition and matches what it heard to
your script. The spelling always comes from your script.

I checked this second method against the real times of Swara and Madhur, on 1,759 words of Hindi and Hinglish. It was
off by 0.03 seconds on average, and 97 of 100 words were within 0.1 seconds. No word was off by 0.5 seconds or more
without a warning.

If a word was not heard clearly, its time is estimated and the result usually has a warning that names the word. This
happens most with whispering. A number also gets a warning when the wrong number was heard. A wrong time without
a warning is rare. It can happen when Azure misses the first part of a word or number.

## Cost

Azure bills the characters you speak. With the emotional voices it also bills the seconds of audio for speech
recognition. Check the [Azure price page](https://azure.microsoft.com/pricing/details/speech/) for your region. Azure's
free tier (F0) is not for commercial use, so use the paid tier (S0) for videos that earn money.

## Development

```
uv run pytest            # fast tests, no Azure
uv run pytest -m live    # calls Azure with your key, costs a few paise
uv run ruff check .
```

## License

MIT
