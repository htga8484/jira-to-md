"""
Unit tests for the ADF -> Markdown converter.

Run from the project root:
    pip install -e ".[test]"
    pytest

These tests exercise every node and mark type listed in the ADF spec
mapping table, plus edge cases (None, empty docs, malformed input,
mark composition, nested lists, tables with and without headers).
"""
from __future__ import annotations

from jira_to_md import (
    NO_DESCRIPTION,
    PARSE_FAILURE,
    adf_to_markdown,
)


# ---------------------------------------------------------------------------
# Tiny helpers to construct ADF JSON structures concisely. Each returns
# the standard dict shape that Jira would send back.
# ---------------------------------------------------------------------------

def text(value: str, marks: list[dict] | None = None) -> dict:
    """Build a text node with optional marks."""
    n: dict = {"type": "text", "text": value}
    if marks:
        n["marks"] = marks
    return n


def para(*children: dict) -> dict:
    return {"type": "paragraph", "content": list(children)}


def doc(*children: dict) -> dict:
    return {"type": "doc", "version": 1, "content": list(children)}


def mark(name: str, **attrs) -> dict:
    """Build a mark dict; pass attrs as kwargs (e.g. href='...')."""
    m: dict = {"type": name}
    if attrs:
        m["attrs"] = attrs
    return m


# ---------------------------------------------------------------------------
# 1. Edge cases
# ---------------------------------------------------------------------------

def test_none_returns_placeholder() -> None:
    assert adf_to_markdown(None) == NO_DESCRIPTION


def test_empty_string_returns_placeholder() -> None:
    # Per spec, empty input → "No description provided."
    assert adf_to_markdown("") == NO_DESCRIPTION


def test_whitespace_string_returns_placeholder() -> None:
    assert adf_to_markdown("   \n  ") == NO_DESCRIPTION


def test_plain_string_returned_as_is() -> None:
    # v2 Jira fallback: description may be a plain string.
    assert adf_to_markdown("Just plain text.") == "Just plain text."


def test_empty_doc_returns_placeholder() -> None:
    assert adf_to_markdown(doc()) == NO_DESCRIPTION


def test_non_dict_non_str_input() -> None:
    # Numbers, lists at the top level — malformed input.
    assert adf_to_markdown(42) == PARSE_FAILURE
    assert adf_to_markdown([1, 2, 3]) == PARSE_FAILURE


def test_unknown_node_type_recurses_to_children() -> None:
    # An unknown wrapper type should not lose its text content.
    weird = doc({
        "type": "imaginaryNewBlock",
        "content": [text("hello")],
    })
    assert adf_to_markdown(weird) == "hello"


# ---------------------------------------------------------------------------
# 2. Inline marks
# ---------------------------------------------------------------------------

def test_strong_mark() -> None:
    out = adf_to_markdown(doc(para(text("bold", [mark("strong")]))))
    assert out == "**bold**"


def test_em_mark() -> None:
    out = adf_to_markdown(doc(para(text("italic", [mark("em")]))))
    assert out == "*italic*"


def test_code_mark() -> None:
    out = adf_to_markdown(doc(para(text("inline_code", [mark("code")]))))
    assert out == "`inline_code`"


def test_strike_mark() -> None:
    out = adf_to_markdown(doc(para(text("gone", [mark("strike")]))))
    assert out == "~~gone~~"


def test_underline_mark() -> None:
    out = adf_to_markdown(doc(para(text("under", [mark("underline")]))))
    assert out == "__under__"


def test_link_mark() -> None:
    out = adf_to_markdown(
        doc(para(text("Anthropic", [mark("link", href="https://anthropic.com")])))
    )
    assert out == "[Anthropic](https://anthropic.com)"


def test_subsup_is_passed_through() -> None:
    # Markdown has no native subscript/superscript — the mark is dropped
    # but the text remains.
    out = adf_to_markdown(doc(para(text("x2", [mark("subsup", type="sup")]))))
    assert out == "x2"


def test_combined_marks_link_outermost() -> None:
    # Bold + link should produce [**text**](url), not **[text](url)**.
    out = adf_to_markdown(
        doc(para(text("LINK", [
            mark("strong"),
            mark("link", href="https://example.com"),
        ])))
    )
    assert out == "[**LINK**](https://example.com)"


def test_bold_and_italic_combined() -> None:
    # ***text*** is the standard nested form.
    out = adf_to_markdown(
        doc(para(text("both", [mark("strong"), mark("em")])))
    )
    assert out == "***both***"


def test_code_inside_link() -> None:
    # Code is innermost; link wraps it.
    out = adf_to_markdown(
        doc(para(text("getX", [
            mark("code"),
            mark("link", href="https://docs.example.com"),
        ])))
    )
    assert out == "[`getX`](https://docs.example.com)"


def test_mixed_inline_text() -> None:
    out = adf_to_markdown(doc(para(
        text("Hello "),
        text("brave", [mark("strong")]),
        text(" "),
        text("world", [mark("em")]),
        text("."),
    )))
    assert out == "Hello **brave** *world*."


# ---------------------------------------------------------------------------
# 3. Inline non-text nodes
# ---------------------------------------------------------------------------

def test_hardbreak_emits_line_break() -> None:
    out = adf_to_markdown(doc(para(
        text("line one"),
        {"type": "hardBreak"},
        text("line two"),
    )))
    # Two trailing spaces + newline is the canonical markdown line break.
    assert out == "line one  \nline two"


def test_mention_uses_attrs_text() -> None:
    out = adf_to_markdown(doc(para(
        text("Hi "),
        {"type": "mention", "attrs": {"id": "abc123", "text": "@Alice"}},
        text("!"),
    )))
    assert out == "Hi @Alice!"


def test_emoji_uses_literal_character() -> None:
    out = adf_to_markdown(doc(para(
        {"type": "emoji", "attrs": {"shortName": ":smile:", "text": "😄"}},
    )))
    assert out == "😄"


def test_inline_card_renders_as_link() -> None:
    out = adf_to_markdown(doc(para(
        {"type": "inlineCard", "attrs": {"url": "https://example.com/issue/1"}},
    )))
    assert out == "[https://example.com/issue/1](https://example.com/issue/1)"


# ---------------------------------------------------------------------------
# 4. Block elements
# ---------------------------------------------------------------------------

def test_headings_levels_1_to_6() -> None:
    for level in range(1, 7):
        out = adf_to_markdown(doc({
            "type": "heading",
            "attrs": {"level": level},
            "content": [text(f"h{level}")],
        }))
        assert out == "#" * level + f" h{level}"


def test_heading_clamps_invalid_level() -> None:
    # ADF could in theory have level 7 or 0 — Markdown only goes 1–6.
    out = adf_to_markdown(doc({
        "type": "heading", "attrs": {"level": 9},
        "content": [text("oversized")],
    }))
    assert out.startswith("###### ")  # clamped to 6


def test_bullet_list_simple() -> None:
    out = adf_to_markdown(doc({
        "type": "bulletList",
        "content": [
            {"type": "listItem", "content": [para(text("first"))]},
            {"type": "listItem", "content": [para(text("second"))]},
        ],
    }))
    assert out == "- first\n- second"


def test_ordered_list_numbers_sequentially() -> None:
    out = adf_to_markdown(doc({
        "type": "orderedList",
        "content": [
            {"type": "listItem", "content": [para(text("alpha"))]},
            {"type": "listItem", "content": [para(text("beta"))]},
            {"type": "listItem", "content": [para(text("gamma"))]},
        ],
    }))
    assert out == "1. alpha\n2. beta\n3. gamma"


def test_nested_bullet_list_indents() -> None:
    inner_list = {
        "type": "bulletList",
        "content": [
            {"type": "listItem", "content": [para(text("child a"))]},
            {"type": "listItem", "content": [para(text("child b"))]},
        ],
    }
    out = adf_to_markdown(doc({
        "type": "bulletList",
        "content": [{
            "type": "listItem",
            "content": [para(text("parent")), inner_list],
        }],
    }))
    expected = "- parent\n  - child a\n  - child b"
    assert out == expected


def test_code_block_with_language() -> None:
    out = adf_to_markdown(doc({
        "type": "codeBlock",
        "attrs": {"language": "python"},
        "content": [text("print('hi')")],
    }))
    assert out == "```python\nprint('hi')\n```"


def test_code_block_without_language() -> None:
    out = adf_to_markdown(doc({
        "type": "codeBlock",
        "content": [text("anonymous")],
    }))
    # No language tag, just bare ``` fences.
    assert out == "```\nanonymous\n```"


def test_blockquote() -> None:
    out = adf_to_markdown(doc({
        "type": "blockquote",
        "content": [para(text("Quoted line."))],
    }))
    assert out == "> Quoted line."


def test_horizontal_rule() -> None:
    out = adf_to_markdown(doc(
        para(text("before")),
        {"type": "rule"},
        para(text("after")),
    ))
    assert out == "before\n\n---\n\nafter"


# ---------------------------------------------------------------------------
# 5. Tables
# ---------------------------------------------------------------------------

def _cell(kind: str, text_value: str) -> dict:
    return {"type": kind, "content": [para(text(text_value))]}


def test_table_with_header_row() -> None:
    table = {
        "type": "table",
        "content": [
            {"type": "tableRow", "content": [
                _cell("tableHeader", "Name"),
                _cell("tableHeader", "Role"),
            ]},
            {"type": "tableRow", "content": [
                _cell("tableCell", "Alice"),
                _cell("tableCell", "Engineer"),
            ]},
            {"type": "tableRow", "content": [
                _cell("tableCell", "Bob"),
                _cell("tableCell", "Designer"),
            ]},
        ],
    }
    out = adf_to_markdown(doc(table))
    expected = (
        "| Name | Role |\n"
        "| --- | --- |\n"
        "| Alice | Engineer |\n"
        "| Bob | Designer |"
    )
    assert out == expected


def test_table_without_header_inserts_empty_header() -> None:
    table = {
        "type": "table",
        "content": [
            {"type": "tableRow", "content": [
                _cell("tableCell", "x"),
                _cell("tableCell", "y"),
            ]},
            {"type": "tableRow", "content": [
                _cell("tableCell", "a"),
                _cell("tableCell", "b"),
            ]},
        ],
    }
    out = adf_to_markdown(doc(table))
    assert out.splitlines()[0] == "|  |  |"
    assert out.splitlines()[1] == "| --- | --- |"


# ---------------------------------------------------------------------------
# 6. Media
# ---------------------------------------------------------------------------

def test_media_emits_attachment_placeholder() -> None:
    media = {
        "type": "mediaSingle",
        "content": [{
            "type": "media",
            "attrs": {
                "id": "abc-123",
                "alt": "diagram.png",
                "type": "file",
            },
        }],
    }
    out = adf_to_markdown(doc(media))
    assert out == "[attachment: diagram.png]"


# ---------------------------------------------------------------------------
# 7. Combined / realistic document
# ---------------------------------------------------------------------------

def test_realistic_document() -> None:
    sample = doc(
        {"type": "heading", "attrs": {"level": 2}, "content": [text("Overview")]},
        para(
            text("This story covers the "),
            text("login flow", [mark("strong")]),
            text(" rewrite. See "),
            text("the Confluence doc", [
                mark("link", href="https://example.atlassian.net/wiki/x"),
            ]),
            text(" for context."),
        ),
        {"type": "bulletList", "content": [
            {"type": "listItem", "content": [para(text("OAuth 2.0 with PKCE"))]},
            {"type": "listItem", "content": [para(text("Session tokens in HttpOnly cookies"))]},
        ]},
        {"type": "codeBlock", "attrs": {"language": "python"}, "content": [
            text("def login(): pass"),
        ]},
    )
    out = adf_to_markdown(sample)
    # Verify each piece is present and formatted.
    assert "## Overview" in out
    assert "**login flow**" in out
    assert "[the Confluence doc](https://example.atlassian.net/wiki/x)" in out
    assert "- OAuth 2.0 with PKCE" in out
    assert "```python" in out
    assert "def login(): pass" in out


# ---------------------------------------------------------------------------
# 8. Failure handling
# ---------------------------------------------------------------------------

def test_parsing_exception_returns_placeholder(monkeypatch) -> None:
    """If a handler raises an exception, the public function should
    catch it, log a warning, and return PARSE_FAILURE rather than
    propagating. We force a failure by replacing one handler."""
    # NODE_HANDLERS is an implementation detail of jira_to_md.adf —
    # we reach into the submodule directly rather than expecting it
    # to be re-exported at the package root.
    from jira_to_md import adf

    def boom(node: dict) -> str:
        raise RuntimeError("boom")

    monkeypatch.setitem(adf.NODE_HANDLERS, "paragraph", boom)
    out = adf_to_markdown(doc(para(text("anything"))))
    assert out == PARSE_FAILURE
