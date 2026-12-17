"""Command-line interface. Every tool is a subcommand; output is one JSON envelope.

    shaderlab get_capabilities
    shaderlab generate_test_case --seed 7
    shaderlab execute_test_case --testcase-id tc_... --args '["-O0"]' --mode standard
    shaderlab create_test_case --testcase @case.json
    shaderlab tools            # list tools and their side effects

List / dict parameters take JSON, or @path to a JSON file. Exit code is 0 when the
tool ran (whatever the verdict), 1 when it returned status "error", 2 on usage errors.
"""

from __future__ import annotations

import argparse
import json
import sys
import types
import typing
from pathlib import Path
from typing import Any

from . import __version__, envelope
from .api import REPO_ROOT, ShaderLab
from .registry import ToolEntry, describe_param, tool_entries


def _unwrap_optional(tp: Any) -> Any:
    origin = typing.get_origin(tp)
    if origin in (typing.Union, types.UnionType):
        args = [a for a in typing.get_args(tp) if a is not type(None)]
        if len(args) == 1:
            return args[0]
    return tp


MAX_ARG_FILE = 32 * 1024 * 1024


def _read_arg_file(name: str) -> str:
    """Read an @file argument: a .json file under the current directory or the repository, never echoed back."""
    p = Path(name).resolve()
    roots = [Path.cwd().resolve(), REPO_ROOT.resolve()]
    if not any(p.is_relative_to(r) for r in roots):
        raise argparse.ArgumentTypeError("@file must be inside the current directory or the ShaderLab repository")
    if p.suffix.lower() != ".json":
        raise argparse.ArgumentTypeError("@file must be a .json file")
    if not p.is_file():
        raise argparse.ArgumentTypeError(f"no such file: {p.name}")
    if p.stat().st_size > MAX_ARG_FILE:
        raise argparse.ArgumentTypeError("@file is larger than 32 MiB")
    return p.read_text(encoding="utf-8")


def _json_arg(text: str) -> Any:
    if text.startswith("@"):
        try:
            return json.loads(_read_arg_file(text[1:]))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise argparse.ArgumentTypeError("@file is not valid UTF-8 JSON") from None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Convenience: comma-separated strings for list[str] parameters.
        return [s for s in text.split(",") if s]


def _add_tool_parser(sub: argparse._SubParsersAction, entry: ToolEntry) -> None:
    p = sub.add_parser(entry.meta.name, aliases=[entry.meta.name.replace("_", "-")], help=entry.meta.description,
                       description=entry.meta.description)
    for name, param in entry.signature.parameters.items():
        base, desc = describe_param(param.annotation)
        base = _unwrap_optional(base)
        flag = "--" + name.replace("_", "-")
        required = param.default is param.empty
        kwargs: dict[str, Any] = {"dest": name, "help": desc or None}
        if not required:
            kwargs["default"] = param.default
        else:
            kwargs["required"] = True
        if typing.get_origin(base) is typing.Literal:
            kwargs["choices"] = list(typing.get_args(base))
        elif base is bool:
            kwargs["action"] = argparse.BooleanOptionalAction
        elif base is int:
            kwargs["type"] = int
        elif base is str:
            kwargs["type"] = str
        else:  # list / dict -> JSON
            kwargs["type"] = _json_arg
            kwargs["metavar"] = "JSON|@file"
        p.add_argument(flag, **kwargs)
    p.set_defaults(_entry=entry)


def build_parser(lab: ShaderLab) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="shaderlab", description="ShaderLab: agent-native shader compiler correctness toolkit")
    parser.add_argument("--version", action="version", version=f"shaderlab {__version__}")
    parser.add_argument("--pretty", action="store_true", help="indent JSON output")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("tools", help="list tools, side effects and descriptions")
    for entry in tool_entries(lab):
        _add_tool_parser(sub, entry)
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    home = None
    if "--home" in argv:  # global option, parsed before building tool parsers
        i = argv.index("--home")
        home = argv[i + 1]
        del argv[i: i + 2]
    lab = ShaderLab(home=home)
    try:
        parser = build_parser(lab)
        ns = parser.parse_args(argv)
        if ns.command == "tools":
            rows = [{"name": e.meta.name, "read_only": e.meta.read_only, "idempotent": e.meta.idempotent,
                     "description": e.meta.description} for e in tool_entries(lab)]
            print(json.dumps(rows, indent=1 if ns.pretty else None))
            return 0
        entry: ToolEntry = ns._entry
        kwargs = {name: getattr(ns, name) for name in entry.signature.parameters}
        result = entry.method(**kwargs)
        print(json.dumps(result, indent=1, ensure_ascii=False) if ns.pretty else envelope.dumps(result))
        return 0 if result.get("status") == "ok" else 1
    finally:
        lab.close()


if __name__ == "__main__":
    sys.exit(main())
