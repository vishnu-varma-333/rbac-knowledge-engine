"""Exact text matching that does not let a match cut a word or a number in half."""


def normalise(text: str) -> str:
    return " ".join(text.split())


def quote_in(quote: str, text: str) -> bool:
    """Both already normalised. True if some occurrence cuts no word or number in half."""
    start = text.find(quote)
    while start >= 0:
        end = start + len(quote)
        if not (cuts(text, start) or cuts(text, end)):
            return True
        start = text.find(quote, start + 1)
    return False


def cuts(text: str, at: int) -> bool:
    """Whether a boundary before text[at] falls inside a word or a number."""
    if at <= 0 or at >= len(text):
        return False
    left, right = text[at - 1], text[at]

    def word(c: str) -> bool:
        return c.isalnum() or c == "_"

    if word(left) and word(right):
        return True
    # "1.5", "1,000" and "-5" split at their punctuation.
    if right in ".," and left.isdigit() and text[at + 1 : at + 2].isdigit():
        return True
    if left in ".," and right.isdigit() and text[at - 2 : at - 1].isdigit():
        return True
    # "-5", "--dry-run", "non-critical" and "5-10".
    if left == "-" and word(right):
        return True
    return right == "-" and word(left) and word(text[at + 1 : at + 2])
