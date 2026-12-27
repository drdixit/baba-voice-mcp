import random

import pytest

from baba_voice_mcp.timing import Heard, split_words, time_words


def heard(*words):
    return [Heard(text, start, start + 0.2) for text, start in words]


def starts(result):
    return [round(start, 2) for start, _ in result.words]


def test_split_words_keeps_unspoken_symbols_with_their_word():
    assert split_words("— डर गए 😱 क्या ?") == ["— डर", "गए 😱", "क्या ?"]
    assert split_words("चाय & coffee") == ["चाय", "&", "coffee"]
    assert split_words("... 😱") == []
    assert split_words("बस ₹ 500 या 500 ₹") == ["बस", "₹ 500", "या", "500", "₹"]
    assert split_words("500🔥लोग गया😱फिर ❤️‍🔥") == ["500🔥", "लोग", "गया😱", "फिर ❤️‍🔥"]
    assert split_words('"₹ 500" (₹ 20) + ₹5') == ['"₹ 500"', "(₹ 20)", "+", "₹5"]


def test_english_words_match_even_when_heard_in_hindi_letters():
    result = time_words(
        ["मेरा", "phone", "अचानक", "बजा।"],
        heard(("मेरा", 0), ("फ़ोन", 0.3), ("अचानक", 0.7), ("बजा", 1.2)),
        2,
    )
    assert starts(result) == [0, 0.3, 0.7, 1.2]
    assert result.guessed == []
    assert result.extra == []


def test_missed_words_share_the_gap():
    result = time_words(["कहा,", "भाई,", "laptop", "और"], heard(("कहा", 0), ("और", 2.2)), 3)
    assert 0.2 <= result.words[1][0] < result.words[2][0] < 2.2
    assert result.guessed == [1, 2]


def test_missed_word_without_a_gap_takes_time_from_the_word_after():
    result = time_words(["एक", "दो", "तीन"], [Heard("एक", 0, 0.6), Heard("तीन", 0.6, 1)], 1)
    assert starts(result)[:2] == [0, 0.6]  # Azure hears "& music" as one long "music"
    assert 0.6 < result.words[2][0] < 1
    assert result.guessed == [1, 2]


def test_split_and_extra_heard_words():
    result = time_words(
        ["laptop", "बंद", "धीरे-धीरे"],
        heard(("लैप", 0), ("टॉप", 0.3), ("बंद", 0.6), ("धीरे", 1), ("धीरे", 1.3), ("डॉट", 2)),
        3,
    )
    assert starts(result) == [0, 0.6, 1]
    assert round(result.words[2][1], 2) == 1.5
    assert result.extra == ["डॉट"]


def test_nothing_heard_still_gives_times_in_order():
    result = time_words(["एक", "दो", "तीन"], [], 1.5)
    flat = [t for pair in result.words for t in pair]
    assert flat == sorted(flat) and flat[0] == 0 and flat[-1] <= 1.5
    assert result.guessed == [0, 1, 2]


def test_symbol_words_keep_their_place():
    result = time_words(["चाय", "&", "coffee"], heard(("चाय", 0), ("एंड", 0.4), ("कॉफी", 0.8)), 1.2)
    assert starts(result) == [0, 0.4, 0.8]


@pytest.mark.parametrize(
    "pair",
    [
        "phone फ़ोन",
        "laptop लैपटॉप",
        "science साइंस",
        "message मैसेज",
        "channel चैनल",
        "group ग्रुप",
        "YouTube यूट्यूब",
        "music म्यूज़िक",
        "password पासवर्ड",
        "Facebook फेसबुक",
        "delivery डिलीवरी",
        "confirm कन्फर्म",
        "video वीडियो",
        "WhatsApp व्हाट्सएप",
        "follow फॉलो",
        "service सर्विस",
        "screen स्क्रीन",
        "order ऑर्डर",
        "charger चार्जर",
        "phone ફોન",
    ],
)
def test_english_words_are_known_by_their_sound(pair):
    word, said = pair.split()
    assert time_words([word], [Heard(said, 0, 1)], 1).guessed == []


def test_a_different_word_is_reported():
    assert time_words(["blue"], [Heard("शर्ट", 0, 1)], 1).guessed == [0]
    assert time_words(["रात", "घर"], heard(("फिल्म", 0), ("घर", 0.5)), 1).guessed == [0]
    result = time_words(["मेरा", "laptop", "charger"], heard(("मेरा", 0), ("चार्जर", 1)), 2)
    assert starts(result)[2] == 1 and result.guessed == [1]


def test_bad_times_from_azure_are_put_in_order_and_inside_the_audio():
    words = ["एक", "दो", "तीन", "चार"]
    odd = [Heard("एक", 0.5, 0.8), Heard("तीन", 0.4, 0.3), Heard("चार", 1.4, 1.6)]
    flat = [t for pair in time_words(words, odd, 1.0).words for t in pair]
    assert flat == sorted(flat) and flat[-1] <= 1.0


def test_random_input_never_breaks_the_order():
    rng = random.Random(7)
    pool = ["एक", "दो", "phone", "25%", "&", "धीरे-धीरे", "घर", "घर"]
    for _ in range(3000):
        words = rng.choices(pool, k=rng.randint(1, 12))
        times = sorted(rng.uniform(0, 5.4) for _ in range(rng.randint(0, 14)))
        odd = [Heard(rng.choice(pool), t, t + rng.uniform(0, 1.5)) for t in times]
        result = time_words(words, odd, 5.0)
        flat = [t for pair in result.words for t in pair]
        assert len(result.words) == len(words)
        assert flat == sorted(flat) and flat[0] >= 0 and flat[-1] <= 5.0 + 1e-9


def test_a_number_is_heard_as_several_words():
    said = heard(("फ़ोन", 0), ("एक", 0.4), ("सौ", 0.7), ("परसेंट", 1), ("डेड", 1.4), ("है", 1.8))
    result = time_words(["phone", "100%", "dead", "है"], said, 2)
    assert starts(result) == [0, 0.4, 1.4, 1.8]
    assert round(result.words[1][1], 2) == 1.2
    assert result.guessed == []


def test_the_pause_separates_two_numbers():
    said = heard(
        ("in", 0),
        ("twenty", 0.2),
        ("twenty", 0.4),
        ("four", 0.6),
        ("seventy", 1.2),
        ("five", 1.4),
        ("of", 1.6),
    )
    assert starts(time_words(["In", "2024,", "75", "of"], said, 2)) == [0, 0.2, 1.2, 1.6]


def test_a_word_that_shares_its_time_is_reported_too():
    result = time_words(["एक", "रात"], [Heard("रात", 0, 0.6)], 1)
    assert 0 == result.words[0][0] < result.words[1][0]
    assert result.guessed == [0, 1]


def test_english_word_with_a_hyphen_heard_as_one_word():
    result = time_words(["Wi-Fi", "off"], [Heard("वाईफाई", 0, 0.4), Heard("ऑफ", 0.45, 0.9)], 1)
    assert starts(result) == [0, 0.45] and result.guessed == []
    said = heard(("टी", 0), ("शर्ट", 0.2), ("सेल", 0.5), ("है", 0.9))
    result = time_words(["T-shirt", "sale", "है"], said, 2)
    assert starts(result) == [0, 0.5, 0.9] and result.guessed == []


@pytest.mark.parametrize(
    ("line", "said", "expected", "guessed"),
    [
        ("Wi-Fi follow-up करो", "वाईफाई फॉलो अप करो", [0, 1, 3], []),
        ("मेरा T-shirt blue है", "मेरा टी शर्ट है", [0, 1, None, 3], [2]),
        ("follow-up call करो", "फॉलो अप करो", [0, None, 2], [1]),
        ("24/7 online रहो", "चौबीस बटा सात रहो", [0, None, 3], [1]),
        ("Wi-Fi off करो", "ऑफ करो", [None, 0, 1], [0]),
    ],
)
def test_words_next_to_a_hyphen(line, said, expected, guessed):
    said = [Heard(word, i + 1, i + 1.6) for i, word in enumerate(said.split())]
    result = time_words(split_words(line), said, len(said) + 1)
    for start, right in zip(starts(result), expected, strict=True):
        assert right is None or start == right + 1
    assert result.guessed == guessed


@pytest.mark.parametrize(
    ("line", "said", "expected"),
    [
        ("काम कर के देखो", "काम करके देखो", [0, 1, 1.3, 2]),
        ("ये सब का सब झूठ", "ये सबका सब झूठ", [0, 1, 1.3, 2, 3]),
        ("अब check out करो", "अब चेकआउट करो", [0, 1, 1.4, 2]),
        ("मेरा laptop", "मेरा लैप टॉप", [0, 1]),
        ("कल जाएगा", "कल जाए गा", [0, 1]),
        ("मेरा O.T.P. लो", "मेरा o t p लो", [0, 1, 4]),
        ("मेरा O.T.P. लो", "मेरा ओ टी पी लो", [0, 1, 4]),
        ("नया iPhone लो", "नया आई फ़ोन लो", [0, 1, 3]),
        ("ये YouTube खोलो", "ये यू ट्यूब खोलो", [0, 1, 3]),
        ("ये KYC है", "ये के वाई सी है", [0, 1, 4]),
        ("ये CCTV है", "ये सी सी टी वी है", [0, 1, 5]),
        ("मैं AI हूँ", "मैं ए आई हूँ", [0, 1, 3]),
        ("वो CA बना", "वो सीए बना", [0, 1, 2]),
        ("मेरी PhD है", "मेरी पीएचडी है", [0, 1, 2]),
        ("NASA ने कहा", "नासा ने कहा", [0, 1, 2]),
        ("STOP! घर चलो", "स्टॉप घर चलो", [0, 1, 2]),
    ],
)
def test_words_that_azure_joins_or_splits(line, said, expected):
    said = [Heard(word, i, i + 0.6) for i, word in enumerate(said.split())]
    result = time_words(split_words(line), said, len(said))
    assert [round(start, 1) for start in starts(result)] == expected
    assert result.words[-1][1] == said[-1].end
    assert result.guessed == [] and result.extra == []


def test_a_missing_word_is_not_joined_to_its_neighbour():
    result = time_words(["तो", "वो", "बोला"], [Heard("वो", 0.5, 0.8), Heard("बोला", 1, 1.4)], 2)
    assert starts(result) == [0, 0.5, 1] and result.guessed == [0]
    said = [
        Heard("अब", 0, 0.4),
        Heard("करते", 1.2, 1.5),
        Heard("हैं", 1.6, 1.9),
    ]  # "check out" sounds a bit like करते
    result = time_words(["अब", "check", "out", "करते", "हैं"], said, 2)
    assert result.words[3][0] == 1.2 and result.guessed == [1, 2]


@pytest.mark.parametrize(
    ("line", "said", "guessed"),
    [
        ("24/7 support मिलेगा", "चौबीस बटा सात मिलेगा", [1, 2]),
        ("100% guarantee है", "एक सौ परसेंट है", [1, 2]),
        ("100 साल पहले", "एक सौ पहले", [1, 2]),
        ("100% guarantee है", "एक सौ परसेंट गारंटी है", []),
        ("AI video बनाओ", "एआई वीडियो बनाओ", []),
        ("AI करना था", "करने था", [0, 1]),
        ("बस 20 लोग", "बीस लोग", [0, 1]),
        ("24/7 support है", "चौबीस बटा सात मदद है", [1]),
        ("AI video बनाओ", "मेरा वीडियो बनाओ", [0]),
        ("Hi guys, सुनो", "हाय गाइज सुनो", []),
        ("1 + 1 = 2 है", "एक प्लस एक दो है", [3, 4]),
        ("in the end", "in the and", []),
        ("नाम @ gmail", "नाम जीमेल", [1, 2]),
        ("tea + coffee", "tea coffee", [1, 2]),
        ("25 75 लोग", "twenty five seventy five लोग", []),
        ("3 2 1 चलो", "तीन दो एक चलो", []),
        ("सिर्फ़ ₹500", "सिर्फ पाँच सौ रुपए", []),
        ("₹500 में लो", "पाँच सौ रुपए में लो", []),
        ("₹ 500 में लो", "पाँच सौ रुपए में लो", []),
        ("₹10 करोड़ का घर", "दस करोड़ रुपए का घर", []),
        ("₹10 crore कमाए", "दस रुपए करोड़ कमाए", []),
        ("$5 million कमाए", "पांच डॉलर मिलियन कमाए", []),
        ("₹1 में", "एक रुपया में", []),
        ("ये number one है", "ये नंबर वन है", []),
        ("part two देखो", "पार्ट टू देखो", []),
        ("who is the boss", "हू इज द बॉस", []),
        ("Vitamin C, D लो", "विटामिन सी डी लो", []),
        ("The end", "द एंड", []),
        ("IRCTC पर देखो", "आई आर सी टी सी पर देखो", []),
        ("G20 की बैठक", "जी ट्वेंटी की बैठक", []),
        ("C++ और A+ है", "सी प्लस प्लस और ए प्लस है", []),
        ("A+ grade", "A + grade", []),
        ("tea (& coffee)", "टी कॉफी", []),
        ("नाम = 25", "नाम ट्वेंटी फाइव", [1, 2]),
        ("नाम @ 123", "नाम वन टू थ्री", [1, 2]),
        ("नाम @ gmail", "नाम एट द रेट जीमेल", []),
        ("COVID-19 2020 में", "कोविड नाइनटीन ट्वेंटी ट्वेंटी में", []),
        ("100% सच", "परसेंट सच", [0]),
        ("₹500 में", "पाँच रुपए में", [0]),
        ("In 2024, 75% of", "in two and twenty four seventy five percent of", [1]),
        ("₹1.5 लाख करोड़ का", "एक दशमलव पांच लाख करोड़ रुपए का", []),
        ("ये #1 trick है", "ये नंबर एक ट्रिक है", []),
        ("2 part चाहिए", "दो पांच चाहिए", [1]),
        ("Check Out करो", "चेकआउट करो", []),
        ("WhatsApp Web खोलो", "व्हाट्सएपवेब खोलो", []),
        ("AI, EMI और KYC", "एआईईएमआई और केवाईसी", []),
        ("AI EMI और", "ईएमआई और", [0, 1]),
        ("R&D team है", "आर एंड डी टीम है", []),
        ("Q&A video", "क्यू एंड ए वीडियो", []),
        ("R&D team", "r and d team", []),
        ("AT&T का", "एटीएनटी का", []),
        ("करो abc@gmail.com पर", "करो एबीसी ऐट जीमेल डॉट कॉम पर", []),
        ("करो abc@gmail.com पर", "करो एबीसी ऐट जीएमएएल डॉट कॉम पर", []),
        ("flipkart.com पर", "फ्लिपकार्ट डॉट कॉम पर", []),
        ("₹2 लाख करोड़ का", "दो लाख करोड़ रुपए का", []),
        ("रात में घर गया", "रात में वो घर गया", [1, 2]),
        ("घर गया", "वो घर गया", [0]),
        ("मेरा T-shirt sort करो", "मेरा टी शर्ट करो", [1]),
    ],
)
def test_a_missed_word_does_not_take_a_wrong_one_in_silence(line, said, guessed):
    said = [Heard(word, i * 0.4, i * 0.4 + 0.4) for i, word in enumerate(said.split())]
    assert time_words(split_words(line), said, len(said) * 0.4).guessed == guessed


def test_a_dash_reported_as_a_word_is_ignored():
    result = time_words(["कहा -", "भाग"], heard(("कहा", 0), ("-", 0.4), ("भाग", 0.6)), 1)
    assert starts(result) == [0, 0.6] and result.guessed == []


def test_a_number_does_not_take_a_wrong_word():
    # A real recording: "part 2" was heard as "पांच दो", after a pause.
    said = [
        Heard("बताओ", 0.75, 1.39),
        Heard("पांच", 1.59, 1.91),
        Heard("दो", 1.91, 2.19),
        Heard("चाहिए", 2.19, 2.59),
    ]
    result = time_words(["बताओ,", "part", "2", "चाहिए"], said, 3)
    assert starts(result) == [0.75, 1.59, 1.91, 2.19] and result.guessed == [1]


@pytest.mark.parametrize(
    ("word", "said"),
    [  # nearly all as Azure really wrote them
        ("2024", "two thousand and twenty four"),
        ("2024", "twenty twenty four"),
        ("1990", "एक नौ नौ शून्य"),
        ("1947", "उन्नीस सौ सैंतालीस"),
        ("₹1,50,000", "एक लाख पचास हज़ार"),
        ("₹12,345", "बारह हज़ार तीन सौ पैंतालीस"),
        ("₹2.5", "दो दशमलव पांच"),
        ("₹2.5", "दो रुपये पचास पैसे"),
        ("5:00", "पांच"),
        ("3:30", "तीन बजकर तीस मिनट"),
        ("05:30", "पांच बजकर तीस मिनट"),
        ("10:05", "दस बजकर पांच मिनट"),
        ("10:00", "दस"),
        ("10.5%", "दस दशमलव पांच परसेंट"),
        ("100.5", "एक सौ दशमलव पांच"),
        ("20.5", "twenty point five"),
        ("200-300", "दो सौ से तीन सौ"),
        ("200-300", "दो सौ तीन सौ"),
        ("₹500-600", "पांच सौ छह सौ"),
        ("1000-2000", "एक हज़ार से दो हज़ार"),
        ("10/2", "दस बटा दो"),
        ("२०२४", "दो हज़ार चौबीस"),
        ("21st", "twenty first"),
        ("10k", "दस के"),
        ("3rd", "तीन आरडी"),
        ("50-50", "पच्चास से पचास"),
        ("007", "zero zero seven"),
        ("9876543210", "नौ आठ सात छह पांच चार तीन दो एक शून्य"),
    ],
)
def test_the_ways_to_say_a_number(word, said):
    said = [Heard(text, i * 0.3, i * 0.3 + 0.3) for i, text in enumerate(said.split())]
    result = time_words([word, "घर"], [*said, Heard("घर", 5, 5.3)], 6)
    assert result.words[0] == (0, pytest.approx(said[-1].end)) and result.guessed == []


def test_money_with_a_big_number():
    # Real recordings: the "रुपए" comes after the "करोड़" that the script writes last, or before it.
    result = time_words(
        ["₹10", "करोड़", "का"], heard(("दस", 0), ("करोड़", 0.3), ("रुपए", 0.6), ("का", 0.9)), 1.2
    )
    assert starts(result) == [0, 0.3, 0.9] and round(result.words[1][1], 2) == 0.8
    result = time_words(
        ["₹10", "crore", "का"], heard(("दस", 0), ("रुपए", 0.3), ("करोड़", 0.6), ("का", 0.9)), 1.2
    )
    assert starts(result) == [0, 0.6, 0.9]


def test_a_number_is_only_clear_if_a_number_was_said():
    # A real recording: "9 to 5 job" was heard as "नाइंटीन की जॉब".
    said = heard(("नाइंटीन", 0), ("की", 0.6), ("जॉब", 0.8))
    assert time_words(["9", "to", "5", "job"], said, 2).guessed == [0, 1, 2]
    said = heard(("વીસ", 0), ("લોકો", 0.4))  # no number words are known for Gujarati
    assert time_words(["20", "લોકો"], said, 1, check_numbers=False).guessed == []


def test_an_extra_word_after_a_number_is_reported():
    said = heard(("पार्ट", 0), ("दो", 0.2), ("दोस्तों", 0.4))
    assert time_words(["part", "2"], said, 1).extra == ["दोस्तों"]


def test_two_numbers_without_a_pause():
    # A real recording.
    said = heard(("कोविड", 0.1), ("उन्नीस", 0.5), ("दो", 1), ("हज़ार", 1.2), ("बीस", 1.7), ("में", 2))
    result = time_words(["COVID-19", "2020", "में"], said, 3)
    assert starts(result) == [0.1, 1, 2] and result.guessed == []


def test_a_missed_last_word_gets_the_time_that_is_left():
    result = time_words(["एक", "दो"], [Heard("एक", 0, 0.85)], 1.0)
    assert result.words == [(0, 0.85), (0.85, 1.0)] and result.guessed == [1]


def test_symbols():
    # Real recordings, with the true start of every word. "&" is not heard, but is part of the long "coffee".
    said = [Heard("चाय", 0.05, 0.37), Heard("कॉफी", 0.41, 0.93), Heard("पियो", 0.93, 1.5)]
    times = starts(time_words(["चाय,", "&", "coffee", "पियो।"], said, 1.6))
    assert times[1] == 0.41 and 0.55 < times[2] < 0.75
    said = heard(("नाम", 0), ("ऐट", 0.5), ("दी", 0.7), ("रेट", 0.8), ("जीमेल", 1.1))
    assert starts(time_words(["नाम", "@", "gmail"], said, 2)) == [0, 0.5, 1.1]
    said = heard(("एक", 0), ("प्लस", 0.4), ("एक", 0.8), ("दो", 1), ("होता", 1.2))
    times = starts(time_words(["1", "+", "1", "=", "2", "होता"], said, 2))
    assert times[:3] == [0, 0.4, 0.8] and times[5] == 1.2


def test_hindi_words_with_two_spellings():
    words = ["गई", "रुपये", "छः", "हँस", "ज़ोर"]
    assert (
        time_words(words, heard(*zip(["गयी", "रुपए", "छह", "हंस", "जोर"], range(5), strict=True)), 5).guessed
        == []
    )


def test_the_pause_and_not_the_word_and_separates_two_numbers():
    said = "two thousand and twenty four".split()  # noqa: SIM905
    said = [Heard(word, i * 0.3, i * 0.3 + 0.3) for i, word in enumerate(said)]
    said += [
        Heard("seventy", 1.7, 2),
        Heard("five", 2, 2.3),
        Heard("percent", 2.3, 2.7),
        Heard("of", 2.7, 2.8),
    ]
    result = time_words(["2024,", "75%", "of"], said, 3)
    assert starts(result) == [0, 1.7, 2.7] and result.guessed == []


def test_a_percent_sign_after_a_space_belongs_to_its_number():
    words = split_words("50 % लोग")
    assert words == ["50 %", "लोग"]
    assert starts(time_words(words, heard(("पचास", 0), ("परसेंट", 0.4), ("लोग", 0.8)), 1.2)) == [0, 0.8]
