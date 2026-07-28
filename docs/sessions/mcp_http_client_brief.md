# MCP HTTP Client — url-shaped servers + streamable-HTTP transport

**Repo:** agora, branch `main`. **Touches:** `core/models.py`,
`core/database.py` (one migration), `mcp/manager.py` (transport
branch), `core/mcp_registry.py` (url passthrough), `ui/main_window.py`
(add-server dialog), `ui_context/server.py` (registry seeding), tests,
README. **Does NOT touch:** the ui_context contract, the four verbs,
any panel, Kerux.

## Context (the ruling)

`MCPManager` is stdio-only: `_connect_server` (manager.py:299) builds
`StdioServerParameters` → `stdio_client` → `ClientSession`, full stop.
The UI context server speaks streamable-HTTP on 127.0.0.1:8005, so
Agora's own agents cannot reach it — they can see the GUI only through
the voice shim's in-band push. This was ruled deferred as F1 during
the UI Context v0 brief, on the operator's judgment that "stdio was
convenience, not a design decision." The trigger has now fired: the
Agora EM asked for `ui_*` tools and could not have them.

Grounded facts the session should not re-derive:

- The installed SDK HAS the transports: `mcp.client.streamable_http`
  exports `streamablehttp_client`, `mcp.client.sse` exports
  `sse_client`.
- **`streamablehttp_client` yields a THREE-tuple** — `(read, write,
  get_session_id)` — where `stdio_client` yields two. This is the
  single most likely place to break the connect path.
- `MCPServerConfig` and `MCPRegistryEntry` (models.py:78, :87) already
  carry `transport: str = "stdio"` with an unused `"sse"` value
  documented. Neither has a `url` field. The `mcp_registry` table
  (database.py:126) has no `url` column and `command TEXT NOT NULL`.
- The background thread is load-bearing and ALREADY CORRECT for this:
  `_dispatch` (manager.py:~150) routes every coroutine onto a
  `SelectorEventLoop` running under `DefaultEventLoopPolicy` in its
  own thread. The MCP HTTP clients use `httpx.AsyncClient` internally,
  and httpx-under-QtAsyncio is a CONFIRMED incompatibility on this
  box — so HTTP connections MUST go through that same thread. Verify
  the loop is started for url-shaped servers too: today it may be
  started only when a stdio server is present.

Transport vocabulary ruling: `"stdio"` (unchanged default),
`"http"` (streamable-HTTP, the modern transport, what agora-ui
speaks), `"sse"` (legacy, wired for completeness). Do not invent
`"streamable-http"` — keep the token short since it appears in YAML.

## Unit 1 — models + schema

- `MCPServerConfig` and `MCPRegistryEntry`: add `url: str | None =
  None`; relax `command: str = ""` (HTTP servers have no command).
- Validation (pydantic validator on both): `transport` must be one of
  the three tokens; `stdio` requires non-empty `command` and rejects
  `url`; `http`/`sse` require non-empty `url` and reject `command`.
  Error messages should name the offending server so a bad YAML is
  diagnosable without a stack trace.
- Migration in the house style — the DDL list is
  `CREATE TABLE IF NOT EXISTS` only, so add an idempotent
  `ALTER TABLE mcp_registry ADD COLUMN IF NOT EXISTS url TEXT` and
  `ALTER TABLE mcp_registry ALTER COLUMN command DROP NOT NULL`
  (or default `''` — implementer's call, but existing rows must
  survive untouched). Check whether database.py has a migrations list
  separate from SCHEMA_SQL and use it if so.
- Note the house norm: `args`/`env` are stored JSON-as-TEXT in this
  table. `url` is a plain TEXT column; no JSON involved.

## Unit 2 — the transport branch (`mcp/manager.py`)

Refactor `_connect_server` so the transport-specific part yields a
`(read_stream, write_stream)` pair and everything after it — the
`ClientSession`, `initialize()`, `list_tools()`, the `MCPConnection`
return — stays SHARED. Do not fork the whole method.

```python
if config.transport == "stdio":
    read, write = await self._exit_stack.enter_async_context(
        stdio_client(params)
    )
elif config.transport == "http":
    # NOTE: three-tuple, unlike stdio
    read, write, _get_session_id = (
        await self._exit_stack.enter_async_context(
            streamablehttp_client(url)
        )
    )
elif config.transport == "sse":
    read, write = await self._exit_stack.enter_async_context(
        sse_client(url)
    )
```

- Keep both clients inside `self._exit_stack` exactly as stdio is —
  that is what makes `stop()` unwind cleanly.
- Imports stay lazy/local if that is the file's habit; otherwise
  top-level with the existing mcp imports.
- Expand `${VAR}` in `url` from `os.environ`, reusing the same regex
  the env-merge block uses (manager.py:~310). This lets a registry
  entry read `http://127.0.0.1:${AGORA_UI_MCP_PORT}/mcp` and follow
  the operator's port setting.
- Connect-time logging: log the resolved URL at INFO on success and
  the failure reason at WARNING. An HTTP server that is simply not
  running (GUI closed) is the COMMON case, not an error — it must not
  block the agent's other servers from starting, exactly as a failed
  stdio server does not today. Verify that path still holds.
- The env-merge block is stdio-only (it builds a subprocess
  environment). Guard it so url-shaped configs skip it rather than
  building a pointless dict.

## Unit 3 — registry + config surfaces

- `MCPRegistry.to_server_config` (mcp_registry.py:95): pass `url` and
  `transport` through. Add an optional `url_override` alongside the
  existing arg/env overrides so a per-agent port differs from the
  registry default.
- Registry CRUD (add/update/get/list) round-trips `url`.
- `registry.test_server(entry)` must work for url-shaped entries —
  it presumably spawns a stdio process today. Route it through the
  same transport branch (extract a shared connect helper if that is
  the cleaner cut) so the MCP Registry panel's test button is
  meaningful for HTTP entries. If that proves invasive, degrade
  gracefully: skip the smoke test for HTTP with a clear "not
  supported for http transport yet" result rather than a false FAIL.
- GUI add-server dialog (`ui/main_window.py:1247`) and the workspace
  panel path (`ui/widgets/workspace_panel.py:867`): add a transport
  selector; show command/args/env for stdio and a url field for
  http/sse, hiding the irrelevant fields. Same for whatever CLI
  surface adds servers, if one exists — mirror it.
- `hybrid/bridge.py:138` does `MCPServerConfig(**s)` straight from
  YAML, so url-shaped entries work there for free once the model
  carries the field. Verify, don't assume.

## Unit 4 — seed `agora-ui` in the registry

Mirror the `ensure_registered` + `--register` pattern that
`mindmap/mcp_server.py` established (commit fb803b2), but for the
GUI-hosted server. It has no `main()` of its own, so put the helper
in `ui_context/server.py` and expose it via
`python -m agora.ui_context.server --register`.

Entry: `registry_id="agora-ui"`, name "Agora UI Context",
`transport="http"`, `command=""`, `args=[]`, `env={}`,
`url="http://127.0.0.1:${AGORA_UI_MCP_PORT}/mcp"` — the `${VAR}`
form deliberately, so Unit 2's expansion resolves it and a
non-default port needs no re-registration. Description should say
plainly that the GUI must be running for this server to answer.

README: a short "attaching the UI context server to an agent"
section — register, assign from the MCP Registry panel, restart the
agent, and the caveat that the tools vanish when the GUI is closed
(the agent simply starts without them; it does not crash).

## Tests

- Model validation: each transport's required/forbidden field
  combinations, error text names the server.
- Migration: applying twice is a no-op; a pre-existing stdio row
  survives with `url IS NULL`.
- `to_server_config`: url passthrough + `url_override`.
- Manager: transport dispatch with the SDK clients patched — assert
  `streamablehttp_client` is called with the expanded URL and that
  the three-tuple is unpacked correctly (this is the regression test
  that matters); assert stdio behavior is byte-identical to today;
  assert a failing HTTP connect logs and continues rather than
  aborting the agent's remaining servers.
- `${VAR}` expansion in url: set/unset env, assert resolution and
  that an unresolved `${VAR}` fails loudly at connect rather than
  dialing a literal URL.
- Registry seeding: `ensure_registered` idempotent add-then-update.
- Full suite green before and after; the known pre-existing failures
  (12 + 3 errors at last baseline) are not this session's problem.

## Acceptance (the marker moment)

1. GUI up with `AGORA_ENABLE_UI_MCP=1`; **open the PM, Mission
   Control, and Mind Map panels at least once** — providers register
   at widget construction and construction is lazy, so an unopened
   panel is legitimately absent from the manifest.
   `curl -s http://127.0.0.1:8005/context/manifest` should list all
   three before proceeding.
2. `python -m agora.ui_context.server --register`, then assign
   `agora-ui` to the Agora EM from the MCP Registry panel.
3. Restart the EM. Its startup log should list the `ui_*` tools.
4. Ask the EM, in chat: "what panels can you see, and what's on the
   Mission Control screen right now?" Expect a real answer from
   `ui_list_panels` + `ui_read_panel mission_control`.
5. Then: "reveal task AGORA-003 on the PM board." Watch the Gantt
   move. An Agora agent steering the operator's screen is the thing
   this whole track was for.
6. Close the GUI, restart the EM: it starts cleanly, minus the
   `ui_*` tools, and says so if asked.

## Scope out (relitigation guards)

- No auth, no headers, no OAuth. Loopback and trusted-LAN URLs only,
  by operator discipline rather than enforcement.
- No remote-host servers in acceptance (the dev-ops-host MCP idea is
  a later, separate effort that this unlocks).
- No reconnect/retry logic, no health polling. A server that is down
  at agent start is simply absent for that agent's lifetime; restart
  the agent to pick it up. Reconnect is a real want, but it is its
  own ruling.
- No changes to the ui_context contract or the four verbs. If
  something pinches, STOP and surface it.
- **Known adjacent bug, NOT in scope:** `get_all_tools`
  (manager.py:~345) deduplicates tool names last-writer-wins across
  servers, so two servers exposing the same tool name silently route
  to one of them — this is why `search_files` misbehaved for the EM
  against the M365 server. Do not fix it here; note it in the
  handoff so it can get its own brief.

## Session start checklist

1. `git status` clean on `main`; suite baseline recorded. NOTE:
   several `docs/sessions/*.md` briefs and `uv.lock` may be
   untracked — commit them first, separately, so this session's
   diff is clean.
2. Read this brief top to bottom. Read before editing:
   `mcp/manager.py` in full (especially `_ensure_bg_loop`,
   `_dispatch`, `_connect_server`, `start`, `stop`),
   `core/mcp_registry.py`, `models.py:78-101`, the `mcp_registry`
   DDL at `database.py:126`, and `mindmap/mcp_server.py`'s
   `ensure_registered`/`--register` pair as the pattern to mirror.
3. Units in order 1→4; commit per unit with `mcp-http:` prefix.

**Effort:** ~1 session. Care points: the three-tuple unpack, keeping
both transports inside `_exit_stack`, ensuring the background
SelectorEventLoop thread is used for HTTP (httpx under QtAsyncio is
a confirmed landmine), and a down server degrading quietly instead
of taking the agent's other tools with it.
