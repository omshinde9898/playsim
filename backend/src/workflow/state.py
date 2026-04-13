from typing import Any, TypedDict


class WorkflowState(TypedDict):
    url: str
    action_to_perform: str
    steps: list[dict[str, Any]]
    current_step_index: int
    results: list[str]
    error: str | None
    page: Any
