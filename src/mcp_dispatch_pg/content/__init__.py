"""Content operations hosts use in a caller-owned transaction."""

from ..read import LinkType as LinkType
from ._reads import _Reads
from ._types import KEEP as KEEP
from ._types import Change as Change
from ._types import Conflict as Conflict
from ._types import Embed as Embed
from ._types import EmbedFailed as EmbedFailed
from ._types import Link as Link
from ._types import Record as Record
from ._types import Tagging as Tagging
from ._types import TreeHop as TreeHop
from ._types import Vector as Vector
from ._writes import _Writes

__all__ = [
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


class Content(_Reads, _Writes):
    """Per-request reads and atomic writes, with the supplied viewer and groups."""
