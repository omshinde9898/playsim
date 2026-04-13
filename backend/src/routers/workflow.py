import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

logger = logging.getLogger(__name__)

from fastapi import APIRouter, BackgroundTasks, Response
from fastapi.responses import FileResponse
from sse_starlette.sse import EventSourceResponse

from backend.src.schemas import WorkflowTriggerRequest, WorkflowTriggerResponse
from backend.src.workflow.graph import graph

router = APIRouter(prefix="/workflow", tags=["workflow"])


@router.get("/vnc/{path:path}")
async def serve_novnc(path: str):
    """Serve noVNC static files from /usr/share/novnc."""
    import os
    safe_path = path.lstrip("/")
    file_path = os.path.join("/usr/share/novnc", safe_path)
    # Security: prevent path traversal
    if not file_path.startswith("/usr/share/novnc/") or ".." in safe_path:
        return Response(status_code=403)
    if not os.path.exists(file_path):
        return Response(status_code=404)
    return FileResponse(file_path)


@dataclass
class Session:
    session_id: str
    url: str
    action: str
    steps: list[dict] = field(default_factory=list)
    results: list[str] = field(default_factory=list)
    error: str | None = None
    done: bool = False
    page: Any = field(default=None)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)


# In-memory session store
_sessions: dict[str, Session] = {}


async def run_workflow_task(session_id: str):
    """Execute workflow in background, updating session as steps complete."""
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
        logger.info(f"[{session_id}] Graph done: steps={len(result.get('steps', []))}, results={len(result.get('results', []))}")
        session.steps = result.get("steps", [])
        session.results = result.get("results", [])
        session.error = result.get("error")
    except Exception as e:
        import traceback
        logger.error(f"[{session_id}] Workflow error: {e}\n{traceback.format_exc()}")
        session.error = str(e)
    finally:
        logger.info(f"[{session_id}] Workflow complete: done={session.done}, steps={len(session.steps)}, results={len(session.results)}")
        session.done = True


@router.post("/stream")
async def start_workflow_stream(
    request: WorkflowTriggerRequest,
    background_tasks: BackgroundTasks,
) -> dict:
    """
    Start a streaming workflow. Returns immediately with session_id and VNC URL.
    Browser runs headfully in Docker, streamed via noVNC.
    """
    session_id = str(uuid.uuid4())
    _sessions[session_id] = Session(
        session_id=session_id,
        url=request.url,
        action=request.action_to_perform,
    )

    # Start workflow in background — noVNC browser stream starts automatically
    # since the browser is launched headful and x11vnc captures the screen
    background_tasks.add_task(run_workflow_task, session_id)

    # VNC path — frontend appends ?host=<window.location.hostname>&port=6080
    return {
        "session_id": session_id,
        "vnc_path": "/workflow/vnc/vnc.html",
        "message": "Browser streaming started.",
    }


@router.get("/events/{session_id}")
async def workflow_events(session_id: str):
    """SSE stream for live workflow execution updates."""

    async def event_generator() -> AsyncIterator[dict]:
        last_results_len = 0
        last_steps_len = 0

        for _ in range(300):  # max 5 min at 1s intervals
            await asyncio.sleep(1)

            session = _sessions.get(session_id)
            if session is None:
                yield {"event": "error", "data": json.dumps({"message": "Session not found"})}
                break

            # Only send update if something changed
            if len(session.results) != last_results_len or len(session.steps) != last_steps_len:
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


@router.get("/result/{session_id}", response_model=WorkflowTriggerResponse)
async def get_workflow_result(session_id: str) -> WorkflowTriggerResponse:
    """Get final workflow result."""
    session = _sessions.get(session_id)
    if session is None:
        return WorkflowTriggerResponse(steps=[], results=[], error="Session not found")
    return WorkflowTriggerResponse(
        steps=session.steps,
        results=session.results,
        error=session.error,
    )


# Keep original /run endpoint for headless workflows
@router.post("/run", response_model=WorkflowTriggerResponse)
async def run_workflow(request: WorkflowTriggerRequest) -> WorkflowTriggerResponse:
    result = await graph.ainvoke(
        {
            "url": request.url,
            "action_to_perform": request.action_to_perform,
            "steps": [],
            "current_step_index": 0,
            "results": [],
            "error": None,
            "page": None,
        }
    )
    return WorkflowTriggerResponse(
        steps=result["steps"],
        results=result["results"],
        error=result["error"],
    )
