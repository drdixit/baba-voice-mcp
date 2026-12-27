"""Match the words of a script to the words a speech service timed.

No Azure code here, only lists of words and seconds.
"""

import re
import unicodedata
from collections.abc import Iterator
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import pairwise
from typing import NamedTuple

UNKNOWN = 0.5  # distance of two words that cannot be compared, like "25" and "पच्चीस"; real matches are nearer
GAP = 0.7  # cost of leaving a word unmatched; two gaps cost more than one bad match
MOST_NUMBER_WORDS = 12
SAME = 0.25  # words are only joined if together they are nearly the same as the other side
SYMBOL = 4  # a spoken "&" or "%" takes about as long as four letters
MOST_PIECES = 6  # heard words that can be one script word, like "I R C T C" or "धीरे-धीरे"
NUMBER_GOES_ON = 0.1  # "100%" is one word in the script, but is spoken as three: एक सौ परसेंट
ONE_MORE_NUMBER = 0.35  # only if it is not the right number already, so the voice or Azure made a mistake
NUMBER_ENDS = 0.6  # the "रुपये" of "₹500" is spoken too, but is not a number word
# Azure reads them out loud: 😱 is "डर से चिल्लाता चेहरा".
EMOJI = re.compile(
    "(?:[\u203c\u2049\u2139\u2194-\u21aa\u231a\u231b\u23e9-\u23fa\u2328\u23cf\u24c2\u25a0-\u25ff\u2600-\u2775\u2794-\u27bf\u2934\u2935\u2b00-\u2bff\u3030\u303d\u3297\u3299\ufe0f\u20e3\U0001f000-\U0001faff\U000e0020-\U000e007f]\u200d?)+"
)
# The words for 0, 1, 2 and so on.
COUNTING = (
    """
    शून्य एक दो तीन चार पाँच छह सात आठ नौ दस ग्यारह बारह तेरह चौदह पंद्रह सोलह सत्रह अठारह उन्नीस बीस
    इक्कीस बाईस तेईस चौबीस पच्चीस छब्बीस सत्ताईस अट्ठाईस उनतीस तीस इकतीस बत्तीस तैंतीस चौंतीस पैंतीस छत्तीस सैंतीस
    अड़तीस उनतालीस चालीस इकतालीस बयालीस तैंतालीस चौवालीस पैंतालीस छियालीस सैंतालीस अड़तालीस उनचास पचास इक्यावन बावन
    तिरपन चौवन पचपन छप्पन सत्तावन अट्ठावन उनसठ साठ इकसठ बासठ तिरसठ चौंसठ पैंसठ छियासठ सड़सठ अड़सठ उनहत्तर सत्तर
    इकहत्तर बहत्तर तिहत्तर चौहत्तर पचहत्तर छिहत्तर सतहत्तर अठहत्तर उनासी अस्सी इक्यासी बयासी तिरासी चौरासी पचासी
    छियासी सत्तासी अट्ठासी नवासी नब्बे इक्यानवे बानवे तिरानवे चौरानवे पचानवे छियानवे सत्तानवे अट्ठानवे निन्यानवे
    """,
    """
    zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen
    eighteen nineteen
    """,
    """
    zeroth first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth fourteenth
    fifteenth sixteenth seventeenth eighteenth nineteenth
    """,
    """
    ज़ीरो वन टू थ्री फोर फाइव सिक्स सेवन एट नाइन टेन इलेवन ट्वेल्व थर्टीन फोर्टीन फिफ्टीन सिक्सटीन सेवनटीन एटीन नाइनटीन
    """,
)
OTHER_NUMBERS = {
    "twenty twentieth ट्वेंटी": 20,
    "thirty thirtieth थर्टी": 30,
    "forty फोर्टी": 40,
    "चवालीस": 44,  # Azure writes these three in two ways
    "निन्यानवें": 99,
    "fifty फिफ्टी पच्चास": 50,
    "sixty सिक्सटी": 60,
    "seventy सेवेंटी": 70,
    "eighty एटी": 80,
    "ninety नाइंटी": 90,
    "सौ hundred हंड्रेड": 100,
    "हज़ार thousand थाउजेंड": 1000,
    "लाख lakh": 100_000,
    "million मिलियन": 1_000_000,
    "करोड़ crore": 10_000_000,
    "अरब billion बिलियन": 1_000_000_000,
}
SPOKEN_SYMBOLS = {  # and what people say for them
    "&": ("and", "एंड", "और"),
    **(
        MONEY := {
            "₹": ("rupees", "rupee", "रुपए", "रुपया"),
            "$": ("dollars", "dollar", "डॉलर"),
            "€": ("euros", "यूरो"),
            "£": ("pounds", "पाउंड"),
        }
    ),
    "@": ("at", "attherate"),
    "+": ("plus", "और"),
    "=": ("equals", "बराबर"),
}
INNER_SYMBOLS = (  # "abc@gmail.com" is said "abc at gmail dot com"
    (r"(?<=\w)@(?=\w)", "at"),
    (r"(?<=[A-Za-z\d]{2})\.(?=[A-Za-z]{2,3}\b)", "dot"),
)
SHORT_WORDS = {"one": "वन", "two": "टू", "the": "द", "who": "हू"}  # too short to be known by their sound
LETTERS = dict(  # how "AC" is said: ए सी
    zip(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        "ए बी सी डी ई एफ जी एच आई जे के एल एम एन ओ पी क्यू आर एस टी यू वी डब्ल्यू एक्स वाई जेड".split(),  # noqa: SIM905
        strict=True,
    )
)
SOUNDS = (  # rough: enough to see that "message" and "मैसेज" are the same word
    ("ph", "f"),
    ("sh", "s"),
    ("ch", "C"),
    ("ck", "k"),
    ("c(?=[eiy])", "s"),
    ("c", "k"),
    ("g(?=[eiy])", "j"),
    ("x", "ks"),
    ("q", "k"),
    ("w", "v"),
    ("z", "j"),
    ("^[aeiouhy]+", "V"),
    ("[aeiouhy]", ""),
    (r"(.)\1+", r"\1"),
)


class Heard(NamedTuple):
    text: str
    start: float
    end: float


class Timed(NamedTuple):
    words: list[tuple[float, float]]  # (start, end) for every script word
    guessed: list[int]  # positions of words that were not clearly heard, so their time is an estimate
    extra: list[str]  # words heard after the script had ended


def _is_word(token: str) -> bool:
    return any(c.isalnum() or c in SPOKEN_SYMBOLS for c in token)


def split_words(text: str) -> list[str]:
    """Split on spaces. A lone "-", "%" or emoji stays with the word before it, and the ₹ of "₹ 500" with its number."""
    words: list[str] = []
    prefix = ""
    # "गया।फिर" is two words, but the quote mark of "रुको।" belongs to its word.
    text = re.sub(rf"([।॥])(?=\S*[\w{''.join(SPOKEN_SYMBOLS)}])", r"\1 ", text)
    text = re.sub(rf"(?<=\S)({EMOJI.pattern})(?=\w)", r"\1 ", text)  # so is "गया😱फिर"
    for token in re.findall(rf"[^\w\s]*[{''.join(MONEY)}]\s+\d\S*|\S+", text):
        token = " ".join(token.split())
        if _is_word(token):
            words.append(prefix + token)
            prefix = ""
        elif words:
            words[-1] += " " + token
        else:
            prefix += token + " "
    return words


def _plain(word: str) -> str:
    """Lower case, no punctuation, and one spelling for Hindi words that are written two ways, like गई and गयी."""
    word = unicodedata.normalize("NFD", word.casefold())
    for one, other in (("\u093c", ""), ("ँ", "ं"), ("ः", "ह"), ("यी", "ई"), ("ये", "ए")):
        word = word.replace(one, other)
    return "".join(str(int(c)) if c.isdecimal() else c for c in word if unicodedata.category(c)[0] in "LMN")


def _latin(letter: str) -> str:
    """The Latin letters of a letter from another alphabet, from its Unicode name: "फ" is "... LETTER PHA"."""
    if letter.isascii():
        return letter
    name = unicodedata.name(letter, "").split()
    if "LETTER" in name:
        return "cha" if name[-1] == "CA" else name[-1].lower()
    return "n" if name and name[-1] in ("ANUSVARA", "CANDRABINDU") else ""


def _sound(word: str) -> str:
    """The consonants you hear, and a V for a vowel in front: "phone" and "फ़ोन" are "fn", "OTP" and "ओटीपी" are "Vtp"."""
    word = "".join(map(_latin, word))
    for pattern, sound in SOUNDS:
        word = re.sub(pattern, sound, word)
    return word


def _script(word: str) -> str:
    """A script word as it is compared: a lone symbol stays a symbol, and "PhD" becomes "PHD"."""
    for symbol, name in INNER_SYMBOLS:
        word = re.sub(symbol, name, word)
    plain = "&".join(map(_plain, word.split("&"))).strip("&") or next(c for c in word if c in SPOKEN_SYMBOLS)
    return plain.upper() if any(c.isupper() for c in word) else plain


def _ways(word: str) -> tuple[str, ...]:
    """The ways a script word can be said. "AC" is said letter by letter, "NASA" is not."""
    if word in SPOKEN_SYMBOLS:
        return word, *SPOKEN_SYMBOLS[word]
    word = re.sub(r"(?<=\D)\d+$", "", word)  # the "20" of "G20" is matched as a number
    small = word.lower()
    ways = [small.replace("&", "and"), small.replace("&", "n")] if "&" in small else [small]
    if small in SHORT_WORDS:
        ways.append(SHORT_WORDS[small])
    if word.isupper():
        ways.append("".join(LETTERS.get(c, c) for c in word.replace("&", "N")))
    return tuple(ways)


VALUES = {_plain(word): value for words in COUNTING for value, word in enumerate(words.split())}
VALUES |= {_plain(word): value for words, value in OTHER_NUMBERS.items() for word in words.split()}
UNITS = {"बटा", "परसेंट", "प्रतिशत", "percent"}.union(*MONEY.values())  # said with a number, but have no value
NUMBER_WORDS = VALUES.keys() | set(map(_plain, UNITS))


@lru_cache(maxsize=10_000)
def _digits(*said: str) -> str:
    """The digits of a spoken number: "2024" for "two thousand twenty four" and for "twenty twenty four"."""
    if any(c.isdigit() for c in "".join(said)):  # classic voices report "₹500" as it is written
        return "".join(c for c in "".join(said) if c.isdigit())
    parts: list[int] = []  # "10.5" and "50-50" have two parts, and "1990" can be read as 1 9 9 0
    big = small = 0  # what is before and after the last "thousand" of this part
    new_part = True
    for word in said:
        value = VALUES.get(word)
        if value is None:
            new_part = new_part or word not in ("and", "और")  # the "से" of "दो सौ से तीन सौ"
            continue
        # "twenty" has room for a "four", but not for another "twenty".
        room = (
            0
            if not big + small
            else 100
            if not small % 100
            else 10
            if small % 100 >= 20 and not small % 10
            else 0
        )
        if new_part or (value < 100 and (value >= room or not value)):
            parts.append(0)
            big = small = 0
            new_part = False
        if value > 100:
            big, small = big + max(1, small) * value, 0
        elif value == 100:
            small = max(1, small) * 100
        else:
            small += value
        parts[-1] = big + small
    return "".join(map(str, parts))


@lru_cache(maxsize=10_000)
def _distance(script: str, heard: str) -> float:
    """0 for the same word, 1 for words with nothing in common."""
    if script in SPOKEN_SYMBOLS and heard[:1].isdigit():  # "=" is never spoken as "1"
        return 1.0
    return min(_compare(way, heard) for way in _ways(script))


@lru_cache(maxsize=10_000)
def _compare(one: str, heard: str) -> float:
    number = heard in NUMBER_WORDS
    if one[0].isdigit() or heard[0].isdigit():
        return UNKNOWN
    if one[0].isascii() != heard[0].isascii():
        one, heard = _sound(one), _sound(heard)
    distance = 1 - SequenceMatcher(None, one, heard, autojunk=False).ratio()
    # The "परसेंट" of "100%" must not go to a missed "guarantee" just because they sound a bit alike.
    return 1.0 if number and distance > SAME else distance


def _same_number(word: str, said: list[str]) -> bool:
    """Whether the number words in `said` are the number that is written in a script word."""
    ends = re.split(r"(?<=\d)[-–](?=[₹$]?\d)", word, maxsplit=1)  # some voices say "200-300" without a "to"
    if len(ends) == 2 and any(
        _same_number(ends[0], said[:n]) and _same_number(ends[1], said[n:]) for n in range(1, len(said))
    ):
        return True
    if ":" in word:  # "05:30" and "10:05" are said without the zeros
        word = re.sub(r"(?<!\d)0(?=\d)", "", word)
    written, spoken = "".join(str(int(c)) for c in word if c.isdecimal()), _digits(*said)
    if re.search(r"[.:]\d", word):  # "5:00" is said "five", and "₹2.5" is said "two rupees fifty"
        return written.rstrip("0") == spoken.rstrip("0")
    return written == spoken


def _pair(words: list[str], script: list[str], heard: list[Heard]) -> list[tuple[range, range]]:
    """Cheapest in-order pairing of two word lists (edit distance), as (script positions, heard positions).

    A number can take several heard words. Two words can also be heard as one ("कर के" as "करके"), and one as
    several ("T-shirt" as "टी शर्ट"), but only if they fit better together than with one of them left out.
    """
    said = [_script(h.text).lower() for h in heard]
    number = [any(c.isdecimal() for c in word) for word in script]
    # In "2024, 75%" the pause tells where one number ends and the next begins.
    pause = [0.0] + [max(0.0, b.start - a.end) for a, b in pairwise(heard)]

    def goes_on(i: int, j: int) -> float:
        """Cost of heard word j as one more word of script word i."""
        if i < 0:
            return GAP
        # The "प्लस" of "A+", and the "रुपए" of "₹2 लाख करोड़", which is said at the end.
        near = [s for w in words[max(0, i - 2) : i] for s in w if s in MONEY]
        symbols = [s for s in SPOKEN_SYMBOLS if s in words[i] or s in near]
        if any(_distance(s, said[j]) < SAME for s in symbols):
            return NUMBER_GOES_ON
        if not number[i]:
            return GAP
        if said[j] in VALUES:
            return min(GAP, pause[j] + ONE_MORE_NUMBER)
        if said[j] in NUMBER_WORDS or said[j] == "and":
            return min(GAP, pause[j] + NUMBER_GOES_ON)
        # Only "10k", "3rd", "25°C", "2.5" and "3:30" have more words. The word after "part 2" is an extra word.
        return min(GAP, pause[j] + NUMBER_ENDS) if re.search(r"[^\W\d]|[.:]\d", words[i]) else GAP

    def moves(i: int, j: int) -> Iterator[tuple[float, int, int]]:
        """Every way to end at script word i and heard word j: cost, script words used, heard words used."""
        if j:  # comes first, so that of two equal words the earlier one is taken
            yield goes_on(i - 1, j - 1), 0, 1
        if i and j:
            for n in range(1, min(j, MOST_NUMBER_WORDS) + 1) if script[i - 1][0].isdigit() else ():
                pieces = said[j - n : j]
                # "#1" is said "number one", and classic voices report the "₹" and "500" of "₹ 500".
                starts = pieces[0] in VALUES or pieces[0] in words[i - 1] or "#" in words[i - 1]
                ends = pieces[-1] in VALUES or pieces[-1][0].isdigit()
                if starts and ends and _same_number(words[i - 1], pieces):
                    yield 0, 1, n
            alone = _distance(script[i - 1], said[j - 1])
            yield alone, 1, 1
            if i > 1:
                if script[i - 2] == "&" and alone < UNKNOWN:  # Azure hears "& music" as one long "music"
                    yield alone + UNKNOWN, 2, 1
                elif script[i - 2].isascii() == script[i - 1].isascii():
                    # By sound for "Check Out", by letters for "AI, EMI", which sounds the same as "EMI" alone.
                    for way in (0, -1):
                        both, before, after = (
                            _compare(_ways(word)[way], said[j - 1])
                            for word in (script[i - 2] + script[i - 1], script[i - 2], script[i - 1])
                        )
                        if both < min(SAME, before, after):
                            yield both, 2, 1
            for n in range(2, min(j, MOST_PIECES) + 1):
                pieces = said[j - n : j]
                fewer = "".join(pieces[1:]), "".join(pieces[:-1]), *pieces
                for way in _ways(script[i - 1]):
                    together = _compare(way, "".join(pieces))
                    if together <= SAME and together < min(_compare(way, text) for text in fewer):
                        yield together, 1, n
        if i:
            yield GAP, 1, 0

    best = {(0, 0): (0.0, 0, 0)}
    for i in range(len(script) + 1):
        for j in range(len(heard) + 1):
            if i or j:
                options = [(best[i - a, j - b][0] + cost, a, b) for cost, a, b in moves(i, j)]
                best[i, j] = min(options, key=lambda option: option[0])

    pairs = []
    i, j = len(script), len(heard)
    while i or j:
        _, a, b = best[i, j]
        if a and b:
            pairs.append((range(i - a, i), range(j - b, j)))
        elif b and goes_on(i - 1, j - 1) < GAP:
            pairs.append((range(i - 1, i), range(j - 1, j)))
        i, j = i - a, j - b
    return pairs[::-1]


def time_words(words: list[str], heard: list[Heard], duration: float, check_numbers: bool = True) -> Timed:
    """Give every script word a start and end. Words that were not heard share the space around them.

    Switch off `check_numbers` for a language whose number words are not in the lists above.
    """
    heard = [h for h in heard if _is_word(h.text)]  # classic voices report a lone "-" too
    script = [_script(word) for word in words]
    letters = [SYMBOL if word in SPOKEN_SYMBOLS else len(word) for word in script]
    pairs = _pair(words, script, heard)
    start: dict[int, float] = {}
    end: dict[int, float] = {}
    clear = set()
    latest = 0.0
    for mine, theirs in pairs:
        latest = min(max(heard[theirs[0]].start, latest), duration)  # in order and inside the audio, always
        until = min(max(heard[theirs[-1]].end, latest), duration)
        per_letter = (until - latest) / sum(letters[i] for i in mine)
        for i in mine:
            start.setdefault(i, latest)
            end[i] = until
            if i != mine[-1]:  # two words heard as one share its time
                latest = min(latest + per_letter * letters[i], until)
        if (
            _distance(
                "".join(script[i] for i in mine), "".join(_script(heard[j].text).lower() for j in theirs)
            )
            <= UNKNOWN
        ):
            clear.update(mine)

    said = [(i, j) for mine, theirs in pairs for i in mine for j in theirs]
    for (i, j), (after, k) in pairwise(said):
        if k > j + 1:  # something between these two was said that is not in the script
            clear -= {i, after}
    for i, word in enumerate(script):  # a number is only clear if the right number was said
        spoken = [_script(heard[j].text).lower() for n, j in said if n == i]
        has_number = word[0].isdecimal() or any(w in NUMBER_WORDS for w in spoken)  # "WW2" can be one word
        if (
            check_numbers
            and has_number
            and any(c.isdecimal() for c in word)
            and not _same_number(words[i], spoken)
        ):
            clear.discard(i)
    if said and said[0][1] > 0:
        clear.discard(said[0][0])

    for i, after in pairwise(sorted(start)):
        end[i] = min(end[i], start[after])

    last = pairs[-1][1][-1] if pairs else len(heard) - 1
    extra = [h.text for h in heard[last + 1 :]]

    i = 0
    while i < len(words):
        if i in start:
            i += 1
            continue
        first = i
        stop = next((k for k in range(i, len(words)) if k in start), len(words))
        left = end[i - 1] if i else 0.0
        right = start[stop] if stop < len(words) else duration
        if right - left < 0.1 * (stop - i):  # no room: share the time of a neighbour too
            if stop < len(words):  # the missing word is mostly heard as the beginning of the next one
                clear.discard(stop)
                stop, right = stop + 1, end[stop]
            elif i:
                clear.discard(i - 1)
                first, left = i - 1, start[i - 1]
        per_letter = (right - left) / sum(letters[first:stop])
        for k in range(first, stop):
            start[k] = left
            left = min(left + per_letter * letters[k], right)
            end[k] = left
        i = stop

    times = []
    for i in range(len(words)):
        limit = start[i + 1] if i + 1 < len(words) else duration
        times.append((start[i], max(start[i], min(end[i], limit))))
    return Timed(times, [i for i in range(len(words)) if i not in clear], extra)
