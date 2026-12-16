from deepagents import CompiledSubAgent
from langchain.agents import create_agent
from pydantic import BaseModel, Field

from src.middleware import LoggingMiddleware


class SecFilingsAgentOutput(BaseModel):
    liquidity_and_runway: str = Field(
        ..., description="Cash runway and any going-concern language"
    )
    financing_and_dilution: str = Field(
        ..., description="Planned or recent capital raises and dilution risk"
    )
    pipeline_disclosures: str = Field(
        ..., description="Programs, trial timelines and collaborations as filed"
    )
    recent_changes: str = Field(
        ..., description="What changed compared with the previous filing"
    )
    citations: list[str] = Field(
        ..., description="IDs of the filing passages that support the findings"
    )
    summary: str = Field(..., description="The summary of your findings")
    score: int = Field(..., description="Score from 1 - 10")


# Empty until filing retrieval (RAG) exists. Not used by any registered version yet.
SEC_FILINGS_TOOLS: list = []


def build_sec_filings_subagent(llm, system_prompt: str) -> CompiledSubAgent:
    agent = create_agent(
        model=llm,
        tools=SEC_FILINGS_TOOLS,
        system_prompt=system_prompt,
        response_format=SecFilingsAgentOutput,
        middleware=[LoggingMiddleware(agent_name="sec_filings")],
    )
    return CompiledSubAgent(
        name="sec_filings_agent",
        description="An agent that specializes in what a biotech company discloses in its SEC 10-K and 10-Q filings (liquidity, financing, pipeline, recent changes).",
        runnable=agent,
    )
