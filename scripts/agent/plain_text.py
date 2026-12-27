"""What makes the text of a card not plain: the one list for who files a card and for who builds it. See docs/card-dispatch.md."""

from __future__ import annotations

import re

from web_read import clean

# The most that a card is filed with. A pattern can take seconds on a longer text, and one card must not hold up all others.
MAX_TEXT = 8000
# Where a page can keep text from its reader. They match anywhere, also in code, because a check and the page can differ about the structure.
HIDES = {
    "a control character": r"[\x00-\x08\x0b-\x1f\x7f-\x9f\xad\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff\U000e0000-\U000e007f]",
    "an HTML tag or entity": r"<[A-Za-z/!?]|&#?\w{1,40};",
    "a link with a text of its own or a picture": r"\]\(|\[\[",
    "a link or footnote definition": r"\]:",
    "an address that the page shortens": r"/(?:commit|tree|blob)/[0-9a-f]{7,64}[/?#]\S|/(?:issues|pulls|compare)/[^\s/?#|]*(?:/[^\s/?#|]*){0,3}[?#|]\S",
    "more than a language after a code fence": r"(?:(?<!`)`{3,}+|(?<!~)~{3,}+)(?![ \t]*[\w+#.-]{0,20}[ \t]*$)",
    "a diagram or a formula": r"(?:```|~~~)[ \t]*(?i:mermaid|math)\b|\$[^$]*\$|\\[(\[]",
    "a table": r"^(?=[ \t>*+\-\d.):|]*$)[^\n]*(?:\|[ \t]*:?-|-[ \t]*\||:-|-:)",
    "a heading with braces": r"^[^\n#]*#+[ \t][^\n]*\{|\{[^\n{]*\n[ \t>]*(?:=+|-+)[ \t]*$",
    "front matter": r"\A\s*---",
}


def line_of(pattern: str, text: str) -> int:
    """Return the line of the first match, or 0."""
    found = re.search(pattern, text, re.MULTILINE)
    return text.count("\n", 0, found.start()) + 1 if found else 0


def first_hidden(text: str) -> str:
    """Say what in a text can hide something from its reader, and where; nothing for a plain text."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(text) > MAX_TEXT:
        return f"more than {MAX_TEXT} characters"
    return next((f"{what} in line {line}" for what, pattern in HIDES.items() if (line := line_of(pattern, text))), "")


def first_unshown(text: str) -> int:
    """Return the line of an HTML comment or declaration as a builder would get it, or 0."""
    return line_of("<[!?]", clean(text))


def refusal(title: str, body: str) -> tuple[str, str] | None:
    """Return the part of a card of the automation that is not plain, and what is in which line of it."""
    for place, text in (("title", title), ("body", body)):
        if found := first_hidden(text):
            return place, found
    line = first_unshown(body)
    return ("body", f"an HTML comment or declaration in line {line}") if line else None
