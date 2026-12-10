"""
Registry of named system versions (v1.0.0, v1.0.1, ...) used by paper trading.

A version is a *configuration*: which subagents are enabled, which prompts they
use, and which LLM runs them. The label is the identifier; the git SHA recorded
at registration is metadata only. Versions are defined here, in code, so adding
one is an ordinary reviewed commit.

Once a version has paper trades it must not change. Two checks enforce that:

* ``verify_prompts``   — the hash of the prompts a version names must equal the
                         ``prompt_hash`` pinned in its config, so editing a prompt
                         file in place fails loudly. To change a prompt, copy it
                         under a new name in ``versioning.PROMPTS`` and register a
                         new version.
* ``register_version`` — writes the config to ``system_versions`` on first use and
                         refuses to continue if the stored config later differs.

A version captures configuration, prompts and the tool *interfaces* (names, descriptions,
argument schemas, pinned by ``tool_hash`` and checked by ``verify_tools``), not tool
code: a bug fix in a shared tool's implementation applies to every version run afterwards. ``git_sha`` on the row records which
commit first registered it.

This module deliberately imports no agent or LLM code. Turning a config into a
running agent is the job of the agent factory (``build_agent``), which also checks
that every subagent a version names has a builder.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.tool_manifest import tool_hash, tool_names
from src.core.versioning import PROMPTS, git_sha, prompt_hash
from src.evaluation.models import SystemVersion


class VersionError(Exception):
    """Base class for version registry errors."""


class UnknownVersion(VersionError):
    pass


class VersionDrift(VersionError):
    """A registered version's prompts or config no longer match what was recorded."""


class LLMConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: str
    model: str
    temperature: float


class VersionConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    description: str
    # Prompt names are keys of ``versioning.PROMPTS``.
    supervisor_prompt: str
    # Enabled subagent name -> the prompt name it uses.
    subagents: dict[str, str]
    llm: LLMConfig
    # Enabled subagent name -> names of the tools it exposes to the LLM. Declared here
    # so the stored config says what the version could call; ``verify_tools`` checks
    # it against the real tools when the agent is built.
    tools: dict[str, tuple[str, ...]]
    # Hash of every prompt this version uses, pinned so an in-place edit is detected.
    prompt_hash: str = Field(min_length=8, max_length=8)
    # Hash of the name, description and argument schema of every tool above, pinned
    # so editing what the LLM sees of a tool is detected like a prompt edit.
    tool_hash: str = Field(min_length=8, max_length=8)

    @property
    def prompt_names(self) -> tuple[str, ...]:
        return tuple(sorted({self.supervisor_prompt, *self.subagents.values()}))

    def snapshot(self) -> dict:
        """The JSON stored in ``system_versions.config``. Excludes the description,
        which is documentation and may be reworded without changing behaviour."""
        return self.model_dump(mode="json", exclude={"description"})


VERSIONS: dict[str, VersionConfig] = {
    "v1.0.0": VersionConfig(
        description="Baseline: supervisor + financial health subagent only",
        supervisor_prompt="biosignalfoundry",
        subagents={"financial_health": "financial_health_agent"},
        llm=LLMConfig(provider="deepseek", model="deepseek-chat", temperature=0.1),
        tools={
            "financial_health": ("get_company_profile", "get_income_statement_annual")
        },
        prompt_hash="aa847f50",
        tool_hash="74f2e54c",
    ),
    "v2.0.0": VersionConfig(
        description="v2.0.0: v1.0.0 + clinical_pipeline subagent",
        supervisor_prompt="biosignalfoundry_v2",
        subagents={
            "financial_health": "financial_health_agent",
            "clinical_pipeline": "clinical_pipeline_agent",
        },
        llm=LLMConfig(provider="deepseek", model="deepseek-chat", temperature=0.1),
        tools={
            "financial_health": ("get_company_profile", "get_income_statement_annual"),
            "clinical_pipeline": (
                "get_fda_approvals",
                "get_fda_complete_response_letters",
                "get_recent_8k_events",
            ),
        },
        prompt_hash="228d9937",
        tool_hash="e2bd07c5",
    ),
    "v3.0.0": VersionConfig(
        description="v3.0.0: v2.0.0 + market_sentiment subagent",
        supervisor_prompt="biosignalfoundry_v3",
        subagents={
            "financial_health": "financial_health_agent",
            "clinical_pipeline": "clinical_pipeline_agent",
            "market_sentiment": "market_sentiment_agent",
        },
        llm=LLMConfig(provider="deepseek", model="deepseek-chat", temperature=0.1),
        tools={
            "financial_health": ("get_company_profile", "get_income_statement_annual"),
            "clinical_pipeline": (
                "get_fda_approvals",
                "get_fda_complete_response_letters",
                "get_recent_8k_events",
            ),
            "market_sentiment": (
                "get_analyst_recommendations",
                "get_insider_transactions",
                "get_recent_company_news",
                "get_short_interest",
            ),
        },
        prompt_hash="b137be27",
        tool_hash="18f48e6d",
    ),
    "v4.0.0": VersionConfig(
        description="v4.0.0: v3.0.0 + macro_context subagent",
        supervisor_prompt="biosignalfoundry_v4",
        subagents={
            "financial_health": "financial_health_agent",
            "clinical_pipeline": "clinical_pipeline_agent",
            "market_sentiment": "market_sentiment_agent",
            "macro_context": "macro_context_agent",
        },
        llm=LLMConfig(provider="deepseek", model="deepseek-chat", temperature=0.1),
        tools={
            "financial_health": ("get_company_profile", "get_income_statement_annual"),
            "clinical_pipeline": (
                "get_fda_approvals",
                "get_fda_complete_response_letters",
                "get_recent_8k_events",
            ),
            "market_sentiment": (
                "get_analyst_recommendations",
                "get_insider_transactions",
                "get_recent_company_news",
                "get_short_interest",
            ),
            "macro_context": (
                "get_rate_environment",
                "get_inflation_trend",
                "get_economic_backdrop",
                "get_financing_conditions",
            ),
        },
        prompt_hash="f16cb2dc",
        tool_hash="b2574d46",
    ),
}

# Version the API serves. Include the label in the /analyze cache key so changing
# this cannot return a decision made by the previous default.
DEFAULT_VERSION = "v1.0.0"


def _validate_registry() -> None:
    for label, config in VERSIONS.items():
        missing_prompts = set(config.prompt_names) - PROMPTS.keys()
        if missing_prompts:
            raise VersionError(
                f"{label}: prompts {sorted(missing_prompts)} are not in "
                "versioning.PROMPTS"
            )
        if config.tools.keys() != config.subagents.keys():
            raise VersionError(
                f"{label}: `tools` must declare tools for exactly the enabled "
                f"subagents {sorted(config.subagents)}, got {sorted(config.tools)}"
            )
    if DEFAULT_VERSION not in VERSIONS:
        raise VersionError(f"DEFAULT_VERSION {DEFAULT_VERSION!r} is not registered")


_validate_registry()


def get_version(label: str) -> VersionConfig:
    try:
        return VERSIONS[label]
    except KeyError:
        raise UnknownVersion(
            f"Unknown version {label!r}. Available: {', '.join(VERSIONS)}"
        ) from None


def resolve_labels(spec: str) -> list[str]:
    """Parse a CLI value: ``all`` or comma-separated labels (``v1.0.0,v1.0.1``)."""
    if spec.strip().lower() == "all":
        return list(VERSIONS)
    labels = [part.strip() for part in spec.split(",") if part.strip()]
    if not labels:
        raise UnknownVersion("No versions given")
    for label in labels:
        get_version(label)
    return list(dict.fromkeys(labels))


def current_prompt_hash(label: str) -> str:
    config = get_version(label)
    return prompt_hash({name: PROMPTS[name] for name in config.prompt_names})


def verify_prompts(label: str) -> None:
    """Raise ``VersionDrift`` if the prompts a version uses were edited in place."""
    expected = get_version(label).prompt_hash
    actual = current_prompt_hash(label)
    if actual != expected:
        raise VersionDrift(
            f"Prompts for {label} changed (hash {actual}, pinned {expected}). "
            "Copy the edited prompt under a new name in versioning.PROMPTS and "
            "register a new version instead of changing this one."
        )


def verify_tools(label: str, tools_by_subagent: Mapping[str, Sequence[Any]]) -> None:
    """Raise if the tools a version's subagents really expose differ from its config.

    ``tools_by_subagent`` maps subagent name to its tool objects (the agent factory
    owns this; the registry imports no agent code). Checks the declared tool names,
    then the pinned interface hash (name, description, argument schema).
    """
    config = get_version(label)
    missing = config.subagents.keys() - tools_by_subagent.keys()
    if missing:
        raise VersionError(
            f"{label}: no tools registered for subagents {sorted(missing)}"
        )
    actual = {name: tools_by_subagent[name] for name in config.subagents}

    for name, tools in actual.items():
        declared = tuple(sorted(config.tools.get(name, ())))
        if declared != tool_names(tools):
            raise VersionDrift(
                f"Tools for {label}/{name} are {list(tool_names(tools))} but the "
                f"version declares {list(declared)}. Give the subagent a new name and "
                "register a new version instead of changing this one."
            )

    actual_hash = tool_hash(actual)
    if actual_hash != config.tool_hash:
        raise VersionDrift(
            f"Tool interfaces for {label} changed (hash {actual_hash}, pinned "
            f"{config.tool_hash}). A tool's name, description or arguments were "
            "edited in place; give the subagent a new name and register a new "
            "version instead of changing this one."
        )


async def register_version(session: AsyncSession, label: str) -> SystemVersion:
    """Ensure ``label`` exists in ``system_versions`` and still matches its config.

    Inserts the row on first use. If it already exists with a different config or
    prompt hash, raises ``VersionDrift``. The caller is responsible for committing.
    """
    config = get_version(label)
    verify_prompts(label)

    row = await session.get(SystemVersion, label)
    if row is None:
        row = SystemVersion(
            label=label,
            description=config.description,
            config=config.snapshot(),
            git_sha=git_sha(),
            prompt_hash=config.prompt_hash,
        )
        session.add(row)
        await session.flush()
        return row

    if row.config != config.snapshot() or row.prompt_hash != config.prompt_hash:
        raise VersionDrift(
            f"{label} is already registered with a different configuration. "
            "Register a new version label instead of changing an existing one."
        )
    return row
