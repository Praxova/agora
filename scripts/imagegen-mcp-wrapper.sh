#!/usr/bin/env bash
# Wrapper for imagegen-mcp-d3 that filters non-JSONRPC stdout to stderr.
#
# Problem: imagegen-mcp-d3 writes human-readable log lines like
#   [DALL-E 3] Generated image...
#   [DALL-E 3] ✅ Image saved...
# to stdout, which breaks MCP stdio transport (expects only valid JSONRPC).
#
# Solution: Pipe stdout through a filter that only passes JSON lines
# (starting with '{') to stdout. Everything else redirects to stderr.
# The subprocess's stderr passes through normally.
# Stdin flows to npx as the first command in the pipeline.

npx imagegen-mcp-d3 "$@" | while IFS= read -r line; do
    if [[ "$line" == \{* ]]; then
        echo "$line"
    else
        echo "$line" >&2
    fi
done
