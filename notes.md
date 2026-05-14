# MCP (Model Context Protocol) — Quick Notes

- **Open standard for connecting AI models to external systems**: MCP is a protocol developed by Anthropic that defines a standardized way for LLM applications (clients) to connect to data sources, tools, and services (servers), eliminating the need for custom integrations per model-tool pairing.

- **Client-server architecture with three primitives**: MCP servers expose three types of capabilities — *tools* (executable functions the model can call), *resources* (readable data/context like files or DB records), and *prompts* (reusable templated workflows) — which clients like Claude Desktop, IDEs, or custom agents can discover and use over JSON-RPC (typically stdio or HTTP).

- **Decouples models from integrations**: Instead of every AI app re-implementing connectors for GitHub, Postgres, Slack, filesystems, etc., developers build one MCP server per tool and any MCP-compatible client can use it — making AI integrations composable, reusable, and ecosystem-friendly.
