"""DXC toolchain discovery, provenance and bounded compilation.

Compilation is a separate property from validity: we always compile with
``-Vd`` (validation disabled) and run the DXIL validator as its own stage, so
"DXC emitted a container" and "the container is valid DXIL" are reported
independently.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .errors import E_INPUT, E_LIMIT, E_NOT_FOUND, E_POLICY, E_TOOLCHAIN, ShaderLabError
from .sandbox import run_bounded
from .store import canonical_json

PROFILE_RE = re.compile(r"^cs_6_[0-9]$")
ENTRY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
DIAG_RE = re.compile(r"^(?P<file>[^\r\n]+?):(?P<line>\d+):(?P<col>\d+): (?P<sev>fatal error|error|warning|note|remark): (?P<msg>.*)$")

# Preprocessor policy. A regex for "#include" is not enough: DXC also honours
# "/**/#include", "#\<newline>include", bare-CR line ends and comments inside a
# directive (all verified against DXC 1.9). We therefore allow-list directive
# names and check every "#" in several normalisations of the source.
ALLOWED_DIRECTIVES = frozenset({"define", "undef", "if", "ifdef", "ifndef", "elif", "else", "endif", "error", "warning", "pragma"})
ALLOWED_PRAGMAS = frozenset({"once", "pack_matrix", "warning", "message", "region", "endregion", "def", "push_macro", "pop_macro"})
_FORBIDDEN_IDENT_RE = re.compile(r"(?<![\w$])(_Pragma|__pragma|__has_include|__has_include_next)(?![\w$])")
_SPLICE_RE = re.compile(r"\\[ \t\f\v]*\n")
_NAME_RE = re.compile(r"[\w$\\]+")
_PSEUDO_FILE_RE = re.compile(r"^<[^<>]+>$")  # <command line>, <built-in>, <scratch space>
_BOM = chr(0xFEFF)

# Compile options an agent may pass. Anything that writes files, reads include
# paths, or changes the output kind is rejected.
FLAG_ARGS = {
    "-O0", "-O1", "-O2", "-O3", "-Od",
    "-Zpr", "-Zpc", "-Gis", "-Ges", "-Gec", "-Gfa", "-Gfp",
    "-WX", "-no-warnings", "-enable-16bit-types", "-all-resources-bound",
    "-res-may-alias", "-no-legacy-cbuf-layout", "-strict-udt-casting",
}
VALUE_ARGS = {
    "-HV": re.compile(r"^(2016|2017|2018|2021|202x)$"),
    "-denorm": re.compile(r"^(any|preserve|ftz)$"),
    "-D": re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}(=[A-Za-z0-9_.+\-]{0,64})?$"),
}
WNO_RE = re.compile(r"^-Wno-[a-z0-9\-]{1,64}$")


def sanitize_args(args: list[str] | None, max_args: int) -> list[str]:
    if not args:
        return []
    if len(args) > max_args:
        raise ShaderLabError(E_LIMIT, f"at most {max_args} compile args allowed")
    out: list[str] = []
    i = 0
    while i < len(args):
        a = str(args[i])
        if a in FLAG_ARGS or WNO_RE.match(a):
            out.append(a)
        elif a in VALUE_ARGS:
            if i + 1 >= len(args) or not VALUE_ARGS[a].match(str(args[i + 1])):
                raise ShaderLabError(E_INPUT, f"bad value for {a}")
            out += [a, str(args[i + 1])]
            i += 1
        elif a.startswith("-D") and VALUE_ARGS["-D"].match(a[2:]):
            out += ["-D", a[2:]]
        else:
            raise ShaderLabError(
                E_POLICY,
                f"compile arg {a[:32]!r} is not allowed",
                "allowed: " + " ".join(sorted(FLAG_ARGS)) + " -HV <v> -denorm <m> -D NAME[=V] -Wno-<w>",
            )
        i += 1
    return out


def check_source(source: str, max_bytes: int) -> None:
    if not isinstance(source, str) or not source.strip():
        raise ShaderLabError(E_INPUT, "shader source is empty")
    if len(source.encode("utf-8")) > max_bytes:
        raise ShaderLabError(E_LIMIT, f"shader source exceeds {max_bytes} bytes")
    if "\x00" in source:
        raise ShaderLabError(E_INPUT, "shader source contains NUL bytes")
    problems = preprocessor_violations(source)
    if problems:
        # Include handling (and file probes) could read local files into diagnostics.
        raise ShaderLabError(
            E_POLICY,
            "shader source uses preprocessor features that are not allowed: " + "; ".join(problems[:3]),
            "inline any included code; allowed directives: #" + " #".join(sorted(ALLOWED_DIRECTIVES))
            + "; allowed pragmas: " + " ".join(sorted(ALLOWED_PRAGMAS))
            + ". The check also applies inside comments and strings.",
        )


def _source_variants(source: str):
    """Normalisations a C preprocessor might apply: line ends, splices, optional trigraphs/digraphs."""
    text = source.lstrip(_BOM).replace("\r\n", "\n").replace("\r", "\n")
    for trigraphs in (False, True):
        t = text.replace("??/", "\\").replace("??=", "#") if trigraphs else text
        t = _SPLICE_RE.sub("", t)
        yield t
        yield t.replace("%:", "#")


def _skip_insignificant(t: str, j: int) -> int:
    n = len(t)
    while j < n:
        if t[j].isspace() or t[j] == "\x00":
            j += 1
        elif t.startswith("/*", j):
            k = t.find("*/", j + 2)
            j = n if k < 0 else k + 2
        elif t.startswith("//", j):
            k = t.find("\n", j + 2)
            j = n if k < 0 else k + 1
        else:
            break
    return j


def _directive_positions(t: str, literals: bool):
    """Yield the index of every "#" that may start a directive: the first token of a line.

    Over-approximation on purpose: a block comment that contains a newline counts as a
    line start (clang is stricter). With ``literals`` the scan skips string and character
    literals (they end at a newline, so they can never hide a line start); without it,
    quotes are ordinary characters. Callers check both scans, so a mismatch between this
    lexer and DXC's in either direction cannot hide a directive.
    """
    n, j, at_start = len(t), 0, True
    while j < n:
        c = t[j]
        if c == "\n":
            at_start, j = True, j + 1
        elif c.isspace() or c == "\x00":
            j += 1
        elif t.startswith("/*", j):
            k = t.find("*/", j + 2)
            end = n if k < 0 else k + 2
            if "\n" in t[j:end]:
                at_start = True
            j = end
        elif t.startswith("//", j):
            k = t.find("\n", j + 2)
            j = n if k < 0 else k
        elif c == "#":
            if at_start:
                yield j
            at_start, j = False, j + 1
        elif literals and c in "\"'":
            k = j + 1
            while k < n and t[k] != c and t[k] != "\n":
                k += 2 if t[k] == "\\" else 1
            at_start, j = False, min(k + 1, n) if k < n and t[k] == c else k
        else:
            at_start, j = False, j + 1


def preprocessor_violations(source: str) -> list[str]:
    """Over-approximate check: every "#" that may start a directive must name an allowed one.

    Checked in several normalisations of the source (line ends, splices, trigraphs,
    digraphs) and with two lexing assumptions. "#" in the middle of a line (the
    stringize and token-paste operators) cannot start a directive and is allowed.
    """
    found: list[str] = []
    for t in _source_variants(source):
        for m in _FORBIDDEN_IDENT_RE.finditer(t):
            found.append(f"{m[1]} is not allowed")
        for literals in (True, False):
            for i in _directive_positions(t, literals):
                name_m = _NAME_RE.match(t, _skip_insignificant(t, i + 1))
                if not name_m:
                    continue  # null directive "#" alone
                name = name_m.group(0)
                if name not in ALLOWED_DIRECTIVES:
                    found.append(f"#{name[:24]} is not an allowed directive")
                elif name == "pragma":
                    p = _NAME_RE.match(t, _skip_insignificant(t, name_m.end()))
                    pname = p.group(0)[:24] if p else "(empty)"
                    if not p or p.group(0) not in ALLOWED_PRAGMAS:
                        found.append(f"#pragma {pname} is not allowed")
    return list(dict.fromkeys(found))


def foreign_file_diagnostics(stderr: str) -> bool:
    """True if compiler output mentions any file other than the submitted shader.hlsl."""
    for line in stderr.splitlines():
        s = line.strip()
        if s.startswith("In file included from"):
            return True
        m = DIAG_RE.match(s)
        if m and m["file"] != "shader.hlsl" and not _PSEUDO_FILE_RE.match(m["file"]):
            return True
    return False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Toolchain:
    name: str
    dxc: Path
    validator: Path
    version: str = ""
    identity: dict = field(default_factory=dict)

    @property
    def toolchain_id(self) -> str:
        return "tc-" + hashlib.sha256(canonical_json(self.identity).encode()).hexdigest()[:12]

    def short(self) -> dict:
        return {"name": self.name, "id": self.toolchain_id, "dxc": self.version}


def _windows_kits_dxc() -> Path | None:
    base = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Windows Kits" / "10" / "bin"
    if not base.is_dir():
        return None
    candidates = []
    for d in base.iterdir():
        exe = d / "x64" / "dxc.exe"
        if exe.is_file() and re.match(r"^\d+\.\d+\.\d+\.\d+$", d.name):
            candidates.append((tuple(int(p) for p in d.name.split(".")), exe))
    return max(candidates)[1] if candidates else None


def which_absolute(exe_name: str) -> Path | None:
    """PATH lookup without the implicit current-directory search of shutil.which on Windows."""
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        d = Path(entry.strip().strip('"'))
        if entry.strip() and d.is_absolute():
            exe = d / exe_name
            if exe.is_file():
                return exe
    return None


def _dxc_on_path() -> Path | None:
    return which_absolute("dxc.exe")


def discover(config: Config, name: str = "default") -> Toolchain:
    if name != "default":
        spec = config.toolchains.get(name)
        if not spec:
            raise ShaderLabError(
                E_NOT_FOUND, f"unknown toolchain {name!r}", "toolchains are registered by a human in config.json"
            )
        dxc = Path(spec["dxc"])
        validator = Path(spec.get("validator") or dxc.with_name("dxil.dll"))
    else:
        dxc = config.dxc_path
        if dxc is None:
            dxc = _dxc_on_path() or _windows_kits_dxc()
        if dxc is None:
            raise ShaderLabError(E_TOOLCHAIN, "DXC not found", "install the Windows SDK or set dxc_path in config.json")
        validator = config.validator_path or dxc.with_name("dxil.dll")
    if not dxc.is_file():
        raise ShaderLabError(E_TOOLCHAIN, f"dxc not found at {dxc}")
    if not validator.is_file():
        raise ShaderLabError(E_TOOLCHAIN, f"DXIL validator not found at {validator}")
    tc = Toolchain(name=name, dxc=dxc, validator=validator)
    res = run_bounded([str(dxc), "--version"], cwd=dxc.parent, timeout_s=30, memory_bytes=config.limits.compile_memory_bytes)
    text = (res.stdout + res.stderr).decode("utf-8", "replace").strip()
    tc.version = text.splitlines()[0] if text else "unknown"
    compiler_dll = dxc.with_name("dxcompiler.dll")
    tc.identity = {
        "dxc_version": tc.version,
        "dxc_sha256": _sha256_file(dxc),
        "dxcompiler_sha256": _sha256_file(compiler_dll) if compiler_dll.is_file() else None,
        "validator_sha256": _sha256_file(validator),
    }
    return tc



MAX_STDERR_CHARS = 64 * 1024
MAX_DISASM_BYTES = 8 * 1024 * 1024
_ICE_RE = re.compile(r"internal compiler error|assertion failed|llvm error|unreachable executed|stack dump", re.IGNORECASE)


@dataclass
class CompileOutput:
    ok: bool
    returncode: int | None
    timed_out: bool
    diagnostics: list[dict]
    stderr: str
    dxil: bytes | None
    disasm: str | None
    wall_ms: float
    peak_memory_bytes: int | None
    argv: list[str]
    # "ok" | "compile_error" | "compiler_crash" | "resource_limit" | "timeout"
    outcome: str = "ok"
    disasm_truncated: bool = False


def _cap_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit * 3 // 4
    return text[:head] + f"\n...[{len(text) - limit} chars omitted]...\n" + text[-(limit - head):]


def compile_hlsl(
    tc: Toolchain,
    source: str,
    *,
    entry: str,
    profile: str,
    args: list[str],
    workdir: Path,
    timeout_s: float,
    memory_bytes: int,
) -> CompileOutput:
    if not PROFILE_RE.match(profile):
        raise ShaderLabError(E_INPUT, f"profile {profile!r} not supported", "use cs_6_0 .. cs_6_9")
    if not ENTRY_RE.match(entry):
        raise ShaderLabError(E_INPUT, f"bad entry point name {entry!r}")
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "shader.hlsl").write_text(source, encoding="utf-8")
    argv = [str(tc.dxc), "-T", profile, "-E", entry, "-Vd", "-Fo", "shader.dxil", "-Fc", "shader.ll", *args, "shader.hlsl"]
    res = run_bounded(argv, cwd=workdir, timeout_s=timeout_s, memory_bytes=memory_bytes)
    stderr = res.stderr.decode("utf-8", "replace")
    if foreign_file_diagnostics(stderr):
        # Defence in depth behind check_source(): never return text from other files.
        raise ShaderLabError(
            E_POLICY,
            "compiler output referenced a file other than the submitted source; output withheld",
            "remove preprocessor constructs that read files",
        )
    diags = parse_diagnostics(stderr)
    dxil_path = workdir / "shader.dxil"
    ll_path = workdir / "shader.ll"
    ok = res.returncode == 0 and not res.timed_out and dxil_path.is_file()
    rc = res.returncode
    if res.timed_out:
        outcome = "timeout"
    elif ok:
        outcome = "ok"
    elif res.memory_limit_suspected:
        outcome = "resource_limit"
    elif rc is None or rc < 0 or rc >= 0xC0000000 or _ICE_RE.search(stderr):
        outcome = "compiler_crash"
    else:
        outcome = "compile_error"
    disasm, truncated = None, False
    if ok and ll_path.is_file():
        raw = ll_path.read_bytes()
        truncated = len(raw) > MAX_DISASM_BYTES
        disasm = raw[:MAX_DISASM_BYTES].decode("utf-8", errors="replace")
    return CompileOutput(
        ok=ok,
        returncode=rc,
        timed_out=res.timed_out,
        diagnostics=diags,
        stderr=_cap_text(stderr, MAX_STDERR_CHARS),
        dxil=dxil_path.read_bytes() if ok else None,
        disasm=disasm,
        wall_ms=res.wall_ms,
        peak_memory_bytes=res.peak_memory_bytes,
        argv=["dxc", *argv[1:]],
        outcome=outcome,
        disasm_truncated=truncated,
    )


def parse_diagnostics(stderr: str) -> list[dict]:
    out = []
    for line in stderr.splitlines():
        m = DIAG_RE.match(line.strip())
        if m:
            out.append(
                {
                    "sev": "error" if m["sev"] == "fatal error" else m["sev"],
                    "line": int(m["line"]),
                    "col": int(m["col"]),
                    "msg": m["msg"].strip(),
                }
            )
    return out


_FUNC_START = re.compile(r"^define .*@(?P<name>[\w.]+)\(")
_INSTR = re.compile(r"^\s+(?:%[\w.]+ = )?(?P<op>[a-z][a-z0-9_]*)\b")
_DXOP = re.compile(r"@dx\.op\.(?P<name>[A-Za-z0-9]+)")


def ir_stats(disasm: str, top: int = 12) -> dict:
    """Cheap structural summary of the DXIL disassembly (LLVM IR text)."""
    in_func = False
    ops: dict[str, int] = {}
    dxops: dict[str, int] = {}
    funcs = []
    blocks = 0
    for line in disasm.splitlines():
        if not in_func:
            m = _FUNC_START.match(line)
            if m:
                in_func = True
                funcs.append(m["name"])
            continue
        if line.startswith("}"):
            in_func = False
            continue
        if re.match(r"^[\w.]+:", line):
            blocks += 1
        m = _INSTR.match(line)
        if m:
            ops[m["op"]] = ops.get(m["op"], 0) + 1
            d = _DXOP.search(line)
            if m["op"] == "call" and d:
                dxops[d["name"]] = dxops.get(d["name"], 0) + 1
    total = sum(ops.values())
    top_ops = dict(sorted(ops.items(), key=lambda kv: (-kv[1], kv[0]))[:top])
    top_dx = dict(sorted(dxops.items(), key=lambda kv: (-kv[1], kv[0]))[:top])
    return {"functions": funcs, "instructions": total, "extra_blocks": blocks, "ops": top_ops, "dx_ops": top_dx}
