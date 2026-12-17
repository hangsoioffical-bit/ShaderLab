"""Tool registry: one source of truth for the CLI and the MCP server."""

from __future__ import annotations

import inspect
import typing
from dataclasses import dataclass
from typing import Any, Callable

from .api import ShaderLab, ToolMeta


@dataclass
class ToolEntry:
    meta: ToolMeta
    method: Callable[..., dict]
    signature: inspect.Signature  # bound signature with resolved annotations (no self)


def tool_entries(lab: ShaderLab) -> list[ToolEntry]:
    out = []
    for name in sorted(dir(type(lab))):
        attr = getattr(type(lab), name)
        meta = getattr(attr, "tool_meta", None)
        if meta is None:
            continue
        bound = getattr(lab, name)
        hints = typing.get_type_hints(attr, include_extras=True)
        sig = inspect.signature(bound)
        params = [p.replace(annotation=hints.get(p.name, p.annotation)) for p in sig.parameters.values()]
        out.append(ToolEntry(meta=meta, method=bound, signature=sig.replace(parameters=params)))
    return out


def describe_param(annotation: Any) -> tuple[Any, str]:
    """Return (base type, description) for an Annotated[...] parameter."""
    desc = ""
    if typing.get_origin(annotation) is typing.Annotated:
        base, *extras = typing.get_args(annotation)
        for e in extras:
            d = getattr(e, "description", None)
            if d:
                desc = d
        return base, desc
    return annotation, desc
