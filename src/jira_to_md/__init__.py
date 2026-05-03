"""
jira-to-md — extract Jira Cloud issues into structured local Markdown files.

This is the package's public entry surface. Anything imported here is
considered stable API; reach into the submodules (`jira_to_md.client`,
`jira_to_md.adf`, etc.) only if you need internals.

The CLI entry point lives in `jira_to_md.cli:main` and is registered
as a console script in `pyproject.toml`. Run the tool from the
command line as:

    jira-to-md --setup
    jira-to-md --jql "..." --output ./Jira_Work_Items
"""

# Single source of truth for the package version. pyproject.toml uses
# this via dynamic versioning, and the API client tags every HTTP
# request with `User-Agent: jira-to-md/<version>`.
__version__ = "0.1.0"

# ----- Re-exports -----------------------------------------------------------
# Convenience imports so that callers can write
#     from jira_to_md import JiraClient, Credentials, adf_to_markdown
# rather than reaching into the submodules. The submodules remain the
# authoritative source — these imports are just shortcuts.

from .adf import (
    NO_DESCRIPTION,
    PARSE_FAILURE,
    adf_to_markdown,
)
from .auth import (
    Credentials,
    CredentialStore,
    CredentialsNotFoundError,
    normalize_site,
)
from .cli import main
from .client import (
    JiraAuthenticationError,
    JiraClient,
    JiraError,
    JiraNotFoundError,
    JiraPermissionError,
)
from .state import (
    StateFile,
    UpdateDecisions,
)
from .writer import (
    attachments_dir_for,
    build_children_map,
    download_attachments_for,
    fetch_ancestors,
    format_datetime,
    format_issue_segment,
    get_issue_type,
    get_parent_chain,
    get_parent_key,
    issue_has_children,
    resolve_file_path,
    sanitize_filename,
    write_markdown,
)

__all__ = [
    "__version__",
    # Auth
    "Credentials",
    "CredentialStore",
    "CredentialsNotFoundError",
    "normalize_site",
    # Client
    "JiraClient",
    "JiraError",
    "JiraAuthenticationError",
    "JiraPermissionError",
    "JiraNotFoundError",
    # ADF
    "adf_to_markdown",
    "NO_DESCRIPTION",
    "PARSE_FAILURE",
    # Path helpers + writer
    "sanitize_filename",
    "format_issue_segment",
    "get_issue_type",
    "get_parent_key",
    "get_parent_chain",
    "build_children_map",
    "issue_has_children",
    "resolve_file_path",
    "fetch_ancestors",
    "attachments_dir_for",
    "format_datetime",
    "write_markdown",
    "download_attachments_for",
    # State
    "StateFile",
    "UpdateDecisions",
    # CLI
    "main",
]
