"""English number words as digits, so "three hundred" is checked like "300"."""

import re

_SMALL = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
_TENS = ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_VALUES = {w: n for n, w in enumerate(_SMALL)} | {w: 10 * n for n, w in enumerate(_TENS, 2)}
_SCALES = {"thousand": 1000, "million": 1_000_000, "billion": 1_000_000_000}
_WORD = "|".join(sorted([*_VALUES, *_SCALES, "hundred"], key=len, reverse=True))
_SEQUENCE = re.compile(
    rf"\b(?:{_WORD})(?:(?:[\s-]+|(?<=hundred) and |(?<=thousand) and )(?:{_WORD}))*\b",
    re.IGNORECASE,
)


def _digits(match: re.Match[str]) -> str:
    words = [w for w in re.split(r"[\s-]+", match[0].lower()) if w != "and"]
    # "one of the replicas" is prose, not a figure.
    if words == ["one"]:
        return match[0]
    found: list[int] = []
    total = current = 0
    for word in words:
        if word == "hundred":
            current = (current or 1) * 100
        elif word in _SCALES:
            total += (current or 1) * _SCALES[word]
            current = 0
        else:
            value, last = _VALUES[word], current % 100
            # "twenty five" is one number; "two three" is two.
            if last and not (last >= 20 and last % 10 == 0 and value < 10):
                found.append(total + current)
                total = current = 0
            current += value
    found.append(total + current)
    return " ".join(map(str, found))


def spell_out_digits(text: str) -> str:
    return _SEQUENCE.sub(_digits, text)
