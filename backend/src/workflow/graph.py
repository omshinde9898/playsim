from langgraph.graph import StateGraph, END

from backend.src.workflow.agents import agent_a, agent_b
from backend.src.workflow.state import WorkflowState


builder = StateGraph(WorkflowState)

builder.add_node("agent_a", agent_a)
builder.add_node("agent_b", agent_b)

builder.set_entry_point("agent_a")
builder.add_edge("agent_a", "agent_b")
builder.add_edge("agent_b", END)

graph = builder.compile()
