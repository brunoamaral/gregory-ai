# MCP telemetry fixes

> This is a historical implementation note. For current behaviour, see [Telemetry and intent logs on disk](../07-mcp-server.md#telemetry-and-intent-logs-on-disk) and [Unknown parameters](../07-mcp-server.md#unknown-parameters).

**Context**: A review of the production MCP logs from August to December 2026 found three defects in the server itself.

---

## What changed

- **Request URLs no longer reach the logs.** `httpx2` logged each upstream URL at INFO, so search text, author names, ORCIDs and DOIs were written to `telemetry.log` and `docker logs`, against the documented design. That logger, `httpcore2` and `mcp.server.streamable_http` are now held at WARNING. The last one wrote a line per healthcheck, 84% of the file by size.
- **Neither do tool error texts.** The MCP SDK logged a failed tool's whole error at INFO, and some errors quote the call, such as a DOI that wasn't found. `mcp.server.mcpserver.server` is held at WARNING too, and so is `sse_starlette.sse`, which logs response bodies at DEBUG. Crashes are still logged.
- **Telemetry no longer delays searches.** The query analysis fetched all of `/categories/` before the tool ran. 162 of 408 free-text calls took more than 10 seconds. It now uses the copy already in the cache and refreshes it in the background.
- **Unknown tool parameters are refused.** They were dropped, so `search_articles(query=...)` returned all 57,829 articles as a success. The error lists the tool's real parameters.

## Reading the logs across this change

- `duration_ms`, `upstream_ms` and `upstream_calls` on free-text searches drop, because they no longer include the category fetch. `cache` is no longer set on a tool that doesn't use the cache itself.
- `matched_category_slugs` and `unmatched_term_count` are missing on the first searches after a restart.
- Calls with a wrong parameter name are now `outcome: error`, `error_kind: tool_error`.

## What did not change

- Lines written before this change stay in the log files until they are removed or rotated out.
- `list_categories` without a `search` still reads every page on a cold cache.
- The 90-day deletion of `intent.log` was added separately: see [Intent lines are deleted after 90 days](../07-mcp-server.md#intent-lines-are-deleted-after-90-days).
