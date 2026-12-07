"""Postgres connections and independently numbered module migrations."""

from importlib.metadata import version

from .content import (
    KEEP,
    Change,
    Conflict,
    Content,
    Embed,
    EmbedFailed,
    Link,
    LinkType,
    Record,
    Tagging,
    TreeHop,
    Vector,
)
from .migrate import MigrationError, Module, Runner
from .pool import Call, Holder, Pool

__version__ = version("mcp-dispatch-pg")
__all__ = ["Call", "Holder", "MigrationError", "Module", "Pool", "Runner"]

__all__ += [
    "KEEP",
    "Change",
    "Conflict",
    "Content",
    "Embed",
    "EmbedFailed",
    "Link",
    "LinkType",
    "Record",
    "Tagging",
    "TreeHop",
    "Vector",
]
