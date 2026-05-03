# jira-to-md

> Extract Jira Cloud issues into structured local Markdown files,
> organised by parent → child hierarchy.

Run any JQL query against your Jira Cloud instance and get back a
clean folder of Markdown files mirroring the issue hierarchy:

```
Jira_Work_Items/
├── EPIC-1 - Authentication Initiative/
│   ├── EPIC-1 - Authentication Initiative.md
│   └── Story/
│       ├── PROJ-12 - OAuth login flow/
│       │   ├── PROJ-12 - OAuth login flow.md
│       │   ├── attachments/
│       │   │   └── design.pdf
│       │   └── Sub-task/
│       │       ├── PROJ-13 - Backend endpoint.md
│       │       └── PROJ-14 - Frontend form.md
│       └── PROJ-15 - Standalone story.md
└── No Parent/
    └── Bug/
        └── PROJ-99 - Lonely bug.md
```

Each `.md` file contains the issue title; a metadata table covering
**every populated field** including custom ones (Module Name, Sprint,
Story Points, Components, Fix versions...); the full description and
any long rich-text custom fields rendered as their own sections;
sub-issues; linked issues; comments; and a list of downloaded
attachments.

---

## Features

- 🔐 **Secure credential storage** — uses your OS keyring (macOS Keychain,
  Windows Credential Manager, Linux Secret Service) with a
  passphrase-encrypted file as a cross-platform fallback.
- 🌳 **Parent-aware folder structure** — walks the parent chain for every
  matching issue so Epics, Stories, and Sub-tasks land where you'd
  expect. Auto-detects the "Epic Link" custom field used by classic
  ("company-managed") Jira projects.
- 🪄 **ADF → Markdown** — full Atlassian Document Format converter
  (headings, lists, tables, code blocks, mentions, emoji, links, with
  combined-mark support) covered by 36 unit tests.
- 🧩 **Every populated field captured** — uses Jira's `fields=*all` +
  `expand=names`, so custom fields (Module Name, Sprint, Story Points,
  Fix versions, etc.) appear in the Details table without per-org
  configuration.
- 📑 **Long fields get readable sections** — rich-text custom fields
  over 300 characters are promoted to their own `## Field Name`
  sections with proper formatting, instead of being squeezed into a
  table cell with `<br>`-flattened newlines.
- ⚡ **Parallel fetching** — `--workers N` for concurrent issue
  retrieval; respects rate limits with automatic 429 / 5xx retry.
- 📎 **Attachment downloads** — saves binary attachments alongside the
  markdown by default.
- ♻️ **Smart update detection** — keeps a state file so re-runs only
  re-fetch issues whose Jira `updated` timestamp has actually changed,
  with an interactive prompt for what to do about them.
- 🪶 **Single-file program** — one well-commented Python file, easy to
  read and modify. Standard `pip install` workflow.

---

## Requirements

- Python **3.10 or newer**
- An Atlassian Cloud account with permission to read the issues you
  want to export
- An Atlassian API token (instructions below)

---

## Install

```bash
git clone https://github.com/<your-username>/jira-to-md.git
cd jira-to-md
pip install .
```

For development (so edits to the source files in `src/jira_to_md/`
take effect immediately without re-installing):

```bash
pip install -e .
```

A virtual environment is recommended:

```bash
python3 -m venv .venv
source .venv/bin/activate   # macOS / Linux
# .venv\Scripts\activate    # Windows
pip install .
```

---

## Setup

### 1. Create an Atlassian API token

1. Sign in to [id.atlassian.com/manage-profile/security/api-tokens](https://id.atlassian.com/manage-profile/security/api-tokens).
2. Click **Create API token**.
3. Give it a label (e.g. `jira-to-md`) and click **Create**.
4. **Copy the token immediately** — Atlassian only shows it once.

The token grants the same Jira permissions you have, so treat it like
a password. You can revoke it at any time from the same page.

### 2. Run the setup wizard

```bash
jira-to-md --setup
```

You'll be asked for:

- **Site URL** — your Jira hostname (`mycompany.atlassian.net`,
  no `https://` needed).
- **Email** — the email on your Atlassian account.
- **API token** — the value you just copied (input is hidden).

The wizard verifies the credentials against Jira (`/rest/api/3/myself`)
before saving them. If anything is wrong, it tells you exactly what
and refuses to save.

By default the token is stored in your OS keyring. To use a passphrase-
encrypted file instead (useful on headless servers), pass `--password`:

```bash
jira-to-md --setup --password
```

---

## Quick start

After setup, run an export:

```bash
jira-to-md \
  --jql "project = PROJ AND updated >= -30d" \
  --output ./Jira_Work_Items
```

What happens:

1. JQL search returns the matching issues (paginated transparently).
2. Parent chains are walked upward — each issue's Epic, Story, etc.
   gets fetched too if it isn't already in the search results.
3. Sub-tasks are fetched recursively up to `--max-subtask-depth`
   (default: unlimited).
4. New issues are written immediately. Issues changed since the last
   run trigger an interactive prompt:
   ```
   Changed: PROJ-123 — Implement login flow
     Local:  2026-04-15 23:02 IST
     Jira:   2026-05-01 02:52 IST
   Update?  [y]es / [n]o / [a]ll / [s]kip-all / [d]etails:
   ```
5. Unchanged issues are skipped — no API calls, no rewrites.
6. Each issue's attachments download into an `attachments/` folder
   alongside the markdown.

A summary line at the end tells you exactly what happened:

```
============================================================
 Run complete
============================================================
  Files written:       12
  Attachments saved:   4
  Skipped (unchanged): 28
  Skipped (declined):  0
  Errors:              0

Output: /Users/you/Jira_Work_Items
```

---

## Usage

### Useful JQL patterns

> ⚠️ Atlassian's `/rest/api/3/search/jql` endpoint **rejects unbounded
> queries** like a bare `ORDER BY updated DESC`. Always include at
> least one filter clause.

| Goal | JQL |
|---|---|
| Everything updated this month | `updated >= startOfMonth()` |
| One project, recent activity | `project = "PROJ" AND updated >= -30d` |
| Stories you own | `assignee = currentUser() AND type = Story` |
| Bugs you reported, sorted | `reporter = currentUser() AND type = Bug ORDER BY created DESC` |
| Issues with a specific label | `labels = NewRMS` |
| In-flight work in a project | `project = PROJ AND status NOT IN (Done, Closed)` |
| One specific Epic and everything under it | `"Epic Link" = EPIC-1 OR key = EPIC-1` |

JQL syntax reference:
[support.atlassian.com/jira-software-cloud/docs/jql-fields](https://support.atlassian.com/jira-software-cloud/docs/jql-fields/).

### CLI reference

```
jira-to-md [authentication] [credentials override] [extraction] [logging]
```

#### Authentication / setup

| Flag | Description |
|---|---|
| `--setup` | Run the interactive first-run wizard |
| `--reset-credentials` | Delete all stored credentials |
| `--password` | Use the passphrase-encrypted file backend |
| `--test-api` | Diagnostic: verify Jira connectivity and exit |

#### Credentials override

These take precedence over stored credentials and environment variables.
All three must be supplied together.

| Flag | Example |
|---|---|
| `--site SITE` | `--site mycompany.atlassian.net` |
| `--email EMAIL` | `--email you@company.com` |
| `--api-token API_TOKEN` | `--api-token ATATT3xFfGF0...` |

The same values can be set via environment variables: `JIRA_SITE`,
`JIRA_EMAIL`, `JIRA_API_TOKEN`. Useful for CI / scripts.

#### Extraction

| Flag | Default | Description |
|---|---|---|
| `--jql JQL` | (required) | The JQL query to extract |
| `--output PATH` | `./Jira_Work_Items` | Output directory |
| `--workers N` | `4` | Parallel fetch threads |
| `--max-subtask-depth N` | unlimited | `0` disables sub-task recursion entirely |
| `--update-mode {ask,always,never}` | `ask` | How to handle changed issues |
| `--no-download-attachments` | (off) | Skip downloading attachment binaries |
| `--dry-run` | (off) | Show planned paths without writing |

#### Logging

| Flag | Description |
|---|---|
| `-v` | INFO-level progress on stderr |
| `-vv` | DEBUG-level progress on stderr |
| `--log-file PATH` | Also write all logs (DEBUG+) to this file |

---

## Output folder structure

For every issue we walk its parent chain. The full path is built like
this:

```
{output}/{Epic}/{ChildType}/{Story}/{ChildType}/{Sub-task}.md
```

Where:

- A folder named `{KEY} - {Summary}` exists for every issue that
  *has visible children* (sub-tasks, sub-stories under an Epic, etc.).
  Inside that folder is the issue's `.md` file plus a subfolder per
  child type.
- A flat `{KEY} - {Summary}.md` is used for issues with **no
  children** in the matched set.
- Issues whose immediate parent isn't visible to your account land
  under `No Parent/{IssueType}/`. The same prefix is applied to any
  of their children for consistency.
- Attachments live in `attachments/` (folder-form issues) or in a
  sibling `{KEY} - {Summary} - attachments/` folder (flat-form issues).

Filenames are sanitised: characters illegal on any major OS
(`: / \ * ? " < > |`) are stripped, leading/trailing dots are
removed, and the summary portion is truncated to 100 characters.

---

## What's in each .md file

Every issue's `.md` file follows the same shape:

1. **Title** — `# KEY — Summary` (em dash separator).
2. **`## Details` table** — every populated field, in two groups:
   - **Core rows** (always present, fixed order): Key, Type, Status,
     Priority, Assignee, Reporter, Created, Updated, Parent, Labels.
   - **Extra rows** — every other populated field, sorted
     alphabetically by display name. Custom fields like Module Name,
     Sprint, Story Points, Components, Fix versions, Epic Link,
     T-Shirt Size, etc. all appear here automatically.
3. **`## Description`** — Jira's `description` field, with ADF
   (Atlassian Document Format) converted to Markdown. Always
   present (shows `No description provided.` if empty).
4. **Promoted sections** *(zero or more)* — any custom field whose
   rendered content is over **300 characters** moves out of the
   Details table into its own `## Field Name` section, with line
   breaks, lists, headings, and embedded sub-tables preserved.
   Sorted alphabetically and inserted between Description and
   Sub-issues. Fields like *Functional Acceptance Criteria*,
   *Functional Impact*, and *Story Detailing* typically end up here.
5. **`## Sub-issues`** *(omitted if none)* — table of children:
   key, summary, type, status, priority.
6. **`## Linked Issues`** *(omitted if none)* — table of `issuelinks`:
   link type, key, summary, status.
7. **`## Comments`** *(omitted if none)* — first 50 only, with a
   note appended if more existed.
8. **`## Attachments`** *(omitted if none)* — bullet list with
   relative links to the downloaded files in the `attachments/`
   subfolder.

### How custom fields are discovered

We pass `fields=*all` and `expand=names` to Jira's REST API. The
`names` map translates internal field IDs like `customfield_10027`
into their display labels like `Module Name`, so each row gets a
friendly title without any per-org configuration.

### Why long fields get promoted

Big rich-text custom fields (acceptance criteria, technical impact,
multi-paragraph descriptions of business logic) often contain
headings, bullet lists, or sub-tables. Squeezed into a Markdown
table cell — where every newline must be replaced with `<br>` —
they become unreadable. Above the **300-character** threshold the
tool moves them out into a dedicated `## Field Name` section so
the original formatting is preserved.

### Classic Jira projects (Epic Link)

In classic ("company-managed") Jira projects, the Epic→Story
relationship is **not** stored in the standard `parent` field.
It's instead stored in a custom field called **"Epic Link"** whose
internal ID varies per Jira instance (often `customfield_10014`).

The tool detects this automatically with a single
`/rest/api/3/field` call at startup, finds whichever customfield
maps to the display name "Epic Link", and treats it as the parent
for folder placement. So Stories under an Epic in a classic project
end up nested correctly without any configuration.

If your Jira admin renamed "Epic Link" to something else, you'll
need to edit the `"Epic Link"` string in `_epic_link_field()`
inside [`src/jira_to_md/client.py`](src/jira_to_md/client.py).

---

## Update detection — what re-runs do

A hidden `.jira_to_md_state.json` file is written into your output
directory recording, for every issue we've ever exported, the Jira
`updated` timestamp at the time we wrote it.

On a re-run we compare each matching issue's *current* `updated`
field against the stored value. There are three outcomes:

| Outcome | What happens |
|---|---|
| **New** — never exported | Fetched and written, no prompt |
| **Unchanged** — same timestamp | Skipped silently (no API calls, no rewrite) |
| **Changed** — newer timestamp | See `--update-mode` |

`--update-mode ask` (default) prompts:

```
Changed: PROJ-123 — Implement login flow
  Local:  2026-04-15 23:02 IST
  Jira:   2026-05-01 02:52 IST
Update?  [y]es / [n]o / [a]ll / [s]kip-all / [d]etails:
```

- `[y]` / `[n]` — decide for this one issue
- `[a]ll` — apply yes to every remaining changed issue (no more prompts)
- `[s]kip-all` — apply no to every remaining changed issue
- `[d]etails` — show path / status / priority / assignee, then re-prompt

For non-interactive contexts (CI, cron), use:

| Flag | Effect |
|---|---|
| `--update-mode always` | Always re-write changed issues |
| `--update-mode never` | Never re-write changed issues |

If `ask` is requested but stdin is not a terminal, the tool
automatically falls back to `never` rather than hanging.

### Site safety guard

If you reuse an output directory between two different Jira sites
(e.g. `foo.atlassian.net` and `bar.atlassian.net`) the tool refuses
to mix the data and exits with a clear error. Use a separate
output directory per Jira site.

---

## Configuration

### Where credentials are stored

| Backend | Location |
|---|---|
| OS keyring (default) | macOS Keychain / Windows Credential Manager / Linux Secret Service |
| Encrypted file (`--password`) | `<config>/jira-to-md/credentials.enc` |

The platform-appropriate config directory is:

| OS | Path |
|---|---|
| macOS | `~/Library/Application Support/jira-to-md/` |
| Linux | `~/.config/jira-to-md/` |
| Windows | `%LOCALAPPDATA%\jira-to-md\` |

Non-secret values (site URL, email, chosen backend) live in plain
JSON in the same directory; only the API token itself is protected.

### Encrypted file details

The encrypted-file backend uses **Fernet** (AES-128-CBC + HMAC-SHA256)
with a key derived via PBKDF2-HMAC-SHA256, **600,000 iterations**
(OWASP 2023 recommendation), and a unique 16-byte random salt
prepended to each file. Forgetting the passphrase means re-running
`--setup` — the encrypted blob cannot be recovered without it.

### Multiple Jira sites

Use a different `--output` directory per site. The state file's
site-mismatch guard prevents accidentally mixing them:

```bash
jira-to-md --jql "..." --output ./jira-foo \
           --site foo.atlassian.net --email ... --api-token ...

jira-to-md --jql "..." --output ./jira-bar \
           --site bar.atlassian.net --email ... --api-token ...
```

---

## Troubleshooting

### `Unbounded JQL queries are not allowed here`

Atlassian's new search endpoint requires every query to include at
least one filter clause. A bare `ORDER BY updated DESC` is rejected.
Add any constraint:

```
✗  ORDER BY updated DESC
✓  updated >= -30d ORDER BY updated DESC
✓  project = MYPROJ ORDER BY updated DESC
```

### `Authentication failed (HTTP 401)`

Your API token is wrong, expired, or revoked. Generate a new one at
[id.atlassian.com/manage-profile/security/api-tokens](https://id.atlassian.com/manage-profile/security/api-tokens)
and run `jira-to-md --setup` again. Double-check that the email
matches the one on your Atlassian account.

### `Refusing to mix data from two Jira sites`

The output directory's `.jira_to_md_state.json` was written for a
different Jira site. Either use a different `--output` directory,
or delete the state file (you'll lose update-tracking history).

### Issues land under `No Parent/`

This means the issue's `parent` field references a Jira issue your
account can't see (different project, restricted permissions, etc.).
Either:

- Run with credentials that have broader read access, or
- Accept the placement — the issue file is still complete, just
  not nested under its parent.

### Stories in a classic Jira project still land under `No Parent/`

Classic ("company-managed") Jira projects store the Epic→Story link
in a custom field called **"Epic Link"** rather than the standard
`parent` field. The tool auto-detects this — but only if the field is
literally named `"Epic Link"` in your Jira instance. If your admin
renamed it to something else, the detection won't fire and Stories
will look orphaned.

To fix, edit the `"Epic Link"` literal inside `_epic_link_field()`
in [`src/jira_to_md/client.py`](src/jira_to_md/client.py) to match
whatever your instance calls it.

### Some attachments fail to download

Failures are logged to `errors.log` in the output directory. The
most common cause is the original attachment having been deleted
from Jira after the metadata was cached. Re-running won't help in
that case.

### Rate-limit errors after long runs

The tool already retries on HTTP 429 with the server-supplied
`Retry-After` header. If you're consistently rate-limited, lower
`--workers` (try 2 or 1) so fewer concurrent requests hit Jira.

---

## Limitations & scope

This tool is intentionally scoped for **personal-use exports**. The
following choices were made deliberately:

| Choice | Why |
|---|---|
| API tokens, not OAuth | OAuth 2.0 (3LO) requires every user to register their own developer-console app. API tokens take 30 seconds to create and are recommended by Atlassian for personal scripts. |
| **Comments**: only the first 50 (no pagination) | Comments are stored in the markdown for context, not as a complete archive. Issues with >50 comments include a note saying so. |
| **Worklogs**: skipped entirely | Few users want time-tracking entries in a Markdown export. The field is omitted from API requests too, saving bandwidth. |
| **Attachments downloaded by default** | An "export" feels incomplete without the files. Disable with `--no-download-attachments`. |
| **Single output file (`.md`)** per issue | Optimised for git-diffable, AI/LLM-friendly, human-readable output, not for re-import into Jira. |
| **Long custom fields auto-promoted** to their own sections | Anything over 300 chars of rendered content gets a `## Field Name` heading instead of a table cell, so rich-text formatting survives. Threshold is `PROMOTED_FIELD_THRESHOLD` in [`src/jira_to_md/writer.py`](src/jira_to_md/writer.py). |
| **No "purge orphans"** | If an issue disappears from your JQL between runs, its local file is kept. Delete it manually if you want a clean slate. |

---

## Development

### Project layout

```
jira-to-md/
├── src/
│   └── jira_to_md/
│       ├── __init__.py    Re-exports the public API + __version__
│       ├── __main__.py    Lets you run `python -m jira_to_md`
│       ├── adf.py         ADF → Markdown converter
│       ├── auth.py        Credentials, CredentialStore
│       ├── client.py      JiraClient + retry + exceptions
│       ├── writer.py      Path helpers + Markdown writer
│       ├── state.py       StateFile + UpdateDecisions
│       └── cli.py         argparse + main + setup_wizard + run_extract
├── tests/
│   └── test_adf.py        36 unit tests for the ADF converter
├── pyproject.toml         Build config (setuptools, src/ layout)
├── requirements.txt       Alternative install path
├── README.md
├── LICENSE
└── .gitignore
```

The package uses the modern `src/` layout — keeps the source out of
the repo root so accidental imports never resolve to a checkout that
wasn't `pip install`ed. Each submodule owns one concern:

| Module | Responsibility |
|---|---|
| `adf.py` | Recursive ADF → Markdown dispatch table, all node + mark handlers |
| `auth.py` | `Credentials`, `CredentialStore` (keyring + Fernet), `normalize_site`, config dir resolution |
| `client.py` | `JiraClient` — Basic Auth, retry on 429/5xx, pagination, Epic Link discovery |
| `writer.py` | Path resolution (`resolve_file_path`, `sanitize_filename`, `format_issue_segment`...) **and** Markdown writer (`write_markdown`, all `_render_*` helpers, `format_datetime`) |
| `state.py` | `StateFile` (sidecar JSON), `UpdateDecisions` (interactive prompt) |
| `cli.py` | argparse setup, `main()`, `run_extract()`, `setup_wizard()`, logging configuration |

Cross-module imports flow in one direction (no cycles):
`auth → client → writer → state → cli`. Each module imports only from
modules to its left in that chain.

### Running tests

```bash
pip install -e ".[test]"
pytest
```

Tests cover the ADF → Markdown converter (the most logic-heavy
piece). Other components are verified manually via `--test-api`,
`--dry-run`, and the inline checks in the build history.

### Dependencies

| Package | Use |
|---|---|
| [`requests`](https://pypi.org/project/requests/) | HTTP client |
| [`keyring`](https://pypi.org/project/keyring/) | Cross-platform secure credential storage |
| [`cryptography`](https://pypi.org/project/cryptography/) | Fernet encryption for the passphrase-encrypted file backend |
| [`platformdirs`](https://pypi.org/project/platformdirs/) | Cross-platform user-config directory paths |

All four are widely-used and well-maintained.

---

## License

[MIT](LICENSE) — do whatever you want, no warranty.

Pull requests welcome. Issues that include a JQL query and a redacted
example of the unexpected output are easiest to debug.
