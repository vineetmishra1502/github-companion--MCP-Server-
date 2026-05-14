"""
GitHub Companion MCP Server

A learning-oriented MCP server that exposes GitHub introspection tools to Claude.
Demonstrates production patterns: auth via .env, retries with exponential backoff,
rate-limit detection, in-memory caching, structured logging, and health checks.

Tools:
- list_my_repos         : List user's repositories
- list_recent_commits   : Recent commits in a repo
- list_issues           : Filter issues by state and label
- read_issue            : Full issue body + comments
- read_pull_request     : PR metadata + file diff (structured return)
- health_check          : Server status + rate limits + cache stats
- clear_cache           : Invalidate cached responses
"""
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP


# ─── Configuration ─────────────────────────────────────────────────────────

def load_env_file(path: Path) -> None:
    """Tiny .env loader. Reads KEY=VALUE lines and sets them in os.environ."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


load_env_file(Path(__file__).parent / ".env")

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_USERNAME = os.environ.get("GITHUB_USERNAME")

if not GITHUB_TOKEN:
    raise RuntimeError("GITHUB_TOKEN is not set. Add it to .env.")
if not GITHUB_USERNAME:
    raise RuntimeError("GITHUB_USERNAME is not set. Add it to .env.")

GITHUB_API = "https://api.github.com"
HEADERS = {
    "Accept": "application/vnd.github+json",
    "Authorization": f"Bearer {GITHUB_TOKEN}",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "github-companion-mcp",
}


# ─── Logging ───────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("github-companion")


# ─── Caching ───────────────────────────────────────────────────────────────

CACHE_TTL_SECONDS = 120  # 2 minutes
_cache: dict[str, tuple[float, dict | list]] = {}


def _cache_key(path: str, params: dict | None) -> str:
    """Build a stable cache key from path + params."""
    if params is None:
        return path
    return f"{path}?{json.dumps(params, sort_keys=True)}"


def _cache_get(key: str) -> dict | list | None:
    """Return cached value if present and not expired, else None."""
    entry = _cache.get(key)
    if entry is None:
        return None
    expiry, value = entry
    if time.time() > expiry:
        del _cache[key]
        return None
    return value


def _cache_set(key: str, value: dict | list) -> None:
    """Store value in cache with TTL expiry."""
    _cache[key] = (time.time() + CACHE_TTL_SECONDS, value)


# ─── Error Handling ────────────────────────────────────────────────────────

class GitHubAPIError(Exception):
    """Raised when a GitHub API call cannot be retried or recovered."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# ─── Centralized HTTP Helper ───────────────────────────────────────────────

def _github_get(
    path: str,
    params: dict | None = None,
    max_retries: int = 3,
) -> dict | list:
    """Centralized GET helper for the GitHub API.

    Handles:
    - In-memory caching (CACHE_TTL_SECONDS)
    - Network errors with retry + exponential backoff
    - Transient HTTP errors (502/503/504) with retry
    - Rate limit detection with clear error message
    - Standard error codes (401/404) with raised exceptions

    Args:
        path: API path beginning with '/', e.g. '/user/repos'
        params: Query parameters dict
        max_retries: How many times to retry transient failures.

    Returns:
        Parsed JSON response (dict or list).

    Raises:
        GitHubAPIError: For unrecoverable errors with a clear message.
    """
    # Cache lookup
    cache_key = _cache_key(path, params)
    cached = _cache_get(cache_key)
    if cached is not None:
        log.info(f"CACHE HIT for {path}")
        return cached

    url = f"{GITHUB_API}{path}"
    backoff = 1.0

    for attempt in range(1, max_retries + 1):
        try:
            log.info(f"GET {path} params={params} (attempt {attempt}/{max_retries})")
            response = httpx.get(url, headers=HEADERS, params=params, timeout=15.0)
        except httpx.RequestError as e:
            log.warning(f"Network error: {e}")
            if attempt == max_retries:
                raise GitHubAPIError(
                    f"Network error after {max_retries} attempts: {e}"
                )
            time.sleep(backoff)
            backoff *= 2
            continue

        # Rate limit (403 with remaining=0)
        if response.status_code == 403:
            remaining = response.headers.get("X-RateLimit-Remaining")
            if remaining == "0":
                reset_ts = response.headers.get("X-RateLimit-Reset", "0")
                try:
                    wait_seconds = max(0, int(reset_ts) - int(time.time()))
                    wait_minutes = wait_seconds // 60
                except ValueError:
                    wait_minutes = "unknown"
                log.error(f"Rate limited. Resets in {wait_minutes} minutes.")
                raise GitHubAPIError(
                    f"GitHub API rate limit exceeded. "
                    f"Resets in approximately {wait_minutes} minutes.",
                    status_code=403,
                )
            raise GitHubAPIError(
                f"GitHub denied the request (403). "
                f"Token may lack required scopes. Response: {response.text[:200]}",
                status_code=403,
            )

        # Permanent errors — don't retry
        if response.status_code == 401:
            raise GitHubAPIError(
                "GitHub auth failed (401). Token may be invalid or expired.",
                status_code=401,
            )
        if response.status_code == 404:
            raise GitHubAPIError(
                f"Resource not found at {path}.",
                status_code=404,
            )

        # Transient server errors — retry
        if response.status_code in {502, 503, 504}:
            log.warning(f"Transient {response.status_code} on {path}")
            if attempt == max_retries:
                raise GitHubAPIError(
                    f"GitHub API unavailable ({response.status_code}) "
                    f"after {max_retries} attempts.",
                    status_code=response.status_code,
                )
            time.sleep(backoff)
            backoff *= 2
            continue

        # Success — cache and return
        if response.status_code == 200:
            data = response.json()
            _cache_set(cache_key, data)
            log.info(f"CACHE MISS, stored {path}")
            return data

        # Unknown status — don't retry
        raise GitHubAPIError(
            f"Unexpected response {response.status_code}: {response.text[:200]}",
            status_code=response.status_code,
        )

    # Defensive — should be unreachable
    raise GitHubAPIError("Exhausted retries with no response.")


# ─── Server ────────────────────────────────────────────────────────────────

mcp = FastMCP("github-companion")


# ─── Helpers ───────────────────────────────────────────────────────────────

def _normalize_repo(repo: str) -> str:
    """Normalize a repo argument to 'owner/name' format.

    Handles:
    - Leading/trailing whitespace and slashes
    - Bare repo names (assumes authenticated user as owner)
    - Validates owner/name structure
    """
    cleaned = repo.strip().strip("/")
    if not cleaned:
        raise ValueError("repo cannot be empty")
    if "/" in cleaned:
        parts = cleaned.split("/")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise ValueError(
                f"repo '{repo}' is not in 'owner/name' format. "
                f"Use e.g. '{GITHUB_USERNAME}/mcp-test-playground'."
            )
        return cleaned
    return f"{GITHUB_USERNAME}/{cleaned}"


# ─── Tools ─────────────────────────────────────────────────────────────────

@mcp.tool()
def list_my_repos(
    sort_by: str = "updated",
    limit: int = 10,
    visibility: str = "all",
) -> str:
    """List repositories owned by the authenticated user.

    Use this when the user asks about "my repos", "my projects", "what I've
    been working on", or wants a quick overview of their GitHub account.

    Args:
        sort_by: How to sort. One of 'updated' (default), 'created', 'pushed', 'full_name'.
        limit: Maximum number of repos to return (1-100). Default 10.
        visibility: Filter by 'all' (default), 'public', or 'private'.

    Returns:
        A formatted summary listing repo name, description, language, stars,
        and last-updated timestamp.
    """
    if sort_by not in {"updated", "created", "pushed", "full_name"}:
        return f"Invalid sort_by '{sort_by}'. Use updated, created, pushed, or full_name."
    if not 1 <= limit <= 100:
        return f"limit must be between 1 and 100, got {limit}."
    if visibility not in {"all", "public", "private"}:
        return f"Invalid visibility '{visibility}'. Use all, public, or private."

    params = {"sort": sort_by, "per_page": limit, "visibility": visibility}
    try:
        repos = _github_get("/user/repos", params=params)
    except GitHubAPIError as e:
        return f"Could not list repos: {e.message}"

    if not repos:
        return f"No repositories found for {GITHUB_USERNAME}."

    lines = [f"**Repositories for {GITHUB_USERNAME}** (sorted by {sort_by}):\n"]
    for r in repos:
        name = r["full_name"]
        desc = r.get("description") or "_no description_"
        lang = r.get("language") or "—"
        stars = r["stargazers_count"]
        updated = r["updated_at"][:10]
        private = " 🔒" if r["private"] else ""
        lines.append(
            f"- **{name}**{private} — {desc}\n"
            f"  - Language: {lang} · ⭐ {stars} · Updated: {updated}"
        )
    return "\n".join(lines)


@mcp.tool()
def list_recent_commits(
    repo: str,
    days: int = 7,
    limit: int = 20,
    author: str | None = None,
) -> str:
    """List recent commits in a repository.

    Use this when the user asks "what did I do this week", "what changed
    recently in <repo>", "show me my commits", or wants a chronological
    activity log.

    Args:
        repo: Repository in 'owner/name' format. Bare name uses the authenticated user.
        days: How many days back to look. Default 7. Range 1-365.
        limit: Max commits to return (1-100). Default 20.
        author: Optional GitHub username to filter commits by author.

    Returns:
        Formatted list of commits with SHA, author, date, and message.
    """
    if not 1 <= days <= 365:
        return f"days must be between 1 and 365, got {days}."
    if not 1 <= limit <= 100:
        return f"limit must be between 1 and 100, got {limit}."

    try:
        repo = _normalize_repo(repo)
    except ValueError as e:
        return f"Invalid repo argument: {e}"

    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    params = {"since": since, "per_page": limit}
    if author:
        params["author"] = author

    try:
        commits = _github_get(f"/repos/{repo}/commits", params=params)
    except GitHubAPIError as e:
        return f"Could not list commits for {repo}: {e.message}"

    if not commits:
        return f"No commits in {repo} in the last {days} days."

    lines = [f"**Last {len(commits)} commits in {repo}** (past {days} days):\n"]
    for c in commits:
        sha = c["sha"][:7]
        author_name = c["commit"]["author"]["name"]
        date = c["commit"]["author"]["date"][:10]
        message = c["commit"]["message"].split("\n")[0]
        lines.append(f"- `{sha}` ({date}) **{author_name}**: {message}")
    return "\n".join(lines)


@mcp.tool()
def list_issues(
    repo: str,
    state: str = "open",
    label: str | None = None,
    limit: int = 20,
) -> str:
    """List issues in a repository, with optional state and label filters.

    Use this when the user asks "what bugs are in <repo>", "show me open
    issues", "what's on the backlog", or wants issues filtered by label.

    Args:
        repo: Repository in 'owner/name' format. Bare name uses the authenticated user.
        state: One of 'open' (default), 'closed', or 'all'.
        label: Optional label name to filter by (e.g., 'bug', 'enhancement').
        limit: Max issues to return (1-100). Default 20.

    Returns:
        Formatted list of issues with number, title, author, and labels.
    """
    if state not in {"open", "closed", "all"}:
        return f"Invalid state '{state}'. Use open, closed, or all."
    if not 1 <= limit <= 100:
        return f"limit must be between 1 and 100, got {limit}."

    try:
        repo = _normalize_repo(repo)
    except ValueError as e:
        return f"Invalid repo argument: {e}"

    params = {"state": state, "per_page": limit}
    if label:
        params["labels"] = label

    try:
        items = _github_get(f"/repos/{repo}/issues", params=params)
    except GitHubAPIError as e:
        return f"Could not list issues for {repo}: {e.message}"

    # GitHub's /issues endpoint returns both issues and PRs; filter out PRs
    issues = [item for item in items if "pull_request" not in item]
    if not issues:
        return f"No {state} issues found in {repo}" + (
            f" with label '{label}'." if label else "."
        )

    label_str = f" with label '{label}'" if label else ""
    lines = [
        f"**{state.title()} issues in {repo}{label_str}** ({len(issues)} shown):\n"
    ]
    for i in issues:
        number = i["number"]
        title = i["title"]
        author = i["user"]["login"]
        labels = ", ".join(l["name"] for l in i["labels"]) or "no labels"
        lines.append(
            f"- **#{number}** {title}\n  - by `{author}` · labels: {labels}"
        )
    return "\n".join(lines)


@mcp.tool()
def read_issue(repo: str, issue_number: int) -> str:
    """Read a single issue including its body and recent comments.

    Use this when the user asks to "read issue #42", "what does issue 17 say",
    or wants the full content (not just title) of a specific issue.

    Args:
        repo: Repository in 'owner/name' format. Bare name uses the authenticated user.
        issue_number: The issue number (the #N you see on GitHub).

    Returns:
        Full issue title, author, state, body, and up to 5 most recent comments.
    """
    if issue_number < 1:
        return f"issue_number must be positive, got {issue_number}."

    try:
        repo = _normalize_repo(repo)
    except ValueError as e:
        return f"Invalid repo argument: {e}"

    try:
        issue = _github_get(f"/repos/{repo}/issues/{issue_number}")
    except GitHubAPIError as e:
        return f"Could not read issue: {e.message}"

    # Comments are non-fatal — log but continue if they fail
    try:
        comments = _github_get(
            f"/repos/{repo}/issues/{issue_number}/comments",
            params={"per_page": 5},
        )
    except GitHubAPIError as e:
        log.warning(f"Could not load comments for #{issue_number}: {e.message}")
        comments = []

    body = issue.get("body") or "_no body_"
    if len(body) > 2000:
        body = body[:2000] + "\n\n…[truncated]…"

    lines = [
        f"# Issue #{issue['number']}: {issue['title']}",
        f"**State:** {issue['state']} · **Author:** {issue['user']['login']} · "
        f"**Opened:** {issue['created_at'][:10]}",
        "",
        "## Body",
        body,
    ]
    if comments:
        lines.append(f"\n## Comments ({len(comments)})")
        for c in comments:
            author = c["user"]["login"]
            date = c["created_at"][:10]
            comment_body = c["body"][:500]
            lines.append(f"\n**{author}** ({date}):\n{comment_body}")
    return "\n".join(lines)


@mcp.tool()
def read_pull_request(repo: str, pr_number: int) -> dict:
    """Read a pull request's metadata and file-change summary.

    Use this when the user asks to "summarize PR #42", "what changed in
    pull request 17", or wants to understand the scope of a PR
    (files touched, lines added/removed).

    Args:
        repo: Repository in 'owner/name' format. Bare name uses the authenticated user.
        pr_number: The pull request number.

    Returns:
        A structured dict with title, author, state, stats (additions/deletions/files),
        description, and a list of changed files.
    """
    if pr_number < 1:
        return {"error": f"pr_number must be positive, got {pr_number}."}

    try:
        repo = _normalize_repo(repo)
    except ValueError as e:
        return {"error": f"Invalid repo argument: {e}"}

    try:
        pr = _github_get(f"/repos/{repo}/pulls/{pr_number}")
    except GitHubAPIError as e:
        return {"error": e.message}

    # File diff is non-fatal — log but continue if it fails
    try:
        files_data = _github_get(
            f"/repos/{repo}/pulls/{pr_number}/files",
            params={"per_page": 50},
        )
    except GitHubAPIError as e:
        log.warning(f"Could not load PR files: {e.message}")
        files_data = []

    files = [
        {
            "filename": f["filename"],
            "status": f["status"],
            "additions": f["additions"],
            "deletions": f["deletions"],
        }
        for f in files_data
    ]

    description = pr.get("body") or ""
    if len(description) > 1500:
        description = description[:1500] + "…[truncated]"

    return {
        "repo": repo,
        "number": pr["number"],
        "title": pr["title"],
        "author": pr["user"]["login"],
        "state": pr["state"],
        "merged": pr.get("merged", False),
        "created_at": pr["created_at"][:10],
        "stats": {
            "additions": pr.get("additions", 0),
            "deletions": pr.get("deletions", 0),
            "changed_files": pr.get("changed_files", 0),
        },
        "description": description,
        "files": files,
    }


@mcp.tool()
def health_check() -> dict:
    """Check server health: GitHub connectivity, rate-limit status, and cache stats.

    Use this when the user asks "is the server working", "am I rate limited",
    "why are tools slow", or when troubleshooting issues with other tools.

    Returns:
        A dict with connectivity status, current rate-limit usage, and cache size.
    """
    result = {
        "server": "github-companion",
        "authenticated_user": GITHUB_USERNAME,
        "cache": {
            "entries": len(_cache),
            "ttl_seconds": CACHE_TTL_SECONDS,
        },
    }

    # /rate_limit endpoint doesn't count against the rate limit itself
    try:
        response = httpx.get(
            f"{GITHUB_API}/rate_limit",
            headers=HEADERS,
            timeout=5.0,
        )
        if response.status_code == 200:
            data = response.json()
            core = data["resources"]["core"]
            result["github"] = {
                "status": "ok",
                "rate_limit": {
                    "limit": core["limit"],
                    "remaining": core["remaining"],
                    "resets_in_minutes": max(
                        0, (core["reset"] - int(time.time())) // 60
                    ),
                },
            }
        else:
            result["github"] = {
                "status": "error",
                "code": response.status_code,
            }
    except httpx.RequestError as e:
        result["github"] = {
            "status": "unreachable",
            "error": str(e),
        }

    return result


@mcp.tool()
def clear_cache() -> str:
    """Clear the server's in-memory cache, forcing fresh API calls.

    Use this when the user says "refresh", "get fresh data", "ignore cache",
    or has made recent changes on GitHub that the server isn't reflecting yet.

    Returns:
        Confirmation message with the number of entries cleared.
    """
    count = len(_cache)
    _cache.clear()
    log.info(f"Cache cleared ({count} entries)")
    return f"Cache cleared ({count} entries removed)."


# ─── Entry Point ─
if __name__ == "__main__":
    log.info("github-companion MCP server starting")
    mcp.run()