"""
CLI / orchestration.

Wires every other module together into the public command-line tool.

Flow:
    1. parse args
    2. configure logging
    3. dispatch to one of:
         --setup / --reset-credentials / --test-api  (housekeeping)
         --jql ... --output ...                       (the real export)
         (no args)                                    (print help)

`setup_wizard()` lives here (rather than in `auth.py`) because it uses
`JiraClient.myself()` to verify credentials before saving — placing it
in `auth.py` would create a circular import. It's still treated as
authentication UX, just orchestrated from the CLI layer.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .auth import (
    Credentials,
    CredentialStore,
    CredentialsNotFoundError,
    MIN_PASSPHRASE_LENGTH,
    normalize_site,
)
from .client import (
    JiraClient,
    JiraError,
    JiraNotFoundError,
    SEARCH_FIELDS,
)
from .state import StateFile, UpdateDecisions
from .writer import (
    build_children_map,
    download_attachments_for,
    fetch_ancestors,
    resolve_file_path,
    write_markdown,
)

log = logging.getLogger(__name__)


# ===========================================================================
# Setup wizard (interactive credential configuration)
# ===========================================================================

def setup_wizard(
    store: CredentialStore,
    use_password_backend: bool = False,
) -> Credentials:
    """Run the interactive first-run setup. Prompts for site, email,
    and API token, verifies them with Jira, and saves them.

    Args:
        store: where to save the verified credentials.
        use_password_backend: if True, prompt for a passphrase and
            store credentials in the encrypted_file backend. Otherwise
            use the OS keyring.

    Returns the saved Credentials.

    Raises:
        SystemExit(1): if credential verification with Jira fails.
        KeyboardInterrupt: if the user presses Ctrl-C.
    """
    print("=" * 70)
    print(" jira-to-md — first-run setup")
    print("=" * 70)
    print()
    print("To use this tool you need an Atlassian API token.")
    print("Create one at:")
    print("  https://id.atlassian.com/manage-profile/security/api-tokens")
    print()
    print("Click 'Create API token', name it (e.g. 'jira-to-md'), and copy")
    print("the value shown. You will only see the token once.")
    print()

    # --- Site ---
    while True:
        raw = input("Site URL (e.g. mycompany.atlassian.net): ").strip()
        if raw:
            site = normalize_site(raw)
            break
        print("  Site URL is required. Try again.")

    # --- Email ---
    while True:
        email = input("Email address: ").strip()
        # Just a sanity check; Jira will tell us if it's actually wrong.
        if "@" in email and "." in email:
            break
        print("  That doesn't look like an email address. Try again.")

    # --- API token (hidden input) ---
    while True:
        token = getpass.getpass("API token (input hidden): ").strip()
        if token:
            break
        print("  API token is required. Try again.")

    creds = Credentials(site=site, email=email, api_token=token)

    # --- Verify with Jira before saving ---
    print()
    print(f"Verifying credentials with {site}...")
    client = JiraClient(creds)
    try:
        me = client.myself()
    except JiraError as e:
        # JiraClient already classifies 401/403/404/network/server problems
        # into helpful subclasses. We just report the message.
        print(f"  ✗ {e}")
        print()
        print("Credentials were NOT saved. Re-run `jira-to-md --setup` to try again.")
        raise SystemExit(1) from e
    finally:
        client.close()
    name = me.get("displayName") or me.get("emailAddress") or creds.email
    print(f"  ✓ Authenticated as {name}")

    # --- For encrypted_file backend, also collect a passphrase ---
    password: str | None = None
    if use_password_backend:
        print()
        print("You chose --password — your token will be encrypted with a")
        print("passphrase. You will need to enter this passphrase every run.")
        while True:
            p1 = getpass.getpass("Choose an encryption passphrase: ")
            if len(p1) < MIN_PASSPHRASE_LENGTH:
                print(
                    f"  Passphrase must be at least "
                    f"{MIN_PASSPHRASE_LENGTH} characters."
                )
                continue
            p2 = getpass.getpass("Confirm passphrase: ")
            if p1 != p2:
                print("  Passphrases do not match. Try again.")
                continue
            password = p1
            break

    # --- Save ---
    print()
    print(f"Saving credentials to {store.config_dir}...")
    try:
        store.save(creds, password=password)
    except RuntimeError as e:
        # Most likely cause: keyring unavailable on a headless system.
        print(f"  ✗ {e}")
        raise SystemExit(1) from e
    backend_name = "encrypted file" if password else "system keyring"
    print(f"  ✓ Saved using the {backend_name} backend.")
    print()
    print("Done. You can now run jira-to-md without --setup.")
    return creds


# ===========================================================================
# Logging configuration
# ===========================================================================

def configure_logging(verbosity: int, log_file: Path | None = None) -> None:
    """Set up the `jira_to_md` logger based on the user's verbosity choice.

    Verbosity:
      0 (default) → WARNING and above on stderr
      1 (-v)      → INFO and above on stderr
      2+ (-vv)    → DEBUG and above on stderr
    If `log_file` is given, EVERYTHING (DEBUG+) is also written to that
    file, no matter the console verbosity.
    """
    levels = {0: logging.WARNING, 1: logging.INFO}
    console_level = levels.get(verbosity, logging.DEBUG)

    root = logging.getLogger("jira_to_md")
    root.handlers.clear()
    root.setLevel(logging.DEBUG if log_file else console_level)
    root.propagate = False

    console = logging.StreamHandler(sys.stderr)
    console.setLevel(console_level)
    console.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(console)

    if log_file:
        log_file = Path(log_file)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(message)s"
        ))
        root.addHandler(file_handler)


# ===========================================================================
# argparse construction
# ===========================================================================

def _depth_arg(value: str) -> int:
    """argparse type for --max-subtask-depth: non-negative integer."""
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError(
            "--max-subtask-depth must be 0 or a positive integer"
        )
    return n


def _build_arg_parser() -> argparse.ArgumentParser:
    """Construct the top-level argparse.ArgumentParser.

    All flags are declared here in one place so the --help output
    reads as a complete reference. Subcommands are deliberately NOT
    used — flat flags with conditional dispatch in main() keeps the
    CLI shape simple for casual users.
    """
    parser = argparse.ArgumentParser(
        prog="jira-to-md",
        description="Extract Jira Cloud issues into structured local Markdown files.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  jira-to-md --setup\n"
            "  jira-to-md --jql 'project = BT AND updated >= -30d' \\\n"
            "             --output ./Jira_Work_Items\n"
            "  jira-to-md --jql 'assignee = currentUser()' \\\n"
            "             --update-mode always --workers 8\n"
        ),
    )

    # ----- Authentication / setup commands ------------------------------
    auth = parser.add_argument_group("authentication / setup")
    auth.add_argument(
        "--setup", action="store_true",
        help="Run the interactive first-run setup wizard.",
    )
    auth.add_argument(
        "--reset-credentials", action="store_true",
        help="Delete all stored credentials.",
    )
    auth.add_argument(
        "--password", action="store_true",
        help="Use a password-encrypted file for credential storage instead "
             "of the system keyring (during --setup), or unlock an existing "
             "encrypted credential file (during normal runs).",
    )
    auth.add_argument(
        "--test-api", action="store_true",
        help="Diagnostic: verify connectivity to Jira and exit.",
    )

    # ----- Credentials override (env vars also work, see README) -------
    creds_group = parser.add_argument_group(
        "credentials override (overrides stored credentials and env vars)"
    )
    creds_group.add_argument("--site", help="Jira site (e.g. mycompany.atlassian.net)")
    creds_group.add_argument("--email", help="Atlassian account email")
    creds_group.add_argument("--api-token", help="Atlassian API token")

    # ----- Extraction parameters ---------------------------------------
    extract = parser.add_argument_group("extraction")
    extract.add_argument(
        "--jql",
        help="JQL query to extract (required for extraction). Example: "
             "'project = BT AND type = Story AND labels = NewRMS'",
    )
    extract.add_argument(
        "--output", default="./Jira_Work_Items",
        help="Output directory (default: ./Jira_Work_Items)",
    )
    extract.add_argument(
        "--workers", type=int, default=4,
        help="Number of parallel fetch threads for full-issue retrieval "
             "(default: 4)",
    )
    extract.add_argument(
        "--max-subtask-depth", type=_depth_arg, default=None,
        metavar="N",
        help="How deep to recurse into sub-tasks. 0 = no recursion, "
             "1 = direct sub-tasks only, 2 = ..., default = unlimited.",
    )
    extract.add_argument(
        "--update-mode",
        choices=["ask", "always", "never"],
        default="ask",
        help="How to handle issues whose Jira `updated` timestamp has "
             "moved since last run (default: ask).",
    )
    extract.add_argument(
        "--no-download-attachments", action="store_true",
        help="Don't download attachment binaries (still listed in the markdown).",
    )
    extract.add_argument(
        "--dry-run", action="store_true",
        help="Show what would be written without actually writing files "
             "(skips full-issue fetches too).",
    )

    # ----- Logging / diagnostics ---------------------------------------
    diag = parser.add_argument_group("logging")
    diag.add_argument(
        "-v", "--verbose", action="count", default=0,
        help="Increase verbosity. -v = INFO, -vv = DEBUG.",
    )
    diag.add_argument(
        "--log-file", metavar="PATH",
        help="Also write all log messages (DEBUG+) to this file.",
    )

    parser.add_argument(
        "--version", action="version",
        version=f"%(prog)s {__version__}",
    )

    return parser


# ===========================================================================
# Credential resolution
# ===========================================================================

def _resolve_credentials(
    args: argparse.Namespace,
    store: CredentialStore,
) -> Credentials | None:
    """Pick credentials in priority order:
       1. CLI flags --site/--email/--api-token (all three present)
       2. Environment variables JIRA_SITE/JIRA_EMAIL/JIRA_API_TOKEN
       3. Stored credentials via CredentialStore
       4. (If interactive) auto-launch the setup wizard
       5. None — caller should print a helpful error
    """
    if args.site and args.email and args.api_token:
        log.debug("Using credentials supplied via CLI flags.")
        return Credentials(
            site=normalize_site(args.site),
            email=args.email,
            api_token=args.api_token,
        )

    env = Credentials.from_env()
    if env:
        log.debug("Using credentials from JIRA_* environment variables.")
        return env

    if not store.has_credentials():
        if sys.stdin.isatty():
            print("No stored credentials. Running first-run setup...")
            print()
            try:
                return setup_wizard(store, use_password_backend=args.password)
            except (SystemExit, KeyboardInterrupt):
                return None
        return None

    password: str | None = None
    if args.password:
        try:
            password = getpass.getpass("Encryption passphrase: ")
        except (EOFError, KeyboardInterrupt):
            return None
    try:
        return store.load(password=password)
    except (CredentialsNotFoundError, ValueError) as e:
        log.error("Could not load credentials: %s", e)
        return None


# ===========================================================================
# Sub-task recursion
# ===========================================================================

def _fetch_subtasks_recursive(
    client: JiraClient,
    parent_keys: list[str],
    issue_map: dict[str, dict],
    max_depth: int | None,
) -> None:
    """Fetch sub-tasks of `parent_keys` (and recursively, their sub-tasks)
    up to `max_depth` levels deep.

    `max_depth` interpretation:
      None → unlimited (recurse all the way)
      0    → no recursion (function returns immediately)
      N>0  → fetch this level then recurse with N-1
    """
    if max_depth is not None and max_depth <= 0:
        return

    next_level: list[str] = []
    for key in parent_keys:
        parent = issue_map.get(key)
        if not parent:
            continue
        for sub in (parent.get("fields") or {}).get("subtasks") or []:
            sub_key = sub.get("key")
            if not sub_key or sub_key in issue_map:
                continue
            try:
                full = client.get_issue(sub_key, fields=SEARCH_FIELDS)
                issue_map[sub_key] = full
                next_level.append(sub_key)
            except JiraNotFoundError:
                log.warning(
                    "Sub-task %s of %s is not accessible — skipping.",
                    sub_key, key,
                )
            except JiraError as e:
                log.warning("Failed to fetch sub-task %s: %s", sub_key, e)

    if not next_level:
        return
    new_depth = None if max_depth is None else max_depth - 1
    _fetch_subtasks_recursive(client, next_level, issue_map, new_depth)


# ===========================================================================
# --test-api diagnostic
# ===========================================================================

def _run_test_api(store: CredentialStore, password_backend: bool) -> int:
    """Diagnostic: verify the API client can talk to Jira end-to-end."""
    if not store.has_credentials():
        print("No credentials stored. Run `jira-to-md --setup` first.")
        return 1

    password: str | None = None
    if password_backend:
        password = getpass.getpass("Encryption passphrase: ")
    try:
        creds = store.load(password=password)
    except (CredentialsNotFoundError, ValueError) as e:
        print(f"Could not load credentials: {e}")
        return 1

    print(f"Connecting to {creds.site}...")
    with JiraClient(creds) as client:
        try:
            me = client.myself()
        except JiraError as e:
            print(f"  ✗ /myself failed: {e}")
            return 1
        print(f"  ✓ Authenticated as {me.get('displayName')} "
              f"({me.get('emailAddress')})")

        diag_jql = "updated >= -30d ORDER BY updated DESC"
        print()
        print(f"Running JQL: {diag_jql} (limit 3)")
        try:
            issues_iter = client.search_jql(diag_jql)
            sample: list[dict[str, Any]] = []
            for issue in issues_iter:
                sample.append(issue)
                if len(sample) >= 3:
                    break
        except JiraError as e:
            print(f"  ✗ Search failed: {e}")
            return 1

        if not sample:
            print("  (No issues visible to your account — that's OK, the API works.)")
            return 0

        for issue in sample:
            key = issue.get("key", "?")
            summary = issue.get("fields", {}).get("summary", "")
            updated = issue.get("fields", {}).get("updated", "")
            print(f"  - {key}  [{updated[:10]}]  {summary[:60]}")

        first_key = sample[0].get("key")
        print()
        print(f"Fetching full detail for {first_key}...")
        try:
            full = client.get_issue(first_key)
        except JiraError as e:
            print(f"  ✗ get_issue failed: {e}")
            return 1
        n_fields = len(full.get("fields") or {})
        n_attachments = len((full.get("fields") or {}).get("attachment") or [])
        n_subtasks = len((full.get("fields") or {}).get("subtasks") or [])
        print(f"  ✓ Got {full.get('key')} — "
              f"{n_fields} fields, {n_attachments} attachments, "
              f"{n_subtasks} sub-tasks.")

    print()
    print("All API checks passed.")
    return 0


# ===========================================================================
# Main extraction pipeline
# ===========================================================================

def run_extract(args: argparse.Namespace, store: CredentialStore) -> int:
    """The main extraction pipeline.

    Runs the full flow: credentials → search → ancestors → sub-tasks →
    diff → prompt → fetch full → write markdown → download attachments
    → save state → summary. Returns the process exit code (0 = success).
    """
    output_dir = Path(args.output).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    error_log = output_dir / "errors.log"
    errors: list[tuple[str, str]] = []

    # ----- 1. Credentials -------------------------------------------------
    creds = _resolve_credentials(args, store)
    if not creds:
        log.error(
            "No credentials available. Run `jira-to-md --setup`, "
            "set JIRA_SITE / JIRA_EMAIL / JIRA_API_TOKEN env vars, "
            "or pass --site --email --api-token on the command line."
        )
        return 1

    # ----- 2. State file --------------------------------------------------
    state = StateFile(output_dir).load()
    try:
        state.verify_site(creds.site)
    except ValueError as e:
        log.error(str(e))
        return 1

    # ----- 3. Update decisions --------------------------------------------
    decisions = UpdateDecisions(args.update_mode)

    # ----- 4. Connect & search --------------------------------------------
    print(f"Searching: {args.jql}")
    with JiraClient(creds) as client:
        try:
            matches = list(client.search_jql(args.jql))
        except JiraError as e:
            log.error("JQL search failed: %s", e)
            return 1

        if not matches:
            print("No issues matched the query.")
            return 0
        print(f"Found {len(matches)} matching issue(s).")

        issue_map: dict[str, dict] = {issue["key"]: issue for issue in matches}
        seed_keys = list(issue_map.keys())

        # ----- 5. Walk parent chains -------------------------------------
        log.info("Walking parent chains...")
        before = len(issue_map)
        fetch_ancestors(client, seed_keys, issue_map)
        log.info("  +%d ancestors fetched (total: %d)",
                 len(issue_map) - before, len(issue_map))

        # ----- 6. Recurse into sub-tasks ---------------------------------
        if args.max_subtask_depth != 0:
            depth_label = (
                "unlimited" if args.max_subtask_depth is None
                else str(args.max_subtask_depth)
            )
            log.info("Recursing into sub-tasks (max-depth=%s)...", depth_label)
            before = len(issue_map)
            _fetch_subtasks_recursive(
                client, seed_keys, issue_map, args.max_subtask_depth,
            )
            log.info("  +%d sub-tasks fetched (total: %d)",
                     len(issue_map) - before, len(issue_map))

        # ----- 7. children_map -------------------------------------------
        children_map = build_children_map(issue_map)

        # ----- 8. Classify issues ----------------------------------------
        new_keys: list[str] = []
        changed_keys: list[str] = []
        unchanged_count = 0
        for key, issue in issue_map.items():
            jira_updated = (issue.get("fields") or {}).get("updated", "") or ""
            if not state.has(key):
                new_keys.append(key)
            elif state.is_changed(key, jira_updated):
                changed_keys.append(key)
            else:
                unchanged_count += 1

        print()
        print(f"  New:        {len(new_keys)}")
        print(f"  Changed:    {len(changed_keys)}")
        print(f"  Unchanged:  {unchanged_count}  (skipping)")

        # ----- 9. Decide which changed issues to update ------------------
        keys_to_write: list[str] = list(new_keys)
        skipped_changed = 0
        for key in changed_keys:
            issue = issue_map[key]
            prior = state.get(key) or {}
            if decisions.should_update(issue, prior):
                keys_to_write.append(key)
            else:
                skipped_changed += 1

        if skipped_changed:
            print(f"  Declined:   {skipped_changed}  (kept as-is)")
        print(f"  To write:   {len(keys_to_write)}")

        # ----- 10. Dry-run short circuit ---------------------------------
        if args.dry_run:
            print()
            print("--dry-run: showing planned paths without writing.")
            for key in keys_to_write:
                issue = issue_map[key]
                path = resolve_file_path(issue, issue_map, children_map, output_dir)
                print(f"  {path}")
            return 0

        if not keys_to_write:
            print("Nothing to write.")
            state.save()  # Still update last_run timestamp.
            return 0

        # ----- 11. Parallel full-detail fetch ----------------------------
        print()
        print(f"Fetching full details for {len(keys_to_write)} issue(s) "
              f"({args.workers} worker(s))...")
        full_issues: dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = {
                ex.submit(client.get_issue, k): k for k in keys_to_write
            }
            done = 0
            total = len(futures)
            for fut in as_completed(futures):
                key = futures[fut]
                done += 1
                try:
                    full_issues[key] = fut.result()
                except JiraError as e:
                    log.error("Failed to fetch %s: %s", key, e)
                    errors.append((key, f"fetch: {e}"))
                # Print a progress line every 10 fetches (or at the end).
                if done % 10 == 0 or done == total:
                    print(f"  ... {done}/{total}")

        # The fully-fetched versions replace the lighter ones in the
        # map so the writer (and resolve_file_path) gets full data.
        for k, full in full_issues.items():
            issue_map[k] = full

        # ----- 12. Write markdown + attachments --------------------------
        print()
        print(f"Writing {len(full_issues)} markdown file(s)...")
        write_count = 0
        attach_ok = 0
        attach_failed = 0
        for key, issue in full_issues.items():
            try:
                path = resolve_file_path(
                    issue, issue_map, children_map, output_dir,
                )
                write_markdown(issue, issue_map, children_map, path)
                state.record(
                    key,
                    (issue.get("fields") or {}).get("updated", "") or "",
                    path,
                )
                write_count += 1
                if not args.no_download_attachments:
                    ok, failed = download_attachments_for(issue, path, client)
                    attach_ok += ok
                    attach_failed += failed
            except Exception as e:  # noqa: BLE001 — record and continue
                log.error("Failed to write %s: %s", key, e)
                errors.append((key, f"write: {e}"))

        # ----- 13. Save state regardless of errors ------------------------
        state.save()

        # ----- 14. Append failures to errors.log -------------------------
        if errors:
            timestamp = (
                datetime.now(timezone.utc).astimezone()
                .isoformat(timespec="seconds")
            )
            with error_log.open("a", encoding="utf-8") as f:
                f.write(f"\n=== Run at {timestamp} ===\n")
                for key, msg in errors:
                    f.write(f"{key}: {msg}\n")

        # ----- 15. Final summary -----------------------------------------
        print()
        print("=" * 60)
        print(" Run complete")
        print("=" * 60)
        print(f"  Files written:       {write_count}")
        if not args.no_download_attachments:
            print(f"  Attachments saved:   {attach_ok}")
            if attach_failed:
                print(f"  Attachments failed:  {attach_failed}")
        print(f"  Skipped (unchanged): {unchanged_count}")
        if skipped_changed:
            print(f"  Skipped (declined):  {skipped_changed}")
        if errors:
            print(f"  Errors:              {len(errors)} "
                  f"(see {error_log})")
        print()
        print(f"Output: {output_dir}")
    return 0


# ===========================================================================
# Top-level entry point
# ===========================================================================

def main(argv: list[str] | None = None) -> int:
    """Entry point used by the `jira-to-md` console script."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    configure_logging(
        verbosity=args.verbose,
        log_file=Path(args.log_file) if args.log_file else None,
    )

    store = CredentialStore()

    # ----- Housekeeping subcommands --------------------------------------
    if args.reset_credentials:
        store.reset()
        print(f"Credentials cleared from {store.config_dir}.")
        return 0

    if args.setup:
        try:
            setup_wizard(store, use_password_backend=args.password)
            return 0
        except KeyboardInterrupt:
            print("\nSetup cancelled.")
            return 130

    if args.test_api:
        return _run_test_api(store, password_backend=args.password)

    # ----- Default action: extraction (requires --jql) -------------------
    if not args.jql:
        parser.print_help()
        return 0

    try:
        return run_extract(args, store)
    except KeyboardInterrupt:
        print("\nAborted by user.")
        return 130
