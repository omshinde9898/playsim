# Headful Browser Streaming — Implementation Guide

This document describes how playsim runs a headful Chromium browser inside a Docker container, with its GUI streamed to the frontend via noVNC.

---

## Architecture Overview

```
User's Browser
      |
      |  <iframe src="http://localhost:3000/vnc?vnc.html?host=...&port=6080">
      |
      +--- Vite proxy: /vnc (ws) ---------> backend:6080 (websockify)
      |                                           |
      |                                           |  WebSocket
      |                                           v
      +--- Vite proxy: /workflow -------------> backend:8000 (FastAPI)
                                                      |
                                                      v
                                         LangGraph workflow
                                                      |
                                         ┌────────────┴────────────┐
                                         |                         |
                                      agent_a                  agent_b
                                   (headless MCP)           (headed MCP via
                                   via @playwright/mcp        @playwright/mcp)
                                         |                         |
                                         |                         |  MCP: browser_navigate
                                         |                         |  DISPLAY=:99
                                         |                         v
                                         +-----------------> Xvfb :99
                                                                  |
                                                                  |  X11 framebuffer
                                                                  v
                                                             x11vnc
                                                           (port 5900)
```

**Data flow:**

1. `POST /workflow/stream` creates a session and schedules `run_workflow_task` as a FastAPI `BackgroundTask`
2. `agent_a` (headless, via `mcp_use` + `@playwright/mcp`) navigates to the URL, enumerates DOM elements via MCP tools, asks the LLM to plan steps
3. `agent_b` launches Chromium **headed** via `MCPAgent.stream()` on `DISPLAY=:99` (Xvfb virtual display), using `mcp_use` as the MCP client
4. x11vnc reads the X11 framebuffer from `:99` and serves it as VNC on port `5900`
5. websockify bridges WebSocket (port `6080`) ↔ VNC protocol (port `5900`)
6. noVNC client connects via WebSocket, renders the GUI in an `<iframe>` on the frontend
7. SSE endpoint `/workflow/events/{id}` polls the session every 1 second and streams step updates
8. After all steps complete, a 2-second `asyncio.sleep(2)` keeps the browser visible before closing

---

## Docker Services

### docker-compose.yml

```yaml
services:
  frontend:
    build:
      context: .
      dockerfile: frontend/Dockerfile
    ports:
      - "3000:3000"
    depends_on:
      - backend

  backend:
    build:
      context: .
      dockerfile: backend/Dockerfile
    ports:
      - "8000:8000"    # FastAPI
      - "6080:6080"    # noVNC / websockify
    env_file:
      - backend/.env
    environment:
      - DATABASE_URL=postgresql+asyncpg://postgres:postgres@db:5432/playsim
      - DEBUG=false
    working_dir: /app
    depends_on:
      db:
        condition: service_healthy

  db:
    image: postgres:16-alpine
    environment:
      - POSTGRES_USER=postgres
      - POSTGRES_PASSWORD=postgres
      - POSTGRES_DB=playsim
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U postgres"]
      interval: 5s
      timeout: 5s
      retries: 5

volumes:
  pgdata:
```

### Port Map

| Port | Service          | Protocol  | Purpose                              |
|------|------------------|-----------|--------------------------------------|
| 3000 | Vite (frontend)  | HTTP/WS   | React SPA + Vite dev proxy           |
| 8000 | FastAPI (backend) | HTTP      | REST API + SSE + noVNC static files  |
| 6080 | websockify       | WebSocket | Bridge: browser WebSocket ↔ VNC       |
| 5900 | x11vnc           | VNC       | Serves X11 framebuffer as VNC        |

---

## Dockerfile — Backend

**`backend/Dockerfile`**:

```dockerfile
FROM python:3.11-slim

WORKDIR /app

# ── Install Xvfb, VNC server, noVNC, and websockify ────────────────────────
# These are required to run a headed browser and stream it to the frontend.
RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb \
    x11vnc \
    novnc \
    websockify \
    && rm -rf /var/lib/apt/lists/*

# ── Install Python dependencies ───────────────────────────────────────────────
RUN python3 -m pip install --upgrade pip \
    && pip install uv

# ── Install Node.js and @playwright/mcp ─────────────────────────────────────
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y nodejs \
    && npm install -g @playwright/mcp@0.0.53 \
    && rm -rf /var/lib/apt/lists/*

# ── Copy and install backend ──────────────────────────────────────────────────
COPY backend/ ./backend/
RUN uv pip install --system -e ./backend

# ── Environment ─────────────────────────────────────────────────────────────
ENV PYTHONPATH=/app
ENV DISPLAY=:99          # <-- Points Chromium to the Xvfb virtual display

EXPOSE 8000 6080

# ── CMD: All services in one bash -c command ─────────────────────────────────
# The order matters: Xvfb must start first, then x11vnc, then websockify,
# then finally uvicorn.
CMD ["bash", "-c", (
    # 1. Xvfb — creates a virtual X11 framebuffer
    #    :99        = display number
    #    -screen 0 = first screen
    #    1920x1080x24 = width × height × color depth (24-bit)
    "Xvfb :99 -screen 0 1920x1080x24 & "
    "sleep 1 && "

    # 2. x11vnc — shares the Xvfb framebuffer via VNC protocol
    #    -display :99       = read from Xvfb display :99
    #    -forever           = stay running after first client disconnects
    #    -shared            = allow multiple simultaneous clients
    #    -rfbport 5900     = VNC server port
    #    -bg                = run in background
    "x11vnc -display :99 -forever -shared -rfbport 5900 -bg && "

    # 3. websockify — bridges WebSocket clients to VNC servers
    #    --web=/usr/share/novnc  = serve noVNC static files from this directory
    #    6080                    = WebSocket port (exposed to host)
    #    localhost:5900           = where to find the x11vnc VNC server
    "websockify --web=/usr/share/novnc 6080 localhost:5900 & "
    "sleep 1 && "

    # 4. uvicorn — FastAPI ASGI server
    #    The MCP server (npx @playwright/mcp) is spawned as a child process
    #    by mcp_use MCPClient at workflow runtime. No separate startup needed.
    "uvicorn backend.src.main:app --host 0.0.0.0 --port 8000"
)]
```

**Startup sequence diagram:**

```
Container start
     │
     v
┌─────────────────┐
│ Xvfb :99        │  Creates virtual display, returns immediately
│ 1920×1080×24    │
└────────┬────────┘
         │ (framebuffer written to /tmp/.X99-lock)
         │  1 second sleep
         v
┌─────────────────────────┐
│ x11vnc -display :99     │  Reads /tmp/.X11-unix/X99 via libX11
│ -forever -shared         │  Serves VNC on port 5900
│ -rfbport 5900 -bg       │
└────────┬────────────────┘
         │ (VNC protocol on port 5900)
         │  1 second sleep
         v
┌───────────────────────────────────┐
│ websockify                        │
│ --web=/usr/share/novnc 6080       │  Bridges WS → VNC
│ localhost:5900                    │  Serves noVNC static files
└────────┬──────────────────────────┘
         │ (WebSocket on port 6080)
         │  1 second sleep
         v
┌─────────────────────────┐
│ uvicorn                 │  FastAPI starts accepting requests
│ backend.src.main:app    │
└─────────────────────────┘
```

---

## Virtual Display (Xvfb)

Xvfb (X Virtual Framebuffer) simulates an X11 display entirely in memory. No physical monitor is needed — Chromium sees a normal 1920×1080 display.

Key flags:
- `:99` — display number (must match `DISPLAY=:99` env var)
- `-screen 0 1920x1080x24` — screen 0 with 1920×1080 resolution, 24-bit color

Without Xvfb, Chromium would fail with `cannot open display` when trying to run headed mode in a Docker container without a physical monitor.

---

## VNC Server (x11vnc)

x11vnc reads the X11 framebuffer from Xvfb and exposes it via the VNC protocol. Crucially it uses the `-forever` flag so it stays alive across multiple browser sessions.

```bash
x11vnc -display :99 -forever -shared -rfbport 5900 -bg
```

| Flag        | Purpose                                               |
|-------------|-------------------------------------------------------|
| `-display :99` | Read from Xvfb display :99                       |
| `-forever`    | Don't exit when the first client disconnects      |
| `-shared`     | Allow multiple simultaneous VNC clients            |
| `-rfbport 5900` | VNC protocol port                              |
| `-bg`         | Run in background                                 |

The VNC server does **not** speak WebSocket — that's websockify's job.

---

## WebSocket Bridge (websockify)

websockify is a general-purpose WebSocket-to-whatever-TCP-protocol bridge. Here it:
1. Accepts WebSocket connections from noVNC clients on port `6080`
2. Forwards them to the x11vnc VNC server on `localhost:5900`
3. Also serves the noVNC static files (HTML, JS, CSS) from `/usr/share/novnc`

```bash
websockify --web=/usr/share/novnc 6080 localhost:5900
```

| Flag                    | Purpose                                   |
|-------------------------|-------------------------------------------|
| `--web=/usr/share/novnc` | Serve static files from this directory |
| `6080`                   | WebSocket port (exposed to host)        |
| `localhost:5900`         | Where x11vnc is listening                |

**Note:** The `--web` flag makes websockify act as both a WebSocket proxy AND an HTTP file server for noVNC's static assets.

---

## noVNC Client

noVNC is a browser-native VNC client written in JavaScript. It:
1. Connects to websockify via WebSocket
2. Receives screen updates (RFB protocol)
3. Renders them on a `<canvas>` element

The noVNC entry point is `vnc.html`. When loaded in an iframe with query params:
- `?host=<backend>&port=6080` — tells noVNC where to connect via WebSocket
- `&autoconnect=1` — immediately opens the WebSocket connection

Since noVNC's static files live inside the Docker container at `/usr/share/novnc`, we serve them through FastAPI rather than exposing websockify's HTTP server directly — this avoids CORS issues when the frontend on port 3000 embeds the iframe.

---

## FastAPI — noVNC Static File Serving

**`backend/src/routers/workflow.py`**:

```python
from fastapi import APIRouter, BackgroundTasks, Response
from fastapi.responses import FileResponse
from sse_starlette.sse import EventSourceResponse

router = APIRouter(prefix="/workflow", tags=["workflow"])


@router.get("/vnc/{path:path}")
async def serve_novnc(path: str):
    """Serve noVNC static files from /usr/share/novnc.

    This avoids CORS issues when the frontend (port 3000)
    embeds the noVNC iframe — the request goes to the same origin
    (backend:8000) instead of directly to websockify (backend:6080).
    """
    import os

    safe_path = path.lstrip("/")
    file_path = os.path.join("/usr/share/novnc", safe_path)

    # Security: prevent path traversal attacks (e.g. /vnc/../../../etc/passwd)
    if not file_path.startswith("/usr/share/novnc/") or ".." in safe_path:
        return Response(status_code=403)

    if not os.path.exists(file_path):
        return Response(status_code=404)

    return FileResponse(file_path)
```

**Security note:** The `file_path.startswith("/usr/share/novnc/")` check ensures attackers cannot escape the noVNC directory with `..` sequences. Any attempt returns HTTP 403.

The noVNC entry point that the frontend loads is `/workflow/vnc/vnc.html`.

---

## Session Management

**`backend/src/routers/workflow.py`** — Session dataclass and in-memory store:

```python
from dataclasses import dataclass, field
from typing import Any

@dataclass
class Session:
    """Holds the state of one streaming workflow execution."""
    session_id: str
    url: str
    action: str
    steps: list[dict] = field(default_factory=list)       # planned steps
    results: list[str] = field(default_factory=list)       # step execution results
    error: str | None = None
    done: bool = False
    page: Any = field(default=None)                       # not used in current impl
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)


# In-memory store — keyed by session_id
# Note: this persists across background tasks within the same uvicorn worker
_sessions: dict[str, Session] = {}
```

---

## Background Workflow Task

**`backend/src/routers/workflow.py`**:

```python
async def run_workflow_task(session_id: str):
    """Execute the LangGraph workflow in the background.

    Called via FastAPI BackgroundTasks — runs after the HTTP response
    is sent to the client. Updates the shared _sessions dict as steps complete.
    """
    session = _sessions.get(session_id)
    if session is None:
        return

    logger.info(f"[{session_id}] Starting workflow: {session.url}")

    from backend.src.workflow.state import WorkflowState

    state: WorkflowState = {
        "url": session.url,
        "action_to_perform": session.action,
        "steps": [],
        "current_step_index": 0,
        "results": [],
        "error": None,
        "page": None,
    }

    try:
        logger.info(f"[{session_id}] Invoking graph.ainvoke...")
        result = await graph.ainvoke(state)
        logger.info(
            f"[{session_id}] Graph done: "
            f"steps={len(result.get('steps', []))}, "
            f"results={len(result.get('results', []))}"
        )
        session.steps = result.get("steps", [])
        session.results = result.get("results", [])
        session.error = result.get("error")
    except Exception as e:
        import traceback
        logger.error(f"[{session_id}] Workflow error: {e}\n{traceback.format_exc()}")
        session.error = str(e)
    finally:
        logger.info(
            f"[{session_id}] Workflow complete: "
            f"done={session.done}, "
            f"steps={len(session.steps)}, "
            f"results={len(session.results)}"
        )
        session.done = True
        # Brief pause so the user can view the final browser state in noVNC
        # before the headed browser is closed and the Xvfb session ends
        await asyncio.sleep(2)
```

---

## POST /workflow/stream

**`backend/src/routers/workflow.py`**:

```python
@router.post("/stream")
async def start_workflow_stream(
    request: WorkflowTriggerRequest,
    background_tasks: BackgroundTasks,
) -> dict:
    """
    Start a streaming workflow. Returns immediately with session_id and VNC URL.

    The browser runs headfully inside Docker, visible via noVNC.
    The frontend should embed the noVNC iframe and connect to SSE for updates.
    """
    session_id = str(uuid.uuid4())
    _sessions[session_id] = Session(
        session_id=session_id,
        url=request.url,
        action=request.action_to_perform,
    )

    # Schedule the workflow to run in the background after the response is sent
    background_tasks.add_task(run_workflow_task, session_id)

    # vnc_path is relative — frontend appends ?host=&port=6080
    return {
        "session_id": session_id,
        "vnc_path": "/workflow/vnc/vnc.html",
        "message": "Browser streaming started.",
    }
```

The response is returned **immediately** (~100ms). The actual browser execution happens asynchronously via `BackgroundTasks`.

---

## SSE Endpoint — /workflow/events/{session_id}

**`backend/src/routers/workflow.py`**:

```python
@router.get("/events/{session_id}")
async def workflow_events(session_id: str):
    """Server-Sent Events (SSE) stream of live workflow execution updates.

    Frontend connects with: new EventSource('/workflow/events/{session_id}')

    Events emitted:
      - "update" — steps or results changed, sent as JSON
      - "done"   — workflow finished, includes final steps/results/error
      - "error"  — session not found
    """

    async def event_generator() -> AsyncIterator[dict]:
        last_results_len = 0
        last_steps_len = 0

        # Poll every 1 second for up to 5 minutes (300 iterations)
        for _ in range(300):
            await asyncio.sleep(1)

            session = _sessions.get(session_id)
            if session is None:
                yield {
                    "event": "error",
                    "data": json.dumps({"message": "Session not found"}),
                }
                break

            # Only emit an "update" event if something actually changed
            if (len(session.results) != last_results_len or
                    len(session.steps) != last_steps_len):
                last_results_len = len(session.results)
                last_steps_len = len(session.steps)
                yield {
                    "event": "update",
                    "data": json.dumps({
                        "steps": session.steps,
                        "results": session.results,
                        "error": session.error,
                    }),
                }

            if session.done:
                yield {
                    "event": "done",
                    "data": json.dumps({
                        "steps": session.steps,
                        "results": session.results,
                        "error": session.error,
                    }),
                }
                break

    return EventSourceResponse(event_generator())
```

The SSE generator holds the connection open. `EventSourceResponse` from `sse-starlette` handles the HTTP headers (`Content-Type: text/event-stream`, `Cache-Control: no-cache`, etc.) automatically.

---

## GET /workflow/result/{session_id}

```python
@router.get("/result/{session_id}", response_model=WorkflowTriggerResponse)
async def get_workflow_result(session_id: str) -> WorkflowTriggerResponse:
    """Poll for the final result of a workflow session.

    The frontend can also get results from the SSE "done" event — no
    need to make this extra call.
    """
    session = _sessions.get(session_id)
    if session is None:
        return WorkflowTriggerResponse(
            steps=[], results=[], error="Session not found"
        )
    return WorkflowTriggerResponse(
        steps=session.steps,
        results=session.results,
        error=session.error,
    )
```

---

## Vite Proxy Configuration

**`frontend/vite.config.ts`**:

```typescript
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 3000,
    proxy: {
      // Proxy /workflow/* → backend:8000 (FastAPI)
      // This includes SSE (/workflow/events/*) and noVNC file serving
      "/workflow": {
        target: "http://backend:8000",
        changeOrigin: true,
      },

      // Proxy /vnc/* → backend:6080 (websockify)
      // ws: true is REQUIRED for the WebSocket upgrade that noVNC uses
      "/vnc": {
        target: "http://backend:6080",
        changeOrigin: true,
        ws: true,          // <-- enables WebSocket upgrade
      },
    },
  },
});
```

**Why the proxy is needed:**

| Without proxy                          | With proxy                           |
|---------------------------------------|--------------------------------------|
| Frontend JS (port 3000)               | Frontend JS (port 3000)             |
| → `http://backend:6080/vnc.html`     | → `/vnc/vnc.html` (Vite proxies)   |
| CORS failure: different origin        | Same origin: no CORS error           |
| WS upgrade to `:6080` also CORS fails | Vite proxies WS with `ws: true`     |

---

## Frontend — noVNC Iframe Integration

**`frontend/src/components/WorkflowRunner.tsx`**:

```typescript
const runWorkflowStream = async () => {
  if (!url || !action) return;
  setLoading(true);
  setError(null);
  setResult(null);
  setLiveSteps([]);
  setLiveResults([]);
  setShowStream(true);

  try {
    // ── Step 1: Start the streaming workflow ────────────────────────────
    const res = await fetch(
      `${import.meta.env.VITE_API_URL}/workflow/stream`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url, action_to_perform: action }),
      }
    );
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data: StreamResponse = await res.json();
    // data = { session_id: "...", vnc_path: "/workflow/vnc/vnc.html", ... }
    const sessionId = data.session_id;

    // ── Step 2: Build the noVNC URL ───────────────────────────────────────
    // vnc_path is like /workflow/vnc/vnc.html
    // Frontend appends host and port so the noVNC client knows where to
    // connect via WebSocket.
    //
    // ?host=  → Vite proxy → backend:6080 (websockify)
    // ?port=6080 → websockify port
    // &autoconnect=1 → immediately open the WebSocket connection
    const vncHost = window.location.hostname;
    const vncFullUrl =
      `${data.vnc_path}?host=${vncHost}&port=6080&autoconnect=1`;

    setVncUrl(vncFullUrl);
    setStreamId(sessionId);

    // ── Step 3: Connect to SSE stream for live step updates ────────────
    const eventSource = new EventSource(
      `${import.meta.env.VITE_API_URL}/workflow/events/${sessionId}`
    );
    eventSourceRef.current = eventSource;

    eventSource.addEventListener("update", (e) => {
      try {
        const data = JSON.parse(e.data);
        setLiveSteps(data.steps || []);
        setLiveResults(data.results || []);
        if (data.error) setError(data.error);
      } catch {}
    });

    eventSource.addEventListener("done", (e) => {
      eventSource.close();
      eventSourceRef.current = null;
      try {
        const data = JSON.parse(e.data);
        setResult({
          steps: data.steps || [],
          results: data.results || [],
          error: data.error || null,
        });
        if (data.error) setError(data.error);
      } catch {
        setError("Failed to parse workflow result");
      } finally {
        setLoading(false);
        setShowStream(false);
      }
    });

    eventSource.addEventListener("error", () => {
      eventSource.close();
      setError("Stream connection lost");
      setLoading(false);
      setShowStream(false);
    });
  } catch (e) {
    setError(e instanceof Error ? e.message : "Unknown error");
    setLoading(false);
    setShowStream(false);
  }
};
```

Embedding the noVNC iframe:

```tsx
{showStream && vncUrl && (
  <div className="bg-slate-800 rounded-xl p-4 space-y-3 shadow-xl">
    <div className="flex items-center justify-between">
      <h3 className="text-sm font-medium text-slate-300">Live Browser</h3>
      <span className="text-xs text-green-400 animate-pulse">● Streaming</span>
    </div>
    <iframe
      // key forces re-mount when sessionId changes (new workflow = new iframe)
      key={streamId ?? "stream"}
      src={vncUrl}
      className="w-full border border-slate-600 rounded-lg"
      style={{ height: "540px" }}
      allow="fullscreen"
      title="Browser Stream"
    />
  </div>
)}
```

The `key` prop on the `<iframe>` is important — it ensures React destroys and recreates the noVNC client whenever a new workflow starts, preventing stale state.

---

## LangGraph Workflow Structure

**`backend/src/workflow/graph.py`**:

```python
from langgraph.graph import StateGraph, END

from backend.src.workflow.agents import agent_a, agent_b
from backend.src.workflow.state import WorkflowState


def should_continue(state: WorkflowState) -> str:
    """No longer used — agent_b executes all steps in one call."""
    if state["error"] is not None:
        return END
    if state["current_step_index"] < len(state["steps"]):
        return "agent_b"
    return END


builder = StateGraph(WorkflowState)

builder.add_node("agent_a", agent_a)
builder.add_node("agent_b", agent_b)

builder.set_entry_point("agent_a")
builder.add_edge("agent_a", "agent_b")
builder.add_edge("agent_b", END)

graph = builder.compile()
```

**Note:** The graph does **not** loop. Previously `agent_b` executed one step per invocation and the conditional edge `should_continue` looped back. Now `agent_b` executes all planned steps sequentially in a single call. The `should_continue` function is kept for reference but unused.

**Graph visualization:**

```
┌─────────────────────────────────┐
│          Entry Point             │
└──────────────┬──────────────────┘
               v
┌─────────────────────────────────┐
│ agent_a (Preflight)              │
│  - Headless Chromium            │
│  - Navigate to URL               │
│  - Enumerate DOM elements        │
│  - LLM plan generation           │
└──────────────┬──────────────────┘
               v
┌─────────────────────────────────┐
│ agent_b (Execution)              │
│  - Headed Chromium (DISPLAY=:99)│
│  - Execute all steps in sequence │
│  - Per-step 30s timeout         │
│  - Selector fallback chains      │
└──────────────┬──────────────────┘
               v
         ┌─────────┐
         │   END   │
         └─────────┘
```

---

## WorkflowState Type Definition

**`backend/src/workflow/state.py`**:

```python
from typing import Any, TypedDict


class WorkflowState(TypedDict):
    url: str                               # Target URL
    action_to_perform: str                # Natural language goal
    steps: list[dict[str, Any]]          # Planned Playwright steps
    current_step_index: int               # Index of next step to execute
    results: list[str]                    # Execution results (one per step)
    error: str | None                    # Error message if workflow failed
    page: Any                             # Unused in current implementation
```

---

## agent_a — Preflight

**`backend/src/workflow/agents.py`**:

```python
MCP_CONFIG = {
    "mcpServers": {
        "playwright": {
            "command": "npx",
            "args": [
                "@playwright/mcp@0.0.53",
                "--caps=tabs,snapshot,vision,testing",
                "--browser", "chrome",
                "--isolated",
                "--console-level", "error",
                "--timeout-navigation", "20000",
                "--timeout-action", "10000",
                "--ignore-https-errors",
            ],
            "env": {
                "DISPLAY": ":99",
                "PLAYWRIGHT_MCP_IMAGE_RESPONSES": "omit",
            },
        }
    }
}

def agent_a(state: WorkflowState) -> WorkflowState:
    """Preflight agent via @playwright/mcp (headless).

    Uses mcp_use MCPClient to:
    1. Navigate to the target URL via browser_navigate
    2. Take a DOM snapshot via browser_snapshot
    3. Get tabs info via browser_tabs
    4. Feed all of the above to GPT-4o-mini to generate a step plan

    Returns the plan as a list of steps attached to the state.
    """
    async def run_preflight():
        from mcp_use import MCPClient

        url = state["url"]
        action = state["action_to_perform"]

        client = MCPClient.from_dict(MCP_CONFIG)
        await client.create_all_sessions()
        session = client.get_session("playwright")

        page_content = ""

        try:
            # Navigate to URL
            await session.call_tool("browser_navigate", {"url": url})

            # Get snapshot
            snapshot_result = await session.call_tool("browser_snapshot", {})
            snapshot_text = _extract_content(snapshot_result)

            # Get page info for inputs/buttons/links
            tabs_result = await session.call_tool("browser_tabs", {})
            tabs_text = _extract_content(tabs_result)

            page_content = (
                f"SNAPSHOT:\n{snapshot_text[:4000]}\n\n"
                f"TABS INFO:\n{tabs_text[:2000]}"
            )

        except Exception as e:
            logger.warning(f"Preflight MCP error: {e}")
            page_content = f"(preflight failed: {e})"
        finally:
            await client.close_all_sessions()

        # LLM generates plan steps
        llm = _create_llm()
        plan_prompt = (
            "You are a browser automation planner.\n"
            f"Target URL: {url}\n"
            f"Goal: {action}\n"
            f"Observed page elements:\n{page_content}\n\n"
            "Available tools: browser_navigate, browser_snapshot, browser_click, "
            "browser_type, browser_pressKey, browser_getTitle, browser_runCode.\n"
            "IMPORTANT: browser_type params MUST include 'selector' (CSS selector).\n"
            "IMPORTANT: browser_click params MUST include 'selector'.\n"
            "IMPORTANT: browser_pressKey params MUST include 'key' (e.g., 'Enter').\n"
            "Use browser_runCode for complex actions.\n"
            "Output a complete plan as a JSON array of step objects with "
            "'tool' and 'params' keys.\n"
            "Example: [{\"tool\": \"browser_navigate\", \"params\": {\"url\": \"https://example.com\"}}, "
            "{\"tool\": \"browser_type\", \"params\": {\"selector\": \"input[name='q']\", \"text\": \"llama\"}}, "
            "{\"tool\": \"browser_pressKey\", \"params\": {\"key\": \"Enter\"}}]"
        )

        steps = []
        try:
            response = await llm.ainvoke(plan_prompt)
            raw = response.content.strip()
            import re
            match = re.search(r"\[[\s\S]*\]", raw)
            if match:
                steps = json.loads(match.group(0))
        except Exception as e:
            logger.warning(f"Planning LLM error: {e}")
            steps = [{"tool": "browser_navigate", "params": {"url": url}}]

        # Ensure navigation is always the first step
        if steps and steps[0]["tool"] != "browser_navigate":
            steps.insert(0, {"tool": "browser_navigate", "params": {"url": url}})
        elif steps and steps[0]["tool"] == "browser_navigate":
            steps[0] = {"tool": "browser_navigate", "params": {"url": url}}

        return {
            **state,
            "steps": steps,
            "current_step_index": 0,
            "results": [],
            "error": None,
            "page": None,
            "preflight_info": page_content,
        }

    return asyncio.run(run_preflight())
```

---

## agent_b — Execution via MCPAgent

**`backend/src/workflow/agents.py`**:

```python
def agent_b(state: WorkflowState) -> WorkflowState:
    """Execution agent via @playwright/mcp (headed on DISPLAY=:99).

    Uses mcp_use MCPAgent to:
    1. Launch a headed Chromium browser visible via noVNC
    2. Execute all planned steps via agent.stream()
    3. Validate each step result with GPT-4o-mini
    4. Return updated results and error state
    """
    async def run_execution():
        from mcp_use import MCPClient, MCPAgent
        from langchain_core.agents import AgentAction

        url = state["url"]
        action = state["action_to_perform"]
        steps = state["steps"]
        results = list(state["results"])

        if state.get("error") is not None:
            return state

        if not steps:
            return state

        prior_ctx = await _build_prior_context(url, action)

        client = MCPClient.from_dict(MCP_CONFIG)
        await client.create_all_sessions()
        agent = MCPAgent(llm=_create_llm(), client=client, max_steps=len(steps) + 5)

        try:
            execution_prompt = (
                f"You are a browser automation executor.\n"
                f"Target URL: {url}\n"
                f"Goal: {action}\n"
                f"Execute the following steps in order:\n"
                + json.dumps(steps, indent=2)
                + ("\n\n" + prior_ctx if prior_ctx else "")
            )

            step_idx = 0
            async for step in agent.stream(execution_prompt):
                if isinstance(step, str):
                    logger.info(f"[agent_b] text output: {step[:200]}")
                elif isinstance(step, tuple) and len(step) == 2:
                    action_obj, observation = step
                    if isinstance(action_obj, AgentAction):
                        tool_name = action_obj.tool
                        tool_input = action_obj.tool_input
                        result_text = _extract_content(observation)
                        results.append(f"step_{step_idx}: {result_text}")

                        validation = await _validate_step(
                            {"tool": tool_name, "params": tool_input},
                            result_text
                        )

                        if validation == "FAILURE":
                            return {
                                **state,
                                "current_step_index": step_idx + 1,
                                "results": results,
                                "error": f"step {step_idx} failed: {result_text}",
                                "page": None,
                            }
                        step_idx += 1

            return {
                **state,
                "current_step_index": len(steps),
                "results": results,
                "error": None,
                "page": None,
            }

        except Exception as e:
            import traceback
            logger.error(f"agent_b error: {e}\n{traceback.format_exc()}")
            return {
                **state,
                "current_step_index": state["current_step_index"],
                "results": results,
                "error": str(e),
                "page": None,
            }
        finally:
            await client.close_all_sessions()

    return asyncio.run(run_execution())
```
    and executes each planned step sequentially.

    Key features:
    - Per-step 30s timeout prevents any single step from hanging
    - asyncio.wait_for wrappers on keyboard/click/fill operations
    - Multi-selector fallback chains for browser_click and browser_type
    - 2-second sleep before closing so the user can view the final state
    """
    url = state["url"]
    action = state["action_to_perform"]
    steps = state["steps"]
    idx = state["current_step_index"]
    results = list(state["results"])

    if state.get("error") is not None:
        return state

    if idx >= len(steps):
        return state

    prior_ctx = await _build_prior_context(url, action)

    page = None
    pwc = None

    try:
        pwc = await async_playwright().start()
        browser = await pwc.chromium.launch(
            headless=False,      # KEY: headed mode → renders to DISPLAY=:99
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars",
                "--disable-setuid-sandbox",
                "--exclude-switches=enable-automation",
                "--no-first-run",
                "--no-zygote",
                "--disable-background-networking",
                "--disable-default-apps",
                "--disable-extensions",
                "--disable-hang-monitor",
                "--disable-popup-blocking",
                "--disable-prompt-on-repost",
                "--disable-sync",
                "--disable-translate",
                "--metrics-recording-only",
                "--no-service-autorun",
                "--password-store=basic",
                "--use-mock-keychain",
                "--disable-features=IsolateOrigins,site-per-process",
                "--window-size=1920x1080",
            ],
        )
        page = await browser.new_page(viewport={"width": 1920, "height": 1080})

        # ── Stealth: hide automation flags ────────────────────────────────
        await page.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
            Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
            Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
            window.chrome = { runtime: {} };
        """)

        await page.set_extra_http_headers({
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        })

        # ── Execute steps sequentially ────────────────────────────────────
        for i in range(idx, len(steps)):
            step = steps[i]
            logger.info(f"[agent_b] step {i}: {step['tool']}")

            try:
                # Per-step timeout: 30s max per step
                result = await asyncio.wait_for(
                    _execute_step(step, page),
                    timeout=30.0,
                )
                results = results + [f"step_{i}: {result}"]

                # Validate step result
                validation = await _validate_step(step, result)
                logger.info(f"[agent_b] step {i} validation: {validation}")

                if validation == "FAILURE":
                    return {
                        **state,
                        "current_step_index": i + 1,
                        "results": results,
                        "error": f"step {i} failed: {result}",
                        "page": None,
                    }

            except asyncio.TimeoutError:
                return {
                    **state,
                    "current_step_index": i + 1,
                    "results": results,
                    "error": f"step_{i} timed out",
                    "page": None,
                }
            except Exception as e:
                return {
                    **state,
                    "current_step_index": i + 1,
                    "results": results,
                    "error": f"step_{i} failed: {e}",
                    "page": None,
                }

        return {
            **state,
            "current_step_index": len(steps),
            "results": results,
            "error": None,
            "page": None,
        }

    except Exception as e:
        import traceback
        logger.error(f"agent_b error: {e}\n{traceback.format_exc()}")
        return {
            **state,
            "current_step_index": idx,
            "results": results,
            "error": str(e),
            "page": None,
        }

    finally:
        # Pause so user can see final browser state in noVNC before closing
        await asyncio.sleep(2)
        if page:
            try:
                await page.close()
            except Exception:
                pass
        if pwc:
            try:
                await pwc.stop()
            except Exception:
                pass
```

---

## Step Execution — _execute_step

**`backend/src/workflow/agents.py`**:

```python
def _fix_params(params: dict) -> dict:
    """Fix common LLM-generated parameter nesting mistakes.

    The LLM sometimes outputs JSON like: {"key": {"key": "Enter"}}
    instead of: {"key": "Enter"}
    This function unwraps those nested dicts.
    """
    fixed = dict(params)

    # browser_press: {"key": {"key": "Enter"}} → {"key": "Enter"}
    if "key" in fixed and isinstance(fixed["key"], dict):
        if "key" in fixed["key"]:
            fixed["key"] = fixed["key"]["key"]
        elif len(fixed["key"]) == 1:
            fixed["key"] = list(fixed["key"].values())[0]

    # browser_click: {"name": {"name": "Submit"}} → {"name": "Submit"}
    if "name" in fixed and isinstance(fixed["name"], dict):
        if "name" in fixed["name"]:
            fixed["name"] = fixed["name"]["name"]
        elif len(fixed["name"]) == 1:
            fixed["name"] = list(fixed["name"].values())[0]

    # browser_type: {"text": {"text": "hello"}} → {"text": "hello"}
    if "text" in fixed and isinstance(fixed["text"], dict):
        if "text" in fixed["text"]:
            fixed["text"] = fixed["text"]["text"]
        elif len(fixed["text"]) == 1:
            fixed["text"] = list(fixed["text"].values())[0]

    return fixed


async def _execute_step(step: dict[str, Any], page) -> str:
    """
    Execute a single Playwright step against the headed browser page.

    All tools use asyncio.wait_for with timeouts to prevent indefinite hangs.
    browser_type and browser_click use multi-selector fallback chains because
    the LLM-generated selectors from headless preflight may differ from the
    headed browser's actual DOM.
    """
    tool = step["tool"]
    params = _fix_params(step.get("params", {}))

    if tool == "browser_navigate":
        url = params.get("url", "")
        if not url:
            return "browser_navigate skipped: no URL provided"
        try:
            current_url = page.url
            if current_url == url or current_url.rstrip("/") == url.rstrip("/"):
                title = await page.title()
                return f"Already at {url} | title: {title}"
            await page.goto(url, wait_until="domcontentloaded", timeout=15000)
            title = await page.title()
            return f"Navigated to {url} | title: {title}"
        except Exception as e:
            return f"browser_navigate failed: {e}"

    elif tool == "browser_type":
        name = params.get("name", "")
        text = params.get("text", "")

        if not isinstance(name, str):
            return f"browser_type skipped: name must be a string"
        if not isinstance(text, str):
            return f"browser_type skipped: text must be a string"
        if not name or not text:
            return "browser_type skipped: missing name or text"

        # Try selectors in order of specificity
        tried = []
        try:
            # Direct name (e.g., name="q")
            await asyncio.wait_for(page.fill(name, text), timeout=10.0)
        except asyncio.TimeoutError:
            tried.append(f"name='{name}'")
            try:
                # CSS selector with name attribute: [name='q']
                await asyncio.wait_for(
                    page.fill(f"[name='{name}']", text), timeout=10.0,
                )
            except asyncio.TimeoutError:
                tried.append(f"[name='{name}']")
                # Google-specific and common selectors as fallbacks
                fallback_selectors = [
                    "#APjFqa",                   # Google's main search box
                    "[aria-label='Search']",
                    "[aria-label*='Search']",
                    "input[type='text']",
                ]
                for sel in fallback_selectors:
                    try:
                        await asyncio.wait_for(
                            page.fill(sel, text), timeout=3.0,
                        )
                        name = sel
                        break
                    except Exception:
                        tried.append(sel)
                else:
                    return (
                        f"browser_type: could not find any input "
                        f"(tried: {', '.join(tried)})"
                    )
        except Exception as e:
            return f"browser_type: could not fill '{name}': {e}"

        return f"Typed '{text}' into {name}"

    elif tool == "browser_press":
        key = params.get("key", "")
        if not isinstance(key, str):
            return f"browser_press skipped: key must be a string"
        if not key:
            return "browser_press skipped: no key provided"
        await asyncio.wait_for(page.keyboard.press(key), timeout=5.0)
        return f"Pressed: {key}"

    elif tool == "browser_get_title":
        return await page.title()

    elif tool == "browser_snapshot":
        return await _snapshot_page(page)

    elif tool == "browser_click":
        name = params.get("name", "")
        if not isinstance(name, str):
            return f"browser_click skipped: name must be a string"
        if not name:
            return "browser_click skipped: no element name provided"

        tried = []
        # Try aria-label
        try:
            await asyncio.wait_for(
                page.click(f"[aria-label='{name}']", timeout=5000), timeout=8.0,
            )
            return f"Clicked (aria-label): {name}"
        except Exception:
            tried.append(f"aria-label='{name}'")

        # Try accessible-name
        try:
            await asyncio.wait_for(
                page.click(f"[accessible-name='{name}']", timeout=5000),
                timeout=8.0,
            )
            return f"Clicked (accessible-name): {name}"
        except Exception:
            tried.append(f"accessible-name='{name}'")

        # Try text match
        try:
            await asyncio.wait_for(
                page.click(f"text={name}", timeout=5000), timeout=8.0,
            )
            return f"Clicked (text): {name}"
        except Exception:
            tried.append(f"text={name}")

        # Try partial text contains
        try:
            await asyncio.wait_for(
                page.click(f"text={name}", timeout=5000), timeout=8.0,
            )
            return f"Clicked (text): {name}"
        except Exception:
            tried.append(f"text*={name}")

        # Try link
        try:
            await asyncio.wait_for(
                page.click(f"a:has-text('{name}')", timeout=5000), timeout=8.0,
            )
            return f"Clicked (link): {name}"
        except Exception:
            tried.append(f"a:has-text('{name}')")

        # Google Search button fallbacks
        google_fallbacks = [
            "input[name='btnK']",
            "input[value='Google Search']",
            "button[type='submit']",
        ]
        for gsel in google_fallbacks:
            try:
                await asyncio.wait_for(page.click(gsel, timeout=3000), timeout=5.0)
                return f"Clicked (fallback): {gsel}"
            except Exception:
                tried.append(gsel)

        return (
            f"browser_click: could not find element '{name}' "
            f"(tried: {', '.join(tried)})"
        )

    else:
        return f"Unknown tool: {tool}"
```

---

## DOM Snapshot Helper

```python
async def _snapshot_page(page) -> str:
    """Custom DOM walker — page.evaluate with a JS function.

    Unlike page.accessibility.snapshot() (which doesn't exist in
    playwright 1.40+ Python), this manually walks the DOM tree
    and extracts role, aria-label, name, and type attributes.

    Depth is limited to 4 levels to avoid huge payloads.
    """
    try:
        tree = await page.evaluate("""() => {
            const walk = (el, depth = 0) => {
                if (depth > 4 || !el) return null;
                const role = el.getAttribute('role') || el.tagName.toLowerCase();
                const label = el.getAttribute('aria-label') ||
                              el.getAttribute('accessible-name') || '';
                const name = el.innerText ? el.innerText.trim().slice(0, 80) :
                             (el.getAttribute('name') ||
                              el.getAttribute('placeholder') || '');
                const type = el.getAttribute('type') || '';
                const children = [];
                for (const c of el.children || []) {
                    const ch = walk(c, depth + 1);
                    if (ch) children.push(ch);
                }
                return { role, label, name, type, children };
            };
            return JSON.stringify(walk(document.body));
        }""")
        return tree[:4000] if tree else "(empty)"
    except Exception as e:
        return f"(snapshot failed: {e})"
```

---

## Step Validation

```python
VALIDATION_PROMPT = """You are a browser automation validator.

Review the following step result and determine if it represents
SUCCESS, FAILURE, or PARTIAL.

Step: {step}
Result: {result}

Respond with ONLY one word: SUCCESS, FAILURE, or PARTIAL"""


async def _validate_step(step: dict, result: str) -> str:
    """Use a separate LLM call to validate whether a step succeeded."""
    llm = _create_validator_llm()
    prompt = VALIDATION_PROMPT.format(step=json.dumps(step), result=result)
    try:
        response = await llm.ainvoke(prompt)
        return response.content.strip().upper()
    except Exception as e:
        logger.warning(f"Validation LLM error: {e}")
        return "SUCCESS"  # Default to success on errors
```

---

## ToolUsageStore — Script Reuse

```python
class ToolUsageStore:
    """
    Simple in-memory store for successful scripts and locators.
    Lookup key is url::action_to_perform.

    This provides "prior context" to the LLM — if the same URL+action
    was run successfully before, the previous script is included in the
    prompt so the LLM can reuse known-good locators.
    """

    def __init__(self):
        self._store: dict[str, dict[str, list[str]]] = {}

    def key(self, url: str, action: str) -> str:
        return f"{url}::{action}"

    def get(self, url: str, action: str) -> dict[str, list[str]]:
        return self._store.get(self.key(url, action), {"locators": [], "scripts": []})

    def put(self, url: str, action: str, locators: list[str], scripts: list[str]):
        k = self.key(url, action)
        existing = self._store.get(k, {"locators": [], "scripts": []})
        for item, store_key in [(locators, "locators"), (scripts, "scripts")]:
            for v in item:
                if v not in existing[store_key]:
                    existing[store_key].append(v)
        self._store[k] = existing


_tool_store = ToolUsageStore()


async def _build_prior_context(url: str, action: str) -> str:
    """Build prior successful script context for the LLM prompt."""
    prior = _tool_store.get(url, action)
    if not prior["locators"] and not prior["scripts"]:
        return ""

    lines = ["\n--- PRIOR SUCCESSFUL SCRIPTS (for reference) ---"]
    if prior["locators"]:
        lines.append(f"Reused locators: {json.dumps(prior['locators'])}")
    if prior["scripts"]:
        lines.append(f"Reused scripts: {json.dumps(prior['scripts'])}")
    lines.append("--- END PRIOR ---\n")
    return "\n".join(lines)
```

---

## LLM Factory

```python
def _create_llm():
    return ChatOpenAI(
        model="gpt-4o-mini",
        api_key=settings.openai_api_key,
        temperature=0,
        timeout=30,
    )


def _create_validator_llm():
    """Separate LLM for step result validation (lower cost)."""
    return ChatOpenAI(
        model="gpt-4o-mini",
        api_key=settings.openai_api_key,
        temperature=0,
        timeout=15,
    )
```

---

## Python Dependencies

**`backend/pyproject.toml`**:

```toml
[project]
name = "backend"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
    "fastapi>=0.110",
    "uvicorn[standard]>=0.27",
    "sqlalchemy>=2.0",
    "asyncpg>=0.29",
    "pydantic-settings>=2.0",
    "langgraph>=0.0.20",
    "langchain-openai>=0.2.0",
    "playwright>=1.40",
    "sse-starlette>=1.8",
]

[project.optional-dependencies]
dev = [
    "pytest>=8.0",
    "pytest-asyncio>=0.23",
    "httpx>=0.27",
]

[tool.pytest.ini_options]
asyncio_mode = "auto"
```

`playwright>=1.40` is the Python Playwright SDK — it includes the browser automation API and ships its own Chromium binary (separate from the `@playwright/mcp` npm package).

---

## API Reference

### POST /workflow/stream

**Request:**
```json
{
  "url": "https://example.com",
  "action_to_perform": "search for gemma4 and click the first result"
}
```

**Response (immediate):**
```json
{
  "session_id": "a119cc25-0aa4-4de2-acbb-474d8f9911e9",
  "vnc_path": "/workflow/vnc/vnc.html",
  "message": "Browser streaming started."
}
```

### GET /workflow/events/{session_id}

**SSE stream:**

```
event: update
data: {"steps": [...], "results": [...], "error": null}

event: done
data: {"steps": [...], "results": [...], "error": null}
```

### GET /workflow/result/{session_id}

**Response:**
```json
{
  "steps": [
    {"tool": "browser_navigate", "params": {"url": "https://example.com"}},
    {"tool": "browser_type", "params": {"name": "q", "text": "gemma4"}},
    {"tool": "browser_press", "params": {"key": "Enter"}},
    {"tool": "browser_snapshot", "params": {}}
  ],
  "results": [
    "step_0: Navigated to https://example.com | title: Example Domain",
    "step_1: Typed 'gemma4' into q",
    "step_2: Pressed: Enter",
    "step_3: {...snapshot JSON...}"
  ],
  "error": null
}
```

### GET /workflow/vnc/{path}

Serves files from `/usr/share/novnc/` inside the container. Key files:

| Path                     | Purpose                          |
|--------------------------|---------------------------------|
| `/workflow/vnc/vnc.html` | noVNC entry point (iframe src)  |
| `/workflow/vnc/vnc.js`   | noVNC client JavaScript         |
| `/workflow/vnc/websockify.js` | WebSocket-to-VNC bridge JS  |

---

## Troubleshooting

### noVNC iframe shows black screen

1. **Chromium not on DISPLAY=:99** — `headless=False` must be set and `DISPLAY=:99` env var must be present
2. **x11vnc not reading :99** — check `docker compose logs backend` for `screen setup finished`
3. **Xvfb resolution mismatch** — Chromium must use the same 1920×1080 as Xvfb's `-screen 0 1920x1080x24`
4. **WebSocket proxy missing** — Vite must proxy `/vnc` with `ws: true`
5. **noVNC URL wrong** — the iframe `src` must include `?host=&port=6080&autoconnect=1`

**Debug command — check what x11vnc sees:**
```bash
docker compose exec backend xwininfo -root -tree -display :99
```
This lists all X11 windows. If Chromium is running headed, you should see a `Chromium` or `chrome` entry.

### Browser closes immediately

- The `finally` block in `agent_b` runs `await asyncio.sleep(2)` before closing
- To increase viewing time: change `asyncio.sleep(2)` to `asyncio.sleep(N)` for N seconds

### Workflow hangs on browser_click or browser_type

- `asyncio.wait_for(..., timeout=10.0)` wraps the Playwright call
- Per-step timeout in `agent_b` is 30 seconds
- Selector fallback chains log all attempted selectors so check backend logs for which ones were tried

### ERR_HTTP2_PROTOCOL_ERROR on some sites

Some sites (e.g., accuweather.com) block headless Chromium:
```
net::ERR_HTTP2_PROTOCOL_ERROR
```

Fixes applied:
- Extensive Chrome stealth args (`--disable-blink-features=AutomationControlled`, etc.)
- urllib fallback in `_fetch_url_fallback()` when navigation fails

### Session not found errors

Sessions live in `_sessions` which is process-local. If using multiple uvicorn workers, each has its own dict. The Docker setup runs a single uvicorn process, so this is not an issue.
