"""Postgres connections and independently numbered module migrations."""

from importlib.metadata import version

from .migrate import MigrationError, Module, Runner
from .pool import Call, Pool

__version__ = version("mcp-dispatch-pg")
__all__ = ["Call", "MigrationError", "Module", "Pool", "Runner"]
