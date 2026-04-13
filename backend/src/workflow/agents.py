import asyncio
import json
import logging
import re
from typing import Any

from langchain_openai import ChatOpenAI

from backend.src.config import settings
from backend.src.workflow.state import WorkflowState

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# LLM factory
# ---------------------------------------------------------------------------

def _create_llm():
    return ChatOpenAI(
        model="gpt-4o-mini",
        api_key=settings.openai_api_key,
        temperature=0,
        timeout=30,
    )


def _create_validator_llm():
    return ChatOpenAI(
        model="gpt-4o-mini",
        api_key=settings.openai_api_key,
        temperature=0,
        timeout=15,
    )


# ---------------------------------------------------------------------------
# ToolUsageStore
# ---------------------------------------------------------------------------

class ToolUsageStore:
    def __init__(self):
        self._store: dict[str, dict[str, list[str]]] = {}

    def key(self, url: str, action: str) -> str:
        return f"{url}::{action}"

    def get(self, url: str, action: str) -> dict[str, list[str]]:
        return self._store.get(self.key(url, action), {"locators": [], "scripts": []})

    def put(self, url: str, action: str, locators: list[str], scripts: list[str]):
        k = self.key(url, action)
        existing = self._store.get(k, {"locators": [], "scripts": []})
        for loc in locators:
            if loc not in existing["locators"]:
                existing["locators"].append(loc)
        for scr in scripts:
            if scr not in existing["scripts"]:
                existing["scripts"].append(scr)
        self._store[k] = existing

    def clear(self):
        self._store.clear()


_tool_store = ToolUsageStore()


# ---------------------------------------------------------------------------
# Prior context builder
# ---------------------------------------------------------------------------

async def _build_prior_context(url: str, action: str) -> str:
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


# ---------------------------------------------------------------------------
# Step validation
# ---------------------------------------------------------------------------

VALIDATION_PROMPT = """You are a browser automation validator.

Review the step result and determine if it represents SUCCESS, FAILURE, or PARTIAL.

Step: {step}
Result: {result}

Respond with ONLY one word: SUCCESS, FAILURE, or PARTIAL"""


async def _validate_step(step: dict, result: str) -> str:
    llm = _create_validator_llm()
    prompt = VALIDATION_PROMPT.format(step=json.dumps(step), result=result)
    try:
        response = await llm.ainvoke(prompt)
        return response.content.strip().upper()
    except Exception as e:
        logger.warning(f"Validation LLM error: {e}")
        return "SUCCESS"


# ---------------------------------------------------------------------------
# MCP client config
# ---------------------------------------------------------------------------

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

# ---------------------------------------------------------------------------
# Agent A — preflight via MCP: navigate + snapshot + LLM planning
# ---------------------------------------------------------------------------

def agent_a(state: WorkflowState) -> WorkflowState:
    """
    Agent A: Preflight - use MCP browser to navigate headlessly,
    enumerate elements, and use LLM to plan execution steps.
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

            # Get accessible tabs/elements info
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
            "Available tools: browser_navigate, browser_snapshot, browser_click, browser_type, browser_pressKey, browser_getTitle, browser_runCode.\n"
            "IMPORTANT: browser_type params MUST include 'selector' (CSS selector or name attribute of input).\n"
            "IMPORTANT: browser_click params MUST include 'selector' for the element.\n"
            "IMPORTANT: browser_pressKey params MUST include 'key' (e.g., 'Enter').\n"
            "Use browser_runCode for complex actions not covered by simple tools.\n"
            "Output a complete plan as a JSON array of step objects with 'tool' and 'params' keys.\n"
            "Example: [{\"tool\": \"browser_navigate\", \"params\": {\"url\": \"https://example.com\"}}, {\"tool\": \"browser_type\", \"params\": {\"selector\": \"input[name='q']\", \"text\": \"llama\"}}, {\"tool\": \"browser_pressKey\", \"params\": {\"key\": \"Enter\"}}]"
        )

        steps = []
        try:
            response = await llm.ainvoke(plan_prompt)
            raw = response.content.strip()
            match = re.search(r"\[[\s\S]*\]", raw)
            if match:
                steps = json.loads(match.group(0))
        except Exception as e:
            logger.warning(f"Planning LLM error: {e}")
            steps = [{"tool": "browser_navigate", "params": {"url": url}}]

        # Ensure navigation is first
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


# ---------------------------------------------------------------------------
# Agent B — execute steps via MCPAgent
# ---------------------------------------------------------------------------

def agent_b(state: WorkflowState) -> WorkflowState:
    """
    Agent B: Execute planned steps using MCPAgent with headed browser
    visible via noVNC (Xvfb display :99).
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
            # Build execution prompt for MCPAgent
            execution_prompt = (
                f"You are a browser automation executor.\n"
                f"Target URL: {url}\n"
                f"Goal: {action}\n"
                f"Execute the following steps in order:\n"
                + json.dumps(steps, indent=2)
                + ("\n\n" + prior_ctx if prior_ctx else "")
            )

            # Stream step results
            step_idx = 0
            async for step in agent.stream(execution_prompt):
                if isinstance(step, str):
                    # Text output from agent
                    logger.info(f"[agent_b] text output: {step[:200]}")
                elif isinstance(step, tuple) and len(step) == 2:
                    action_obj, observation = step
                    if isinstance(action_obj, AgentAction):
                        tool_name = action_obj.tool
                        tool_input = action_obj.tool_input

                        logger.info(f"[agent_b] tool: {tool_name} -> {str(observation)[:100]}")

                        # Map back to step index
                        result_text = _extract_content(observation)
                        results.append(f"step_{step_idx}: {result_text}")

                        # Validate
                        validation = await _validate_step(
                            {"tool": tool_name, "params": tool_input},
                            result_text
                        )
                        logger.info(f"[agent_b] step {step_idx} validation: {validation}")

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


# ---------------------------------------------------------------------------
# Helper: extract content from MCP tool result
# ---------------------------------------------------------------------------

def _extract_content(result) -> str:
    """Extract readable text from MCP tool call result."""
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    try:
        # MCP results are usually TextContent or similar
        content = getattr(result, "content", None)
        if content is not None:
            if isinstance(content, list):
                return "\n".join(getattr(c, "text", str(c)) for c in content)
            return str(content)
    except Exception:
        pass
    return str(result)