# GitHub Companion — MCP Server

An MCP (Model Context Protocol) server that lets Claude — or any MCP-compatible client — introspect a GitHub account through natural language. Ask Claude about your repos, recent commits, open issues, and pull requests; it calls this server's tools to fetch live data from the GitHub API.

Built as a learning project to master MCP with real production patterns: authentication, exponential-backoff retries, rate-limit detection, in-memory caching, structured logging, and structured returns.

## Features

| Tool | What it does |
|---|---|
| `list_my_repos` | List repositories owned by the authenticated user, sortable and filterable |
| `list_recent_commits` | Chronological commits in a repo, with day-window and author filters |
| `list_issues` | Open, closed, or all issues, optionally filtered by label |
| `read_issue` | Full issue body plus up to 5 recent comments |
| `read_pull_request` | PR metadata plus file-level diff stats (structured return) |
| `health_check` | Server status, GitHub auth state, rate-limit usage, cache stats |
| `clear_cache` | Manually invalidate cached responses for fresh data |

## Quick Demo

In Claude Desktop, after connecting the server:

> **You:** What are my 5 most recently updated repos?
>
> **Claude:** *[calls `list_my_repos`]* Here are your most recently updated repositories...

> **You:** Summarize PR #5 in my mcp-test-playground repo — what changed?
>
> **Claude:** *[calls `read_pull_request`]* This PR adds an installation section to README.md (+5 lines, 0 deletions across 1 file)...

> **You:** Is the server healthy?
>
> **Claude:** *[calls `health_check`]* The server is connected to GitHub as `your-username` with 4,847 of 5,000 API calls remaining this hour. Cache has 3 entries.

## Setup

### Prerequisites

- **Python 3.10 or later** (uses modern type-hint syntax like `str | None`)
- **A GitHub Personal Access Token** with `repo` and `read:user` scopes
  Generate one at https://github.com/settings/tokens (classic token)

### Install

```bash
# Clone or copy this folder, then:
python -m venv .venv

# Windows:
.\.venv\Scripts\Activate.ps1
# macOS/Linux:
# source .venv/bin/activate

pip install "mcp[cli]" httpx
```

### Configure

Copy the example environment file and fill in your credentials:

```bash
# Windows:
copy .env.example .env
# macOS/Linux:
# cp .env.example .env
```

Edit `.env`:

```
GITHUB_TOKEN=ghp_yourTokenHere
GITHUB_USERNAME=your-github-username
```

> **Security note:** `.env` is gitignored. Never commit it. If you accidentally do, rotate the token immediately at https://github.com/settings/tokens.

### Verify Standalone

Run the smoke test script to confirm GitHub connectivity and basic correctness:

```bash
python test_server.py
```

You should see all tests pass. If any fail, the error messages indicate which tool or which credential is the problem.

### Verify in the MCP Inspector

Test the server with a browser-based UI before connecting to Claude:

```bash
mcp dev server.py
```

Open the URL it prints (includes a session token), click **Tools**, and run each tool with sample inputs.

### Connect to Claude Desktop

Edit Claude Desktop's config file:

- **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`
- **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`

Add an entry under `mcpServers`:

```json
{
  "mcpServers": {
    "github-companion": {
      "command": "C:\\full\\path\\to\\github-companion\\.venv\\Scripts\\python.exe",
      "args": ["C:\\full\\path\\to\\github-companion\\server.py"]
    }
  }
}
```

Replace the paths with your actual absolute paths. On Windows, use double backslashes (`\\`) in JSON strings.

**Fully quit Claude Desktop** (system tray → right-click → Quit, not just close the window) and reopen. The server should appear in the Connectors menu (click `+` in the chat input).

## Usage Examples

Once connected, try these natural-language prompts:

- "What are my 5 most recently updated repos?"
- "What did I commit to mcp-test-playground in the last week?"
- "Show me only the bug-labeled issues in my mmm-pipeline repo."
- "Read issue #1 in mcp-test-playground and explain what it's about."
- "Summarize PR #5 — which file had the most changes?"
- "Is the GitHub server healthy? How much rate limit do I have left?"
- "Clear the cache and show me my repos with fresh data."

## Architecture

The server follows a layered design that keeps tool code thin:

```
┌──────────────────────────────────────────────────────┐
│  Tool layer (7 @mcp.tool() functions)                │
│  Validates inputs, calls helper, formats output      │
└────────────────────┬─────────────────────────────────┘
                     │
                     ▼
┌──────────────────────────────────────────────────────┐
│  _github_get() — Centralized HTTP helper             │
│  • In-memory TTL cache                               │
│  • Exponential-backoff retries (1s → 2s → 4s)        │
│  • Rate-limit detection via X-RateLimit-* headers    │
│  • Status-code-specific GitHubAPIError raising       │
│  • Structured logging to stderr                      │
└────────────────────┬─────────────────────────────────┘
                     │
                     ▼
              GitHub REST API v3
```

### Key Design Choices

- **Centralized HTTP helper.** Every tool calls `_github_get()` instead of `httpx.get()` directly. This means all tools inherit caching, retries, and rate-limit handling for free.
- **Custom exception type.** `GitHubAPIError` carries a status code, so tools can render specific user-facing messages without parsing string errors.
- **Logging to stderr, not stdout.** MCP servers communicate via JSON-RPC on stdout — any stray `print()` would corrupt the protocol. All diagnostic output goes to stderr, which Claude Desktop captures into `%APPDATA%\Claude\logs\mcp-server-github-companion.log` (Windows) or the equivalent on macOS.
- **Mostly string returns, one structured return.** Most tools return formatted Markdown strings for direct display. `read_pull_request` returns a structured `dict` so Claude can analyze fields like `stats.additions` and `files[].filename` without re-parsing.
- **Fail-fast on missing config.** If `GITHUB_TOKEN` or `GITHUB_USERNAME` is missing at startup, the server raises immediately rather than silently failing on every tool call.
- **In-memory cache with TTL.** Default 120-second TTL balances freshness against rate-limit savings. Cache is per-process; restarting the server clears it. For multi-process deployment, swap in Redis or `diskcache`.

## Retry Behavior

Transient failures retry automatically with exponential backoff:

| Failure type | Action |
|---|---|
| Network error (timeout, DNS, connection refused) | Retry up to 3 times, 1s → 2s → 4s backoff |
| HTTP 502, 503, 504 | Retry up to 3 times with backoff |
| HTTP 401 (bad token) | Fail immediately with auth-specific message |
| HTTP 403 + `X-RateLimit-Remaining: 0` | Fail immediately, report wait time |
| HTTP 403 (other) | Fail immediately, suggest token scope check |
| HTTP 404 | Fail immediately, report missing resource |

## Project Structure

```
github-companion/
├── server.py            # The MCP server (all tools and helpers)
├── test_server.py       # Smoke tests — run after every change
├── .env                 # Your secrets (gitignored, never committed)
├── .env.example         # Template for new users
├── .gitignore
└── README.md            # This file
```

## Troubleshooting

**Server doesn't appear in Claude Desktop's connector menu.**
Make sure you fully quit Claude Desktop (system tray → Quit, not just close the window). Reopen from the Start menu. Check `%APPDATA%\Claude\logs\mcp-server-github-companion.log` for startup errors.

**Tools return "GitHub auth failed (401)".**
Your token is invalid, expired, or missing required scopes. Regenerate at https://github.com/settings/tokens with `repo` and `read:user` scopes. Update `.env` and restart Claude Desktop.

**Tools return "Resource not found (404)" for repos you own.**
Confirm `GITHUB_USERNAME` in `.env` exactly matches your GitHub handle (case-sensitive). For private repos, confirm your token includes the `repo` scope, not just `public_repo`.

**"Rate limit exceeded" errors.**
You've used your 5,000 authenticated requests in the past hour. The error message tells you how many minutes until reset. The cache (`CACHE_TTL_SECONDS`) reduces how often you hit this — consider increasing the TTL if you hit limits regularly.

**Cached data is stale after a GitHub update.**
Ask Claude to "clear the cache" — it will call `clear_cache` and the next query will fetch fresh data.

## Known Limitations

- **Read-only.** No tools modify GitHub state (no creating issues, commenting, merging PRs). This is intentional — write operations carry higher risk and need careful approval-flow design.
- **Single-user auth.** Uses a personal access token, not OAuth. Not suitable for multi-tenant deployment as-is.
- **In-memory cache only.** Doesn't survive restarts. For shared or persistent caching, swap in Redis or `diskcache`.
- **Synchronous HTTP.** Tools that make multiple API calls (`read_issue`, `read_pull_request`) call them sequentially. Could be parallelized with `httpx.AsyncClient` and `async def` tools.

## Possible Extensions

- **Async tools** to parallelize multi-call workflows
- **MCP Resources** to expose repos and issues as readable resources (in addition to tools)
- **HTTP+SSE transport** to serve over the network instead of stdio
- **Write tools** with explicit confirmation prompts (create issue, comment, label, close)
- **Webhook integration** for push notifications into chat sessions

## License

Personal learning project. Use freely.

## Acknowledgments

Built using the official [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) and the [GitHub REST API](https://docs.github.com/en/rest).