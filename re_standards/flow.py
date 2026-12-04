"""Section 11 of the writing standards, "Reading flow": the lint half of W-83, which `re-check style` runs as a note.

W-83 asks two things of a sentence. A relative clause whose subject is a noun keeps its "that" ("the rows that the
merge wrote"). Only a parser can find one that dropped it, so that half is the critic's. And a verb of mind, will or
speech goes with a subject that can have one: a person, a team, the reader, or a model when its choice is the point.

A word list finds most of the second without a parser. For each verb that data/writing.toml's [style] lists, the
subject is the word before it. Adverbs and auxiliaries between the two are passed over ("the guard never refuses", "the
host can decide"), a relative pronoun stands for its head noun ("a check that decides", "the gate, which decides"),
and a person before a "who" is the subject of what follows the clause ("a shopper who types it wants").
A subject that isn't on [style]'s list of minds, such as a program, a rule, a document, "it" or a code span, gives a
note. So does a chapter with more such verbs per 1,000 sentences than `minded_per_1k_sentences`. A note names a
sentence to read again and never fails the check. Whether a model's choice is the point, and which verb says what a
program does, are for the writer and the critic to judge.

What the word list can't read, it leaves alone rather than guess. That covers a verb after "to", "and" or a comma,
whose subject is elsewhere, and the -ed forms, which passives and adjectives share ("the value expected"). Text in
quotation marks or in a quoted block is the source's, not ours.
"""
from __future__ import annotations

import re

from . import narrative
from .bookfmt import Book

TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’\-]*|[^\sA-Za-z0-9]")
CODE = re.compile(r"^CODE(\d+)$")                       # a code span's placeholder: a function, a file or a command
CONTRACTED = re.compile(r"'(?:ll|d|ve|re)$")            # "you'll know" is "you" knowing
# Words that sit between a subject and its verb without changing who acts: auxiliaries, "not" and adverbs
BETWEEN = frozenset("""can could will would shall should must may might do does did don't doesn't didn't can't cannot
    couldn't won't wouldn't shouldn't mustn't not never always also only still then now first later again once ever
    often usually typically generally mostly sometimes rarely already otherwise automatically silently explicitly
    alone itself themselves even instead actually therefore thus no longer each all both""".split())
# Relative pronouns: the noun before them does the verb's work
RELATIVE = frozenset({"that", "which"})
# Words that are never a verb's subject. A verb after one of them has its subject elsewhere ("to decide", "and asks",
# "helps choose"), or is a noun ("the ask")
NOT_SUBJECT = frozenset("""to and or but nor if when whether while what whatever how why where whom whose than as so
    because since until unless of in on for with by from at about into onto over under after before through between
    against without within the a an its their our your my his every any some let lets help helps make makes please
    go""".split())


def _key(token: str) -> str:
    return CONTRACTED.sub("", token.lower().replace("’", "'"))


def _wordlike(token: str) -> bool:
    return token[:1].isalnum()


def _subject(tokens: list[str], i: int) -> tuple[int, str | None]:
    """Where the word that does the verb at `i` is, and the word, or None when the word list can't say."""
    j = i - 1
    while j >= 0 and _key(tokens[j]) in BETWEEN:
        j -= 1
    if j < 0 or not _wordlike(tokens[j]):
        return j, None                                   # an imperative, or a verb after a comma or a quotation
    word = _key(tokens[j])
    if word in RELATIVE:
        k = j - 1
        if k >= 0 and tokens[k] == ",":
            k -= 1
        if k >= 0 and _wordlike(tokens[k]) and _key(tokens[k]) not in NOT_SUBJECT | BETWEEN:
            return k, tokens[k]
        return j, (tokens[j] if word == "that" and j == 0 else None)    # "That decides it." is a pronoun's doing
    return j, (None if word in NOT_SUBJECT else tokens[j])


def _after_whom(tokens: list[str], j: int, minds: set[str]) -> bool:
    """Whether the word at `j` ends a clause on a person: "a shopper who types it wants", where the shopper wants."""
    for k in range(j - 1, 0, -1):
        if not _wordlike(tokens[k]):
            return False
        if _key(tokens[k]) == "who":
            return _key(tokens[k - 1]) in minds
    return False


def minded(sentence: str, verbs: set[str], minds: set[str]) -> list[tuple[str, str]]:
    """Each (subject, verb) in a sentence where a verb of mind, will or speech has a subject that can't have one, as
    ("guard", "refuses") for "The guard refuses good SQL." A code span as the subject is given as written."""
    spans: list[str] = []

    def code(m: re.Match) -> str:
        spans.append(m.group(0))
        return f" CODE{len(spans) - 1} "

    text = narrative.QUOTED.sub(' " ', narrative.CODE_SPAN.sub(code, sentence))
    tokens = TOKEN.findall(text)
    found: list[tuple[str, str]] = []
    for i, token in enumerate(tokens):
        if _key(token) not in verbs or (i and token[:1].isupper()):     # a capital mid-sentence: a title or a name
            continue
        j, subject = _subject(tokens, i)
        if subject is None or _key(subject) in minds or _after_whom(tokens, j, minds):
            continue
        m = CODE.match(subject)
        shown = spans[int(m.group(1))] if m else subject
        if (shown.isdigit() or shown == "N") and j and _wordlike(tokens[j - 1]):
            shown = f"{tokens[j - 1]} {shown}"                           # "chapter 3 chose", not "3 chose"
        found.append((shown, token))
    return found


def warnings(book: Book, cfg: dict) -> list[str]:
    """W-83's verbs of mind given to what can't have one: each sentence, and each chapter past the rate in [style].
    Notes to read again; none fails the check."""
    rules = cfg.get("style")
    if not rules:
        return []
    verbs = {v.lower() for v in rules["minded_verbs"]}
    minds = {m.lower() for m in rules["minds"]}
    limit = float(rules["minded_per_1k_sentences"])
    found: list[str] = []
    for c in book.chapters:
        notes: list[str] = []
        sentences = 0
        for block in narrative.blocks(c.body, c.body_offset):
            for n, unit in narrative.units(block):
                for s in narrative.sentences(narrative.plain(unit)):
                    sentences += 1
                    for subject, verb in minded(s, verbs, minds):
                        notes.append(f"{c.file}:{n}: W-83: \"{subject} {verb}\" gives a verb of mind to something that "
                                     "can't have one; say what it does, as a guard rejects, a specification requires, "
                                     f"a chapter shows (\"{narrative._short(s)}\")" + narrative.NOTE)
        rate = len(notes) * 1000 / sentences if sentences else 0.0
        if rate > limit:
            found.append(f"{c.file}: W-83: {len(notes)} verb(s) of mind with a subject that can't have one in "
                         f"{sentences:,} sentences, {rate:.0f} per 1,000, past [style]'s {limit:g}; read them again, "
                         "and keep minds for people" + narrative.NOTE)
        found += notes
    return found
