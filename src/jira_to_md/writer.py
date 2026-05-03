"""
Path resolution + Markdown writer.

This module combines two concerns that work together:

  1. **Path helpers** — turn a Jira issue into a concrete file path.
     The folder hierarchy mirrors Jira's parent-child relationships:

       {output_dir}/
         EPIC-1 - Big Epic/                  ← top-level parent (folder)
           EPIC-1 - Big Epic.md              ← the Epic's own .md file
           Story/                            ← child issue type subfolder
             STORY-1 - First Story/          ← Story has children → folder
               STORY-1 - First Story.md
               Sub-task/
                 ST-1 - Sub-task A.md        ← leaf (no children) → flat
             STORY-2 - Standalone.md         ← Story without children → flat
         No Parent/                          ← orphans / inaccessible-parent
           Bug/
             BUG-1 - Lonely Bug.md

     Rules:
       - An issue gets a FOLDER (not a flat file) if it has any
         children we can see — its .md file lives inside that folder
         alongside child subdirectories.
       - An issue gets a FLAT .md if it has no visible children.
       - Issues whose IMMEDIATE parent isn't visible to us go under
         "No Parent/{ISSUE_TYPE}/" — same for children of such issues,
         so the whole subtree stays consistent.

  2. **Markdown writer** — turns a fully-fetched Jira issue into the
     Markdown content we save to disk. The output mirrors the spec:

         # KEY — Summary

         ## Details
         | Field | Value |
         ...

         ## Description
         {adf_to_markdown(description)}

         ## (long custom fields, one section each — promoted)
         ## Sub-issues          ← omit if none
         ## Linked Issues       ← omit if none
         ## Comments            ← first 50 only (no pagination)
         ## Attachments         ← omit if none

     Worklogs are deliberately skipped (per design decision).

`write_markdown()` is intentionally pure (no HTTP). Attachment files
are downloaded separately by `download_attachments_for()`, which the
orchestration layer calls after writing.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .adf import adf_to_markdown
from .client import (
    JiraClient,
    JiraError,
    JiraNotFoundError,
    SEARCH_FIELDS,
)

log = logging.getLogger(__name__)


# ===========================================================================
# 1. PATH HELPERS
# ===========================================================================

# Characters that are illegal (or risky) in file names on at least one
# major OS. Stripped from issue summaries before they appear in paths.
FORBIDDEN_FILENAME_CHARS = ':/\\*?"<>|'

# Maximum length of the *sanitised summary* portion of a path segment.
# The full segment ("KEY - summary") may be a few characters longer; that
# is well under the 255-byte filename ceiling on every modern filesystem.
MAX_FILENAME_LENGTH = 100

# Folder name used when an issue has no visible parent chain.
NO_PARENT_FOLDER = "No Parent"


def sanitize_filename(s: str) -> str:
    """Make `s` safe to use as a filename or folder name.

    Steps:
      1. Drop the forbidden cross-platform characters.
      2. Replace control characters / newlines with spaces.
      3. Collapse runs of whitespace to a single space.
      4. Strip leading/trailing dots and spaces (Windows quirk).
      5. Truncate to MAX_FILENAME_LENGTH characters.
    """
    if not s:
        return ""
    cleaned = "".join(c for c in s if c not in FORBIDDEN_FILENAME_CHARS)
    cleaned = "".join(c if c.isprintable() else " " for c in cleaned)
    cleaned = " ".join(cleaned.split())
    cleaned = cleaned.strip(". ")
    if len(cleaned) > MAX_FILENAME_LENGTH:
        cleaned = cleaned[:MAX_FILENAME_LENGTH].rstrip()
    return cleaned


def format_issue_segment(issue: dict) -> str:
    """Return a path-segment string of the form "{KEY} - {sanitized summary}".

    Falls back to just the key if the summary is empty / all-special-chars.
    """
    key = issue.get("key", "UNKNOWN")
    summary = (issue.get("fields") or {}).get("summary", "") or ""
    sanitized = sanitize_filename(summary)
    return f"{key} - {sanitized}" if sanitized else key


def get_issue_type(issue: dict) -> str:
    """Return the human-readable issue type ("Story", "Bug", "Sub-task", ...)
    or "Unknown" if the field is missing."""
    fields = issue.get("fields") or {}
    issuetype = fields.get("issuetype") or {}
    return issuetype.get("name") or "Unknown"


def get_parent_key(issue: dict) -> str | None:
    """Return the parent issue key, or None if the issue has no parent."""
    fields = issue.get("fields") or {}
    parent = fields.get("parent")
    if not parent:
        return None
    return parent.get("key")


def get_parent_chain(
    issue: dict,
    issue_map: dict[str, dict],
) -> list[dict]:
    """Walk up the parent chain, returning ancestors in root-to-immediate-
    parent order.

    Stops at the first ancestor that is not in `issue_map` (i.e. one we
    weren't able to fetch). If `issue` has no parent, returns [].

    Includes simple cycle protection — Jira shouldn't have parent cycles
    in practice, but defensive code is cheap and prevents an infinite
    loop on malformed data.
    """
    chain: list[dict] = []
    seen: set[str] = {issue.get("key")} if issue.get("key") else set()
    current = issue
    while True:
        parent_key = get_parent_key(current)
        if not parent_key or parent_key in seen:
            break
        seen.add(parent_key)
        parent_issue = issue_map.get(parent_key)
        if not parent_issue:
            break  # Parent isn't accessible; stop here.
        chain.insert(0, parent_issue)
        current = parent_issue
    return chain


def build_children_map(issue_map: dict[str, dict]) -> dict[str, set[str]]:
    """Build a dict mapping each issue key to the set of its children's
    keys, considering both the `parent` field and the `subtasks` array.

    Used by `issue_has_children()` to decide between flat-file vs folder
    placement.
    """
    children: dict[str, set[str]] = {}
    for key, issue in issue_map.items():
        parent_key = get_parent_key(issue)
        if parent_key:
            children.setdefault(parent_key, set()).add(key)
        # Also inspect the subtasks array — sub-tasks reference their
        # story via `parent` too, but we cover both signals just in case.
        for sub in (issue.get("fields") or {}).get("subtasks") or []:
            sub_key = sub.get("key")
            if sub_key and sub_key in issue_map:
                children.setdefault(key, set()).add(sub_key)
    return children


def issue_has_children(issue: dict, children_map: dict[str, set[str]]) -> bool:
    """True if the issue has any descendants we can see."""
    return bool(children_map.get(issue.get("key")))


def resolve_file_path(
    issue: dict,
    issue_map: dict[str, dict],
    children_map: dict[str, set[str]],
    output_dir: Path,
) -> Path:
    """Compute the final `.md` path for `issue`.

    See the module header for the placement rules. The core trick is
    that we may need to prefix the whole subtree with "No Parent/" when
    the chain root has its own (inaccessible) parent — otherwise the
    inaccessible-parent issue and its children would be placed in
    different parts of the output tree.
    """
    output_dir = Path(output_dir)
    issue_segment = format_issue_segment(issue)
    issue_type = get_issue_type(issue)
    has_kids = issue_has_children(issue, children_map)
    parent_key = get_parent_key(issue)
    chain = get_parent_chain(issue, issue_map)

    # ---- Pick the base directory the issue's content sits in. ----
    if chain:
        chain_root = chain[0]
        if get_parent_key(chain_root):
            # The topmost ancestor we could reach itself has a parent
            # we couldn't reach → place the whole subtree under "No
            # Parent/{root_type}/" so X.md and any children of X end up
            # in consistent locations.
            base = output_dir / NO_PARENT_FOLDER / get_issue_type(chain_root)
        else:
            base = output_dir
        # Walk down the chain, alternating "{KEY - summary}" folders
        # and "{ChildType}" subfolders.
        for i, ancestor in enumerate(chain):
            base = base / format_issue_segment(ancestor)
            if i + 1 < len(chain):
                base = base / get_issue_type(chain[i + 1])
            else:
                # Last ancestor → next subfolder is *this* issue's type.
                base = base / issue_type
    else:
        # Empty chain. Either the issue truly has no parent, or its
        # immediate parent is inaccessible.
        if parent_key is None:
            # True root.
            if has_kids:
                # Top-level parent gets its own folder under output_dir.
                return output_dir / issue_segment / f"{issue_segment}.md"
            else:
                # Standalone leaf → "No Parent/{type}/".
                return output_dir / NO_PARENT_FOLDER / issue_type / f"{issue_segment}.md"
        else:
            # Immediate parent inaccessible — place under No Parent.
            base = output_dir / NO_PARENT_FOLDER / issue_type

    # ---- Place the issue itself relative to `base`. ----
    if has_kids:
        return base / issue_segment / f"{issue_segment}.md"
    return base / f"{issue_segment}.md"


def fetch_ancestors(
    client: JiraClient,
    seed_keys: Iterable[str],
    issue_map: dict[str, dict] | None = None,
    fields: list[str] | None = None,
) -> dict[str, dict]:
    """Fetch every ancestor needed to compute folder paths for `seed_keys`.

    Walks each seed's parent chain upwards, fetching ancestors that
    aren't already in `issue_map`. Issues that can't be retrieved (404
    / permission) are silently skipped — children of an inaccessible
    parent will land under "No Parent/" via resolve_file_path's logic.

    Returns the (possibly newly-populated) `issue_map`. Pass an existing
    map if you want to reuse one; pass None to start fresh.
    """
    if issue_map is None:
        issue_map = {}
    if fields is None:
        # Lightweight set — enough to walk the chain and pick a path.
        fields = SEARCH_FIELDS

    queue: list[str] = list(seed_keys)
    while queue:
        key = queue.pop(0)
        # If we already have the issue in the map (e.g. it was a JQL
        # match), reuse the existing dict — but DO NOT skip the parent
        # check. Skipping parent checks for in-map issues would mean
        # we never walk up from JQL match results to their ancestors.
        if key in issue_map:
            issue = issue_map[key]
        else:
            try:
                issue = client.get_issue(key, fields=fields)
            except JiraNotFoundError:
                log.warning(
                    "Could not access issue %s — children of it will be "
                    "placed under '%s/'.", key, NO_PARENT_FOLDER,
                )
                continue
            except JiraError as e:
                log.warning("Error fetching ancestor %s: %s", key, e)
                continue
            issue_map[key] = issue
        parent_key = get_parent_key(issue)
        if parent_key and parent_key not in issue_map:
            queue.append(parent_key)
    return issue_map


def ensure_parent_dir(path: Path) -> None:
    """Create `path.parent` (and intermediate directories) if missing.

    Used right before writing an issue's markdown file. `mkdir(..., parents=True,
    exist_ok=True)` is idempotent — safe to call repeatedly.
    """
    path.parent.mkdir(parents=True, exist_ok=True)


# ===========================================================================
# 2. MARKDOWN WRITER
# ===========================================================================

# How many comments to show. The Jira /issue endpoint returns up to 50
# inline; we don't paginate further (per design decision).
COMMENT_LIMIT = 50


def format_datetime(iso_string: str | None) -> str:
    """Convert Jira's ISO 8601 timestamp to local time, formatted as
    'YYYY-MM-DD HH:MM TZNAME'.

    Jira returns dates like '2026-04-15T10:32:00.000-0700'. We parse,
    convert to the user's local timezone (so '2 hours ago' looks like
    2 hours ago), and append the timezone abbreviation so the result
    is unambiguous when shared.

    Returns the input unchanged if it can't be parsed.
    """
    if not iso_string:
        return ""
    raw = iso_string
    # `datetime.fromisoformat` in 3.11+ handles the trailing 'Z' but
    # some intermediate versions don't — normalise just in case.
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return iso_string  # fall back to raw if it doesn't parse
    if parsed.tzinfo is None:
        # Naive timestamp — assume UTC.
        parsed = parsed.replace(tzinfo=timezone.utc)
    local = parsed.astimezone()
    tz_label = local.strftime("%Z") or local.strftime("%z")
    formatted = local.strftime("%Y-%m-%d %H:%M")
    return f"{formatted} {tz_label}".strip()


def _escape_cell(value: str) -> str:
    """Escape characters that would break a GFM table cell.

    Pipes need a backslash, newlines become `<br>` (HTML line break,
    universally supported in GitHub-flavoured Markdown tables).
    """
    if value is None:
        return ""
    return str(value).replace("|", "\\|").replace("\n", "<br>")


def _format_table(headers: list[str], rows: list[list[str]]) -> str:
    """Build a GitHub-flavoured Markdown table from a header row + body rows.

    Returns "" if there are no body rows so the caller can decide
    whether to omit the section entirely.
    """
    if not rows:
        return ""
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        # Pad short rows in case a caller forgot a column.
        padded = list(row) + [""] * (len(headers) - len(row))
        lines.append("| " + " | ".join(_escape_cell(c) for c in padded[: len(headers)]) + " |")
    return "\n".join(lines)


def _safe_attachment_filename(filename: str) -> str:
    """Make `filename` safe to write to disk without losing identifying
    information. Less aggressive than `sanitize_filename` — attachments
    can keep most of their original characters; we just strip path
    separators and unprintable chars.
    """
    if not filename:
        return "unnamed"
    safe = "".join(
        c for c in filename
        if c.isprintable() and c not in "/\\\x00"
    )
    safe = safe.strip(". ") or "unnamed"
    return safe[:255] if len(safe) > 255 else safe


def attachments_dir_for(output_path: Path, issue: dict) -> Path:
    """Return the directory where this issue's attachments live.

    - Folder-form issue (.md is inside its own folder, like
      `STORY-1/STORY-1.md`) → `STORY-1/attachments/`.
    - Flat-form issue (.md sits next to its siblings, like
      `Story/STORY-2.md`) → `Story/STORY-2 - attachments/` as a sibling.

    Either way the markdown links to the attachment via a relative path
    that the .md file's location can resolve.
    """
    md_dir = output_path.parent
    md_stem = output_path.stem
    if md_dir.name == md_stem:
        # Folder form — attachments go inside the issue folder.
        return md_dir / "attachments"
    # Flat form — sibling folder named after the issue.
    return md_dir / f"{format_issue_segment(issue)} - attachments"


# ----- Generic ("extra") field rendering ---------------------------------
# JiraClient.get_issue() requests every populated field, so the Details
# table can include things like "Module Name", "Sprint", "Story Points",
# etc. without per-org configuration. The helpers below classify and
# format those values.

# Field IDs we never render in the Details table — either because
# they're rendered elsewhere (description, comments...), they're
# Jira-internal metadata, or they were excluded by design (worklogs,
# time tracking).
DETAIL_SKIP_FIELDS: set[str] = {
    # Rendered in the title (`# KEY — Summary`), not the table.
    "summary",
    # Already rendered as their own dedicated sections.
    "description", "comment", "subtasks", "issuelinks", "attachment",
    # Worklogs and time tracking — skipped per design decision.
    "worklog", "timetracking",
    "timeestimate", "timeoriginalestimate", "timespent",
    "aggregatetimeestimate", "aggregatetimeoriginalestimate",
    "aggregatetimespent",
    # Jira-internal aggregates that aren't user-facing.
    "aggregateprogress", "progress", "workratio",
    # Personalised metadata (specific to the API caller, not the issue).
    "lastViewed", "watches", "votes",
    # Status category — we already render `status.name`.
    "statusCategory", "statusCategoryChangeDate",
    # Big and redundant with the issue key prefix already shown.
    "project",
    # Security / access-control internals.
    "security", "issuerestriction",
    # Image thumbnail URL — not useful in markdown.
    "thumbnail",
}

# Pattern used to recognise ISO 8601 timestamps in unknown field
# values so we can format them in local time like our other dates.
_ISO_DATETIME_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")

# Custom fields whose rendered Markdown is longer than this threshold
# get "promoted" — they're rendered as their own `## Field Name`
# section after the Description, with proper line breaks preserved,
# instead of crammed into a single Details-table cell with `<br>`
# substitutions. 300 chars catches the giant rich-text fields (like
# Functional Impact, Story Detailing) while leaving short identifiers
# (Sprint, Module Name, Story Points, etc.) in the table.
PROMOTED_FIELD_THRESHOLD: int = 300


def _has_value(value: Any) -> bool:
    """True if a Jira field's value is meaningful (not None / empty).

    Used to decide whether a generic field row should appear in the
    Details table. We treat empty strings, empty lists, and empty
    dicts as "no value" so the table doesn't fill up with blank rows.
    """
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


def _render_field_value(value: Any) -> str:
    """Convert any Jira field value to a Markdown-table-cell string.

    Jira's API uses several different value shapes depending on field
    type:

      - simple scalars      : strings, numbers, booleans
      - select dropdowns    : `{"name": "..."}` or `{"value": "..."}`
      - user pickers        : `{"displayName": "..."}`
      - multi-selects       : list of any of the above
      - rich text           : ADF document (`{"type": "doc", ...}`)
      - dates               : ISO 8601 strings

    We try them in priority order and fall through to a "best effort"
    join for anything we don't recognise.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        # Render before the int branch — booleans are also ints in Python.
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        # Pretty-print ISO timestamps in local time, matching our
        # Created / Updated rows.
        if _ISO_DATETIME_PATTERN.match(value):
            return format_datetime(value)
        return value.strip()
    if isinstance(value, list):
        rendered = [_render_field_value(item) for item in value]
        return ", ".join(r for r in rendered if r)
    if isinstance(value, dict):
        # Rich-text custom fields → run our ADF -> Markdown converter.
        if value.get("type") == "doc":
            return adf_to_markdown(value)
        # Common single-element shapes, in priority order.
        for k in ("displayName", "value", "name", "key"):
            v = value.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        # Last-resort: concatenate any scalar children.
        scalars = [
            str(v) for v in value.values()
            if isinstance(v, (str, int, float)) and str(v).strip()
        ]
        return ", ".join(scalars)
    return str(value)


def _iter_extra_fields(issue: dict) -> Iterator[tuple[str, str]]:
    """Yield (display_name, rendered_value) for every populated field
    that should appear *somewhere* in the output (Details table OR
    its own promoted section).

    Filters out fields rendered explicitly in the Details table's
    "core" rows, fields in DETAIL_SKIP_FIELDS, and empty values.
    Display names are looked up via the `names` dict that Jira
    returns when we pass `expand=names`.
    """
    fields = issue.get("fields") or {}
    names = issue.get("names") or {}
    rendered_explicitly = {
        "issuetype", "status", "priority", "assignee", "reporter",
        "created", "updated", "parent", "labels",
    }
    for field_id, raw_value in fields.items():
        if field_id in rendered_explicitly or field_id in DETAIL_SKIP_FIELDS:
            continue
        if not _has_value(raw_value):
            continue
        rendered = _render_field_value(raw_value)
        if not rendered:
            continue
        display_name = names.get(field_id, field_id)
        yield display_name, rendered


# ----- Section renderers --------------------------------------------------

def _render_details_section(issue: dict) -> str:
    """The `## Details` table.

    Renders the "core" rows (Key, Type, Status, Priority, Assignee,
    Reporter, Created, Updated, Parent, Labels) in a fixed order, then
    appends a row for every other populated field, sorted
    alphabetically by display name. Custom fields like "Module Name"
    and "Sprint" land in this second group automatically — no
    per-org configuration needed.
    """
    fields = issue.get("fields") or {}
    # The set of field-ids handled here is duplicated in
    # _iter_extra_fields()'s `rendered_explicitly` set so the same
    # fields don't appear twice (once core, once extra).

    rows: list[list[str]] = [
        ["**Key**", issue.get("key", "")],
        ["**Type**", get_issue_type(issue)],
        ["**Status**", (fields.get("status") or {}).get("name", "")],
    ]
    priority = (fields.get("priority") or {}).get("name") or ""
    if priority:
        rows.append(["**Priority**", priority])
    rows.append([
        "**Assignee**",
        (fields.get("assignee") or {}).get("displayName") or "Unassigned",
    ])
    rows.append([
        "**Reporter**",
        (fields.get("reporter") or {}).get("displayName") or "",
    ])
    rows.append(["**Created**", format_datetime(fields.get("created"))])
    rows.append(["**Updated**", format_datetime(fields.get("updated"))])

    parent = fields.get("parent")
    if parent:
        parent_key = parent.get("key", "")
        parent_summary = (parent.get("fields") or {}).get("summary", "") or ""
        if parent_summary:
            rows.append(["**Parent**", f"{parent_key} — {parent_summary}"])
        else:
            rows.append(["**Parent**", parent_key])

    labels = fields.get("labels") or []
    rows.append(["**Labels**", ", ".join(labels) if labels else "None"])

    # ---- Extra fields (short only) ---------------------------------------
    # Short custom fields go in this table. Long ones (over
    # PROMOTED_FIELD_THRESHOLD chars of rendered content) are emitted
    # as their own `## Field Name` sections by
    # `_render_promoted_field_sections` so the markdown stays readable.
    extra: list[tuple[str, str]] = [
        (display_name, rendered)
        for display_name, rendered in _iter_extra_fields(issue)
        if len(rendered) <= PROMOTED_FIELD_THRESHOLD
    ]
    extra.sort(key=lambda pair: pair[0].lower())
    for display_name, rendered in extra:
        rows.append([f"**{display_name}**", rendered])

    return "## Details\n" + _format_table(["Field", "Value"], rows) + "\n"


def _render_promoted_field_sections(issue: dict) -> list[str]:
    """Return one Markdown section per "long" custom field.

    Any field whose rendered content exceeds PROMOTED_FIELD_THRESHOLD
    characters gets its own `## Field Name` heading with the content
    underneath, preserving line breaks and any embedded structure
    (lists, sub-tables, headings).

    Sorted alphabetically by display name. Empty list if there are
    no long fields.
    """
    long_fields = [
        (display_name, rendered)
        for display_name, rendered in _iter_extra_fields(issue)
        if len(rendered) > PROMOTED_FIELD_THRESHOLD
    ]
    long_fields.sort(key=lambda pair: pair[0].lower())
    return [
        f"## {display_name}\n\n{content}\n"
        for display_name, content in long_fields
    ]


def _render_description_section(issue: dict) -> str:
    """The `## Description` section. Always present, even if empty
    (it just shows 'No description provided.')."""
    desc = (issue.get("fields") or {}).get("description")
    return "## Description\n\n" + adf_to_markdown(desc) + "\n"


def _render_subissues_section(
    issue: dict,
    issue_map: dict[str, dict],
    children_map: dict[str, set[str]],
) -> str:
    """The `## Sub-issues` table. Includes both:
    - children we've fully fetched (from `issue_map` via `children_map`)
    - sub-tasks listed in `fields.subtasks` we haven't fetched yet
      (rare in normal use, but possible)

    Omitted if there are no sub-issues at all.
    """
    issue_key = issue.get("key", "")
    child_keys = children_map.get(issue_key, set())

    rows: list[list[str]] = []
    seen_keys: set[str] = set()

    # Fully-fetched children, sorted for determinism.
    for k in sorted(child_keys):
        child = issue_map.get(k)
        if child:
            rows.append(_subissue_row(child))
            seen_keys.add(k)

    # Sub-tasks listed in fields.subtasks but not in issue_map.
    fields = issue.get("fields") or {}
    for sub in fields.get("subtasks") or []:
        sk = sub.get("key", "")
        if sk and sk not in seen_keys:
            rows.append(_subissue_row(sub))
            seen_keys.add(sk)

    if not rows:
        return ""

    return "## Sub-issues\n" + _format_table(
        ["Key", "Summary", "Type", "Status", "Priority"],
        rows,
    ) + "\n"


def _subissue_row(issue: dict) -> list[str]:
    """Build a single row for the Sub-issues table from any issue dict
    (either a fully-fetched issue or a partial entry from fields.subtasks)."""
    f = issue.get("fields") or {}
    return [
        issue.get("key", ""),
        f.get("summary", "") or "",
        (f.get("issuetype") or {}).get("name", "") or "",
        (f.get("status") or {}).get("name", "") or "",
        (f.get("priority") or {}).get("name", "") or "",
    ]


def _render_linked_issues_section(issue: dict) -> str:
    """The `## Linked Issues` table.

    Each link in `fields.issuelinks` has either an `inwardIssue` or an
    `outwardIssue`, plus a type carrying both labels (`type.inward`
    e.g. 'is blocked by', `type.outward` e.g. 'blocks'). We pick the
    label matching whichever side is present.
    """
    links = (issue.get("fields") or {}).get("issuelinks") or []
    if not links:
        return ""

    rows: list[list[str]] = []
    for link in links:
        link_type = link.get("type") or {}
        if "outwardIssue" in link:
            other = link["outwardIssue"]
            type_name = link_type.get("outward", "") or ""
        elif "inwardIssue" in link:
            other = link["inwardIssue"]
            type_name = link_type.get("inward", "") or ""
        else:
            continue
        f = other.get("fields") or {}
        rows.append([
            type_name,
            other.get("key", ""),
            f.get("summary", "") or "",
            (f.get("status") or {}).get("name", "") or "",
        ])

    if not rows:
        return ""
    return "## Linked Issues\n" + _format_table(
        ["Link Type", "Key", "Summary", "Status"],
        rows,
    ) + "\n"


def _render_comments_section(issue: dict) -> str:
    """The `## Comments` table. First COMMENT_LIMIT (50) only — we don't
    paginate to fetch the rest (per design decision).

    If the issue has more than COMMENT_LIMIT comments, a small note is
    appended so the reader knows the list was truncated.
    """
    comment_data = (issue.get("fields") or {}).get("comment") or {}
    comments = comment_data.get("comments") or []
    total = comment_data.get("total", len(comments))

    if not comments:
        return ""

    shown = comments[:COMMENT_LIMIT]
    rows: list[list[str]] = []
    for c in shown:
        author = (c.get("author") or {}).get("displayName") or "Unknown"
        date = format_datetime(c.get("created"))
        body_md = adf_to_markdown(c.get("body"))
        rows.append([author, date, body_md])

    section = "## Comments\n" + _format_table(
        ["Author", "Date", "Comment"],
        rows,
    ) + "\n"

    # Note when there were more than COMMENT_LIMIT comments and we
    # silently dropped the rest.
    if total and total > len(shown):
        section += (
            f"\n_Showing the first {len(shown)} of {total} comments — "
            f"jira-to-md does not paginate comment history._\n"
        )
    return section


def _render_attachments_section(issue: dict, output_path: Path) -> str:
    """The `## Attachments` bullet list.

    Each bullet links to the local file (downloaded separately by
    `download_attachments_for`) using angle-bracket Markdown link syntax
    so spaces in filenames render correctly in every renderer.
    """
    attachments = (issue.get("fields") or {}).get("attachment") or []
    if not attachments:
        return ""

    attach_dir = attachments_dir_for(output_path, issue)
    rel_dir = attach_dir.relative_to(output_path.parent)

    lines = ["## Attachments", ""]
    for a in attachments:
        filename = a.get("filename") or "unnamed"
        mime = a.get("mimeType") or ""
        size_bytes = a.get("size") or 0
        size_kb = round(size_bytes / 1024, 1) if size_bytes else 0
        local_name = _safe_attachment_filename(filename)
        link_path = (rel_dir / local_name).as_posix()
        lines.append(
            f"- [{filename}](<{link_path}>) ({mime}, {size_kb} KB)"
        )

    return "\n".join(lines) + "\n"


# ----- Public entry points ------------------------------------------------

def write_markdown(
    issue: dict,
    issue_map: dict[str, dict],
    children_map: dict[str, set[str]],
    output_path: Path,
    *,
    dry_run: bool = False,
) -> None:
    """Render `issue` and write its Markdown file to `output_path`.

    This function is pure — no HTTP calls. The attachment list section
    is rendered with links pointing to where the attachment WILL be
    downloaded (`download_attachments_for` does the actual download).

    If `dry_run` is True, the path is logged but no file is written —
    used for the `--dry-run` CLI flag.
    """
    output_path = Path(output_path)
    if dry_run:
        log.info("Would write: %s", output_path)
        return

    key = issue.get("key", "UNKNOWN")
    summary = (issue.get("fields") or {}).get("summary", "") or "(no summary)"

    parts: list[str] = []
    # Title — em dash separator per spec.
    parts.append(f"# {key} — {summary}")
    parts.append("")

    # Sections, in fixed order. Each renderer returns "" / [] if empty.
    # `_render_promoted_field_sections` returns 0+ sections (one per
    # long custom field), inserted right after Description so the
    # narrative content sits together at the top of the file.
    sections: list[str] = [
        _render_details_section(issue),
        _render_description_section(issue),
        *_render_promoted_field_sections(issue),
        _render_subissues_section(issue, issue_map, children_map),
        _render_linked_issues_section(issue),
        _render_comments_section(issue),
        _render_attachments_section(issue, output_path),
    ]
    for section in sections:
        if section:
            parts.append(section)

    content = "\n".join(parts).rstrip() + "\n"

    # Write atomically: write to temp file, then rename. Prevents
    # readers (or our own process if killed) from seeing a half-written file.
    ensure_parent_dir(output_path)
    tmp = output_path.with_suffix(output_path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(output_path)


def download_attachments_for(
    issue: dict,
    output_path: Path,
    client: JiraClient,
) -> tuple[int, int]:
    """Download every attachment on `issue` to the appropriate folder.

    Returns (n_downloaded, n_failed). Failures are logged but never
    raised — one bad attachment shouldn't stop the rest of the export.
    """
    attachments = (issue.get("fields") or {}).get("attachment") or []
    if not attachments:
        return (0, 0)

    attach_dir = attachments_dir_for(output_path, issue)
    attach_dir.mkdir(parents=True, exist_ok=True)

    ok = 0
    failed = 0
    for a in attachments:
        filename = a.get("filename") or "unnamed"
        url = a.get("content")
        if not url:
            log.warning(
                "Attachment %r on %s has no content URL; skipping.",
                filename, issue.get("key"),
            )
            failed += 1
            continue
        target = attach_dir / _safe_attachment_filename(filename)
        try:
            data = client.get_attachment(url)
            target.write_bytes(data)
            ok += 1
        except JiraError as e:
            log.warning(
                "Could not download attachment %r for %s: %s",
                filename, issue.get("key"), e,
            )
            failed += 1
    return (ok, failed)
