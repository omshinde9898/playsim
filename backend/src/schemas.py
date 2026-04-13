from pydantic import BaseModel


class WorkflowTriggerRequest(BaseModel):
    url: str
    action_to_perform: str


class WorkflowTriggerResponse(BaseModel):
    steps: list[dict]
    results: list[str]
    error: str | None
