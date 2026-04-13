import pytest

from backend.src.workflow.graph import graph


@pytest.mark.asyncio
async def test_workflow_returns_navigate_step() -> None:
    """agent_a should always produce a browser_navigate as first step."""
    result = await graph.ainvoke(
        {
            "url": "https://example.com",
            "action_to_perform": "get the page title",
            "steps": [],
            "current_step_index": 0,
            "results": [],
            "error": None,
        }
    )
    assert result["steps"][0]["tool"] == "browser_navigate"
    assert result["error"] is None
