# Project: PySide6 QtAsyncio Network I/O Implementation
## Seed Prompt for Agora Agent Team

**Project ID:** `qtasyncio-network-io`
**Date:** 2026-04-07
**Origin:** Discovered while building Agora's local task daemon (PG LISTEN requires `create_connection()`)
**Goal:** Implement the missing network I/O primitives in PySide6's QtAsyncio event loop, enabling asyncpg, aiohttp, httpx, and all async networking libraries to work natively under Qt's event loop without background thread workarounds.
**Upstream target:** Contribute as a PR to the PySide6 project (Qt for Python)

---

## 1. Problem Statement

PySide6 provides `QtAsyncio` — a module that replaces Python's default asyncio event loop with one driven by Qt's event system (`QAsyncioEventLoop`). This allows Qt GUI applications to use `async/await` natively.

However, the implementation is **incomplete**. There are **29 methods** that raise `NotImplementedError`, covering all network I/O, file descriptor watching, DNS resolution, pipe handling, and Unix signals. This means any async library that opens a TCP connection (asyncpg, aiohttp, httpx, websockets, etc.) **fails immediately** under QtAsyncio.

The current workaround (used by Agora, and likely by every other QtAsyncio user) is to spin up a background thread running a standard `SelectorEventLoop` and dispatch all network operations to it. This works but adds complexity, threading bugs, and defeats the purpose of having an integrated event loop.

## 2. Why This Matters

- **Every PySide6 async application** hits this wall when using a database, HTTP client, or WebSocket
- asyncpg (PostgreSQL), aiohttp, httpx, websockets, aiomqtt — none work under QtAsyncio
- The Qt team marked these as "not implemented yet" (their words in the source)
- A clean implementation would benefit the entire Python/Qt ecosystem
- Estimated impact: thousands of developers (PySide6 has ~2M monthly PyPI downloads)

## 3. Architecture Analysis

### What QtAsyncio Already Implements (working)

| Category | Methods | Notes |
|----------|---------|-------|
| Scheduling | `call_soon`, `call_later`, `call_at` | Via `QTimer` |
| Futures/Tasks | `create_future`, `create_task` | Custom `QAsyncioTask` |
| Thread pool | `run_in_executor` | Uses `concurrent.futures.ThreadPoolExecutor` |
| Subprocess | `subprocess_exec`, `subprocess_shell` | Via `QProcess` |
| Lifecycle | `run_forever`, `stop`, `close`, `is_running`, `is_closed` | Via `QEventLoop` |
| Task factory | `set_task_factory`, `get_task_factory` | Standard |
| Time | `time` | Via `QDeadlineTimer` |

### What Is NOT Implemented (29 methods raising NotImplementedError)

| Category | Methods | Count |
|----------|---------|-------|
| **FD watching** | `add_reader`, `remove_reader`, `add_writer`, `remove_writer` | 4 |
| **TCP client** | `create_connection` | 1 |
| **TCP server** | `create_server`, `connect_accepted_socket` | 2 |
| **Unix sockets** | `create_unix_connection`, `create_unix_server` | 2 |
| **UDP** | `create_datagram_endpoint` | 1 |
| **Raw socket ops** | `sock_recv`, `sock_recv_into`, `sock_recvfrom`, `sock_recvfrom_into`, `sock_sendall`, `sock_sendto`, `sock_connect`, `sock_accept`, `sock_sendfile` | 9 |
| **DNS** | `getaddrinfo`, `getnameinfo` | 2 |
| **Pipes** | `connect_read_pipe`, `connect_write_pipe` | 2 |
| **TLS** | `start_tls` | 1 |
| **File transfer** | `sendfile` | 1 |
| **Signals** | `add_signal_handler`, `remove_signal_handler` | 2 |
| **Misc** | `shutdown_default_executor`, `shutdown_asyncgens` | 2 |

### Critical Dependency Chain

You **cannot** implement `create_connection()` in isolation. The dependency chain is:

```
create_connection()
  └─► creates _SelectorSocketTransport
        └─► needs add_reader(fd, callback) to watch the socket for incoming data
        └─► needs add_writer(fd, callback) to watch for write-readiness
              └─► add_reader/add_writer are ALSO NotImplementedError

create_server()
  └─► needs add_reader() to accept incoming connections
  └─► creates transports that need add_reader/add_writer

sock_connect(), sock_recv(), sock_sendall()
  └─► need add_reader/add_writer for non-blocking socket I/O
```

**Therefore: `add_reader`/`add_writer` are the keystone.** Everything else builds on them.

### The Qt Primitive That Solves This

Qt provides `QSocketNotifier` — a class that watches a file descriptor and emits a signal when it's ready for reading, writing, or has an exception. This is the **exact** equivalent of what `SelectorEventLoop` does with `selectors.DefaultSelector`.

```python
# This is conceptually what needs to happen:
from PySide6.QtCore import QSocketNotifier

def add_reader(self, fd, callback, *args):
    notifier = QSocketNotifier(fd, QSocketNotifier.Type.Read)
    notifier.activated.connect(lambda: callback(*args))
    notifier.setEnabled(True)
    self._readers[fd] = notifier  # Track for remove_reader()
```

The real implementation needs handle management (storing notifiers, preventing duplicates, cleanup), but `QSocketNotifier` is the bridge between Qt's event system and asyncio's fd-watching interface.

## 4. Implementation Plan — Phased Approach

### Phase 1: Foundation — File Descriptor Watching (~80 lines)
**Priority: CRITICAL — everything depends on this**

Implement using `QSocketNotifier`:
- `add_reader(fd, callback, *args)` — Create `QSocketNotifier(fd, Read)`, connect its `activated` signal
- `remove_reader(fd)` — Disable and delete the notifier
- `add_writer(fd, callback, *args)` — Create `QSocketNotifier(fd, Write)`, connect its `activated` signal
- `remove_writer(fd)` — Disable and delete the notifier

Internal state needed:
```python
self._readers: dict[int, QSocketNotifier] = {}   # fd → notifier
self._writers: dict[int, QSocketNotifier] = {}   # fd → notifier
```

**Test:** After Phase 1, raw `sock_connect` + `sock_recv` + `sock_sendall` can be implemented trivially since they just need fd watching + non-blocking sockets.

### Phase 2: DNS Resolution (~20 lines)
**Priority: HIGH — needed by `create_connection` for hostname resolution**

- `getaddrinfo(host, port, ...)` — Delegate to `socket.getaddrinfo` via `run_in_executor` (already working)
- `getnameinfo(sockaddr, flags)` — Same pattern

These are simple: the blocking stdlib calls run in the thread pool.

### Phase 3: TCP Client Connection (~150 lines)
**Priority: HIGH — this is what asyncpg, aiohttp, etc. need**

Implement `create_connection()`. The approach:
1. Call `getaddrinfo()` (Phase 2) to resolve the hostname
2. Create a non-blocking `socket.socket`
3. Call `sock_connect()` (uses Phase 1's `add_writer` to detect connection completion)
4. Optionally wrap in SSL via `start_tls()` or `ssl` parameter
5. Create a `_QSocketTransport` wrapping the connected socket
6. Call `protocol_factory()` to get the Protocol
7. Wire them together, return `(transport, protocol)`

**Key decision:** Either write a custom `_QSocketTransport` class, or reuse CPython's `_SelectorSocketTransport` directly (it works with any loop that provides `add_reader`/`add_writer`). The latter is less code but couples to CPython internals.

**Recommended approach:** Reuse CPython's transport classes. After Phase 1, the `QAsyncioEventLoop` has the same fd-watching interface as `SelectorEventLoop`, so CPython's `_SelectorSocketTransport` should work without modification. The `create_connection()` logic can be largely copied from `asyncio.BaseEventLoop.create_connection()`.

### Phase 4: TCP Server (~100 lines)

- `create_server()` — Create listening socket, `add_reader` on it, accept connections
- `connect_accepted_socket()` — Wrap an already-accepted socket

### Phase 5: Remaining Methods (~100 lines)

- `create_unix_connection` / `create_unix_server` — Same as TCP but `AF_UNIX`
- `create_datagram_endpoint` — UDP via `QSocketNotifier` on a `SOCK_DGRAM` socket
- `connect_read_pipe` / `connect_write_pipe` — `QSocketNotifier` on pipe fds
- `sendfile` — Use `os.sendfile` with fd watching
- `start_tls` — Wrap existing transport in SSL
- `add_signal_handler` / `remove_signal_handler` — Use `QSocketNotifier` on `signal.set_wakeup_fd`

## 5. Testing Strategy

### Unit Tests (per phase)

| Phase | Test | What It Proves |
|-------|------|----------------|
| 1 | Add reader on a pipe fd, write to the pipe, verify callback fires | `QSocketNotifier` bridge works |
| 1 | Add/remove reader, verify no callback after removal | Cleanup works |
| 1 | Multiple readers on different fds | No cross-talk |
| 2 | `getaddrinfo("localhost", 5432)` returns results | DNS delegation works |
| 3 | `create_connection` to a local TCP echo server | Full connection lifecycle |
| 3 | `create_connection` with SSL to `https://example.com:443` | TLS works |
| 4 | `create_server` + connect a client + echo data | Server lifecycle |

### Integration Tests (real-world validation)

These are the tests that actually matter — proving that existing async libraries work:

| Test | Library | What It Proves |
|------|---------|----------------|
| `asyncpg.connect()` under QtAsyncio | asyncpg | PostgreSQL works (Agora's use case) |
| `aiohttp.ClientSession.get()` under QtAsyncio | aiohttp | HTTP client works |
| `httpx.AsyncClient.get()` under QtAsyncio | httpx | Alternative HTTP client works |
| MCP subprocess via `create_connection` | mcp | MCP stdio transport works |

### Test Harness

```python
"""Test that verifies create_connection works under QAsyncioEventLoop."""
import asyncio
import sys
from PySide6.QtWidgets import QApplication
from PySide6.QtAsyncio import QAsyncioEventLoop

async def test_asyncpg():
    import asyncpg
    conn = await asyncpg.connect("postgresql://user:pass@localhost:5432/test")
    result = await conn.fetchval("SELECT 1")
    assert result == 1
    await conn.close()
    print("PASS: asyncpg works under QtAsyncio")

app = QApplication(sys.argv)
loop = QAsyncioEventLoop()
asyncio.set_event_loop(loop)
loop.run_until_complete(test_asyncpg())
```

## 6. Source Files to Study

### PySide6 QtAsyncio (the code we're modifying)

Located at: `{venv}/lib/python3.11/site-packages/PySide6/QtAsyncio/`
- `events.py` (739 lines) — `QAsyncioEventLoop` class. All 29 stubs are here.
- `futures.py` — `QAsyncioFuture` wrapping `QFuture`
- `tasks.py` — `QAsyncioTask` wrapping `QFuture`-based tasks
- `__init__.py` — `run()` entry point, `QAsyncioEventLoopPolicy`

### CPython asyncio (reference implementation to port from)

Located at: `Lib/asyncio/` in CPython source (github.com/python/cpython)
- `selector_events.py` — `BaseSelectorEventLoop` — **the primary reference**
  - `add_reader()` / `add_writer()` implementation using `selectors.DefaultSelector`
  - `_SelectorSocketTransport` — the transport class for connected sockets
  - `create_connection()` — full TCP connection logic
  - `create_server()` — full TCP server logic
- `base_events.py` — `BaseEventLoop` — shared logic (DNS, happy eyeballs, etc.)
- `transports.py` — `Transport`, `ReadTransport`, `WriteTransport` base classes
- `protocols.py` — `Protocol`, `BufferedProtocol` base classes
- `sslproto.py` — `SSLProtocol` for TLS upgrade

### Qt Documentation

- `QSocketNotifier`: https://doc.qt.io/qt-6/qsocketnotifier.html
- `QAbstractSocket`: https://doc.qt.io/qt-6/qabstractsocket.html (alternative approach, not recommended)
- `QTcpSocket`: https://doc.qt.io/qt-6/qtcpsocket.html (higher-level, not recommended for this)

### Agora's Workarounds (examples of the problem this solves)

- `src/agora/core/database.py` — `_ensure_bg_loop()`, `_dispatch()` — background thread for asyncpg
- `src/agora/mcp/manager.py` — Background thread for MCP subprocess_exec
- `src/agora/core/local_tasks.py` — `LocalTaskDaemon.start()` — bg thread for PG LISTEN
- `src/agora/core/mcp_registry.py` — `_dispatch_test()` — bg thread for MCP server testing

## 7. Scope Estimate

| Phase | Lines of Code | Effort | Dependencies |
|-------|---------------|--------|-------------|
| 1: FD watching | ~80 | 1 day | None |
| 2: DNS | ~20 | 0.5 day | Phase 1 (for tests) |
| 3: TCP client | ~150 | 1-2 days | Phase 1 + 2 |
| 4: TCP server | ~100 | 1 day | Phase 1 |
| 5: Remaining | ~100 | 1 day | Phase 1 |
| **Total** | **~450** | **4-5 days** | |


## 8. Agora Agent Configuration

### Project Team

| Agent | Role |
|-------|------|
| **Engineering Manager** | Owns scope, phases, milestone tracking. Reviews PRs. Coordinates with Qt upstream. |
| **Programmer** | Implements the code. Writes tests. Studies CPython source. |
| **DevOps** (optional) | Sets up CI, manages the fork, handles PR submission process. |

### Documentation MCP Server

Create a `qtasyncio-docs` MCP server (same pattern as `horizon-spec-query` and `pve-spec-query`) that indexes:

1. **PySide6 QtAsyncio source** — The 4 files from the QtAsyncio package
2. **CPython asyncio source** — `selector_events.py`, `base_events.py`, `transports.py`, `protocols.py`, `sslproto.py`
3. **Qt C++ API docs** — `QSocketNotifier`, `QAbstractSocket` class references
4. **This seed document** — Project scope and implementation plan

Tools the MCP should expose:
- `qtasyncio_get_source(file, method?)` — Read QtAsyncio source, optionally filtered to a method
- `cpython_get_asyncio_source(file, method?)` — Read CPython reference implementation
- `qtasyncio_list_not_implemented()` — List all 29 stub methods with signatures
- `qtasyncio_get_dependency_chain(method)` — Show what a method depends on

### Agent System Prompt Additions

**For the Programmer:**
```
You are implementing missing network I/O methods for PySide6's QtAsyncio event loop.
Your primary reference is CPython's SelectorEventLoop in Lib/asyncio/selector_events.py.
The key insight: QSocketNotifier is Qt's equivalent of selectors.DefaultSelector.
Use the qtasyncio-docs MCP to read source files and understand dependencies.
Always implement add_reader/add_writer FIRST — everything else depends on them.
Write tests that verify real libraries (asyncpg, httpx) work, not just toy examples.
```

**For the Engineering Manager:**
```
You are managing the implementation of network I/O for PySide6's QtAsyncio module.
The project has 5 phases with a clear dependency chain — Phase 1 (fd watching) is
the foundation. Do not allow work on Phase 3+ until Phase 1 passes its tests.
The deliverable is a PR to the PySide6 project. Code must match Qt's coding style
and include comprehensive tests. Use the qtasyncio-docs MCP for source reference.
```

## 9. Key Design Decisions to Make


1. **Reuse CPython transports vs write custom Qt transports?**
   - Recommended: Reuse. After `add_reader`/`add_writer` work, CPython's `_SelectorSocketTransport` should function correctly since it only depends on those primitives.
   - Risk: CPython transport classes are prefixed with `_` (private). They could change between Python versions.
   - Alternative: Write thin `_QSocketTransport` that wraps `QSocketNotifier` directly. More work but no CPython coupling.

2. **QSocketNotifier vs QAbstractSocket for TCP?**
   - Recommended: `QSocketNotifier` on raw fds. This is the lower-level, more general approach.
   - NOT recommended: `QTcpSocket` / `QAbstractSocket`. These are higher-level Qt classes that manage their own state machines. Bridging them to asyncio's protocol interface would be fighting two abstractions.

3. **Happy Eyeballs (RFC 8305) for dual-stack connections?**
   - CPython implements this in `BaseEventLoop.create_connection()`. If we reuse that logic, we get it for free.
   - If writing from scratch, defer happy eyeballs to a later PR. Just try addresses sequentially.

4. **Thread safety of QSocketNotifier?**
   - `QSocketNotifier` must be created and managed on the thread that owns the event loop (the main Qt thread). This is fine since `QAsyncioEventLoop` runs on the main thread.
   - Verify: callbacks from `QSocketNotifier.activated` fire on the main thread.

## 10. Success Criteria

The implementation is complete when:

1. **All 29 NotImplementedError stubs are replaced** with working implementations
2. **asyncpg.connect() works** under `QAsyncioEventLoop` without background threads
3. **httpx.AsyncClient works** for HTTP requests under QtAsyncio
4. **Agora's background thread workarounds can be removed** from `database.py`, `mcp/manager.py`, `local_tasks.py`, and `mcp_registry.py`
5. **All existing PySide6 QtAsyncio tests still pass**
6. **New tests cover** every implemented method
7. **PR submitted** to the PySide6 repository with Qt coding style compliance

## 11. References

- PySide6 source: https://code.qt.io/cgit/pyside/pyside-setup.git/tree/sources/pyside6/PySide6/QtAsyncio
- CPython asyncio source: https://github.com/python/cpython/tree/main/Lib/asyncio
- Qt QSocketNotifier docs: https://doc.qt.io/qt-6/qsocketnotifier.html
- Python asyncio event loop API: https://docs.python.org/3/library/asyncio-eventloop.html
- PySide6 bug tracker: https://bugreports.qt.io (component: PySide)

---

*This document is the seed prompt for the qtasyncio-network-io Agora project. Upload to the project's doc MCP and agent workspaces before starting.*
