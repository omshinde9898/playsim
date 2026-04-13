# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Full-stack browser automation app. React frontend + FastAPI backend with LangGraph + Playwright.

## Stack

- **Frontend**: React 18 + Vite + Tailwind CSS + TypeScript
- **Backend**: Python 3.11, FastAPI, Uvicorn
- **Database**: PostgreSQL 16 via SQLAlchemy 2.0 (async via asyncpg)
- **Browser**: Playwright Python SDK (Chromium headful via Xvfb + noVNC streaming, or headless)
- **Browser Streaming**: Xvfb (virtual display :99) + x11vnc + noVNC/websockify — browser GUI streamed to frontend via noVNC iframe
- **AI**: LangGraph (state graph workflow)
- **Testing**: pytest, pytest-asyncio, httpx

## Commands

```bash
# Full stack (frontend + backend + DB)
docker compose build
docker compose up -d

# Frontend (dev, port 3000)
cd frontend && npm install && npm run dev

# Backend (dev, port 8000)
cd backend && uv pip install -e ".[dev]"

# Backend tests
pytest

# Run a single test
pytest backend/tests/test_health.py
```

## Services

| Service | URL | Description |
|---------|-----|-------------|
| frontend | http://localhost:3000 | React SPA |
| backend | http://localhost:8000 | FastAPI |
| db | internal:5432 | PostgreSQL |

## Architecture

```
backend/
├── src/
│   ├── main.py          # FastAPI app factory, CORS middleware
│   ├── config.py        # Settings via pydantic-settings (env vars)
│   ├── database.py      # Async SQLAlchemy engine + session factory
│   ├── models.py        # SQLAlchemy models
│   ├── schemas.py       # Pydantic request/response schemas
│   ├── routers/         # Route modules
│   └── workflow/        # LangGraph state graph
│       ├── state.py     # WorkflowState TypedDict
│       ├── agents.py    # agent_a (parser), agent_b (Playwright executor)
│       └── graph.py     # StateGraph: agent_a → loop(agent_b) → END
├── tests/
├── pyproject.toml
└── Dockerfile

frontend/
├── src/
│   ├── App.tsx
│   └── components/
│       └── WorkflowRunner.tsx   # URL + action input, results display
├── index.html
├── package.json
├── vite.config.ts
└── Dockerfile
```

## API

- **POST /workflow/run** — `{"url", "action_to_perform"}` → `{"steps", "results", "error"}` (headless, synchronous)
- **POST /workflow/stream** — `{"url", "action_to_perform"}` → `{"session_id", "vnc_path", "message"}` (headful, background, returns immediately)
- **GET /workflow/events/{session_id}** — SSE stream of workflow step updates
- **GET /workflow/result/{session_id}** — final workflow result for a session
- **GET /workflow/vnc/{path}** — serves noVNC static files from `/usr/share/novnc`
- CORS: open (allow all origins for development)

## Key Conventions

- Backend route handlers are async
- `agent_a` (async) preflights headlessly, enumerates elements, uses GPT-4o-mini to plan steps
- `agent_b` (async) executes all planned steps in a single invocation with its own headed Chromium browser launched via Playwright — it does NOT loop or reuse a page across multiple graph invocations
- LangGraph graph is linear: `agent_a → agent_b → END` (no conditional loop edges)
- Available tools: `browser_navigate`, `browser_snapshot`, `browser_click`, `browser_type`, `browser_press`, `browser_get_title`
- `browser_navigate` skips re-navigation if already on the correct URL
- `browser_type` uses `page.fill()` with name or CSS selector fallback chain
- `browser_click` tries aria-label → accessible-name → text selector → link fallback chain
- Playwright browser runs headful via Xvfb display `:99` with noVNC streaming (streaming mode) or headless (run mode)
- Sites blocking headless Chrome (ERR_HTTP2_PROTOCOL_ERROR) get a urllib fallback response
- Streaming workflow (`/workflow/stream`) runs browser headful, serves noVNC at port 6080, frontend embeds noVNC iframe during execution
- `reset_browser()` must be called between workflow runs to close the headful browser
- Frontend calls `VITE_API_URL` env var for the backend URL (defaults to `http://localhost:8000`)
