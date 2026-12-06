"""Mattermost's symbols for the bus's meanings (arc42 §5.1).

The core speaks in meanings (model.Mark, Answer, StatusMark) and gets the
characters from the adapter through `a2a`, the wire door (no port signature,
arc42 §5.1); this is the only Python module
that knows which emoji or shortcode stands for which meaning. The characters
are written as escapes with their name beside them, so no source line carries
an emoji. What the channel shows is unchanged, byte for byte.
"""

from __future__ import annotations

import re

from .model import Answer, Head, Mark, StatusMark

_SELECTOR = "\ufe0f"  # VARIATION SELECTOR-16: emoji presentation
_KEYCAP = "\u20e3"    # COMBINING ENCLOSING KEYCAP

_MARKS: dict[Mark, str] = {
    Mark.CROWN: "\U0001F451",         # crown
    Mark.ASK: "\U0001F64B",           # person raising hand
    Mark.QUESTION: "\u2753",          # red question mark
    Mark.REMINDER: "\U0001F514",      # bell
    Mark.HEADER: "\U0001F68C",         # bus (the channel header)
    Mark.INBOX: "\U0001F4E8",         # incoming envelope
    Mark.SIGNOFF: "\u270b",           # raised hand
    Mark.ANSWER: "\U0001F4AC",        # speech balloon
    Mark.LOCK: "\U0001F510",          # locked with key
    Mark.DESKTOP: "\U0001F5A5" + _SELECTOR,  # desktop computer
    Mark.ALLOWED: "\u2705",           # white heavy check mark
    Mark.DENIED: "\u26d4",            # no entry
    Mark.SEEN: "\U0001F440",          # eyes
    Mark.WAITS: "\u23f3",             # hourglass with flowing sand
}
_ANSWERS: dict[Answer, str] = {
    Answer.YES: "\U0001F44D",           # thumbs up
    Answer.NO: "\U0001F44E",            # thumbs down
    Answer.ONE: "1" + _SELECTOR + _KEYCAP,
    Answer.TWO: "2" + _SELECTOR + _KEYCAP,
    Answer.THREE: "3" + _SELECTOR + _KEYCAP,
    Answer.FOUR: "4" + _SELECTOR + _KEYCAP,
}

# Reaction names (shortcodes) that answer an ask, and the one that closes it.
_YES = frozenset({"+1", "thumbsup", "white_check_mark", "heavy_check_mark", "ballot_box_with_check"})
_NO = frozenset({"-1", "thumbsdown", "x", "no_entry", "no_entry_sign"})
_CHOICE_NAMES = ("one", "two", "three", "four")
_DONE = "white_check_mark"
# The receipts of the 👑's server as reactions (ADR-007 step 3, amendment step 2).
_RECEIPTS: dict[Mark, str] = {Mark.SEEN: "eyes", Mark.WAITS: "hourglass_flowing_sand"}

# The custom status emoji (a shortcode) of each state.
_STATUS: dict[StatusMark, str] = {
    StatusMark.WORKING: "hammer_and_wrench",
    StatusMark.LISTENING: "ear",
    StatusMark.IDLE: "zzz",
    StatusMark.BUS: "satellite_antenna",
    StatusMark.COORDINATOR: "crown",
}

_CROWN = _MARKS[Mark.CROWN]
_ASK, _QUESTION = _MARKS[Mark.ASK], _MARKS[Mark.QUESTION]
# A leading mark an agent put in front of an answer (`<thumbs up> = yes`): the
# server gives the marks by position (RT-6.11 step 1).
_TONE = "[\U0001F3FB-\U0001F3FF]?"
_ANSWER_MARK = re.compile(
    rf"^\s*(?:(?:{_ANSWERS[Answer.YES]}|{_ANSWERS[Answer.NO]}){_TONE}|\u2705|\u274c|\u2714{_SELECTOR}?"
    rf"|\u2611{_SELECTOR}?|[1-4]{_SELECTOR}?{_KEYCAP})\s*[=:\-–]?\s*")
_ASK_LINK = re.compile(rf"{_ASK}\s*asked\s+(?:[a-z0-9]{{26}}|\[[^\]]*\]\([^)\s]*/[a-z0-9]{{26}}\))\s*")
_ASK_HEAD = re.compile(rf"({_ASK}|{_QUESTION})\s*@([\w.-]*\w)")
_STATUS_HEAD = re.compile(rf"^({_CROWN}\s*)?(`?)([A-Z]{{2,11}})(`?)(?![A-Za-z])")
_MANDATE_CROWN = rf"(?:{_CROWN}|:crown:)"


def symbol(mark: Mark) -> str:
    """The characters Mattermost shows for a meaning."""
    return _MARKS[mark]


# The custom emoji that stands for a meaning where the installation has uploaded
# it (#541: the owner's `:choirbus:` in the channel header, RT-6.6 step 7); the
# writer checks that it exists and shows symbol(mark) while it does not.
_CUSTOM: dict[Mark, str] = {Mark.HEADER: "choirbus"}


def custom_emoji(mark: Mark) -> str:
    """The name of the custom emoji for a meaning (`choirbus`), as
    `GET /api/v4/emoji/name/<name>` looks it up."""
    return _CUSTOM[mark]


def custom_symbol(mark: Mark) -> str:
    """The shortcode Mattermost shows the custom emoji for (`:choirbus:`)."""
    return f":{_CUSTOM[mark]}:"


def answer_symbol(answer: Answer) -> str:
    """The characters Mattermost shows for an answer."""
    return _ANSWERS[answer]


# A message that opens with one of these is a Markdown block (table row, list item,
# heading, code fence, quote): a crown in front of it on the same line would stop it
# rendering (a table needs a blank line before it).
_BLOCK_START = re.compile(r"^\s*(?:\||[-*+]\s|\d+[.)]\s|#{1,6}\s|```|~~~|>)")


def opens_with_block(message: str) -> bool:
    """Whether the text opens with a Markdown block (table row, list item,
    heading, code fence, quote), which needs a line of its own."""
    return _BLOCK_START.match(message) is not None


def with_crown(message: str) -> str:
    """The message with the crown in front, once. A message that opens with a
    Markdown block gets the crown on its own line and a blank line after it
    (RT-6.6 step 3); `strip_crown` takes both away again."""
    if message.startswith(_CROWN):
        return message
    return f"{_CROWN}\n\n{message}" if opens_with_block(message) else f"{_CROWN} {message}"


def strip_crown(message: str) -> str:
    """The message without the crown `with_crown` put in front: the crown and
    exactly its separator (a blank line, or one space); of an older post that
    has just the crown, the spaces after it too."""
    if not message.startswith(_CROWN):
        return message
    rest = message.removeprefix(_CROWN)
    if rest.startswith("\n\n"):
        return rest[2:]
    if rest.startswith(" "):
        return rest[1:]
    return rest.lstrip(" ")


def parse_head(message: str) -> Head:
    """What a post's text opens with: the crown, an ask head (`<hand> @name`),
    a question head, an ask link line."""
    bare = message.strip().removeprefix(_CROWN).lstrip()
    return Head(crowned=message.lstrip().startswith(_CROWN), body=bare,
                ask=bare.startswith(_ASK), ask_at=bare.startswith(f"{_ASK} @"),
                ask_link=_ASK_LINK.fullmatch(bare) is not None)


def ask_head(message: str) -> tuple[str, str] | None:
    """The first ask head in the text, (kind, name): `ask` or `question`."""
    m = _ASK_HEAD.search(message)
    return None if m is None else ("question" if m[1] == _QUESTION else "ask", m[2])


def status_head(message: str) -> re.Match[str] | None:
    """A status post's bus word at the very start, after an optional crown."""
    return _STATUS_HEAD.match(message)


def mandate_crown() -> str:
    """The regex alternation for the crown in a pinned mandate post (RT-6.26)."""
    return _MANDATE_CROWN


def status_emoji(mark: StatusMark) -> str:
    return _STATUS[mark]


def status_of(emoji: str) -> StatusMark | None:
    return next((m for m, e in _STATUS.items() if e == emoji), None)


def done_reaction() -> str:
    """The reaction that closes an ask."""
    return _DONE


def is_done(emoji: str) -> bool:
    return emoji == _DONE


def receipt_reaction(mark: Mark) -> str:
    """The reaction (a shortcode) of a receipt: Mark.SEEN or Mark.WAITS."""
    return _RECEIPTS[mark]


def receipt_of(emoji: str) -> Mark | None:
    """Mark.SEEN or Mark.WAITS for a receipt's reaction, None for any other."""
    return next((m for m, e in _RECEIPTS.items() if e == emoji), None)


def answer_of(emoji: str) -> Answer | None:
    """yes / no for the agreed reaction, None for anything else (a remark)."""
    if emoji in _YES:
        return Answer.YES
    return Answer.NO if emoji in _NO else None


def console_reaction(choice: str) -> str:
    """The reaction name a console answer's `choice` stands for (RT-6.11 step 8), one that
    answer_of or choice_of reads back: go and no as the thumbs, A to D as the keycaps' names."""
    if choice in ("go", "no"):
        return "+1" if choice == "go" else "-1"
    return _CHOICE_NAMES["ABCD".index(choice)]


def choice_of(emoji: str) -> int | None:
    """The 1-based alternative a keycap reaction picks, None for anything else."""
    return _CHOICE_NAMES.index(emoji) + 1 if emoji in _CHOICE_NAMES else None


def clean_answer_mark(text: str) -> str:
    """The text without a leading answer mark."""
    return _ANSWER_MARK.sub("", text, count=1)


def answer_marks(count: int) -> list[str]:
    """The characters by position for `count` answers: yes (the go) and no for
    two, the keycaps for three or four."""
    if count == 2:
        return [answer_symbol(Answer.YES), answer_symbol(Answer.NO)]
    return [answer_symbol(Answer.choice(i)) for i in range(1, count + 1)]

