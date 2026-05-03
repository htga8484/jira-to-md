"""
Update detection / state file.

A "state file" is software's way of remembering things between runs.
Without one, every run of jira-to-md would re-fetch every issue from
scratch. With one, we can compare each issue's current Jira `updated`
timestamp against the value we recorded last time, and re-fetch only
the ones that have actually changed.

The state lives in `.jira_to_md_state.json` inside the output
directory (hidden by the leading dot — already in .gitignore). It is
OUR file, not Jira's; the user can delete it any time to force a
full re-fetch.

Public API:
    StateFile               — load / save / record / verify_site
    UpdateDecisions         — should_update() driven by a mode flag
    STATE_FILE_NAME         — filename used inside the output dir
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .writer import format_datetime

log = logging.getLogger(__name__)


# Filename used in the output directory.
STATE_FILE_NAME = ".jira_to_md_state.json"

# Bumped if we ever change the on-disk schema. Old files with a
# different version are ignored (we start fresh) rather than risking a
# bad migration.
STATE_FORMAT_VERSION = 1


class StateFile:
    """Persistent record of which issues we've fetched and when.

    On-disk format:

        {
          "version":  1,
          "site":     "mycompany.atlassian.net",
          "last_run": "2026-05-02T16:00:00+05:30",
          "issues": {
            "PROJ-123": {
              "updated": "2026-04-15T10:32:00.000-0700",
              "path":    "EPIC-1 - Auth/Story/PROJ-123 - Login.md"
            },
            ...
          }
        }

    The `path` field stores the file's location relative to the output
    directory, so the state still works after the user moves their
    output folder elsewhere.
    """

    def __init__(self, output_dir: Path) -> None:
        self.output_dir = Path(output_dir)
        self.path = self.output_dir / STATE_FILE_NAME
        self._data: dict[str, Any] = self._empty_state()

    # ----- Public API ------------------------------------------------------

    def load(self) -> StateFile:
        """Load any existing state from disk. Returns `self` so calls
        can be chained: `state = StateFile(out).load()`."""
        if not self.path.exists():
            self._data = self._empty_state()
            return self
        try:
            with self.path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            # If the file is corrupt we start fresh rather than crashing —
            # losing the state is annoying but not catastrophic; we just
            # re-fetch everything next run.
            log.warning(
                "State file %s is unreadable (%s); starting fresh.",
                self.path, e,
            )
            self._data = self._empty_state()
            return self
        if data.get("version") != STATE_FORMAT_VERSION:
            log.warning(
                "State file version %r differs from expected %d; starting fresh.",
                data.get("version"), STATE_FORMAT_VERSION,
            )
            self._data = self._empty_state()
            return self
        if not isinstance(data.get("issues"), dict):
            data["issues"] = {}
        self._data = data
        return self

    def save(self) -> None:
        """Write state atomically to disk.

        Atomic = write to a temp file, then rename it on top of the
        destination. The OS rename is atomic, so readers (or our own
        process if killed mid-write) never see a half-written file.
        """
        self._data["last_run"] = (
            datetime.now(timezone.utc)
            .astimezone()
            .isoformat(timespec="seconds")
        )
        self.output_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(self._data, f, indent=2, sort_keys=True)
        tmp.replace(self.path)

    def verify_site(self, site: str) -> None:
        """Stamp the state with the Jira site, or refuse to mix.

        If the state already records a different site, we raise — the
        user is probably reusing an output dir between two Jira
        instances by mistake, and silently mixing the two would produce
        confusing output.
        """
        existing = self._data.get("site")
        if existing and existing != site:
            raise ValueError(
                f"State file at {self.path} was written for site "
                f"{existing!r}, but you are running against {site!r}. "
                f"Refusing to mix data from two Jira sites in the same "
                f"output directory. Use a different output dir, or "
                f"delete the state file to start fresh."
            )
        self._data["site"] = site

    def has(self, key: str) -> bool:
        """True if we have a record for this issue."""
        return key in self._data.get("issues", {})

    def get(self, key: str) -> dict[str, Any] | None:
        """Return the stored record for `key`, or None if not stored."""
        return self._data.get("issues", {}).get(key)

    def is_changed(self, key: str, jira_updated: str) -> bool:
        """True if Jira's `updated` timestamp differs from our stored
        value (or if we have no record for this issue at all)."""
        prior = self.get(key)
        if not prior:
            return True
        return prior.get("updated") != jira_updated

    def record(self, key: str, updated: str, path: Path) -> None:
        """Note that we just wrote `path` for `key` with Jira-`updated`.

        The path is stored relative to the output directory so the
        state remains valid if the user moves the output folder.
        """
        rel_path = self._relative_path(path)
        self._data.setdefault("issues", {})[key] = {
            "updated": updated,
            "path": rel_path,
        }

    def remove(self, key: str) -> None:
        """Drop an entry. Safe to call for keys that aren't recorded."""
        self._data.get("issues", {}).pop(key, None)

    def entries(self) -> dict[str, dict[str, Any]]:
        """Return all stored entries (read-only-ish view)."""
        return dict(self._data.get("issues", {}))

    @property
    def site(self) -> str | None:
        """The recorded Jira site, or None if state was never used."""
        return self._data.get("site")

    @property
    def last_run(self) -> str | None:
        """ISO-8601 timestamp of the last successful save, or None."""
        return self._data.get("last_run")

    # ----- Internal --------------------------------------------------------

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "version": STATE_FORMAT_VERSION,
            "site": None,
            "last_run": None,
            "issues": {},
        }

    def _relative_path(self, path: Path) -> str:
        """Return `path` expressed relative to `output_dir`, falling
        back to the absolute string if path is outside the output dir.
        Posix-style separators ('/') are used so the value is portable
        across operating systems."""
        try:
            return Path(path).resolve().relative_to(
                self.output_dir.resolve()
            ).as_posix()
        except ValueError:
            # path isn't under output_dir — store as-is.
            return str(path)


class UpdateDecisions:
    """Decides whether each changed issue should be re-written.

    Three modes:
      "ask"     — interactive prompt (default)
      "always"  — always update changed issues
      "never"   — never update changed issues (always skip)

    During an interactive run the user can answer 'all' or 'skip-all'
    once and the choice sticks for the remainder of the run.

    If `ask` is requested but stdin is not a terminal (e.g. running
    under cron, in CI, or with input redirected from a file), we
    auto-fall back to 'never' with a warning rather than hanging.
    """

    VALID_MODES = ("ask", "always", "never")

    def __init__(self, mode: str = "ask") -> None:
        if mode not in self.VALID_MODES:
            raise ValueError(
                f"mode must be one of {self.VALID_MODES}, got {mode!r}"
            )
        self.mode = mode
        if mode == "ask" and not sys.stdin.isatty():
            log.warning(
                "Interactive update mode 'ask' was requested but stdin is "
                "not a terminal. Falling back to 'never' so the run does "
                "not hang. Use --update-mode always or never for "
                "non-interactive contexts."
            )
            self.mode = "never"
        # If the user picks 'all' or 'skip-all' during an interactive
        # run, we remember that and stop prompting for the rest of the
        # run.
        self._sticky: str | None = None

    def should_update(self, issue: dict, prior: dict[str, Any]) -> bool:
        """Decide whether the given changed issue should be re-written.

        Args:
            issue: the freshly-fetched (light or full) Jira issue dict.
            prior: the StateFile entry for the same key.
        """
        if self.mode == "always":
            return True
        if self.mode == "never":
            return False
        # mode == "ask"
        if self._sticky == "all":
            return True
        if self._sticky == "skip-all":
            return False
        choice = self._prompt(issue, prior)
        if choice == "all":
            self._sticky = "all"
            return True
        if choice == "skip-all":
            self._sticky = "skip-all"
            return False
        return choice == "yes"

    # ----- Internal --------------------------------------------------------

    def _prompt(self, issue: dict, prior: dict[str, Any]) -> str:
        """Interactive question. Returns 'yes' / 'no' / 'all' / 'skip-all'."""
        key = issue.get("key", "?")
        summary = (issue.get("fields") or {}).get("summary", "") or ""
        jira_updated = (issue.get("fields") or {}).get("updated", "") or ""
        local_updated = prior.get("updated", "")

        while True:
            print()
            print(f"Changed: {key} — {summary}")
            print(f"  Local:  {format_datetime(local_updated)}")
            print(f"  Jira:   {format_datetime(jira_updated)}")
            try:
                response = input(
                    "Update?  [y]es / [n]o / [a]ll / [s]kip-all / [d]etails: "
                ).strip().lower()
            except EOFError:
                # No more input — treat as skip-all so the run finishes
                # rather than crashing.
                print()
                return "skip-all"
            if response in ("y", "yes"):
                return "yes"
            if response in ("n", "no"):
                return "no"
            if response in ("a", "all"):
                return "all"
            if response in ("s", "skip", "skip-all"):
                return "skip-all"
            if response in ("d", "details"):
                self._show_details(issue, prior)
                continue
            print("  Please answer one of: y / n / a / s / d.")

    @staticmethod
    def _show_details(issue: dict, prior: dict[str, Any]) -> None:
        """Print extra info for the 'details' option."""
        f = issue.get("fields") or {}
        print()
        print(f"  Path:     {prior.get('path', '(unknown)')}")
        print(f"  Status:   {(f.get('status') or {}).get('name', '')}")
        priority = (f.get('priority') or {}).get('name')
        if priority:
            print(f"  Priority: {priority}")
        assignee = (
            (f.get('assignee') or {}).get('displayName') or 'Unassigned'
        )
        print(f"  Assignee: {assignee}")
