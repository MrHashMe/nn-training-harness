"""Trusted Computing Base (TCB) Boundary Auditor & Manifest Generator (Python 3.8+, pure stdlib).

Enforces the strict architectural invariant that security-critical TCB modules
(`src/nnharness/<mod>.py`) and agent guard/tripwire hooks (`.claude/hooks/*.py`):
  1. NEVER import any non-TCB `nnharness.*` module (static or dynamic string-constant import).
  2. NEVER import third-party packages (100% pure Python stdlib + TCB internals).
  3. Stay within the auditable TCB line-of-code budget (`max_tcb_loc`).
  4. Produce a canonical SHA-256 manifest (`manifest_sha256`) over all TCB source files.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple

SCHEMA_TCB_AUDIT = "nnharness.tcb_audit/v1"

# Transitively closed TCB module set inside `src/nnharness/`.
# `plugins` is included because `protection.py` imports it at module level for
# SHA-256 allowlisted sandbox-provider resolution, and `plugins.py` itself only
# depends on stdlib + `_common` + `version`.
TCB_MODULES: FrozenSet[str] = frozenset({
    "_common",
    "_net",
    "_scrub",
    "version",
    "guard_rules",
    "fencing",
    "evolve_blocks",
    "figure_audit",
    "integrity",
    "signing",
    "score",
    "protection",
    "plugins",
    "winjob",
    "tcb",
})

TCB_HOOK_FILES: Tuple[str, ...] = (
    ".claude/hooks/nn_guard.py",
    ".claude/hooks/nn_posttool.py",
    ".claude/hooks/nn_readonly.py",
)

_TCB_HOOK_STEMS: FrozenSet[str] = frozenset(Path(p).stem for p in TCB_HOOK_FILES)

# Complete cross-platform Python 3.8-3.15 stdlib top-level module allowlist so auditing
# on Windows accepts POSIX stdlib modules (`fcntl`, `pwd`, `grp`, `resource`, `termios`)
# and auditing on Linux/macOS accepts Windows stdlib modules (`msvcrt`, `winreg`, `_winapi`),
# while working identically on Python 3.8/3.9 where `sys.stdlib_module_names` does not exist.
_STDLIB_FALLBACK: FrozenSet[str] = frozenset({
    "__future__", "_abc", "_aix_support", "_ast", "_asyncio", "_bisect", "_blake2",
    "_bootsubprocess", "_bz2", "_codecs", "_codecs_cn", "_codecs_hk", "_codecs_iso2022",
    "_codecs_jp", "_codecs_kr", "_codecs_tw", "_collections", "_collections_abc",
    "_compat_pickle", "_compression", "_contextvars", "_crypt", "_csv", "_ctypes",
    "_curses", "_curses_panel", "_datetime", "_dbm", "_decimal", "_dummy_thread",
    "_elementtree", "_frozen_importlib", "_frozen_importlib_external", "_functools",
    "_gdbm", "_hashlib", "_heapq", "_imp", "_io", "_json", "_locale", "_lsprof",
    "_lzma", "_markupbase", "_md5", "_msi", "_multibytecodec", "_multiprocessing",
    "_opcode", "_operator", "_osx_support", "_overlapped", "_pickle", "_posixshmem",
    "_posixsubprocess", "_py_abc", "_pydecimal", "_pyio", "_queue", "_random",
    "_scproxy", "_sha1", "_sha256", "_sha3", "_sha512", "_signal", "_sitebuiltins",
    "_socket", "_sqlite3", "_sre", "_ssl", "_stat", "_statistics", "_string",
    "_strptime", "_struct", "_symtable", "_thread", "_threading_local", "_tkinter",
    "_tokenize", "_tracemalloc", "_typing", "_uuid", "_warnings", "_weakref",
    "_weakrefset", "_winapi", "_zoneinfo", "abc", "aifc", "annotationlib", "antigravity",
    "argparse", "array", "ast", "asynchat", "asyncio", "asyncore", "atexit", "audioop",
    "base64", "bdb", "binascii", "binhex", "bisect", "builtins", "bz2", "cProfile",
    "calendar", "cgi", "cgitb", "chunk", "cmath", "cmd", "code", "codecs", "codeop",
    "collections", "colorsys", "compileall", "compression", "concurrent", "configparser",
    "contextlib", "contextvars", "copy", "copyreg", "crypt", "csv", "ctypes", "curses",
    "dataclasses", "datetime", "dbm", "decimal", "difflib", "dis", "distutils",
    "doctest", "dummy_threading", "email", "encodings", "ensurepip", "enum", "errno",
    "faulthandler", "fcntl", "filecmp", "fileinput", "fnmatch", "formatter", "fractions",
    "ftplib", "functools", "gc", "genericpath", "getopt", "getpass", "gettext", "glob",
    "graphlib", "grp", "gzip", "hashlib", "heapq", "hmac", "html", "http", "idlelib",
    "imaplib", "imghdr", "imp", "importlib", "inspect", "io", "ipaddress", "itertools",
    "json", "keyword", "lib2to3", "linecache", "locale", "logging", "lzma", "macpath",
    "mailbox", "mailcap", "marshal", "math", "mimetypes", "mmap", "modulefinder",
    "msilib", "msvcrt", "multiprocessing", "netrc", "nis", "nntplib", "nt", "ntpath",
    "nturl2path", "numbers", "opcode", "operator", "optparse", "os", "ossaudiodev",
    "parser", "pathlib", "pdb", "pickle", "pickletools", "pipes", "pkgutil", "platform",
    "plistlib", "poplib", "posix", "posixpath", "pprint", "profile", "pstats", "pty",
    "pwd", "py_compile", "pyclbr", "pydoc", "pydoc_data", "pyexpat", "queue", "quopri",
    "random", "re", "readline", "reprlib", "resource", "rlcompleter", "runpy", "sched",
    "secrets", "select", "selectors", "shelve", "shlex", "shutil", "signal", "site",
    "smtpd", "smtplib", "sndhdr", "socket", "socketserver", "spwd", "sqlite3",
    "sre_compile", "sre_constants", "sre_parse", "ssl", "stat", "statistics", "string",
    "stringprep", "struct", "subprocess", "sunau", "symbol", "symtable", "sys",
    "sysconfig", "syslog", "tabnanny", "tarfile", "telnetlib", "tempfile", "termios",
    "textwrap", "this", "threading", "time", "timeit", "tkinter", "token", "tokenize",
    "tomllib", "trace", "traceback", "tracemalloc", "tty", "turtle", "turtledemo",
    "types", "typing", "unicodedata", "unittest", "urllib", "uu", "uuid", "venv",
    "warnings", "wave", "weakref", "webbrowser", "winreg", "winsound", "wsgiref",
    "xdrlib", "xml", "xmlrpc", "zipapp", "zipfile", "zipimport", "zlib", "zoneinfo",
})


def _stdlib_module_names() -> FrozenSet[str]:
    names = set(_STDLIB_FALLBACK)
    runtime_stdlib = getattr(sys, "stdlib_module_names", None)
    if runtime_stdlib is not None:
        names.update(str(m) for m in runtime_stdlib)
    names.update(str(m) for m in sys.builtin_module_names)
    return frozenset(names)


def _extract_const_str(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_dynamic_import_call(node: ast.Call) -> Optional[str]:
    """Return dynamic import callee name (`import_module` or `__import__`) if matched."""
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr in ("import_module", "__import__"):
            return func.attr
    elif isinstance(func, ast.Name):
        if func.id in ("import_module", "__import__"):
            return func.id
    return None


def _audit_ast(
    tree: ast.AST,
    rel_path: str,
    *,
    is_hook: bool,
    tcb_modules: FrozenSet[str],
    stdlib_names: FrozenSet[str],
) -> List[Dict[str, Any]]:
    violations: List[Dict[str, Any]] = []

    def _add(line: int, kind: str, target: str, detail: str) -> None:
        violations.append({
            "file": rel_path,
            "line": int(line),
            "kind": kind,
            "target": target,
            "detail": detail,
        })

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            lineno = int(getattr(node, "lineno", 0))
            for alias in node.names:
                name = str(alias.name or "")
                top = name.split(".", 1)[0]
                if top == "nnharness":
                    parts = name.split(".")
                    if len(parts) < 2:
                        _add(
                            lineno,
                            "non_tcb_import",
                            name,
                            "Bare `import nnharness` loads non-TCB package exports; import an explicit TCB submodule.",
                        )
                    elif parts[1] not in tcb_modules:
                        _add(
                            lineno,
                            "non_tcb_import",
                            name,
                            f"TCB file imports non-TCB module {name!r}.",
                        )
                elif is_hook and top in _TCB_HOOK_STEMS:
                    continue
                elif top in stdlib_names:
                    continue
                else:
                    _add(
                        lineno,
                        "non_stdlib_import",
                        name,
                        f"TCB file imports non-stdlib module {name!r}.",
                    )

        elif isinstance(node, ast.ImportFrom):
            lineno = int(getattr(node, "lineno", 0))
            level = int(getattr(node, "level", 0) or 0)
            mod = str(node.module or "")
            if level > 0:
                if is_hook:
                    target = ("." * level) + mod
                    _add(
                        lineno,
                        "non_tcb_import",
                        target,
                        f"Hook file uses disallowed relative import {target!r}.",
                    )
                elif level > 1:
                    target = ("." * level) + mod
                    _add(
                        lineno,
                        "non_tcb_import",
                        target,
                        f"Relative import {target!r} escapes the `nnharness` package boundary.",
                    )
                elif mod:
                    sub = mod.split(".", 1)[0]
                    if sub not in tcb_modules:
                        _add(
                            lineno,
                            "non_tcb_import",
                            f"nnharness.{sub}",
                            f"TCB module imports non-TCB sibling `.{mod}`.",
                        )
                else:
                    for alias in node.names:
                        aname = str(alias.name or "")
                        if aname == "*" or aname not in tcb_modules:
                            _add(
                                lineno,
                                "non_tcb_import",
                                f"nnharness.{aname}",
                                f"TCB module imports non-TCB sibling `.{aname}`.",
                            )
            else:
                top = mod.split(".", 1)[0] if mod else ""
                if mod == "nnharness":
                    for alias in node.names:
                        aname = str(alias.name or "")
                        if aname == "*" or aname not in tcb_modules:
                            _add(
                                lineno,
                                "non_tcb_import",
                                f"nnharness.{aname}",
                                f"TCB file imports non-TCB symbol/module `nnharness.{aname}`.",
                            )
                elif top == "nnharness":
                    parts = mod.split(".")
                    if len(parts) < 2 or parts[1] not in tcb_modules:
                        _add(
                            lineno,
                            "non_tcb_import",
                            mod,
                            f"TCB file imports non-TCB module {mod!r}.",
                        )
                elif is_hook and top in _TCB_HOOK_STEMS:
                    continue
                elif top in stdlib_names:
                    continue
                else:
                    _add(
                        lineno,
                        "non_stdlib_import",
                        mod,
                        f"TCB file imports non-stdlib module {mod!r}.",
                    )

        elif isinstance(node, ast.Call):
            callee = _is_dynamic_import_call(node)
            if callee is None:
                continue
            lineno = int(getattr(node, "lineno", 0))
            arg_node: Optional[ast.AST] = node.args[0] if node.args else None
            if arg_node is None:
                for kw in node.keywords:
                    if kw.arg == "name":
                        arg_node = kw.value
                        break
            target_str = _extract_const_str(arg_node)
            if target_str is None:
                continue
            target = target_str.strip()
            if not target:
                continue
            if target.startswith("."):
                sub = target.lstrip(".").split(".", 1)[0]
                if not sub or sub not in tcb_modules:
                    _add(
                        lineno,
                        "non_tcb_import",
                        f"nnharness.{sub}" if sub else target,
                        f"Dynamic `{callee}({target!r})` targets non-TCB module.",
                    )
            else:
                top = target.split(".", 1)[0]
                if top == "nnharness":
                    parts = target.split(".")
                    if len(parts) < 2 or parts[1] not in tcb_modules:
                        _add(
                            lineno,
                            "non_tcb_import",
                            target,
                            f"Dynamic `{callee}({target!r})` targets non-TCB module.",
                        )
                elif is_hook and top in _TCB_HOOK_STEMS:
                    continue
                elif top in stdlib_names:
                    continue
                else:
                    _add(
                        lineno,
                        "non_stdlib_import",
                        target,
                        f"Dynamic `{callee}({target!r})` targets non-stdlib module.",
                    )

    return violations


def audit_tcb_boundary(root: Path, *, max_tcb_loc: int = 25000) -> Dict[str, Any]:
    """Audit all TCB modules and hooks under `root` for import boundary violations and LOC budget."""
    root_res = Path(root).resolve()
    stdlib_names = _stdlib_module_names()

    targets: List[Tuple[str, bool]] = [
        (f"src/nnharness/{mod}.py", False) for mod in sorted(TCB_MODULES)
    ] + [
        (hook_rel, True) for hook_rel in TCB_HOOK_FILES
    ]

    violations: List[Dict[str, Any]] = []
    files_info: List[Dict[str, Any]] = []
    total_loc = 0

    for rel, is_hook in targets:
        fpath = root_res / rel
        if not fpath.is_file():
            violations.append({
                "file": rel,
                "line": 0,
                "kind": "missing_tcb_file",
                "target": rel,
                "detail": f"Expected TCB file is missing: {rel}",
            })
            continue
        try:
            raw_bytes = fpath.read_bytes()
            text = raw_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            violations.append({
                "file": rel,
                "line": 0,
                "kind": "unreadable_tcb_file",
                "target": rel,
                "detail": f"Cannot read TCB file {rel}: {exc}",
            })
            continue

        loc = len(text.splitlines())
        total_loc += loc
        file_sha = hashlib.sha256(raw_bytes.replace(b"\r\n", b"\n")).hexdigest()
        files_info.append({
            "path": rel,
            "role": "hook" if is_hook else "module",
            "loc": loc,
            "sha256": file_sha,
        })

        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            violations.append({
                "file": rel,
                "line": int(exc.lineno or 0),
                "kind": "syntax_error",
                "target": rel,
                "detail": f"SyntaxError parsing {rel}: {exc.msg}",
            })
            continue

        violations.extend(
            _audit_ast(
                tree,
                rel,
                is_hook=is_hook,
                tcb_modules=TCB_MODULES,
                stdlib_names=stdlib_names,
            )
        )

    if max_tcb_loc > 0 and total_loc > int(max_tcb_loc):
        violations.append({
            "file": "<tcb>",
            "line": 0,
            "kind": "tcb_loc_budget_exceeded",
            "target": str(total_loc),
            "detail": f"Total TCB LOC ({total_loc}) exceeds max_tcb_loc budget ({int(max_tcb_loc)}).",
        })

    files_sorted = sorted(files_info, key=lambda item: str(item["path"]))
    violations.sort(key=lambda v: (str(v["file"]), int(v["line"]), str(v["kind"]), str(v["target"])))
    canonical_manifest = json.dumps(files_sorted, sort_keys=True, separators=(",", ":")).encode("utf-8")
    manifest_sha256 = hashlib.sha256(canonical_manifest).hexdigest()

    return {
        "schema": SCHEMA_TCB_AUDIT,
        "ok": len(violations) == 0,
        "root": str(root_res),
        "tcb_module_count": len(TCB_MODULES),
        "tcb_hook_count": len(TCB_HOOK_FILES),
        "tcb_loc": total_loc,
        "max_tcb_loc": int(max_tcb_loc),
        "manifest_sha256": manifest_sha256,
        "violations": violations,
        "files": files_sorted,
    }


def _default_repo_root() -> Path:
    here = Path(__file__).resolve()
    if len(here.parents) >= 3 and (here.parents[2] / "src" / "nnharness").is_dir():
        return here.parents[2]
    return Path.cwd().resolve()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit nn-training-harness Trusted Computing Base (TCB) import boundary and LOC budget.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=_default_repo_root(),
        help="Repository root containing src/nnharness/ and .claude/hooks/.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")
    parser.add_argument(
        "--max-loc",
        type=int,
        default=25000,
        help="Maximum allowed total LOC across all TCB modules and hooks (default: 25000).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    report = audit_tcb_boundary(args.root, max_tcb_loc=args.max_loc)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        status = "PASS" if report["ok"] else "FAIL"
        print(
            f"TCB Boundary Audit: {status} "
            f"(modules={report['tcb_module_count']}, hooks={report['tcb_hook_count']}, "
            f"loc={report['tcb_loc']}/{report['max_tcb_loc']}, "
            f"manifest={report['manifest_sha256'][:12]}, violations={len(report['violations'])})"
        )
        for v in report["violations"]:
            print(f"  - [{v['kind']}] {v['file']}:{v['line']} -> {v['target']}: {v['detail']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
