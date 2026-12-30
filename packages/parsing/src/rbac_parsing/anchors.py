"""Section anchors: the names that citations use."""

import unicodedata


def section_anchor(heading_text: str) -> str:
    """GitHub-style slug of a heading's plain text: lowercase alphanumerics and hyphens.

    Every run of other characters between words becomes a single hyphen if it contains
    whitespace, "-" or "_", and is dropped otherwise ("node.js" -> "nodejs"). Combining
    marks stay with their letter. A heading with nothing to keep gives "section".
    """
    words: list[str] = []
    word = ""
    for char in unicodedata.normalize("NFC", heading_text).lower():
        kind = unicodedata.category(char)[0]
        if kind in "LN" or (kind == "M" and word):
            word += char
        elif (char.isspace() or char in "-_") and word:
            words.append(word)
            word = ""
    if word:
        words.append(word)
    return "-".join(words) or "section"
