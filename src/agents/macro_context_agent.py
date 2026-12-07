from deepagents import CompiledSubAgent
from langchain.agents import create_agent
from pydantic import BaseModel, Field

from src.middleware import LoggingMiddleware


class MacroContextAgentOutput(BaseModel):
    rate_environment: str = Field(
        ..., description="Interest rate level and direction (policy rate, yields)"
    )
    inflation_trend: str = Field(..., description="Inflation level and direction")
    economic_backdrop: str = Field(
        ..., description="Growth and labour market conditions"
    )
    macro_regime: str = Field(
        ...,
        description="Overall backdrop for biotech - Supportive | Neutral | Restrictive | Unknown",
    )
    summary: str = Field(..., description="The summary of your findings")
    score: int = Field(..., description="Score from 1 - 10")


# Single source of truth for this subagent's tools: the builder uses it and the version
# registry fingerprints it (see SUBAGENT_TOOLS in src/biosignalfoundry.py). Empty for
# now: tools are added once their data providers have been validated.
MACRO_CONTEXT_TOOLS: list = []


def build_macro_context_subagent(llm, system_prompt: str) -> CompiledSubAgent:
    agent = create_agent(
        model=llm,
        tools=MACRO_CONTEXT_TOOLS,
        system_prompt=system_prompt,
        response_format=MacroContextAgentOutput,
        middleware=[LoggingMiddleware(agent_name="macro_context")],
    )
    return CompiledSubAgent(
        name="macro_context_agent",
        description="An agent that specializes in the macroeconomic backdrop for biotech stocks (interest rates, inflation, economic growth).",
        runnable=agent,
    )
