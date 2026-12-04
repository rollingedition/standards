import json
import tomllib

import pytest

from re_standards import bookfmt, data_path, digest, flow, narrative, rules, standards_root, style
from bookkit import make_book

LONG = " ".join(["word"] * 240)

CHAPTER = f'''---
chapter_id: first-steps
---

# First steps

{LONG}

## Count the bad rows {{#count-bad-rows}}

{LONG}

[Example: count](../examples/count.py)

The export has {{{{out:count:unreadable amounts}}}} unreadable amounts, checked with pandas {{{{version:pandas}}}}.

**Working rule:** Coerce, count, then decide.
'''

COUNT = ('"""Count the rows whose amount is unreadable."""\nprint("unreadable amounts:", 1)\nprint("rows:", 9)\n',
         "unreadable amounts: 1\nrows: 9\n")


def book_with(tmp_path, chapter=CHAPTER, examples=None, pins="pandas==2.2.2\n"):
    root = make_book(tmp_path, chapter=chapter, examples=examples or {"count": COUNT})
    (root / "examples" / "requirements.txt").write_text(pins)
    (root / "examples" / ".python-version").write_text("3.12.15\n")
    return bookfmt.load_book(root)


def lint(book, **length):
    cfg = style.load_config()
    cfg["length"] = {**cfg["length"], "chapter_words": [1, 100_000], "section_words": [1, 100_000], "book_chapters": [1, 12], **length}
    return style.check_style(book, cfg)


def test_bindings_fill_in_output_values_and_pinned_versions(tmp_path):
    book = book_with(tmp_path)
    assert book.binding_problems() == []
    assert "has 1 unreadable amounts, checked with pandas 2.2.2" in book.bind(book.chapters[0].body)
    assert book.bind("{{version:python}}") == "3.12.15"
    html = bookfmt.render_chapter(book.chapters[0], lambda eid: "<pre></pre>", bind=book.bind)
    assert "has 1 unreadable amounts" in html and "{{" not in html


def test_unresolved_bindings_are_reported_with_their_line(tmp_path):
    chapter = CHAPTER.replace("{{out:count:unreadable amounts}}", "{{out:count:missing label}} {{out:nope:x}}") \
                     .replace("{{version:pandas}}", "{{version:numpy}}")
    problems = book_with(tmp_path, chapter=chapter).binding_problems()
    assert len(problems) == 3
    assert all(p.startswith("chapters/01-first-steps.md:15:") for p in problems)
    assert any("no line(s) labelled 'missing label'" in p for p in problems)
    assert any("there is no example 'nope'" in p for p in problems)
    assert any("numpy isn't pinned" in p for p in problems)


def test_a_clean_chapter_passes(tmp_path):
    assert lint(book_with(tmp_path)) == []


def test_time_words_banned_words_and_exclamations_name_their_rule(tmp_path):
    chapter = CHAPTER.replace(LONG + "\n\n[Example", "Recently, BM25 simply became the latest default!\n\n[Example")
    problems = lint(book_with(tmp_path, chapter=chapter))
    assert any("W-24" in p and '"recently"' in p for p in problems)
    assert any("W-24" in p and '"the latest"' in p for p in problems)
    assert any("W-35" in p and '"simply"' in p for p in problems)
    assert any("W-35: no exclamation marks" in p for p in problems)


def test_words_inside_code_are_not_prose(tmp_path):
    chapter = CHAPTER.replace(LONG + "\n\n[Example", "Call `just_do_it()` here.\n\n```python\nsimply = 'latest!'\n```\n\n[Example")
    assert lint(book_with(tmp_path, chapter=chapter)) == []


def test_a_typed_version_must_be_a_binding(tmp_path):
    chapter = CHAPTER.replace("{{version:pandas}}", "2.2.2").replace("pandas 2.2.2", "pandas 2.2.2")
    problems = lint(book_with(tmp_path, chapter=chapter))
    assert any("W-25" in p and "{{version:pandas}}" in p for p in problems)


def test_title_case_headings_and_missing_alt_text(tmp_path):
    chapter = CHAPTER.replace("## Count the bad rows", "## Count The Bad Rows") + "\n![](figure.png)\n"
    problems = lint(book_with(tmp_path, chapter=chapter))
    assert any("W-36" in p for p in problems)
    assert any("W-39" in p for p in problems)


def test_a_drafted_chapter_title_never_says_end_to_end_and_a_released_one_keeps_its_title(tmp_path):
    book = book_with(tmp_path, chapter=CHAPTER.replace("# First steps", "# Governance, end to end"))
    assert not any("W-4" in p for p in lint(book))                          # the test book is live
    book.manifest["status"] = "draft"
    (problem,) = [p for p in lint(book) if "W-4" in p]
    assert problem.startswith("chapters/01-first-steps.md: W-4:") and '"end to end"' in problem
    book = book_with(tmp_path / "b", chapter=CHAPTER.replace("# First steps", "# End-to-end tests for a first agent"))
    book.manifest["status"] = "draft"
    assert any('"end-to-end"' in p for p in lint(book))
    book = book_with(tmp_path / "c", chapter=CHAPTER.replace("# First steps", "# Predicting the next word"))
    book.manifest["status"] = "draft"
    assert not any("W-4" in p for p in lint(book))


def test_lengths_long_examples_and_chapter_count(tmp_path):
    long_example = ("\n".join(f"x{i} = {i}" for i in range(45)) + '\nprint("unreadable amounts:", 1)\n', "unreadable amounts: 1\n")
    book = book_with(tmp_path, examples={"count": long_example})
    problems = lint(book, chapter_words=[3000, 6000], section_words=[200, 900], book_chapters=[5, 12])
    assert not any("words of prose" in p or "for a section" in p for p in problems)   # lengths are warnings
    assert any("W-18" in p for p in problems)
    assert any("W-7: a book has 5 to 12 chapters" in p for p in problems)   # the test book is live with 1 chapter


def test_lengths_outside_the_ranges_are_to_read_again(tmp_path):
    """W-7's word ranges are for planning: a chapter or section outside them is a warning, never a failure."""
    book = book_with(tmp_path)
    cfg = style.load_config()
    cfg["length"] = {**cfg["length"], "chapter_words": [3000, 6000], "section_words": [200, 900]}
    warned = [p for p in style.check_warnings(book, cfg) if style.rule_of(p) == "W-7"]
    assert any("words of prose, outside the usual 3,000 to 6,000" in p for p in warned)
    assert all(p.endswith("(a warning: read it again)") for p in warned)
    assert not any(style.rule_of(p) == "W-7" and "words" in p for p in style.check_style(book, cfg))


def test_recorded_outputs_need_a_complete_manifest(tmp_path):
    book = book_with(tmp_path)
    folder = book.root / "examples" / "data" / "recorded" / "judgments"
    folder.mkdir(parents=True)
    assert any("need a manifest.json" in p for p in style.check_recordings(book.root))
    (folder / "manifest.json").write_text(json.dumps({"script": "recordings/judge.py", "model": "m", "outputs": ["j.jsonl"]}))
    problems = style.check_recordings(book.root)
    assert any("missing model_version, prompt_sha256, created" in p for p in problems)
    assert any("recordings/judge.py doesn't exist" in p for p in problems)
    assert any("lists j.jsonl, which doesn't exist" in p for p in problems)


def test_the_model_bar_is_configured_and_the_writer_prompt_names_it():
    """Haiku 5.5 drafts and Opus 5.5 critiques Rolling Edition's books; every role's model is on the bar."""
    with open(data_path("drafting.toml"), "rb") as f:
        bar = tomllib.load(f)["drafting"]
    models = bar["models"]
    assert len(models) == len(set(models))
    assert bar["roles"]["write"] == "claude-haiku-5-5" and bar["roles"]["critic"] == "claude-opus-5-5"
    assert all(m in models for m in [*bar["roles"].values(), *bar["member_roles"].values()])
    assert bar["context"]["max_prompt_tokens"] == 100000
    writer = (standards_root() / "prompts" / "writer.md").read_text()
    assert "`data/drafting.toml`" in writer and "Claude Haiku 5.5" in writer


def test_quoted_text_and_as_soon_as_are_not_ours(tmp_path):
    chapter = CHAPTER.replace(LONG + "\n\n[Example",
                              'The paper says "users click as soon as a result looks relevant" and “the latest run was simply better”. '
                              "Judge each result as soon as it loads.\n\n[Example")
    assert lint(book_with(tmp_path, chapter=chapter)) == []


def test_internal_links_must_name_live_ids(tmp_path):
    chapter = CHAPTER.replace(LONG + "\n\n[Example",
                              "See [counting](#count-bad-rows), [the chapter](#first-steps), [gone](#no-such-id) "
                              "and [chapter 2](02-other.md#x).\n\n[Example")
    problems = lint(book_with(tmp_path, chapter=chapter))
    assert any("#no-such-id" in p for p in problems)
    assert any("not by file name" in p for p in problems)
    assert not any("#count-bad-rows" in p or "#first-steps" in p for p in problems)


def test_internal_links_are_rewritten_by_the_renderer(tmp_path):
    book = book_with(tmp_path)
    chapter = book.chapters[0]
    chapter.body += "\nSee [elsewhere](#somewhere-else) and [here](#count-bad-rows).\n"
    html = bookfmt.render_chapter(chapter, lambda eid: "", bind=book.bind,
                                  link=lambda i: "/other/page#somewhere-else" if i == "somewhere-else" else None)
    assert 'href="/other/page#somewhere-else"' in html and 'href="#count-bad-rows"' in html


def test_a_table_wider_than_a_phone_names_w53(tmp_path):
    wide = "| " + " | ".join(f"c{i}" for i in range(7)) + " |\n|" + "---|" * 7 + "\n| " + " | ".join("1" * 7) + " |\n"
    narrow = "| a | b |\n| :--- | ---: |\n| 1 | 2 |\n"
    problems = lint(book_with(tmp_path, chapter=CHAPTER + "\n" + wide + "\n" + narrow))
    w53 = [p for p in problems if "W-53" in p]
    assert len(w53) == 1 and "7 columns" in w53[0]


def test_the_renderer_wraps_tables_only_when_asked(tmp_path):
    book = book_with(tmp_path)
    chapter = book.chapters[0]
    chapter.body += "\n| Run | nDCG@10 |\n| --- | ---: |\n| BM25 | 0.412 |\n"
    plain = bookfmt.render_chapter(chapter, lambda eid: "", bind=book.bind)
    wrapped = bookfmt.render_chapter(chapter, lambda eid: "", bind=book.bind, table_wrap=("<div class=\"frame\">", "</div>"))
    assert "<table>" in plain and "frame" not in plain
    assert wrapped.count('<div class="frame">') == 1 and "</table>\n</div>" in wrapped
    assert wrapped.index('<div class="frame">') < wrapped.index("<table>")


def w10(tmp_path, chapter):
    return [p for p in lint(book_with(tmp_path, chapter=chapter)) if "W-10" in p]


def test_a_working_rule_when_used_closes_its_section_under_its_label(tmp_path):
    """W-10: a section needs no working rule, but one that's used takes the label from config, so a retired
    one is named, and a rule that isn't last, or a second rule, is out of place."""
    assert w10(tmp_path / "ok", CHAPTER) == []
    retired = w10(tmp_path / "old", CHAPTER.replace("**Working rule:**", "**What to do:**"))
    assert len(retired) == 1 and '"**Working rule:**", not "**What to do:**"' in retired[0] and ":17:" in retired[0]
    missing = w10(tmp_path / "missing", CHAPTER.replace("**Working rule:** Coerce", "Coerce"))
    lower = w10(tmp_path / "lower", CHAPTER.replace("**Working rule:** Coerce", "**Working rule:** coerce"))
    assert len(lower) == 1 and "start the working rule with a capital" in lower[0]
    assert missing == []                                   # a section may end when its reasoning is complete
    early = w10(tmp_path / "early", CHAPTER.replace("**Working rule:** Coerce, count, then decide.\n",
                                                    "**Working rule:** Coerce, count, then decide.\n\nOne more thing.\n"))
    assert len(early) == 1 and "move what follows it above it" in early[0]
    twice = w10(tmp_path / "twice", CHAPTER.replace("\n[Example: count]", "\n**Working rule:** Count first.\n\n[Example: count]"))
    assert len(twice) == 1 and "move what follows it above it" in twice[0]


def test_subsections_may_close_with_rules_and_summaries_need_none(tmp_path):
    """A ### subsection, or the text before it, may close with its own rule; the ## section's last rule may come
    at the end of its last subsection; and a section that ends in a list, like a chapter's summary, has none."""
    chapter = CHAPTER.replace("**Working rule:** Coerce, count, then decide.\n", "### Then decide {#then-decide}\n\n"
                              "**Working rule:** Coerce, count, then decide.\n") + (
        "\n## Decide again {#decide-again}\n\nWords.\n\n**Working rule:** Decide.\n\n### A detail {#a-detail}\n\nMore.\n\n"
        "**Working rule:** Decide twice.\n\n## What this chapter decided {#decided}\n\n- **Coerce.** Then count.\n")
    assert w10(tmp_path, chapter) == []


def test_the_renderer_marks_working_rules_only_when_asked(tmp_path):
    book = book_with(tmp_path)
    chapter = book.chapters[0]
    chapter.body += "\n**What to do:** an earlier label.\n\n**Not a rule:** a bold start.\n"
    plain = bookfmt.render_chapter(chapter, lambda eid: "", bind=book.bind)
    assert "working-rule" not in plain and "<strong>Working rule:</strong> Coerce" in plain
    marked = bookfmt.render_chapter(chapter, lambda eid: "", bind=book.bind, working_rule=("Working rule", "What to do"))
    assert ('<p class="working-rule"><strong class="working-rule-label">Working rule<span class="visually-hidden">:</span>'
            '</strong> Coerce, count, then decide.</p>') in marked
    assert '<strong class="working-rule-label">What to do<span' in marked and "<p><strong>Not a rule:</strong>" in marked
    assert marked.count('class="working-rule"') == 2


def test_a_book_may_skip_rules_it_does_not_keep(tmp_path, capsys):
    """A short book skips W-7's lengths and keeps every other rule; the command line takes the same list."""
    from re_standards import cli
    chapter = CHAPTER.replace(LONG + "\n\n[Example", "Short, and simply put.\n\n[Example")
    book = book_with(tmp_path, chapter=chapter)
    everything = style.check_style(book) + style.check_warnings(book)
    assert any("words of prose, outside" in p for p in everything) and any("W-35" in p for p in everything)
    kept = style.check_style(book, skip={"W-7"}) + style.check_warnings(book, skip={"W-7"})
    assert kept and not any(style.rule_of(p) == "W-7" for p in kept) and any("W-35" in p for p in kept)
    assert style.rule_of("W-26: chapters/01.md:3: unresolved") == "W-26"
    assert cli.main(["style", "--book", str(book.root), "--skip", "W-7"]) == 1        # W-35 still fails
    out = capsys.readouterr()
    assert "W-7" not in out.err and "W-35" in out.err
    assert cli.main(["style", "--book", str(book.root), "--skip", "W-7,W-35", "--skip", "W-10"]) in (0, 1)
    assert "W-35" not in capsys.readouterr().err
    assert cli.main(["style", "--book", str(book.root), "--skip", "chapter length"]) == 1
    assert "--skip takes rule IDs" in capsys.readouterr().err



def test_a_book_may_keep_its_own_length_limits(tmp_path, capsys):
    """A short book's chapter minimum, given on the command line: the rest of W-7 still applies."""
    from re_standards import cli
    words = lambda n: " ".join(["term"] * n)                       # noqa: E731
    book = book_with(tmp_path, chapter=CHAPTER.replace(LONG, words(300), 1).replace(LONG, words(1000), 1))
    cfg, wrong = style.with_limits(style.load_config(), ["chapter_words=1500,6000"])
    assert not wrong and cfg["length"]["chapter_words"] == [1500, 6000] and cfg["length"]["section_words"] == [200, 900]
    warned = style.check_warnings(book, cfg)
    assert any("outside the usual 1,500 to 6,000" in p for p in warned)                 # 1,300-odd words: still short
    assert any("outside the usual 200 to 900 for a section" in p for p in warned)       # the section range stays
    longer = book_with(tmp_path / "b", chapter=CHAPTER.replace(LONG, words(700), 1).replace(LONG, words(800), 1))
    kept = style.check_warnings(longer, cfg)
    assert not any("words of prose" in p for p in kept)                                 # 1,500-odd words now fit
    assert any("outside the usual 3,000 to 6,000" in p for p in style.check_warnings(longer))  # the standards' own
    assert cli.main(["style", "--book", str(longer.root), "--limit", "chapter_words=1500,6000"]) == 1
    out = capsys.readouterr()
    assert "words of prose" not in out.err and "W-7: a book has 5 to 12 chapters" in out.err   # the chapter count fails
    for bad in ("chapter_words=1500", "pages=1,2", "chapter_words=6000,1500", "example_lines=1,2", "chapter words"):
        assert cli.main(["style", "--book", str(longer.root), "--limit", bad]) == 1
        assert "--limit" in capsys.readouterr().err
    assert style.with_limits(style.load_config(), ["example_lines=50"])[0]["length"]["example_lines"] == 50


# ---------------------------------------------------------------- section 14, Narrative (W-61 to W-68; Nov 13, 2026)

def more_chapters(book, *openings):
    """The book with more chapters, each opening with the given text; reloaded."""
    for i, text in enumerate(openings, 2):
        (book.root / "chapters" / f"0{i}-more-{i}.md").write_text(
            f"---\nchapter_id: more-{i}\n---\n\n# More {i}\n\n{text}\n\n## Part {i} {{#part-{i}}}\n\n{LONG}\n\n"
            "**Working rule:** Keep going.\n")
    return bookfmt.load_book(book.root)


CHECK = ('"""Check the export twice, and count what it holds."""\nprint("same as before:", True)\n'
         + "".join(f'print("n{i}:", {i})\n' for i in range(6)),
         "same as before: True\n" + "".join(f"n{i}: {i}\n" for i in range(6)))


def test_a_bound_yes_or_no_fails_and_a_ledger_of_numbers_warns(tmp_path):
    """W-61: a yes or no is asserted, never bound into the prose; more than 4 bound numbers in a paragraph is a
    warning to lead with the point."""
    chapter = CHAPTER.replace(LONG + "\n\n[Example", "The second run agrees: {{out:check:same as before}}.\n\n"
                              + " ".join(f"It holds {{{{out:check:n{i}}}}} of kind {i}." for i in range(5))
                              + "\n\n" + " ".join(f"It holds {{{{out:check:n{i}}}}}." for i in range(4)) + "\n\n[Example")
    book = book_with(tmp_path, chapter=chapter, examples={"count": COUNT, "check": CHECK})
    problems = lint(book)
    assert [p for p in problems if "W-61" in p] == [
        'chapters/01-first-steps.md:11: W-61: {{out:check:same as before}} puts "True" in the prose; assert it in the '
        "example and state it as a fact, or print a word the sentence can use"]
    warned = style.check_warnings(book)
    assert [p.split(" bound")[0] for p in warned if "W-61" in p] == ["chapters/01-first-steps.md:13: W-61: 5"]
    assert all(p.endswith("(a warning: read it again)") for p in warned)
    assert style.check_warnings(book, skip={"W-61"}) == [p for p in warned if "W-61" not in p]


def test_quotations_and_links_warn_past_their_limits(tmp_path):
    """W-62: one quotation of 4 words or more in a paragraph, a quoted term doesn't count; 2 links in a sentence."""
    one = 'The guide says "rank by what the shopper meant" for this case, and calls it "intent".'
    two = 'The guide says "rank by what the shopper meant" and "count every result as judged".'
    links = "See [one](https://example.org/1), [two](https://example.org/2) and [three](https://example.org/3)."
    chapter = CHAPTER.replace(LONG + "\n\n[Example", f"{one}\n\n{two}\n\n{links}\n\n[Example")
    warned = [p for p in style.check_warnings(book_with(tmp_path, chapter=chapter)) if "W-62" in p]
    assert len(warned) == 2
    assert warned[0].startswith("chapters/01-first-steps.md:13: W-62: 2 quotations in one paragraph")
    assert warned[1].startswith("chapters/01-first-steps.md:15: W-62: 3 links in one sentence")


def test_a_stock_opener_or_phrase_fails_past_twice_in_a_chapter(tmp_path):
    """W-63: "For the store," and its kin open at most two sentences in a chapter; "as here" appears at most twice."""
    three = " ".join(f"For the store, take product {i}." for i in range(3))
    book = book_with(tmp_path, chapter=CHAPTER.replace(LONG + "\n\n[Example", three + "\n\n[Example"))
    found = [p for p in lint(book) if "W-63" in p]
    assert len(found) == 1 and found[0].startswith('chapters/01-first-steps.md:11: W-63: "For the store," 3 times in '
                                                   "this chapter (lines 11, 11, 11), 2 at most")
    two = " ".join(f"In the store, take product {i}." for i in range(2)) + " Measure it, as here. Count it, as here."
    assert not [p for p in lint(book_with(tmp_path / "b", chapter=CHAPTER.replace(LONG + "\n\n[Example", two + "\n\n[Example")))
                if "W-63" in p]
    thrice = "Measure it, as here. Count it, as here. Sort it, as here."
    assert any('W-63: "as here" 3 times' in p
               for p in lint(book_with(tmp_path / "c", chapter=CHAPTER.replace(LONG + "\n\n[Example", thrice + "\n\n[Example"))))


def test_a_long_sentence_said_twice_in_the_book_fails_unless_its_words_are_a_sources(tmp_path):
    """W-63: a sentence of 12 words or more says its thing once in a book; a source quoted twice is the source's."""
    said = "A check that runs only when someone remembers to run it is a report, and reports go unread."
    quoted = 'The law says "the withdrawal of consent shall not affect the lawfulness of processing based on it".'
    book = more_chapters(book_with(tmp_path), f"{said} {quoted}", f"{said} {quoted}")
    found = [p for p in lint(book) if "W-63" in p]
    assert len(found) == 1                                                  # the quoted law isn't flagged
    assert found[0].startswith("chapters/03-more-3.md:7: W-63: this sentence is also at chapters/02-more-2.md:7: "
                               '"A check that runs only when someone remembers to run it is a report')


def test_a_sentence_opening_shared_by_three_chapters_fails_but_the_promise_doesnt(tmp_path):
    """W-64: the same ten opening words in three chapters are a template; W-2's promise opens every chapter."""
    case = "The platform, the online learning platform this book follows, sells courses about {}."
    promise = "By the end of this chapter you can find the {} in any table you're given."
    book = more_chapters(book_with(tmp_path), *(f"{promise.format(w)} {case.format(w)}" for w in ("cats", "dogs", "owls")))
    found = [p for p in lint(book) if "W-64" in p]
    assert found == ['chapters/02-more-2.md:7: W-64: 3 chapters open a sentence with "The platform the online learning '
                     'platform this book follows sells" (chapters/02-more-2.md:7, chapters/03-more-3.md:7, '
                     "chapters/04-more-4.md:7); write each in that chapter's own words"]
    assert not [p for p in lint(more_chapters(book_with(tmp_path / "b"), case.format("cats"), case.format("dogs")))
                if "W-64" in p]                                                        # two chapters: not yet a template


def test_an_example_needs_a_docstring_and_its_comments_dont_count_toward_its_length(tmp_path):
    """W-68 and W-18: a docstring opens every example, and neither it nor a comment line counts toward the limit;
    an index with a literal offset and no comment near it is a warning."""
    bare = ('ids = [1, 2, 3]\nprint("rest:", ids[0 + 1:])\n', "rest: [2, 3]\n")
    commented = ('"""What follows the first id.\n\nTwo lines of docstring."""\n'
                 + "".join(f"# a note on step {i}\nx{i} = {i}\n" for i in range(38))
                 + 'ids = [1, 2, 3]\nprint("rest:", ids[0 + 1:])                # the ids after the start marker\n',
                 "rest: [2, 3]\n")
    book = book_with(tmp_path, examples={"count": COUNT, "bare": bare, "commented": commented})
    problems = lint(book)
    assert [p for p in problems if "W-68" in p] == [
        "examples/bare.py: W-68: open the example with a docstring of one or two sentences: what it shows, and which "
        "printed line the prose's point rests on"]
    assert not [p for p in problems if "W-18" in p]                         # 40 lines of code, 38 comments aside
    assert style.narrative.code_lines(commented[0]) == 40
    warned = [p for p in style.check_warnings(book) if "W-68" in p]
    assert warned == ["examples/bare.py:2: W-68: an index with an offset, ids[0 + 1:]; say why in a comment on its line, "
                      "in the prose's words (a warning: read it again)"]


def test_re_check_style_lists_what_to_read_again_and_still_passes(tmp_path, capsys):
    from re_standards import cli
    chapter = CHAPTER.replace(LONG + "\n\n[Example", 'He wrote "rank by what the shopper meant" and "count every result '
                              'as judged".\n\n[Example')
    book = book_with(tmp_path, chapter=chapter)
    assert cli.main(["style", "--book", str(book.root), "--skip", "W-7"]) == 0
    err = capsys.readouterr().err
    assert "Writing standards, to read again: 1 warning(s)" in err and "W-62: 2 quotations" in err
    assert cli.main(["style", "--book", str(book.root), "--skip", "W-7,W-62"]) == 0
    assert "to read again" not in capsys.readouterr().err


# ---------------------------------------------------------------- section 11, Reading flow (W-83; Nov 29, 2026)

def with_text(text: str) -> str:
    return CHAPTER.replace(LONG + "\n\n[Example", text + "\n\n[Example")


def test_a_verb_of_mind_given_to_a_program_is_a_note_and_never_a_failure(tmp_path):
    """W-83: a guard can't refuse, and the reader can decide. The note lists the sentence, and the chapter whose rate
    is past [style]'s; neither fails the check."""
    book = book_with(tmp_path, chapter=with_text("The guard refuses good SQL. The reader decides which rows to keep."))
    assert not [p for p in lint(book) if "W-83" in p]
    warned = [p for p in style.check_warnings(book) if style.rule_of(p) == "W-83"]
    assert warned == [
        "chapters/01-first-steps.md: W-83: 1 verb(s) of mind with a subject that can't have one in 5 sentences, 200 per "
        "1,000, past [style]'s 10; read them again, and keep minds for people" + narrative.NOTE,
        'chapters/01-first-steps.md:11: W-83: "guard refuses" gives a verb of mind to something that can\'t have one; say '
        'what it does, as a guard rejects, a specification requires, a chapter shows ("The guard refuses good SQL.")'
        + narrative.NOTE]
    assert not [p for p in style.check_warnings(book, skip={"W-83"}) if "W-83" in p]
    cfg = style.load_config()
    cfg["style"] = {**cfg["style"], "minded_per_1k_sentences": 1000}          # the rate is config's, not the code's
    assert [p for p in style.check_warnings(book, cfg) if "W-83" in p] == warned[1:]
    person = book_with(tmp_path / "b", chapter=with_text("The reader decides which rows to keep."))
    assert not [p for p in style.check_warnings(person) if "W-83" in p]


@pytest.mark.parametrize("sentence, found", [
    ("The guard refuses good SQL.", [("guard", "refuses")]),
    ("The host can decide what each server sees.", [("host", "decide")]),
    ("The guard doesn’t refuse it.", [("guard", "refuse")]),
    ("A check that decides the result runs last.", [("check", "decides")]),
    ("The gate, which never refuses, logs each query.", [("gate", "refuses")]),
    ("Those tools know one vocabulary.", [("tools", "know")]),
    ("`merge()` knows the keys.", [("`merge()`", "knows")]),
    ("It decides.", [("It", "decides")]),
    ("These rows are what chapter 3 chose.", [("chapter 3", "chose")]),
    ("The reader decides which rows to keep.", []),
    ("Readers and the team choose a table, and nobody knows why.", []),
    ("You'll know when it fails.", []),
    ("The model decides which tool to call.", []),                  # a model may have one, when its choice is the point
    ("A shopper who types it wants a curtain.", []),
    ("To decide, run it and then ask.", []),
    ('The old text said "the guard refuses" here.', []),           # the source's words
    ("Read Know Your Data first.", []),                             # a title
])
def test_the_subject_of_a_verb_of_mind_is_the_word_before_it(sentence, found):
    """W-83's word list: the subject is the word before the verb, past adverbs and auxiliaries, or a relative's head;
    what can't be read without a parser is left alone."""
    cfg = style.load_config()["style"]
    verbs, minds = {v.lower() for v in cfg["minded_verbs"]}, {m.lower() for m in cfg["minds"]}
    assert flow.minded(sentence, verbs, minds) == found


def test_re_check_style_prints_w83_notes_and_exits_0_either_way(tmp_path, capsys):
    from re_standards import cli
    minded = book_with(tmp_path / "a", chapter=with_text("The guard refuses good SQL."))
    assert cli.main(["style", "--book", str(minded.root), "--skip", "W-7"]) == 0
    err = capsys.readouterr().err
    assert "Writing standards, to read again: 2 warning(s)" in err and 'W-83: "guard refuses"' in err
    person = book_with(tmp_path / "b", chapter=with_text("The reader decides which rows to keep."))
    assert cli.main(["style", "--book", str(person.root), "--skip", "W-7"]) == 0
    assert "W-83" not in capsys.readouterr().err


def test_w83_follows_w51_is_dated_and_the_critic_checks_it():
    text = (standards_root() / "writing" / "README.md").read_text()
    flow_section = text.split("## 11. Reading flow")[1].split("## 12. ")[0]
    assert flow_section.index("**W-51 ") < flow_section.index("**W-83 ") < flow_section.index("**W-52 ")
    w83 = next(r for s in digest.parse(text) if s.number == 11 for r in s.rules if r.id == "W-83")
    assert w83.checks == ["lint", "critic"]                         # how `re-check rules` lists it
    assert "W-83" in rules.dated()
    critic = (standards_root() / "prompts" / "critic.md").read_text()
    assert "W-83" in critic and '"the rows that the merge wrote"' in critic and '"The guard rejects good SQL"' in critic
    assert "W-83" in (standards_root() / "prompts" / "writer.md").read_text()        # and the writer writes to it
