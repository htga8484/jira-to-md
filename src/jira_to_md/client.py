"""
Jira API client.

Thin wrapper around `requests.Session` providing:
  - HTTP Basic Auth using (email, api_token) — the standard scheme for
    Atlassian API tokens, no OAuth dance required.
  - Automatic retry on HTTP 429 (rate limit) and 5xx (transient server
    error), with exponential backoff.
  - Transparent pagination over the JQL search endpoint.
  - Automatic discovery of the "Epic Link" customfield in classic
    Jira projects, with parent-chain normalisation so downstream code
    doesn't need to care which project type it's looking at.
  - Helpful, typed exceptions (`JiraAuthenticationError`,
    `JiraPermissionError`, `JiraNotFoundError`, `JiraError`) so the
    calling code can branch cleanly.

Why /search/jql instead of the older /search?
    Atlassian deprecated the legacy /rest/api/3/search endpoint in 2024
    in favour of /rest/api/3/search/jql, which uses cursor-based
    pagination (nextPageToken) instead of offset-based (startAt). The
    new endpoint is the recommended path for new tooling and avoids the
    5,000-issue ceiling that's being applied to the legacy /search.
    Callers see the same generator interface either way.

Public API:
    JiraClient                      — main client class
    JiraError                       — base exception (use to catch all API errors)
    JiraAuthenticationError         — HTTP 401
    JiraPermissionError             — HTTP 403
    JiraNotFoundError               — HTTP 404
    DEFAULT_ISSUE_FIELDS            — historical default field list
    SEARCH_FIELDS                   — light fields for search
    HTTP_TIMEOUT_SECONDS            — default per-request timeout
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from typing import Any

import requests

from . import __version__
from .auth import Credentials

log = logging.getLogger(__name__)


# --- Constants -------------------------------------------------------------

# Default HTTP request timeout in seconds.
HTTP_TIMEOUT_SECONDS = 30

# Historical default field list — kept here for reference. As of v0.1.0
# we no longer use this for full-issue fetches; we request `fields=*all`
# + `expand=names` (see JiraClient.get_issue) so custom fields appear in
# the markdown automatically. This list documents what the markdown
# writer always renders explicitly; everything else falls into the
# "extra fields" portion of the Details table.
DEFAULT_ISSUE_FIELDS: list[str] = [
    "summary",
    "description",
    "status",
    "issuetype",
    "priority",
    "assignee",
    "reporter",
    "created",
    "updated",
    "parent",
    "labels",
    "subtasks",
    "comment",
    "attachment",
    "issuelinks",
]

# Lighter set of fields requested during JQL search. Just enough info to
# walk the parent chain, recurse into sub-tasks, and decide whether an
# issue needs a full re-fetch. Skipping "description" / "comment" /
# "attachment" here keeps the search payload small.
SEARCH_FIELDS: list[str] = [
    "summary",
    "issuetype",
    "status",
    "parent",
    "updated",
    "subtasks",  # needed by --max-subtask-depth recursion.
]

# Maximum issues per /search/jql page. The endpoint accepts up to 100;
# using the maximum reduces the number of round-trips needed.
SEARCH_PAGE_SIZE = 100

# Default retry budget for transient errors (429 / 5xx / network).
DEFAULT_MAX_RETRIES = 5

# Wait time (seconds) when the server returned 429 without a Retry-After
# header. 60 s matches Atlassian's typical advice for unspecified backoff.
DEFAULT_RETRY_AFTER_SECONDS = 60


# --- Exceptions -----------------------------------------------------------

class JiraError(Exception):
    """Base class for all Jira API errors raised by JiraClient."""


class JiraAuthenticationError(JiraError):
    """HTTP 401 — credentials were rejected by Jira (bad email / token)."""


class JiraPermissionError(JiraError):
    """HTTP 403 — credentials are valid but lack permission for this call."""


class JiraNotFoundError(JiraError):
    """HTTP 404 — the requested resource doesn't exist or is not visible."""


# --- Client ----------------------------------------------------------------

class JiraClient:
    """Talks to the Jira Cloud REST API v3 with retry and pagination.

    Construct one per (Credentials, configuration) tuple. Internally
    holds a `requests.Session` so HTTP keep-alive reuses TCP connections
    across calls — much faster than creating a fresh connection per
    request when fetching hundreds of issues.

    Always call `client.close()` when finished, or use it as a context
    manager (`with JiraClient(...) as client:`).
    """

    def __init__(
        self,
        creds: Credentials,
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        timeout: float = HTTP_TIMEOUT_SECONDS,
    ) -> None:
        self.creds = creds
        # All API calls use this prefix; methods append the path.
        self.base_url = f"https://{creds.site}/rest/api/3"
        self.max_retries = max_retries
        self.timeout = timeout

        # A persistent Session reuses TCP connections via HTTP keep-alive.
        self._session = requests.Session()
        self._session.auth = (creds.email, creds.api_token)
        self._session.headers.update({
            "Accept": "application/json",
            "User-Agent": f"jira-to-md/{__version__}",
        })

        # Lazily-cached customfield ID for "Epic Link" — populated on
        # first access via _epic_link_field(). In classic
        # company-managed Jira projects, the Epic→Story relationship
        # is stored here rather than in the standard `parent` field.
        # The ID varies per Jira instance (often customfield_10014 or
        # customfield_10008), so we discover it dynamically.
        self._epic_link_field_id: str | None = None
        self._epic_link_lookup_done: bool = False

    # ----- Context manager support ----------------------------------------

    def __enter__(self) -> JiraClient:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def close(self) -> None:
        """Release the underlying HTTP session."""
        self._session.close()

    # ----- Epic Link discovery + parent normalisation ---------------------
    # In modern ("team-managed" / next-gen) Jira projects, the parent
    # of a Story is a regular `parent` field. In classic
    # ("company-managed") projects, the Epic→Story relationship is
    # instead stored in a custom field called "Epic Link" — and the
    # customfield ID varies per Jira instance.
    #
    # To make the parent-chain walk work for both project types, we
    # lazily look up the Epic Link customfield ID once, automatically
    # request that field along with `parent`, and after fetching we
    # synthesise `fields.parent` from the Epic Link value if needed.
    # All downstream code (path resolution, sub-task recursion) then
    # works unchanged.

    def _epic_link_field(self) -> str | None:
        """Return the customfield ID for "Epic Link", or None if this
        Jira instance doesn't have one (modern team-managed projects).

        Result is cached after the first call.
        """
        if self._epic_link_lookup_done:
            return self._epic_link_field_id
        self._epic_link_lookup_done = True
        try:
            response = self._get("/field")
            for field in response.json():
                if field.get("name") == "Epic Link":
                    field_id = field.get("id")
                    log.debug("Epic Link field detected: %s", field_id)
                    self._epic_link_field_id = field_id
                    return field_id
        except JiraError as e:
            log.warning(
                "Could not look up the 'Epic Link' field. "
                "Epic→Story parent chains in classic projects may be missed. "
                "(%s)", e,
            )
        return None

    def _augment_fields(
        self, fields: list[str] | None,
    ) -> list[str] | None:
        """If a specific field list was requested, automatically include
        the Epic Link customfield so we can normalise parent chains.

        Returns `None` unchanged (which means "all fields") — that case
        already includes Epic Link.
        """
        if fields is None:
            return None
        epic_field = self._epic_link_field()
        if epic_field and epic_field not in fields:
            return list(fields) + [epic_field]
        return fields

    def _normalize_issue(self, issue: dict[str, Any]) -> dict[str, Any]:
        """Synthesise `fields.parent.key` from the Epic Link value when
        the issue has no real `parent`. Mutates and returns `issue`.

        After this call, downstream code can treat Epic→Story like any
        other parent-child relationship.
        """
        if not isinstance(issue, dict):
            return issue
        fields = issue.get("fields") or {}
        # If a real parent is already there, no normalisation needed.
        if fields.get("parent"):
            return issue
        epic_field = self._epic_link_field()
        if not epic_field:
            return issue
        epic_value = fields.get(epic_field)
        # Epic Link is usually a plain string (the Epic's issue key),
        # but some endpoints wrap it as `{"key": "..."}`.
        epic_key: str | None = None
        if isinstance(epic_value, str) and epic_value:
            epic_key = epic_value
        elif isinstance(epic_value, dict):
            epic_key = epic_value.get("key") or None
        if epic_key:
            fields["parent"] = {"key": epic_key}
            issue["fields"] = fields
        return issue

    # ----- Public API: high-level operations ------------------------------

    def myself(self) -> dict[str, Any]:
        """GET /rest/api/3/myself — info about the authenticated user.

        Useful as a credential-validation probe. Raises
        JiraAuthenticationError on bad credentials.
        """
        return self._get("/myself").json()

    def get_issue(
        self,
        key: str,
        fields: list[str] | None = None,
    ) -> dict[str, Any]:
        """Fetch a single issue with full detail.

        By default (`fields=None`), this requests **every populated
        field** plus a `names` mapping that translates internal field
        IDs (e.g. `customfield_10027`) into their display names (e.g.
        `Module Name`). This way custom fields appear in the markdown's
        Details table without any per-org configuration — whatever
        shows in Jira's "Key details" panel will show in the export.

        Pass an explicit list to limit the response — useful when many
        issues are being fetched and you don't need everything (e.g.
        light parent-chain walks use SEARCH_FIELDS).
        """
        params: dict[str, Any] = {}
        if fields is None:
            # `*all` returns every field; `expand=names` adds the
            # field-id → display-name dictionary so we can render
            # `customfield_10027` as "Module Name" in the markdown.
            params["fields"] = "*all"
            params["expand"] = "names"
        else:
            # When a specific list is requested, automatically tack
            # on the Epic Link customfield so classic-Jira parent
            # chains can be resolved.
            augmented = self._augment_fields(fields)
            if augmented:
                params["fields"] = ",".join(augmented)
        result = self._get(f"/issue/{key}", params=params).json()
        return self._normalize_issue(result)

    def search_jql(
        self,
        jql: str,
        fields: list[str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Generator yielding every issue matching `jql`.

        Pagination is transparent: the caller can simply do
            for issue in client.search_jql(jql):
                ...
        and the client will fetch additional pages on demand using the
        cursor (`nextPageToken`) returned by the API.

        Args:
            jql:    JQL query string (e.g. "project = BT AND type = Story").
            fields: optional override for which fields to include in each
                    issue. Defaults to SEARCH_FIELDS (a light set).

        Raises JiraError (or a subclass) on any non-recoverable HTTP error.
        """
        if fields is None:
            fields = SEARCH_FIELDS
        # Tack on the Epic Link customfield so classic-Jira projects
        # have the data we need to walk Story→Epic chains.
        fields = self._augment_fields(fields) or []

        next_token: str | None = None
        page = 0

        while True:
            params: dict[str, Any] = {
                "jql": jql,
                "maxResults": SEARCH_PAGE_SIZE,
            }
            if fields:
                params["fields"] = ",".join(fields)
            if next_token is not None:
                params["nextPageToken"] = next_token

            log.debug(
                "Searching JQL (page %d, token=%r)", page + 1, next_token
            )
            resp = self._get("/search/jql", params=params)
            data = resp.json()

            issues = data.get("issues") or []
            for issue in issues:
                yield self._normalize_issue(issue)

            # Pagination ends when the response says it's the last page,
            # or when no nextPageToken is provided.
            if data.get("isLast", False):
                break
            next_token = data.get("nextPageToken")
            if not next_token:
                break

            page += 1

    def get_attachment(self, url: str) -> bytes:
        """Download an attachment's binary content.

        Pass the URL from `issue.fields.attachment[].content`. Atlassian
        attachments live on a CDN host but accept the same Basic Auth
        credentials, so we go through the same session.
        """
        # Override the default Accept header — attachments aren't JSON.
        return self._request_with_retry(
            "GET", url, headers={"Accept": "*/*"}
        ).content

    # ----- Internal: HTTP shortcuts and retry loop ------------------------

    def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> requests.Response:
        """GET a path relative to the API base, with retry."""
        url = f"{self.base_url}{path}"
        return self._request_with_retry("GET", url, params=params)

    def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> requests.Response:
        """Execute an HTTP request, retrying on 429 and 5xx with backoff.

        Retry policy:
          - HTTP 429 (rate limited): wait Retry-After header (default 60s),
            then retry. Up to `max_retries` attempts.
          - HTTP 5xx (server error): exponential backoff (1, 2, 4, 8, 16 s).
          - Connection / timeout errors: same exponential backoff.
          - HTTP 401 / 403 / 404: raise immediately — retrying won't help.
          - All other 4xx: raise immediately with body (truncated).
        """
        last_error: Exception | None = None

        for attempt in range(self.max_retries + 1):
            # ---- Try the request ----
            try:
                resp = self._session.request(
                    method,
                    url,
                    params=params,
                    headers=headers,
                    timeout=self.timeout,
                )
            except (requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout) as e:
                last_error = e
                if attempt == self.max_retries:
                    raise JiraError(
                        f"Network error after {self.max_retries} retries "
                        f"({type(e).__name__}): {e}"
                    ) from e
                wait = 2 ** attempt
                log.warning(
                    "Network error (%s). Retrying in %ds (attempt %d/%d).",
                    type(e).__name__, wait, attempt + 1, self.max_retries,
                )
                time.sleep(wait)
                continue

            # ---- 2xx: success, return immediately ----
            if 200 <= resp.status_code < 300:
                return resp

            # ---- 401 Unauthorized: bad credentials, do not retry ----
            if resp.status_code == 401:
                raise JiraAuthenticationError(
                    f"Authentication failed (HTTP 401) for {url}. "
                    f"Your API token may have been revoked, or the email "
                    f"is wrong."
                )

            # ---- 403 Forbidden: do not retry ----
            if resp.status_code == 403:
                raise JiraPermissionError(
                    f"Forbidden (HTTP 403) for {url}. "
                    f"Token is valid but lacks permission. "
                    f"Body: {resp.text[:200]}"
                )

            # ---- 404 Not Found: do not retry ----
            if resp.status_code == 404:
                raise JiraNotFoundError(
                    f"Not found (HTTP 404): {url}"
                )

            # ---- 429 Rate Limited: wait per Retry-After, retry ----
            if resp.status_code == 429:
                try:
                    wait = int(
                        resp.headers.get(
                            "Retry-After", DEFAULT_RETRY_AFTER_SECONDS,
                        )
                    )
                except ValueError:
                    wait = DEFAULT_RETRY_AFTER_SECONDS
                if attempt == self.max_retries:
                    raise JiraError(
                        f"Still rate-limited (HTTP 429) after "
                        f"{self.max_retries} retries: {url}"
                    )
                log.warning(
                    "Rate limited (HTTP 429). Waiting %ds (attempt %d/%d).",
                    wait, attempt + 1, self.max_retries,
                )
                time.sleep(wait)
                continue

            # ---- 5xx Server Error: exponential backoff, retry ----
            if 500 <= resp.status_code < 600:
                if attempt == self.max_retries:
                    raise JiraError(
                        f"Server error (HTTP {resp.status_code}) after "
                        f"{self.max_retries} retries: {url}. "
                        f"Body: {resp.text[:200]}"
                    )
                wait = 2 ** attempt
                log.warning(
                    "Server error (HTTP %d). Retrying in %ds (attempt %d/%d).",
                    resp.status_code, wait, attempt + 1, self.max_retries,
                )
                time.sleep(wait)
                continue

            # ---- Other 4xx: raise immediately with body excerpt ----
            raise JiraError(
                f"HTTP {resp.status_code} for {url}: {resp.text[:200]}"
            )

        # Should be unreachable; defensive fallback.
        raise JiraError(
            f"Retry loop exited without returning: {url} "
            f"(last error: {last_error})"
        )
