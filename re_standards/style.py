"""`re-check style`: the mechanical half of the writing standards (standards/writing/README.md).

Each problem names the rule it breaks, as "W-24", so a writer or an agent can look it up. Limits and word
lists live in data/writing.toml. Rules a linter can't judge go to critic agents and reviewers instead.
Prose is checked with code spans, fenced code and example embeds removed; examples are checked as code.
"""
from __future__ import annotations

import json
import re
import tomllib
import unicodedata
from pathlib import Path

from . import data_path, figures, flow, narrative, steps as step_format
from .bookfmt import BINDING, HEADING_ID, Book

WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’\-]*")
FENCE = re.compile(r"^(```|~~~)")
CODE_SPAN = re.compile(r"`[^`]*`")
LINK_TARGET = re.compile(r"\]\([^)]*\)")
IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)]*)\)")
EMBED_LINE = re.compile(r"^\s*\[Example:[^\]]*\]\([^)]*\)\s*$")
LINK_LINE = re.compile(r"^\s*\[([^\]]*)\]\(([^)\s]*)\)\s*$")


def is_embed(line: str) -> bool:
    """A line that embeds an example, or a terminal book's step, check or file (steps.embed_ref): never prose."""
    if EMBED_LINE.match(line):
        return True
    m = LINK_LINE.match(line)
    return bool(m) and step_format.embed_ref(m.group(2), m.group(1)) is not None
ID_LINK = re.compile(r"\]\(#([^)\s]+)\)")
TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")   # the line under a table's header
FILE_LINK = re.compile(r"\]\((?:\.\./chapters/|\./)?\d\d-[^)\s]*\.md(?:#[^)\s]*)?\)")
VERSION_NUMBER = r"v?\d+(?:\.\d+)+"
# Quoted text is the source's wording, not ours, so W-24 and W-35 skip it. "As soon as" means "when".
QUOTED = re.compile(r'"[^"]*"|“[^”]*”')
NOT_TIME = re.compile(r"\bas\s+soon\s+as\b", re.IGNORECASE)
LEAD = re.compile(r"^\*\*([^*]+):\*\*")       # a paragraph's bold label, as in "**Working rule:**"
SECTION_HEADING = re.compile(r"^#{2,3} ")
LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")


def load_config(path: Path | None = None) -> dict:
    with open(path or data_path("writing.toml"), "rb") as f:
        return tomllib.load(f)


def _prose_lines(body: str, offset: int, raw: bool = False) -> list[tuple[int, str]]:
    """(line number in the file, text) for prose lines: no fenced code or embeds. Code spans, bindings and
    link targets are blanked unless raw is set."""
    out, fenced = [], False
    for n, line in enumerate(body.split("\n"), offset + 1):
        if FENCE.match(line.strip()):
            fenced = not fenced
            continue
        if fenced or is_embed(line):
            continue
        out.append((n, line if raw else LINK_TARGET.sub("]", CODE_SPAN.sub(" ", BINDING.sub(" ", line)))))
    return out


def _section_parts(body: str, offset: int) -> list[tuple[int, list[tuple[str, int, str]]]]:
    """Each ## or ### heading's own text, up to the next heading of either level, as (level, blocks). A block is
    (kind, first line, text), and its kind is "paragraph", "list", "table", "code", "embed", "figure" or "quote"."""
    parts: list[tuple[int, list[tuple[str, int, str]]]] = []
    blocks: list[tuple[str, int, str]] | None = None
    fenced, open_block = False, False
    for n, line in enumerate(body.split("\n"), offset + 1):
        stripped = line.strip()
        if FENCE.match(stripped):
            if not fenced and blocks is not None:
                blocks.append(("code", n, ""))
            fenced, open_block = not fenced, False
            continue
        if fenced:
            continue
        if SECTION_HEADING.match(line):
            blocks = []
            parts.append((len(line) - len(line.lstrip("#")), blocks))
            open_block = False
        elif blocks is None or line.startswith("# "):
            continue
        elif not stripped:
            open_block = False
        elif open_block:
            kind, start, text = blocks[-1]
            blocks[-1] = (kind, start, text + "\n" + line)
        else:
            kind = ("embed" if is_embed(line) else "figure" if IMAGE.match(stripped) else "list" if LIST_ITEM.match(line)
                    else "table" if stripped.startswith("|") else "quote" if stripped.startswith(">") else "paragraph")
            blocks.append((kind, n, line))
            open_block = True
    return parts


def _working_rules(file: str, body: str, offset: int, rule: dict) -> list[str]:
    """W-10, its mechanical half. A section needs no working rule: it ends when its reasoning is complete.
    Where one is used, it carries the label config gives, starts with a capital and closes its ## section or ###
    subsection, or the text before one; a rule anywhere else is out of place. Whether a section wants a rule, and
    whether it's a good one, is the critic's to judge."""
    label, retired = rule["label"], set(rule.get("retired", []))
    problems: list[str] = []

    def is_rule(block):
        lead = LEAD.match(block[2]) if block[0] == "paragraph" else None
        return lead is not None and (lead.group(1) == label or lead.group(1) in retired)

    for _level, blocks in _section_parts(body, offset):
        rules = [b for b in blocks if is_rule(b)]
        for b in rules:
            lead = LEAD.match(b[2])
            if lead.group(1) != label:
                problems.append(f"{file}:{b[1]}: W-10: label the working rule \"**{label}:**\", not \"**{lead.group(1)}:**\"")
            elif b[2][lead.end():].lstrip()[:1].islower():
                problems.append(f"{file}:{b[1]}: W-10: start the working rule with a capital; the sites set its label "
                                "on a line of its own")
        closing = rules[-1] if rules and rules[-1] is blocks[-1] else None
        for b in (b for b in rules if b is not closing):
            problems.append(f"{file}:{b[1]}: W-10: a working rule closes its section; move what follows it above it, "
                            "or make it a rule of its own section")
    return problems


def _words(text: str) -> int:
    return len(WORD.findall(text))


def _phrase(term: str) -> re.Pattern:
    return re.compile(r"(?<![A-Za-z0-9\-])" + re.escape(term).replace(r"\ ", r"\s+") + r"(?![A-Za-z0-9\-])", re.IGNORECASE)


def _is_emoji(ch: str) -> bool:
    return unicodedata.category(ch) == "So" and ord(ch) > 0x2100


RULE = re.compile(r"\bW-\d+(?=:)")
RULE_ID = re.compile(r"^W-\d+$")


LIMIT = re.compile(r"^([a-z_]+)=(\d+)(?:,(\d+))?$")


def with_limits(cfg: dict, limits: list[str]) -> tuple[dict, list[str]]:
    """The config with some of its [length] limits replaced, each given as "name=lo,hi" for a range (such as
    chapter_words=1500,6000) or "name=n" for a single limit: a book whose own limits differ keeps the rest of the rule.
    Returns the config and the problems with what was given."""
    lengths, problems = dict(cfg["length"]), []
    for given in limits:
        m = LIMIT.match(given.strip())
        name = m.group(1) if m else None
        if not m or name not in lengths:
            problems.append(f"--limit takes one of {', '.join(sorted(lengths))} as name=lo,hi or name=n, not {given!r}")
            continue
        lo, hi = int(m.group(2)), m.group(3)
        if isinstance(lengths[name], list):
            if hi is None or int(hi) < lo:
                problems.append(f"--limit {name} is a range: {name}=lo,hi with lo at most hi")
                continue
            lengths[name] = [lo, int(hi)]
        elif hi is not None:
            problems.append(f"--limit {name} is one number: {name}=n")
        else:
            lengths[name] = lo
    return dict(cfg, length=lengths), problems


def rule_of(problem: str) -> str | None:
    """The rule a problem names first, such as "W-7"."""
    m = RULE.search(problem)
    return m.group() if m else None


def check_style(book: Book, cfg: dict | None = None, skip: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """Every problem the lint rules find, but those of the rules in `skip`: a book whose own rules leave one out, such
    as a short book that doesn't keep W-7's lengths, passes without it."""
    problems = _check_style(book, cfg)
    return [p for p in problems if rule_of(p) not in skip] if skip else problems


def check_warnings(book: Book, cfg: dict | None = None, skip: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """What the lint asks a writer to read again, which never fails the check: a paragraph of many bound numbers,
    quotations and links (W-61, W-62), an index with an unexplained offset (W-68), a verb of mind given to a program,
    a rule or a document (W-83). Rules in `skip` are left out."""
    cfg = cfg or load_config()
    found = length_warnings(book, cfg) + narrative.warnings(book, cfg) + flow.warnings(book, cfg)
    return [p for p in found if rule_of(p) not in skip] if skip else found


def length_warnings(book: Book, cfg: dict) -> list[str]:
    """W-7's word ranges, for planning and review: a chapter or a ## section outside them is one to read again
    for missing reasoning, repetition or a scope that wants splitting, never a failure. The chapter count still fails."""
    lengths, found = cfg["length"], []
    for c in book.chapters:
        prose = _prose_lines(c.body, c.body_offset)
        total = sum(_words(t) for _, t in prose)
        lo, hi = lengths["chapter_words"]
        if not lo <= total <= hi:
            found.append(f"{c.file}: W-7: {total:,} words of prose, outside the usual {lo:,} to {hi:,}; check it for "
                         "missing reasoning, repetition or a scope that wants splitting" + narrative.NOTE)
        lo, hi = lengths["section_words"]          # each ## heading and everything under it until the next one
        current, count, start = None, 0, 0
        for n, text in prose + [(None, "## end")]:
            if text.startswith("## "):
                if current is not None and not lo <= count <= hi:
                    found.append(f"{c.file}:{start}: W-7: \"{current}\" has {count} words, outside the usual {lo} to "
                                 f"{hi} for a section" + narrative.NOTE)
                current, count, start = HEADING_ID.sub("", text[3:]).strip(), 0, n
            elif current is not None:
                count += _words(text)
    return found


def _check_style(book: Book, cfg: dict | None = None) -> list[str]:
    cfg = cfg or load_config()
    problems: list[str] = []
    lengths, words = cfg["length"], cfg["words"]
    time_words = [(t, _phrase(t)) for t in words["time"]]
    banned = [(t, _phrase(t)) for t in words["banned"]]
    pins = book.pins
    names = {name: [name] + cfg["words"].get("aliases", {}).get(name, []) for name in pins}
    typed_version = [(name, re.compile(r"(?<![A-Za-z0-9\-])" + re.escape(alias) + r"(?:\s+version)?\s*(?:==\s*)?" + VERSION_NUMBER, re.IGNORECASE))
                     for name, aliases in names.items() for alias in aliases]
    proper = set(cfg["headings"]["proper_nouns"])
    title_avoid = [(t, _phrase(t)) for t in cfg["headings"].get("chapter_title_avoid", [])]

    status = book.manifest.get("status", "draft")
    lo, hi = lengths["book_chapters"]
    if status == "live" and not lo <= len(book.chapters) <= hi:
        problems.append(f"W-7: a book has {lo} to {hi} chapters; this one has {len(book.chapters)}")

    for c in book.chapters:
        if status == "draft":                       # released books keep the titles they launched with
            for term, rx in title_avoid:
                if rx.search(c.title):
                    problems.append(f"{c.file}: W-4: a chapter's title names what it builds, in the book's own terms; "
                                    f"\"{term}\" could open any book (\"{c.title}\")")
        prose = _prose_lines(c.body, c.body_offset)       # its word ranges are warnings (length_warnings)

        for n, text in prose:
            if text.lstrip().startswith("#"):
                heading = HEADING_ID.sub("", text.lstrip("# ").rstrip())
                tokens = heading.split()
                capped = [w for w in tokens[1:] if w[:1].isupper() and not w.isupper() and w.strip(",.:;()") not in proper
                          and not any(ch.isdigit() for ch in w) and not any(ch.isupper() for ch in w[1:])]
                if len(capped) >= 2:
                    problems.append(f"{c.file}:{n}: W-36: headings use sentence case (\"{heading}\"); "
                                    f"add proper nouns to data/writing.toml if these are names: {', '.join(capped)}")
                continue
            own = NOT_TIME.sub(" ", QUOTED.sub(" ", text))
            for term, rx in time_words:
                if rx.search(own):
                    problems.append(f"{c.file}:{n}: W-24: \"{term}\" dates the text; describe behaviour at the pinned version")
            for term, rx in banned:
                if rx.search(own):
                    problems.append(f"{c.file}:{n}: W-35: \"{term}\" is a banned word")
            if "!" in text.replace("![", "").replace("!=", ""):
                problems.append(f"{c.file}:{n}: W-35: no exclamation marks")
            if any(_is_emoji(ch) for ch in text):
                problems.append(f"{c.file}:{n}: W-35: no emoji")
            for name, rx in typed_version:
                if rx.search(text):
                    problems.append(f"{c.file}:{n}: W-25: a typed version of {name}; write {{{{version:{name}}}}}")

        for n, text in _prose_lines(c.body, c.body_offset, raw=True):
            plain = CODE_SPAN.sub(" ", text)
            for target in ID_LINK.findall(plain):
                if book.resolve(target) is None:
                    problems.append(f"{c.file}:{n}: W-40: links to #{target}, which isn't a chapter, section or example ID in this book")
            if FILE_LINK.search(plain):
                problems.append(f"{c.file}:{n}: W-40: link other chapters by ID, as [text](#chapter-or-section-id), not by file name")
            for alt, src in IMAGE.findall(plain):           # a figure's alt text is figures.writing_problems'
                if not alt.strip() and figures.name_of(src.split()[0] if src.split() else "") is None:
                    problems.append(f"{c.file}:{n}: W-39: every figure needs alt text that states its point")
            if TABLE_RULE.match(text):
                columns = len(text.strip().strip("|").split("|"))
                if columns > lengths["table_columns"]:
                    problems.append(f"{c.file}:{n - 1}: W-53: a table with {columns} columns; keep it to {lengths['table_columns']} "
                                    "so it fits a phone, by putting the things compared in columns or splitting it")

        problems += _working_rules(c.file, c.body, c.body_offset, cfg["working_rule"])

    problems += [f"{'W-82' if '{{fig:' in p else 'W-26'}: {p}" for p in book.binding_problems()]
    problems += figures.writing_problems(book)          # W-39's alt text, and W-82: figures drawn by examples
    problems += narrative.problems(book, cfg)

    limit = lengths["example_lines"]
    for eid, ex in book.examples.items():
        lines = narrative.code_lines(ex.code)          # its docstring and comment lines don't count (W-68)
        if lines > limit:
            problems.append(f"{ex.file}: W-18: {lines} lines, its docstring and comments aside; keep an example to "
                            f"about 30 (limit {limit}) and move setup into a shared module")

    problems += check_recordings(book.root, cfg)
    if status == "draft":                       # the kit (kit.py) holds the drafts it started; a released book's pull
                                                # requests don't change, nor does a member's book
        from . import kit
        problems += kit.style_problems(book, cfg.get("kit") or kit.load_config())
    return problems


def check_recordings(root: Path, cfg: dict | None = None) -> list[str]:
    """W-48: every folder of recorded outputs carries a complete manifest whose script exists."""
    cfg = cfg or load_config()
    need = cfg["recordings"]["manifest"]
    problems = []
    base = root / "examples" / "data" / "recorded"
    for folder in sorted(p for p in base.iterdir() if p.is_dir()) if base.is_dir() else []:
        rel = folder.relative_to(root).as_posix()
        mf = folder / "manifest.json"
        if not mf.exists():
            problems.append(f"{rel}: W-48: recorded outputs need a manifest.json ({', '.join(need)})")
            continue
        try:
            manifest = json.loads(mf.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            problems.append(f"{rel}/manifest.json: W-48: doesn't parse: {e}")
            continue
        missing = [k for k in need if not manifest.get(k)]
        if missing:
            problems.append(f"{rel}/manifest.json: W-48: missing {', '.join(missing)}")
        script = manifest.get("script")
        if script and not (root / script).exists():
            problems.append(f"{rel}/manifest.json: W-48: its script {script} doesn't exist")
        for out in manifest.get("outputs", []):
            if not (folder / out).exists():
                problems.append(f"{rel}/manifest.json: W-48: lists {out}, which doesn't exist")
    return problems
