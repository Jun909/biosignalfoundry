from deepagents import CompiledSubAgent
from langchain.agents import create_agent
from pydantic import BaseModel, Field

from src.middleware import LoggingMiddleware


class MarketSentimentAgentOutput(BaseModel):
    analyst_view: str = Field(
        ..., description="Analyst recommendation consensus and how it is changing"
    )
    insider_activity: str = Field(..., description="Recent insider buying or selling")
    news_tone: str = Field(..., description="Tone and main themes of recent news")
    sentiment_level: str = Field(
        ..., description="Overall sentiment - Bullish | Neutral | Bearish | Unknown"
    )
    summary: str = Field(..., description="The summary of your findings")
    score: int = Field(..., description="Score from 1 - 10")


# Single source of truth for this subagent's tools: the builder uses it and the version
# registry fingerprints it (see SUBAGENT_TOOLS in src/biosignalfoundry.py). Empty for
# now: tools are added once their data providers have been validated.
MARKET_SENTIMENT_TOOLS: list = []


def build_market_sentiment_subagent(llm, system_prompt: str) -> CompiledSubAgent:
    agent = create_agent(
        model=llm,
        tools=MARKET_SENTIMENT_TOOLS,
        system_prompt=system_prompt,
        response_format=MarketSentimentAgentOutput,
        middleware=[LoggingMiddleware(agent_name="market_sentiment")],
    )
    return CompiledSubAgent(
        name="market_sentiment_agent",
        description="An agent that specializes in market sentiment towards biotech companies (analyst views, insider activity, news).",
        runnable=agent,
    )
