"""Effect classes, autonomy levels, vault zones and the tool spec."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class Effect(StrEnum):
    READ = "read"
    INTERNAL = "internal"
    VISIBLE = "visible"
    EXTERNAL = "external"


class Autonomy(StrEnum):
    AUTO = "auto"
    NOTIFY = "notify"
    ASK = "ask"
    NEVER = "never"


_RANK: dict[Autonomy, int] = {
    Autonomy.AUTO: 0,
    Autonomy.NOTIFY: 1,
    Autonomy.ASK: 2,
    Autonomy.NEVER: 3,
}


def stricter(a: Autonomy, b: Autonomy) -> Autonomy:
    """Return the more restrictive of two autonomy levels."""
    return a if _RANK[a] >= _RANK[b] else b


class Zone(StrEnum):
    INBOX = "inbox"
    RAW = "raw"
    CALLS = "calls"
    TOPICS = "topics"
    KNOWLEDGE = "knowledge"
    IDEAS = "ideas"
    PROJECTS = "projects"
    PEOPLE = "people"
    WORK = "work"
    DOCUMENTS = "documents"
    ANSWERS = "answers"
    DRAWINGS = "drawings"
    ARCHIVE = "archive"
    # A team vault keeps these as their own zones: a shared repository reads very differently from
    # one person's notes, and "where is the postmortem" has to have one answer.
    SYSTEMS = "systems"
    INCIDENTS = "incidents"
    DECISIONS = "decisions"
    RUNBOOKS = "runbooks"
    BRAIN = "_brain"
    META = "_meta"


# A personal vault does not have the four team zones: requiring them everywhere would force an
# empty folder on every brain. A schema maps what its vault has, and nothing else is demanded.
PERSONAL_ZONES: frozenset[Zone] = frozenset(Zone) - {
    Zone.SYSTEMS,
    Zone.INCIDENTS,
    Zone.DECISIONS,
    Zone.RUNBOOKS,
}


FRONTMATTER_KEYS: frozenset[str] = frozenset(
    {
        "type",
        "created",
        "updated",
        "tags",
        "domain",
        "share",
        "sources",
        "confidence",
        "contested",
        "trust",
        "status",
        "date",
        "start",
        "participants",
        "organizer",
        "event",
        "audio",
        "transcript",
        "category",
        "parties",
        "issued",
        "expires",
        "original",
        "original_sha256",
        "project",
        "jira",
        "due",
        "index",
        "job",
    }
)


class ToolSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    description: str
    params: type[BaseModel]
    effect: Effect
    autonomy: Autonomy
    hosts: tuple[str, ...] = ()
    credentials: tuple[str, ...] = ()
    # The result carries content written by someone other than the user: mail, web, a calendar
    # description, another brain's answer.
    taints_untrusted: bool = False
    # The result carries private data: vault notes, documents, mail.
    taints_private: bool = False
    # One line for the approval card, with `{arg}`, `{arg|fallback}` and `{list_arg:key}` taken
    # from the call's arguments, for example "Create branch `{name}` in {repo|the default repo}".
    approval: str = ""
    # The tool reads a chat attachment by file name: brain_guard copies that file out of Hermes'
    # cache into the attachment volume before the call, and only then.
    takes_attachment: bool = False
    # The call changes something the owner cares about and is decided by brain_guard's reviewer,
    # which lets it run only when the owner's own messages ask for it.
    reviewed: bool = False
    # The call downloads the URLs it is given. Once the session read private data, each must be one
    # the owner typed or one a web search returned, whole: brain_guard blocks anything else.
    user_urls_only: bool = False
