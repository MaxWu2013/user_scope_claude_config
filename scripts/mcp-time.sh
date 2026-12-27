#!/usr/bin/env bash
# Start the time MCP server. uvx is found via PATH; ~/.local/bin (uv's default
# install dir on macOS and Linux) is added in case the launcher's PATH is minimal.
export PATH="$HOME/.local/bin:$PATH"
exec uvx mcp-server-time --local-timezone Asia/Singapore
