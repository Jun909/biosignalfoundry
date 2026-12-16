import asyncio

from langchain_core.callbacks import AsyncCallbackHandler

TOOL_LABELS: dict[str, str] = {
    "get_company_profile": "Fetching company profile",
    "get_income_statement_annual": "Fetching annual income statement",
    "financial_health_agent": "Running financial health analysis",
    "get_fda_approvals": "Fetching FDA approval history",
    "get_fda_complete_response_letters": "Fetching FDA complete response letters",
    "get_recent_8k_events": "Fetching recent SEC 8-K events",
    "clinical_pipeline_agent": "Running clinical pipeline analysis",
    "get_analyst_recommendations": "Fetching analyst recommendations",
    "get_insider_transactions": "Fetching insider transactions",
    "get_recent_company_news": "Fetching recent company news",
    "get_short_interest": "Fetching short interest",
    "market_sentiment_agent": "Running market sentiment analysis",
    "get_rate_environment": "Fetching interest rate environment",
    "get_inflation_trend": "Fetching inflation trend",
    "get_economic_backdrop": "Fetching economic backdrop",
    "get_financing_conditions": "Fetching financing conditions",
    "macro_context_agent": "Running macro context analysis",
    "sec_filings_agent": "Reading SEC filings",
}


class StreamingProgressCallback(AsyncCallbackHandler):
    def __init__(self, queue: asyncio.Queue):
        self.queue = queue

    async def on_tool_start(self, serialized: dict, input_str: str, **kwargs) -> None:
        name = serialized.get("name", "")  # serialized returns the name of the tool
        label = TOOL_LABELS.get(name, f"Running {name}...")
        await self.queue.put({"type": "progress", "message": label})
