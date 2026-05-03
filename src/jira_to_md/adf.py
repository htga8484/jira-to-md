"""
ADF → Markdown converter.

Atlassian Document Format (ADF) is a JSON tree describing rich text.
Every node has:
  - "type"     — kind of node (e.g. "paragraph", "text", "heading")
  - "content"  — array of child nodes, when present (recursive structure)
  - "attrs"    — type-specific attributes (e.g. heading level, link URL)
  - "marks"    — formatting decorations on text nodes (bold, italic, ...)

We convert ADF to Markdown using a recursive dispatch pattern:
    adf_to_markdown(root) → _convert_node(node) → NODE_HANDLERS[type](node)
Each handler returns the Markdown string for its subtree, recursively
invoking _convert_node for child nodes.

Public API: `adf_to_markdown(node)`, plus `NO_DESCRIPTION` /
`PARSE_FAILURE` constants for callers that want to detect those
specific outcomes.
"""

from __future__ import annotations

import logging
import re
from typing import Any

log = logging.getLogger(__name__)


# ----- 1. Recursion helpers --------------------------------------------

def _convert_node(node: Any) -> str:
    """Convert a single ADF node to its Markdown representation.

    Looks up the node's type in NODE_HANDLERS and delegates. Unknown
    types fall through to a defensive default that emits the node's
    children (so we don't lose content on unexpected input).
    """
    if node is None:
        return ""
    if isinstance(node, str):
        # Loose input — should not happen for valid ADF, but be lenient.
        return node
    if not isinstance(node, dict):
        return ""

    node_type = node.get("type")
    handler = NODE_HANDLERS.get(node_type, _handle_unknown)
    return handler(node)


def _convert_children(node: dict) -> str:
    """Convert every child of `node` and concatenate the results."""
    return "".join(
        _convert_node(child) for child in (node.get("content") or [])
    )


# ----- 2. Block-level handlers -----------------------------------------

def _handle_doc(node: dict) -> str:
    """The root container — just join child output."""
    return _convert_children(node)


def _handle_paragraph(node: dict) -> str:
    """A paragraph emits its children followed by a blank line."""
    return _convert_children(node) + "\n\n"


def _handle_heading(node: dict) -> str:
    """`# ` (×level) prefix. Markdown supports levels 1–6."""
    level = node.get("attrs", {}).get("level", 1)
    level = max(1, min(6, int(level)))
    return ("#" * level) + " " + _convert_children(node) + "\n\n"


def _handle_bulletList(node: dict) -> str:
    """Each child listItem becomes a `- ` line."""
    items = [
        _render_list_item(child, "- ")
        for child in (node.get("content") or [])
        if child.get("type") == "listItem"
    ]
    if not items:
        return ""
    return "\n" + "\n".join(items) + "\n\n"


def _handle_orderedList(node: dict) -> str:
    """Each child listItem becomes a `N. ` line."""
    items = []
    for index, child in enumerate(node.get("content") or [], start=1):
        if child.get("type") == "listItem":
            items.append(_render_list_item(child, f"{index}. "))
    if not items:
        return ""
    return "\n" + "\n".join(items) + "\n\n"


def _handle_listItem(node: dict) -> str:
    """Direct conversion when called outside of a list context."""
    return _convert_children(node)


def _render_list_item(item_node: dict, marker: str) -> str:
    """Render one list item, prepending `marker` to the first line and
    indenting continuation lines so nested content stays visually
    inside the bullet."""
    content = _convert_children(item_node).strip()
    # Collapse runs of blank lines — they break list continuation in
    # most Markdown renderers when nested inside a list item.
    content = re.sub(r"\n{2,}", "\n", content)

    lines = content.split("\n") if content else [""]
    indent = " " * len(marker)
    rendered = marker + lines[0]
    for line in lines[1:]:
        rendered += "\n" + indent + line
    return rendered


def _handle_codeBlock(node: dict) -> str:
    """Triple-backtick fenced code block. Language goes after the opener."""
    language = (node.get("attrs", {}) or {}).get("language", "") or ""
    inner = _convert_children(node)
    return f"```{language}\n{inner}\n```\n\n"


def _handle_blockquote(node: dict) -> str:
    """Prefix every line with `> `."""
    inner = _convert_children(node).rstrip("\n")
    quoted = "\n".join(("> " + line) if line else ">" for line in inner.split("\n"))
    return quoted + "\n\n"


def _handle_rule(node: dict) -> str:
    """Horizontal rule."""
    return "---\n\n"


def _handle_table(node: dict) -> str:
    """ADF table → GitHub-flavoured Markdown table.

    Markdown tables are limited (no row/col-spans, single-line cells)
    so we render best-effort: cell content is flattened to one line by
    replacing internal newlines with spaces.
    """
    rows: list[list[str]] = []
    first_row_is_header = False

    for index, row in enumerate(node.get("content") or []):
        if row.get("type") != "tableRow":
            continue
        cells = []
        cell_types = []
        for cell in row.get("content") or []:
            ctype = cell.get("type")
            if ctype not in ("tableCell", "tableHeader"):
                continue
            cell_types.append(ctype)
            text = _convert_children(cell).strip().replace("\n", " ")
            cells.append(text)
        if index == 0 and cell_types and all(t == "tableHeader" for t in cell_types):
            first_row_is_header = True
        rows.append(cells)

    if not rows:
        return ""

    # Pad to a uniform column count.
    max_cols = max(len(r) for r in rows)
    rows = [r + [""] * (max_cols - len(r)) for r in rows]

    if not first_row_is_header:
        # Markdown requires a header row; synthesise an empty one.
        rows.insert(0, [""] * max_cols)

    md_lines = ["| " + " | ".join(rows[0]) + " |"]
    md_lines.append("| " + " | ".join("---" for _ in range(max_cols)) + " |")
    for r in rows[1:]:
        md_lines.append("| " + " | ".join(r) + " |")

    return "\n".join(md_lines) + "\n\n"


def _handle_tableRow(node: dict) -> str:
    """Should normally be consumed by _handle_table; defensive default."""
    return _convert_children(node)


def _handle_tableCell(node: dict) -> str:
    """Same — consumed by _handle_table; defensive default."""
    return _convert_children(node)


def _handle_tableHeader(node: dict) -> str:
    """Same — consumed by _handle_table; defensive default."""
    return _convert_children(node)


def _handle_mediaSingle(node: dict) -> str:
    """Wrapper around a single media node — pass through."""
    return _convert_children(node)


def _handle_mediaGroup(node: dict) -> str:
    """Container for multiple media nodes — pass through."""
    return _convert_children(node)


def _handle_media(node: dict) -> str:
    """ADF media (an image or attachment reference). We can't display
    binary data in markdown so we emit a placeholder that names the file."""
    attrs = node.get("attrs") or {}
    name = (
        attrs.get("alt")
        or attrs.get("collection")
        or attrs.get("id")
        or "media"
    )
    return f"[attachment: {name}]"


# ----- 3. Inline handlers ----------------------------------------------

def _handle_text(node: dict) -> str:
    """Raw text, with marks applied (innermost first, link outermost)."""
    text = node.get("text", "")
    marks = node.get("marks") or []

    # The order in which marks are nested matters. We sort so:
    #   code (innermost) < strike < underline < em < strong < link (outermost)
    # That produces e.g. `[**bold link**](url)` instead of `**[bold link](url)**`.
    mark_order = {
        "code":      0,
        "strike":    1,
        "underline": 2,
        "em":        3,
        "strong":    4,
        "link":      5,
    }
    sorted_marks = sorted(
        marks, key=lambda m: mark_order.get(m.get("type"), 99)
    )
    for mark in sorted_marks:
        text = _apply_mark(text, mark)
    return text


def _apply_mark(text: str, mark: dict) -> str:
    """Wrap `text` with the markdown syntax for one mark."""
    mtype = mark.get("type")
    if mtype == "strong":
        return f"**{text}**"
    if mtype == "em":
        return f"*{text}*"
    if mtype == "code":
        return f"`{text}`"
    if mtype == "strike":
        return f"~~{text}~~"
    if mtype == "underline":
        return f"__{text}__"
    if mtype == "link":
        href = (mark.get("attrs") or {}).get("href", "")
        return f"[{text}]({href})" if href else text
    if mtype == "subsup":
        # Markdown has no native subscript / superscript syntax; per the
        # spec we drop the mark and pass the text through unchanged.
        return text
    # Unknown mark — preserve the text.
    return text


def _handle_hardBreak(node: dict) -> str:
    """A forced line break inside a paragraph. Two trailing spaces +
    newline is the canonical Markdown line-break syntax."""
    return "  \n"


def _handle_mention(node: dict) -> str:
    """User mention. ADF puts the display name in attrs.text, including
    the leading `@` sign."""
    attrs = node.get("attrs") or {}
    return attrs.get("text") or f"@{attrs.get('id', 'user')}"


def _handle_emoji(node: dict) -> str:
    """Use the literal emoji character if available, else the shortname."""
    attrs = node.get("attrs") or {}
    return attrs.get("text") or attrs.get("shortName", "")


def _handle_inlineCard(node: dict) -> str:
    """An auto-linked URL card."""
    url = (node.get("attrs") or {}).get("url", "")
    return f"[{url}]({url})" if url else ""


# ----- 4. Default / unknown ---------------------------------------------

def _handle_unknown(node: dict) -> str:
    """Fallback for ADF node types we don't recognise.

    We log at DEBUG level (so --vv users see it) and recurse into the
    children so we don't lose their text content.
    """
    log.debug("Unknown ADF node type: %r", node.get("type"))
    return _convert_children(node)


# ----- 5. Dispatch table ------------------------------------------------
# Maps each ADF "type" string to the handler that renders it. The dict
# is constructed AFTER the handler definitions, but referenced by
# _convert_node only at call time, so there's no ordering issue.

NODE_HANDLERS: dict[str, Any] = {
    # block
    "doc":          _handle_doc,
    "paragraph":    _handle_paragraph,
    "heading":      _handle_heading,
    "bulletList":   _handle_bulletList,
    "orderedList":  _handle_orderedList,
    "listItem":     _handle_listItem,
    "codeBlock":    _handle_codeBlock,
    "blockquote":   _handle_blockquote,
    "rule":         _handle_rule,
    "table":        _handle_table,
    "tableRow":     _handle_tableRow,
    "tableCell":    _handle_tableCell,
    "tableHeader":  _handle_tableHeader,
    "mediaSingle":  _handle_mediaSingle,
    "mediaGroup":   _handle_mediaGroup,
    "media":        _handle_media,
    # inline
    "text":         _handle_text,
    "hardBreak":    _handle_hardBreak,
    "mention":      _handle_mention,
    "emoji":        _handle_emoji,
    "inlineCard":   _handle_inlineCard,
}


# ----- 6. Public entry point --------------------------------------------

NO_DESCRIPTION = "No description provided."
PARSE_FAILURE = "[Content could not be parsed]"


def adf_to_markdown(node: Any) -> str:
    """Convert an ADF tree (or v2 string fallback) to Markdown.

    Edge cases (per spec):
      - None / empty input          → "No description provided."
      - Plain string (v2 fallback)  → returned as-is
      - Empty / contentless ADF doc → "No description provided."
      - Any parsing exception       → "[Content could not be parsed]"
    """
    # None or empty.
    if node is None:
        return NO_DESCRIPTION

    # v2 fallback: some older Jira instances return a plain string for
    # the description field.
    if isinstance(node, str):
        return node if node.strip() else NO_DESCRIPTION

    # Anything other than a dict at this point is malformed.
    if not isinstance(node, dict):
        return PARSE_FAILURE

    try:
        result = _convert_node(node)
    except Exception as e:  # noqa: BLE001 — see comment below
        # We intentionally catch broadly: ADF is user-supplied data and
        # we want one bad description to skip with a placeholder rather
        # than crash the whole export. The exception is logged so it
        # can be diagnosed later.
        log.warning("ADF parsing failed: %s", e)
        return PARSE_FAILURE

    # Trim and collapse runs of 3+ blank lines to a single blank line
    # — keeps output tidy without changing structure.
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result if result else NO_DESCRIPTION
