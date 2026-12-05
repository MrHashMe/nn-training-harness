#!/usr/bin/env python3
"""Tool-call guard for the nn-training harness (stdlib only). One rule set for Claude Code, Codex and Cursor.

Deterministic seatbelts for the failure modes that matter most when an agent runs training
campaigns. It never edits tool input; it answers "deny", "ask" (the user is prompted) or allows.

  deny  paths that resolve to sealed test data (file tools and shell arguments, resolved against
        the session's working directory) and test-unsealing tokens. The rules of every checkout of
        the repository are combined and hold in each; a protected folder that is a link to storage
        elsewhere is protected at both ends
  deny  Edit/Write inside an active run's directory or code snapshot
  deny  a hook input it cannot read (not JSON, nested too deeply to parse, no tool name, a shell
        call without a command, a file call without a path): an unread call is refused, never
        let through
  deny  writes, signals and launches by the read-only subagents (experiment-reviewer, run-analyst)
  ask   anything else that mentions a sealed path (e.g. inside a python -c string, in the text
        an edit writes, in an MCP tool's arguments)
  ask   recursive or wildcard sweeps over the folder that holds sealed data (find, grep -r,
        ls -R, cp -r, tar, rsync, rg, du -a, a tree walk in code on the line, an MCP tool that is
        handed the folder, or globs such as data/*/...), and a forced `git add` or
        `git stash --all` there
  deny  the configured final-evaluation command itself, however its interpreter and script are
        spelled: it runs through `expctl final-eval`, which keeps a receipt of every use
  ask   `expctl final-eval` (each test-set access is a human decision)
  ask   `expctl audit-splits` where the config seals anything (it prints counts only, but each
        count of records shared with a sealed split is a small look at that split)
  ask   edits to frozen evaluation/protocol files, to the harness itself or to git's own files,
        and git settings that make git start a program (core.hooksPath, core.fsmonitor, an alias,
        `git -c`, the GIT_* variables for them)
  ask   kill/stop commands (always: jobs outside the harness are protected too); deleting run
        directories or checkpoints; shell writes into an active run's directory; destructive git;
        any git push; branch switches/pulls while a run executes from the working tree;
        dependency changes (and syncing `uv run`) while harness runs or listed external jobs are live
  ask   commands that start paid compute directly (outside the remote module's spending cap) and
        commands that pipe a download into a shell
  ask   text the guard cannot read before it runs: decoded text that reaches a shell or an
        interpreter (base64 -d | sh, a decoder inside $( ), code that decodes its own text), and
        a notes file (.md, .mdx, .rst) run as code

A command line is read as written and as a POSIX shell and PowerShell would take it (a backslash
inside a name, $'..', a brace list, an escape character). Code behind -c, in PowerShell's
-EncodedCommand and on a runner's standard input is read like a command, from every folder the
line may be in.

Usage: nn_guard.py [--agent claude|codex|cursor] [--readonly]. --agent names the caller, which
decides the answer format; the input shape is recognised from the payload. Every "ask" becomes
"deny" where a prompt would not reach a person: always on Codex (its hooks cannot ask) and Cursor
(a hook cannot tell whether anyone is there), and on Claude Code under bypassPermissions, dontAsk
or NN_UNATTENDED=1. A deny for Codex or Cursor, and every unreadable input, exits with code 2,
which blocks on all three agents without depending on stdout being parsed.

Fails safe: an unreadable .claude/nn-training.json (reading that file stays allowed) or an
internal error turns every tool call, reads included, into an "ask" with the reason, instead of
silently allowing it.
Audit trail: .claude/state/guard.log (JSON lines; commands and paths, never file content). This
is a seatbelt against mistakes, not a sandbox: a program can still build a path at run time. For
hard isolation keep the test split outside the repository, or use the agent's sandbox.
"""
from __future__ import annotations

import base64
import errno
import fnmatch
import functools
import glob
import itertools
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import unicodedata
from pathlib import Path
from urllib.parse import unquote

DENY, ASK = "deny", "ask"
LIMIT = 12  # seconds after which the guard answers "ask" by itself: its hooks give it 15 to 20
READ_TOOLS = ("Read", "NotebookRead", "LS", "Grep", "Glob")
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
READONLY_AGENTS = ("experiment-reviewer", "run-analyst")
# tool names of Claude Code, Codex, Cursor, Antigravity (agy), and Gemini CLI -> this guard's vocabulary.
TOOL_NAMES = {
    "bash": "Bash", "monitor": "Bash", "powershell": "Bash", "shell": "Bash",
    "run_command": "Bash", "run_shell_command": "Bash", "execute_command": "Bash",
    "read": "Read", "read_file": "Read", "view_file": "Read", "view_file_outline": "Read", "view_code_item": "Read",
    "notebookread": "NotebookRead", "ls": "LS", "grep": "Grep", "grep_search": "Grep",
    "glob": "Glob", "find_by_name": "Glob", "list_dir": "Glob", "list_directory": "Glob",
    "edit": "Edit", "edit_file": "Edit", "replace_file_content": "Edit", "replace": "Edit",
    "write": "Write", "write_file": "Write", "write_to_file": "Write",
    "multiedit": "MultiEdit", "multi_replace_file_content": "MultiEdit",
    "notebookedit": "NotebookEdit", "delete": "Delete", "apply_patch": "apply_patch",
}
PATH_KEYS = (
    "file_path", "notebook_path", "path", "target_file", "filePath",
    "Path", "AbsolutePath", "TargetFile", "FilePath", "SearchPath", "SearchDirectory", "DirectoryPath",
)
CONTENT_KEYS = (
    "content", "contents", "new_string", "old_string", "text", "code", "new_str", "old_str",
    "Content", "CodeContent", "Replacement", "ReplacementContent", "Target", "TargetContent",
)
OLD_KEYS = ("old_string", "old_str", "old_source", "Target", "TargetContent")  # text replaced (leaves file)


class _LazyRegex:
    """Defer heavy Bash/Git/PS regex compilation so Read/Edit/Write hook calls stay fast.
    Optional `need` tuple provides a sound C-level substring pre-gate on long strings (>512 chars)."""
    __slots__ = ("_factory", "_compiled", "_need", "_icase")

    def __init__(self, factory, need=None, icase=False):
        self._factory = factory
        self._compiled = None
        self._need = need
        self._icase = icase

    def _get(self):
        c = self._compiled
        if c is None:
            c = self._factory()
            self._compiled = c
        return c

    def search(self, string, *args, **kwargs):
        need = self._need
        if need and not args and not kwargs and len(string) > 512:
            hay = string.lower() if self._icase else string
            if not any(tok in hay for tok in need):
                return None
        return self._get().search(string, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._get(), name)
PLACE_KEY = re.compile(r"path|dir|folder|root|cwd|ur[il]|file|location", re.I)  # an MCP tool's argument that names a place
PATCH_FILE = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$", re.M)
QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
# A redirection writes its target, also behind a descriptor or an & (2> f, &> f) unless that target is the null
# device, and as >& f, which is no copy of a descriptor (>&2, >&-). sed's in-place option counts wherever it stands
# in the command (perl's and ruby's too: perl -p -i -e), git's checkout and restore put a file back as a commit has
# it, and find deletes with -delete. A program's name counts in any case: Windows and a Mac find RM and Sed as well.
_INPLACE = (r"\b(?i:sed)\b[^;&|]*?\s(?:-[a-zA-Z]*[iI]|--in-place)|"
            r"\b(?i:perl|ruby)\b[^;&|]*?\s-[a-zA-Z0-9]*i\b")
# git restore --staged alone changes the index, not the files
_GIT_BACK = (r"\bgit\s+(?:checkout\b|restore\b(?:(?![^;&|]*\s--staged\b)|"
             r"(?=[^;&|]*\s(?:--worktree\b|-[a-zA-Z]*W))))")
# a forced clean deletes what git does not track below the paths it names, and a kept file may be among that. The -f
# counts wherever it stands among the options, and written out (-fd, -d -f, --force). GIT_DESTRUCTIVE asks about the
# same spelling, so that as a write verb this adds a reason to an ask and no ask of its own
_GIT_CLEAN = r"\bgit\s+clean\b(?=[^;&|]*?\s(?:-[a-zA-Z]*f|--force\b))"
_REDIRECT =r"(?<![0-9&])>{1,2}(?!&)|(?<=[0-9&])>(?![>&])(?!\s*(?:/dev/null\b|(?i:\$null|nul)\b))|>&(?!\s*[0-9-])"
# the verbs behind which any path of the line may be the one written
VERBS = re.compile(
    r"\b(?i:mv|cp|rm|rmdir|unlink|chmod|chown|truncate|ln|dd|rsync)\b|" + _INPLACE +
    r"|" + _GIT_BACK + r"|" + _GIT_CLEAN + r"|\b(?i:find)\b[^;&|]*?\s-delete\b|open\([^)]*['\"][wax+]|write_text|"
    r"write_bytes|"
    r"shutil\.(?:rmtree|move|copy)|os\.(?:remove|unlink|rename|replace)")
WRITE_VERBS = re.compile(_REDIRECT + r"|\b(?i:tee|sponge)\b|" + VERBS.pattern)
# A redirection and a tee that starts a command name the file they write: > f, 2>> f, &> f, >| f, | tee -a f g.
# The third group is a tee that stands elsewhere (sudo -D eval tee f): what it writes this does not read. moreutils'
# sponge names its file as tee does (| sponge -a f), and is read as one
_TEE = r"(?i:tee|sponge)"
SAVES = re.compile(r"(?:" + _REDIRECT + r")\|?[ \t]*([^\s;&|<>()]*)|"
                   r"(?:^|[;&|(])[ \t]*" + _TEE + r"(?:\.exe)?((?:[ \t]+[^\s;&|<>()]+)*)(?![^\s;&|<>()])|\b" + _TEE
                   + r"\b()", re.M)
# What follows a tee's first words on its command: a blank, a redirection with its target (< f, <<< "text",
# 2>/dev/null, >&2), or a further word, which is a file that the tee writes as well (tee >/dev/null f, tee <<< "{}" f).
# Until 19 November 2026 the reading of a tee ended at its first redirection, and the files behind it passed unseen
TEE_REST = re.compile(r"[ \t]+|\d*(?:<<<|<>|>\||&>>?|[<>]{1,2}&?)[ \t]*[^\s;&|<>()]*|([^\s;&|<>()]+)")
def _nn_flag_prefix(subcmd_pat: str) -> str:
    """Linear O(N) optional CLI flag-prefix matcher (non-overlapping: value tokens never start with `-`)."""
    return (
        r"(?:(?:-[A-Za-z0-9]+|--[\w-]+)"
        r"(?:=\S+|\s+(?!" + subcmd_pat + r")[^\s;&|-][^\s;&|]*)?\s+)*"
    )


KILL = _LazyRegex(lambda: re.compile(
    r"(?:^|[\s;&|(`])(?:sudo\s+)?(?:kill|pkill|killall|taskkill)\b|Stop-Process|"
    r"tmux\s+kill-(?:session|server|window|pane)|tmux\s+send-keys\b[^;&|]{0,200}?\bC-[cd]\b|"
    r"screen\s+[^;&|]{0,200}?-X\s+quit|nvidia-smi\s+[^;&|]{0,200}?(?:--gpu-reset|\s-r\b)|\bfuser\b[^;&|]{0,200}?\s-k\b|"
    r"systemctl\s+(?:stop|kill|restart)|docker\s+(?:stop|kill|rm)\b|podman\s+(?:stop|kill|rm)\b|\bscancel\b|"
    r"\bqdel\b|\bbkill\b|\bray\s+stop\b|expctl(?:\.py)?\s+stop\b|"
    r"(?:(?<=^)|(?<=[\s;&|(`/\\]))(?:nn|nnharness)(?:\.exe)?\s+"
    + _nn_flag_prefix(r"stop\b") + r"stop\b|"
    r"\bnnharness\.cli\b[^;&|\n]{0,120}?\bstop\b", re.I),
    need=("kill", "stop", "tmux", "screen", "nvidia-smi", "fuser", "systemctl", "docker", "podman", "scancel", "qdel"),
    icase=True)
# git's own options, which stand between `git` and its subcommand: those with a value (which may hold a quoted
# blank), then any other one (-P, --no-pager, --bare, --no-advice ...), so that none hides the subcommand
_GV = r"(?:\"[^\"]*\"|'[^']*'|[^\s'\"])+"
GIT_WORD = re.compile(r"\bgit(?:\.exe)?(?=\s)", re.I)  # GIT and git.exe are git: plain() writes them so
GIT_GLOBAL = re.compile(
    r"\bgit((?:\s+(?:-[Cc]\s+" + _GV + r"|--(?:git-dir|work-tree|namespace|super-prefix|attr-source|config-env|"
    r"exec-path)(?:=|\s+)" + _GV + r"|--?[A-Za-z][\w-]*))+)(?=\s)")
GIT_VALUE_OPT = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--attr-source", "--config-env")
# A setting can make git start a program by itself, later and outside this guard: core.hooksPath, core.fsmonitor,
# core.pager, core.sshCommand, alias.*, filter.*, diff.*.textconv, credential.helper and more, and git keeps adding
# to them. So the rule names the keys that hold a plain value and asks about every other one
GIT_PLAIN_KEY = re.compile(
    r"(?:user\.(?:name|email)|core\.(?:autocrlf|eol|safecrlf|filemode|longpaths|quotepath|symlinks|ignorecase|abbrev)|"
    r"init\.defaultbranch|pull\.(?:rebase|ff)|push\.(?:default|autosetupremote)|fetch\.prune|commit\.gpgsign|"
    r"color\.[\w.]+|advice\.\w+)$", re.I)
_NO_PROGRAM = r"['\"]?(?:cat|less|more|true|:)?['\"]?"  # a pager or an editor that is none
GIT_NO_PROGRAM = re.compile(r"(?:core\.pager|core\.editor|sequence\.editor)=" + _NO_PROGRAM + "$", re.I)
GIT_ENV = re.compile(  # the same settings as environment variables (GIT_CONFIG_COUNT with its keys, GIT_SSH_COMMAND ...)
    r"\bGIT_(?:CONFIG(?:_(?!NOSYSTEM)\w+)?|SSH(?:_COMMAND)?|EXTERNAL_DIFF|PAGER|EDITOR|SEQUENCE_EDITOR|ASKPASS|EXEC_PATH|"
    r"PROXY_COMMAND|TEMPLATE_DIR)\s*=\s*(?!" + _NO_PROGRAM + r"(?:[\s;&|)]|$))")
GIT_CONFIG_READ = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color", "--get-colorbool", "-l", "--list"}
GIT_CONFIG_FLAG = re.compile(  # git config's options that take no value and leave the file it writes alone
    r"--(?:global|local|system|worktree|add|replace-all|append|all|bool|int|bool-or-int|path|expiry-date|no-type|null|"
    r"fixed-value|show-origin|show-scope|name-only|(?:no-)?includes|unset|unset-all|type=[\w-]+)$|-z$")
# A checkout discards work where it is forced, where -- ends its options, and where a path of it stands for the
# tree or a part of it (., ./, :/, '*.py', which git matches in every folder), wherever its options stand
GIT_DESTRUCTIVE = re.compile(
    _GIT_CLEAN + r"|\bgit\s+(?:reset\s+--hard|"
    r"checkout\b(?=[^;&|]*?\s(?:-[a-zA-Z]*f[a-zA-Z]*(?=[\s;&|)]|$)|--force\b|--(?=[\s;&|)]|$)|"
    r"['\"]?(?:\.\.?/?|:[/(!^][^\s'\"]*|[^\s;&|'\"]*[*?\[][^\s;&|'\"]*)['\"]?(?=\s|$|[;&|)}\"'`])))|"
    r"restore\b(?:(?![^;&|]*\s--staged\b)|(?=[^;&|]*\s(?:--worktree\b|-[a-zA-Z]*W)))|"
    r"stash\s+(?:drop|clear)\b|switch\s+(?:-f\b|--discard-changes)|"
    r"push\b[^;&|]*(?:--force\b|--force-with-lease\b|\s-f\b)|branch\s+-D\b)")
# a forced clean that takes along what git ignores: data, run folders and checkpoints are usually ignored, so this
# is more than an undo of the session's own work (see ROUTINE). Its -x is read on the command's own line and on the
# lines that continue it: chmod -x on the next line is no option of the clean. A ` or ^ before the line's end
# continues it here; a backslash does in the reading that joins such lines (readings), and none stands in the form
# that the rules read. A backslash before \r\n continues a line in Git Bash, which drops every carriage return
# (measured on 29 November 2026; "in no shell", this said until then): readings() gives the text without them
GIT_CLEAN_IGNORED = re.compile(_GIT_CLEAN + r"(?=(?:[^;&|\n]|(?<=[`^])\r?\n)*?(?<=\s)-[a-zA-Z]*[xX])")
GIT_PUSH = re.compile(r"\bgit\s+push\b")
GIT_OPAQUE_MUTATE = re.compile(
    r"\bgit\s+(?:(?:merge|rebase|pull|revert|cherry-pick)\b"
    r"(?![^;&|\n]*?\s(?:--(?:help(?:-all)?|abort|quit)(?![\w-])|-h(?=[\s;&|)]|$)))|"
    r"stash\s+(?:pop|apply)\b(?![^;&|\n]*?\s(?:--help(?:-all)?(?![\w-])|-h(?=[\s;&|)]|$))))")
GIT_TREE_CHANGE = re.compile(
    r"\bgit\s+(?:checkout|switch|pull|merge|rebase|am|cherry-pick|revert|stash(?!\s+(?:list|show)\b))\b")
# git takes the files that it ignores as well: a forced add (in a group of letters too) and a stash of everything.
# From its store, `git diff --cached`, `git show` and `git stash show -p` print them without naming one
GIT_TAKES = re.compile(r"\bgit\s+(?:add\b[^;&|]*?\s(?:-[a-zA-Z]*f[a-zA-Z]*|--force)|"
                       r"stash\b[^;&|]*?\s(?:-[a-zA-Z]*a[a-zA-Z]*|--all))(?=[\s;&|)]|$)")
DEP_CHANGE = re.compile(
    r"\b(?:pip3?|python3?\s+-m\s+pip)\s+(?:install|uninstall)\b|"
    r"\buv\s+(?:add|remove|sync|lock\s+--upgrade|pip\s+(?:install|uninstall|sync))\b|"
    r"\b(?:conda|mamba|micromamba)\s+(?:install|update|remove|upgrade|env\s+(?:update|create|remove))\b|"
    r"\bpixi\s+(?:add|remove|update|install)\b|\bpoetry\s+(?:add|remove|update|install|lock)\b")
UV_RUN_SYNCING = re.compile(r"\buv\s+run\b(?![^;&|]*\s--(?:frozen|no-sync|locked|offline)\b)")
RM_ANY = re.compile(r"(?:^|[\s;&|(])(?:sudo\s+)?(?i:rm)\s")
FIND_DELETE = re.compile(r"\b(?i:find)\b[^;&|]*\s-delete\b|\bshutil\.rmtree\b|\bos\.(?:remove|unlink)\b")
CKPT_HINT = re.compile(r"checkpoint|ckpt|\.pth?\b|\.safetensors\b", re.I)
def recursive_re(posix):
    """The commands that walk a whole folder tree. posix: the line surely runs in a POSIX shell, where `ls -r` and
    `dir -s` list one folder; anywhere else they may be PowerShell's Get-ChildItem, which recurses."""
    gci = "Get-ChildItem|gci" + ("" if posix else "|dir|ls")
    return re.compile(
        # PowerShell, where a switch may be cut short (-r, -rec) and -s and -Depth recurse as well (-Depth 0 lists one
        # folder), and cmd.exe. They stand first, so that `ls -r` and `tree /f` are read by their rules
        r"(?P<ps>(?i:(?<![\w/.-])(?:" + gci + r"|Copy-Item|cpi|copy)\b[^;|&]{0,200}?\s-(?:r[ecurs]*(?::\$true)?"
        r"(?=[\s;|&)]|$)|de[pth]*(?=[\s;|&):]|$)(?!(?:\s+|:)0+(?=[\s;|&)]|$)))|"
        r"(?<![\w/.-])(?:" + gci + r")\b[^;|&]{0,200}?\s-s(?=[\s;|&)]|$)|"
        r"(?<![\w/.-])(?:dir|findstr)\b[^;|&]{0,200}?\s/s(?=[\s;|&)/]|$)|\btree\b[^;|&]{0,200}?\s/[af](?=[\s;|&)/]|$)|"
        r"(?<![\w/.-])for\s+/r(?=\s)|"  # cmd's loop over every file of a tree: for /r data %f in (*) do type %f
        r"\b(?:Compress-Archive|robocopy|xcopy|AllDirectories)\b))|"  # AllDirectories: .NET's word for the whole tree
        # a program's name in any case (GREP -r), which Windows and a Mac find as well
        r"\b(?i:find|tree|tar|zip|rsync|rg|ag|rgrep)\b|"
        r"\b(?i:grep|egrep|fgrep|cp|scp|diff)\b[^;|&]{0,200}?\s(?:-[a-zA-Z]*[rR][a-zA-Z]*|--recursive)(?=[\s;|&)]|$)|"
        r"\bgit\s+diff\b[^;|&]{0,200}?\s--no-index\b|"  # compares two folders, whatever git ignores
        r"\b(?i:cp)\b[^;|&]{0,200}?\s(?:-[a-zA-Z]*a[a-zA-Z]*|--archive)(?=[\s;|&)]|$)|"  # cp -a copies the tree as well
        # ls -ltr sorts in reverse and chmod -r takes a permission away: there only -R recurses
        r"\b(?i:ls|dir|chmod|chown)\b[^;|&]{0,200}?\s(?:-[a-zA-Z]*R[a-zA-Z]*|--recursive)(?=[\s;|&)]|$)|"
        r"\b(?i:du)\b[^;|&]{0,200}?\s(?:-[a-zA-Z]*a[a-zA-Z]*|--all)(?=[\s;|&)]|$)")  # du -a lists every file of the tree


RECURSIVE = _LazyRegex(lambda: recursive_re(False))
RECURSIVE_POSIX = _LazyRegex(lambda: recursive_re(True))
# A move takes a folder along with all that it holds, and under a new name the sealed files in it are sealed no more
MOVERS = {"mv", "move", "ren", "rename", "mi", "rni", "move-item", "rename-item"}
MOVE = re.compile(r"(?<![\w/.-])(?:" + "|".join(sorted(MOVERS, key=len, reverse=True)) + r")\b", re.I)
PAID_COMPUTE = re.compile(
    r"\bhf\s+jobs\s+(?:run|uv\s+run|scheduled)\b|\bsky\s+(?:launch|jobs\s+launch)\b|\bmodal\s+(?:run|deploy)\b|"
    r"\brunpodctl\s+(?:create|start)\b|\bvastai\s+create\b|\bdstack\s+apply\b|"
    r"\bgcloud\s+compute\s+instances\s+create\b|\baws\s+ec2\s+run-instances\b|\baz\s+vm\s+create\b")
_NN_CMD = r"(?:(?<=^)|(?<=[\s;&|(`/\\]))(?:nn|nnharness)(?:\.exe)?"
LOOP_CTL = _LazyRegex(lambda: re.compile(
    r"\bnn(?:loop|remote)(?:\.py)?\b[^;&|]{0,300}?\b(?:start|resume|launch|stop)\b|"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"(?:loop|remote)\b") + r"(?:loop|remote)\b[^;&|]{0,300}?\b(?:start|resume|launch|stop)\b|"
    r"\bnnharness\.cli\b[^;&|]{0,120}?\b(?:loop|remote)\b[^;&|]{0,200}?\b(?:start|resume|launch|stop)\b"),
    need=("loop", "remote"))
FINAL_CTL = _LazyRegex(lambda: re.compile(
    r"\bexpctl(?:\.py)?\b[^;&|]{0,300}?\bfinal-eval\b|"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"final-eval\b") + r"final-eval\b|"
    r"\bnnharness\.cli\b[^;&|]{0,120}?\bfinal-eval\b"),
    need=("final-eval",))
AUDIT_CTL = _LazyRegex(lambda: re.compile(
    r"\bexpctl(?:\.py)?\b[^;&|]{0,300}?\baudit-splits\b|"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"audit-splits\b") + r"audit-splits\b|"
    r"\bnnharness\.cli\b[^;&|]{0,120}?\baudit-splits\b"),
    need=("audit-splits",))
FREEZE_CTL = _LazyRegex(lambda: re.compile(
    r"\bexpctl(?:\.py)?\b[^;&|]{0,300}?\bfreeze\b|"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"freeze\b") + r"freeze\b|"
    r"\bnnharness\.cli\b[^;&|]{0,120}?\bfreeze\b|"
    r"\bnnharness\.integrity\b[^;\n]{0,300}?\b(?:clear_tamper|freeze_state)\b|"
    r"\bfrom\s+nnharness(?:\.integrity)?\s+import\b[^;\n]{0,200}?\b(?:clear_tamper|freeze_state)\b|"
    r"\bfrom\s+nnharness\s+import\b[^;\n]{0,200}?\bintegrity\b.{0,300}?\b(?:clear_tamper|freeze_state)\b|"
    r"\b(?:clear_tamper|freeze_state)\s*\(",
    re.S),
    need=("freeze", "clear_tamper"))
FINALIZE_PR_CTL = _LazyRegex(lambda: re.compile(
    r"(?:"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"finalize\b") + r"finalize\b"
    r"|\bexpctl(?:\.py)?\b[^;&|\n]{0,120}?\bfinalize\b"
    r"|\bnnharness\.cli\b[^;&|\n]{0,120}?\bfinalize\b"
    r"|\bfinalize\.py\b"
    r"|\bnnharness\.finalize\b"
    r")[^;&|\n]{0,400}?(?:--create-pr\b|--push\b)"
    r"|\bnnharness\.finalize\b.{0,400}?(?:--create-pr\b|--push\b|\bcreate_pr\s*=\s*True\b)"
    r"|\bfrom\s+nnharness\s+import\b[^;\n]{0,200}?\bfinalize\b.{0,400}?(?:--create-pr\b|--push\b|\bcreate_pr\s*=\s*True\b)"
    r"|\bfinalize_campaign\s*\([^)\n]{0,400}?\bcreate_pr\s*=\s*True\b",
    re.S),
    need=("--create-pr", "--push", "create_pr"))
UI_CTL = _LazyRegex(lambda: re.compile(
    r"(?:"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"ui\b") + r"ui\b"
    r"|\bexpctl(?:\.py)?\b[^;&|\n]{0,120}?\bui\b"
    r"|\bnnharness\.cli\b[^;&|\n]{0,120}?\bui\b"
    r"|\bnnharness\.webui\b|\bwebui\.py\b"
    r"|\bfrom\s+nnharness(?:\.webui)?\s+import\b[^;\n]{0,200}?\b(?:webui|create_server|serve)\b)"),
    need=("ui", "serve"))
UI_INTERACTIVE = _LazyRegex(lambda: re.compile(r"(?:--interactive\b|\binteractive\s*=\s*(?!False\b|None\b|0\b))"),
                            need=("interactive",))
SIGN_CTL = _LazyRegex(lambda: re.compile(
    r"(?:"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"sign\b") + r"sign\b"
    r"|\bexpctl(?:\.py)?\b[^;&|\n]{0,120}?\bsign\b"
    r"|\bnnharness\.cli\b[^;&|\n]{0,120}?\bsign\b"
    r"|\b(?:from\s+nnharness\.(?:cli|_entrypoints)\s+import|import\s+nnharness\.(?:cli|_entrypoints)|import_module\s*\(\s*['\"]nnharness\.(?:cli|_entrypoints)['\"]\s*\))\b.{0,300}?(?:\bsign\b|--sign-key\b|\bsigning_main\b)"
    r"|\bfrom\s+nnharness\s+import\b[^;\n]{0,200}?\b(?:cli|_entrypoints)\b.{0,300}?(?:\bsign\b|--sign-key\b|\bsigning_main\b)"
    r"|\bsigning_main\s*\("
    r"|\b(?:finalize_main|grader_check_main|capsule_main|audit_stack_main)\s*\([^)\n]{0,300}?--sign-key\b"
    r"|\bsigning\.py\b[^;&|\n]{0,120}?\b(?:sign|keygen)\b"
    r"|\bnnharness\.signing\b[^;&|\n]{0,120}?\b(?:sign|keygen)\b"
    r"|\bssh-keygen(?:\.exe)?\b[^;&|\n]{0,200}?-Y\s*sign\b"
    r"|(?:finalize(?:\.py)?\b|\bnnharness\.finalize\b|\bgrader-check\b|\bvaccine(?:\.py)?\b|\bnnharness\.vaccine\b|\bcapsule\b|\bcompliance(?:\.py)?\b|\bnnharness\.compliance\b|\baudit-stack\b|\baudit_stack(?:\.py)?\b|\bnnharness\.audit_stack\b)[^;&|\n]{0,300}?(?:--sign-key\b|\bsign_key\s*=\s*(?!None\b))"
    r")|\bnnharness\.(?:finalize|vaccine|compliance|audit_stack)\b.{0,400}?(?:--sign-key\b|\bsign_key\s*=\s*(?!None\b))"
    r"|\bfrom\s+nnharness\s+import\b[^;\n]{0,200}?\b(?:finalize|vaccine|compliance|audit_stack)\b.{0,400}?(?:--sign-key\b|\bsign_key\s*=\s*(?!None\b))"
    r"|\b(?:finalize_campaign|run_grader_vaccine|export_capsule|main_capsule)\s*\([^)\n]{0,400}?(?:--sign-key\b|\bsign_key\s*=\s*(?!None\b))"
    r"|\bnnharness\.signing\b.{0,300}?\b(?:sign_file|generate_keypair|main)\s*\("
    r"|\bfrom\s+nnharness\s+import\b[^;\n]{0,200}?\bsigning\b.{0,300}?\b(?:sign|keygen|sign_file|generate_keypair|main)\b"
    r"|\b(?:sign_file|generate_keypair)\s*\(",
    re.S),
    need=("sign", "keygen"))
WAIVER_CTL = _LazyRegex(lambda: re.compile(
    r"(?:"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"audit-stack\b") + r"audit-stack\b[^;&|\n]{0,200}?\bwaive\b"
    r"|\bexpctl(?:\.py)?\b[^;&|\n]{0,120}?\baudit-stack\b[^;&|\n]{0,200}?\bwaive\b"
    r"|\bnnharness\.cli\b[^;&|\n]{0,120}?\baudit-stack\b[^;&|\n]{0,200}?\bwaive\b"
    r"|\b(?:from\s+nnharness\.(?:cli|_entrypoints)\s+import|import\s+nnharness\.(?:cli|_entrypoints)|import_module\s*\(\s*['\"]nnharness\.(?:cli|_entrypoints)['\"]\s*\))\b.{0,300}?(?:\baudit-stack\b.{0,200}?\bwaive\b|\baudit_stack_main\b.{0,200}?\bwaive\b)"
    r"|\bfrom\s+nnharness\s+import\b[^;\n]{0,200}?\b(?:cli|_entrypoints)\b.{0,300}?(?:\baudit-stack\b.{0,200}?\bwaive\b|\baudit_stack_main\b.{0,200}?\bwaive\b)"
    r"|\baudit_stack_main\s*\([^)\n]{0,200}?\bwaive\b"
    r"|\baudit_stack\.py\b[^;&|\n]{0,200}?\bwaive\b"
    r"|\bnnharness\.audit_stack\b[^;&|\n]{0,200}?\b(?:waive|add_waiver)\b"
    r")|(?:nnharness\.)?audit_stack\b.{0,300}?(?:\badd_waiver\s*\(|\bwaive\b)"
    r"|\bfrom\s+nnharness(?:\.audit_stack)?\s+import\b.{0,300}?(?:\badd_waiver\b|\bwaive\b)"
    r"|\badd_waiver\s*\(",
    re.S),
    need=("waive",))
RADAR_MUTATE = _LazyRegex(lambda: re.compile(
    r"(?:"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"radar\b") + r"radar\b[^;&|\n]{0,200}?\b(?:check|decide|snooze|ignore|regret|stage-advisory)\b"
    r"|\bexpctl(?:\.py)?\b[^;&|\n]{0,120}?\bradar\b[^;&|\n]{0,200}?\b(?:check|decide|snooze|ignore|regret|stage-advisory)\b"
    r"|\bnnharness\.cli\b[^;&|\n]{0,120}?\bradar\b[^;&|\n]{0,200}?\b(?:check|decide|snooze|ignore|regret|stage-advisory)\b"
    r"|\bnnharness\.radar(?:\.\w+)?\b[^;&|\n]{0,250}?\b(?:check|decide|snooze|ignore|regret|stage-advisory|stage_advisory|save_state|dismiss)\b"
    r"|\bradar\.py\b[^;&|\n]{0,200}?\b(?:check|decide|snooze|ignore|regret|stage-advisory)\b"
    r"|\bfrom\s+nnharness(?:\.radar(?:\.\w+)?)?\s+import\b.{0,250}?\b(?:stage_advisory|save_radar_state|record_decision|snooze|dismiss|radar_check)\b"
    r")",
    re.S),
    need=("radar", "stage_advisory", "save_radar_state", "record_decision", "snooze", "dismiss"))

TEAM_SYNC_CTL = _LazyRegex(lambda: re.compile(
    r"(?:"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"team-sync\b") + r"team-sync\b[^;&|\n]{0,200}?\b(?:push|pull)\b"
    r"|\bexpctl(?:\.py)?\b[^;&|\n]{0,120}?\bteam-sync\b[^;&|\n]{0,200}?\b(?:push|pull)\b"
    r"|\bnnharness\.cli\b[^;&|\n]{0,120}?\bteam-sync\b[^;&|\n]{0,200}?\b(?:push|pull)\b"
    r"|\b(?:nnharness\.team_sync|team_sync\.py)\b[^;&|\n]{0,250}?\b(?:push|pull|push_to_|pull_from_|merge_run_pack|main)\b"
    r"|\bfrom\s+nnharness(?:\.team_sync)?\s+import\b.{0,250}?\b(?:push_to_|pull_from_|merge_run_pack|team_sync)\b"
    r")",
    re.S),
    need=("team-sync", "team_sync", "push_to_", "pull_from_", "merge_run_pack"))

CACHE_GC_CTL = _LazyRegex(lambda: re.compile(
    r"(?:"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"cache\b") + r"cache\b[^;&|\n]{0,200}?\bgc\b[^;&|\n]{0,200}?--apply\b"
    r"|\bexpctl(?:\.py)?\b[^;&|\n]{0,120}?\bcache\b[^;&|\n]{0,200}?\bgc\b[^;&|\n]{0,200}?--apply\b"
    r"|\bnnharness\.cli\b[^;&|\n]{0,120}?\bcache\b[^;&|\n]{0,200}?\bgc\b[^;&|\n]{0,200}?--apply\b"
    r"|\b(?:nnharness\.cas|cas\.py)\b.{0,300}?(?:\bgc\b[^;&|\n]{0,200}?--apply\b|\bapply\s*=\s*True\b)"
    r"|\bgc_cas\s*\([^)\n]{0,300}?\bapply\s*=\s*True\b"
    r")",
    re.S),
    need=("--apply", "apply"))

SWEEP_RUN_CTL = _LazyRegex(lambda: re.compile(
    r"(?:"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"sweep\b") + r"sweep\b[^;&|\n]{0,200}?\brun\b"
    r"|\bexpctl(?:\.py)?\b[^;&|\n]{0,120}?\bsweep\b[^;&|\n]{0,200}?\brun\b"
    r"|\bnnharness\.cli\b[^;&|\n]{0,120}?\bsweep\b[^;&|\n]{0,200}?\brun\b"
    r"|\b(?:nnharness\.sweep|sweep\.py)\b[^;&|\n]{0,250}?\b(?:run|run_sweep)\b"
    r"|\bfrom\s+nnharness(?:\.sweep)?\s+import\b.{0,250}?\brun_sweep\b"
    r")",
    re.S),
    need=("sweep", "run_sweep"))

EVOLVE_HARNESS_CTL = _LazyRegex(lambda: re.compile(
    r"(?:"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"evolve-harness\b") + r"evolve-harness\b"
    r"|\bexpctl(?:\.py)?\b[^;&|\n]{0,120}?\bevolve-harness\b"
    r"|\bnnharness\.cli\b[^;&|\n]{0,120}?\bevolve-harness\b"
    r"|\b(?:nnharness\.evolve_harness|evolve_harness\.py)\b"
    r"|\bfrom\s+nnharness(?:\.evolve_harness)?\s+import\b.{0,250}?\b(?:evolve_harness|rrsi_evaluate_patch|evolve_charter)\b"
    r")",
    re.S),
    need=("evolve-harness", "evolve_harness", "rrsi_evaluate_patch", "evolve_charter"))

AUDIT_OVERRIDE_CTL = _LazyRegex(lambda: re.compile(
    r"(?:"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"audit-stack\b") + r"audit-stack\b"
    r"|\bexpctl(?:\.py)?\b[^;&|\n]{0,120}?\baudit-stack\b"
    r"|\bnnharness\.cli\b[^;&|\n]{0,120}?\baudit-stack\b"
    r"|\b(?:nnharness\.audit_stack|audit_stack\.py)\b"
    r"|\bfrom\s+nnharness(?:\.audit_stack)?\s+import\b[^;\n]{0,200}?\baudit_stack\b"
    r")[^;&|\n]{0,300}?(?:--allow-unsigned-overlay\b|--advisory-db(?:\b|=)|\ballow_unsigned_overlay\s*=\s*True\b|\badvisory_db\s*=)",
    re.S),
    need=("--allow-unsigned-overlay", "--advisory-db", "allow_unsigned_overlay", "advisory_db"))

GDPR_ERASE_CTL = _LazyRegex(lambda: re.compile(
    r"(?:"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(r"gdpr\b") + r"gdpr\s+" + _nn_flag_prefix(r"erase\b") + r"erase\b"
    r"|\bexpctl(?:\.py)?\s+" + _nn_flag_prefix(r"gdpr\b") + r"gdpr\s+" + _nn_flag_prefix(r"erase\b") + r"erase\b"
    r"|\bnnharness\.cli\b[^;&|\n]{0,120}?\bgdpr\s+" + _nn_flag_prefix(r"erase\b") + r"erase\b"
    r"|\b(?:nnharness\.gdpr_vault|gdpr_vault\.py)\s+" + _nn_flag_prefix(r"erase\b") + r"erase\b"
    r"|\bnnharness\.gdpr_vault\b[^;\n]{0,250}?\berase_subject\b"
    r"|\bfrom\s+nnharness(?:\.gdpr_vault)?\s+import\b[^;\n]{0,200}?\berase_subject\b"
    r"|\berase_subject\s*\("
    r")",
    re.S),
    need=("erase",))

_INLINE_SIGNING_REF_RE = _LazyRegex(lambda: re.compile(
    r"\bnnharness\.signing\b|\bfrom\s+nnharness\s+import\b[^;\n]{0,200}?\bsigning\b"
    r"|(?:import_module|run_module)\s*\([^)\n]{0,160}?['\"]nnharness\.signing['\"]",
    re.S,
), need=("signing",))
_INLINE_SIGNING_VERIFY_ONLY_RE = re.compile(
    r"^\s*(?:(?:python[0-9.]*(?:\.exe)?|py(?:\.exe)?)\s+(?:-[a-zA-Z]+\s+)*-c\s+(['\"])\s*)?"
    r"from\s+nnharness\.signing\s+import\s+verify_signature\s*;"
    r"[^;]*\bverify_signature\s*\([^)]*\)\s*(?:\1\s*)?$",
    re.S,
)
_INLINE_WAIVER_REF_RE = _LazyRegex(lambda: re.compile(
    r"\bnnharness\.audit_stack\b|\bfrom\s+nnharness\s+import\b[^;\n]{0,200}?\baudit_stack\b"
    r"|(?:import_module|run_module)\s*\([^)\n]{0,160}?['\"]nnharness\.audit_stack['\"]",
    re.S,
), need=("audit_stack",))
_INLINE_WAIVER_RISK_RE = re.compile(
    r"\b(?:add_waiver|waive|main|getattr|import_module|run_module)\b|import\s+\*|\bfrom\s+nnharness\.audit_stack\s+import\b[^;\n]{0,160}?\bas\b",
    re.S,
)


def _hits_sign_ctl(s: str) -> bool:
    if SIGN_CTL.search(s):
        return True
    if _INLINE_SIGNING_REF_RE.search(s):
        # Allow strictly read-only CLI `python -m nnharness.signing verify ...` or `--help`
        if re.search(r"(?:^|\s)-m\s+nnharness\.signing\s+(?:verify\b|--help\b|-h\b)", s) and not re.search(
            r"(?:\b(?:sign|keygen|sign_file|generate_keypair|getattr|import_module|run_module)\b|--sign-key\b)", s
        ):
            return False
        if _INLINE_SIGNING_VERIFY_ONLY_RE.match(s) and not re.search(
            r"(?:\b(?:sign_file|generate_keypair|main|getattr|import_module|run_module|keygen)\b|--sign-key\b)", s
        ):
            return False
        return True
    return False


def _hits_waiver_ctl(s: str) -> bool:
    if WAIVER_CTL.search(s):
        return True
    if _INLINE_WAIVER_REF_RE.search(s) and _INLINE_WAIVER_RISK_RE.search(s):
        # Allow read-only `python -m nnharness.audit_stack` without waive/main/getattr/run_module
        if re.search(r"(?:^|\s)-m\s+nnharness\.audit_stack\b", s) and not re.search(
            r"\b(?:waive|add_waiver|getattr|import_module|run_module)\b", s
        ):
            return False
        return True
    return False


def _unquote_words(s):
    """Strip quotes wrapping whitespace-free fragments (e.g. `nn 'launch'`, `-Y'sign'`, `'--create-pr'`)
    without unquoting multi-word quoted strings like `grep "nn launch" README.md`."""
    prev, cur = None, s
    for _ in range(3):
        if cur == prev:
            break
        prev = cur
        cur = re.sub(r"(['\"])([^'\"\s]*)\1", r"\2", cur)
    return cur
PUBLISH = re.compile(
    r"\b(?:hf|huggingface-cli)\s+(?:upload(?:-large-folder)?|repos?\s+create)\b|\bpush_to_hub\s*\(|\btwine\s+upload\b|"
    r"\bgh\s+(?:repo|release|gist)\s+create\b|\bdocker\s+push\b")
_FETCH = r"\b(?:curl|wget|iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b"
PIPE_TO_SHELL = re.compile(
    _FETCH + r"[^;&]*\|\s*(?:sudo\s+)?(?:(?:(?:ba|z|da|k|c)?sh|pwsh|powershell|iex|Invoke-Expression)\b|"
    r"python3?\s*-?\s*(?=$|[;&|]))|\b(?:ba|z)?sh\s+(?:-c\s+)?[\"']?(?:<\(|\$\()\s*" + _FETCH, re.I)
# what the read-only subagents may not run (the shell rules above apply to them as well)
_MUT_EXPCTL_SUBS = (
    r"(?:launch|stop|resume|_supervise|freeze|score|plan|profile|export-check|wrap|report|finalize|ui|"
    r"grader-check|export-rl|init|gc-checkpoints|rollback|data-manifest|sync|eval-import|rescore|audit-ckpt|radar|"
    r"sweep|cache|prompts|team-sync|bisect|handbook|evolve-harness|gdpr)\b"
)
_MUT_NN_SUBS = (
    r"(?:launch|stop|resume|freeze|score|plan|profile|export-check|wrap|report|install|demo|finalize|ui|"
    r"grader-check|export-rl|init|quickstart|setup|loop|remote|gc-checkpoints|rollback|data-manifest|sync|capsule|"
    r"eval-import|rescore|audit-ckpt|radar|sweep|cache|prompts|team-sync|bisect|handbook|evolve-harness|gdpr)\b"
)
_V9_MUT_CLI = (
    r"sweep\s+(?:init|ask|tell|run)\b|cache\s+(?:run|gc)\b|"
    r"prompts\s+(?:commit|tag|promote-trace)\b|team-sync\s+(?:push|pull)\b|"
    r"bisect\s+run\b|evolve-harness\b|"
    r"gdpr\s+" + _nn_flag_prefix(r"(?:store|erase)\b") + r"(?:store|erase)\b"
)
_V9_MUT_MODS = (
    r"sweep|cas|prompts|team_sync|bisect_eval|reliability|evolve_harness|handbook|genai_traces|gdpr_vault"
)
MUTATING = _LazyRegex(lambda: re.compile(
    r"\bexpctl(?:\.py)?\s+" + _nn_flag_prefix(_MUT_EXPCTL_SUBS)
    + r"(?:launch|stop|resume|_supervise|freeze|score|plan|profile|export-check|wrap|report|finalize|ui|"
    r"grader-check|export-rl|init|gc-checkpoints|rollback|data-manifest|sync|eval-import|rescore|"
    r"audit-ckpt\s+gc\b|radar\s+(?:check|decide|snooze|ignore|regret|stage-advisory)\b|"
    + _V9_MUT_CLI + r")\b|"
    r"\bexpctl(?:\.py)?\b[^;&|\n]{0,300}?\bcompare\b[^;&|\n]{0,300}?--claim\b|"
    + _NN_CMD + r"\s+" + _nn_flag_prefix(_MUT_NN_SUBS)
    + r"(?:launch|stop|resume|freeze|score|plan|profile|export-check|wrap|report|install|demo|finalize|ui|"
    r"grader-check|export-rl|init|quickstart|setup|gc-checkpoints|rollback|data-manifest|sync|eval-import|rescore|"
    r"audit-ckpt\s+gc\b|radar\s+(?:check|decide|snooze|ignore|regret|stage-advisory)\b|"
    r"capsule\s+export\b|(?:loop|remote)\s+(?!status\b)\w|"
    + _V9_MUT_CLI + r")\b|"
    + _NN_CMD + r"\b[^;&|\n]{0,300}?\bcompare\b[^;&|\n]{0,300}?--claim\b|"
    r"(?:\bexpctl(?:\.py)?|" + _NN_CMD + r"|\bnnharness\.cli\b)[^;&|\n]{0,200}?\bbisect\b[^;&|\n]{0,200}?\bflakes\b[^;&|\n]{0,200}?--save\b|"
    r"(?:\bexpctl(?:\.py)?|" + _NN_CMD + r"|\bnnharness\.cli\b)[^;&|\n]{0,200}?\bhandbook\b[^;&|\n]{0,200}?--out(?:\b|=)|"
    r"\bnnharness\.cli\b[^;&|\n]{0,120}?\b(?:launch|stop|resume|freeze|score|plan|profile|export-check|wrap|report|"
    r"install|demo|finalize|ui|grader-check|export-rl|init|quickstart|setup|gc-checkpoints|rollback|data-manifest|sync|"
    r"eval-import|rescore|audit-ckpt\s+gc|radar\s+(?:check|decide|snooze|ignore|regret|stage-advisory)|"
    + _V9_MUT_CLI + r")\b|"
    r"\bnnharness\.(?:finalize|webui|vaccine|rl_export|templates|ckpt_guard|telemetry|mirrors|eval_bridge|compliance|audit_stack|radar|"
    + _V9_MUT_MODS + r")\b|"
    r"\b(?:finalize|webui|vaccine|rl_export|templates|ckpt_guard|telemetry|mirrors|eval_bridge|compliance|audit_stack|radar|"
    + _V9_MUT_MODS + r")\.py\b|"
    r"\bfrom\s+nnharness\s+import\b[^;\n]{0,200}?\b(?:integrity|finalize|webui|vaccine|rl_export|templates|signing|ckpt_guard|telemetry|mirrors|eval_bridge|compliance|audit_stack|radar|"
    + _V9_MUT_MODS + r")\b|"
    r"\bfrom\s+nnharness\.(?:integrity|finalize|webui|vaccine|rl_export|templates|signing|ckpt_guard|telemetry|mirrors|eval_bridge|compliance|audit_stack|radar|"
    + _V9_MUT_MODS + r")(?:\.\w+)?\s+import\b|"
    r"\bnn(?:loop|remote)(?:\.py)?\s+(?!status\b)\w|"
    r"\bgit\s+(?:commit|push|reset|checkout|switch|merge|rebase|stash|clean|restore|add|rm|mv|tag|branch|am|"
    r"cherry-pick|revert|pull|fetch|apply)\b|"
    r"\b(?:pip3?|uv|conda|mamba|micromamba|pixi|poetry|npm|npx)\s+(?:install|add|remove|sync|update|uninstall|lock)\b|"
    r"\b(?:torchrun|deepspeed|nohup|setsid|tmux|screen|sbatch|srun|docker|podman)\b|\baccelerate\s+launch\b"),
    need=("expctl", "nn", ".py", "git", "pip", "uv", "conda", "mamba", "pixi", "poetry",
          "npm", "npx", "torchrun", "deepspeed", "nohup", "setsid", "tmux", "screen",
          "sbatch", "srun", "docker", "podman", "accelerate"))
PY_WRITES = re.compile(  # open() counts with a complete write mode ('w', "ab", 'r+'), not with a path that starts with w.
    # Its path may be a call in a call: open(os.path.join(os.getcwd(), name), 'w').
    # pathlib's .rename(x) and .replace(x) count with their one argument (str.replace(a, b) has two), and like
    # .touch( not where a quote and a blank follow the bracket, which is a search for the word: grep "\.replace(" src
    r"open\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*?['\"](?=[rbtU]*[wax+])[rwaxbtU+]{1,4}['\"]|write_text|write_bytes|"
    r"shutil\.(?:rmtree|move|copy)|"
    r"os\.(?:remove|unlink|rename|replace|makedirs|mkdir|truncate|link|symlink)|"
    r"\.(?:(?:rename|replace)\((?![^()]*,)|(?:touch|symlink_to|hardlink_to|link_to)\()(?![\"']?(?:\s|$))|"
    r"\.to_(?:csv|parquet|json)\(|torch\.save|np\.save|\.savefig\(|"
    # since 19 November 2026: a file opened below the built-in open(), a mode that the text gives by a name
    # (open(f, m)), fileinput's edit in place, and an archive that the standard library unpacks
    r"os\.open\(|\bFileIO\(|open\([^(),]*,\s*(?:mode\s*=\s*)?(?!['\"\d])[A-Za-z_][\w.]*\s*[,)]|"
    r"\bfileinput\b[^;\n]*?\binplace\b|(?<!\.str)\.extractall\(|unpack_archive|"
    r"\bgetattr\s*\([^()\n]*builtins")
# the call with which program text unpacks an archive, and its arguments where they hold no call of their own
# (pandas has a .str.extractall of its own)
PY_UNPACK = re.compile(r"((?<!\.str)\.extractall|unpack_archive)(?:\(([^()]*)\))?")
# A database file is written by what is done with it after this call. The main session is asked where the line names
# a kept file; a read-only agent may open one, as it reads a study's database
PY_OPENS = re.compile(r"sqlite3\.connect")
# Program text in a language whose write calls this guard keeps no list of (node -e, perl -e, ruby -e, php -r): on a
# line that runs one, a call whose name has a word of writing in it counts as a write verb (fs.writeFileSync(...),
# File.write "f", unlink $f, file_put_contents(...), FileUtils.rm_rf(...), write.csv(...)), and so do a call that
# starts a command (system "...", execSync(...)) and a file opened to be written (perl's open(F, ">f"), a mode
# given as , 'w' or = "a+"). The word alone is none (perl -ne 'print if /saved/' reads), and neither is one that
# ends a quoted text (scripts['save']), a write to the screen as a call on its stream (process.stdout.write(...),
# $stderr.write "x"), or node's createHash(, createHmac(, createInterface(, createRequire( and createReadStream(,
# which make no file. Two that read stay refused: a stream given as an argument (PHP's fwrite(STDERR, ...), julia's
# write(stdout, x)), which a variable of that name could be as well, and a regular expression's .exec( in node,
# which in perl and PHP, where a dot joins two texts, is the call that starts a command.
# The language's name is the program's: with a version (lua5.4, julia-1.10, nodejs) or .exe, not a folder or a file
# of that name (grep -rn "writeFile(" node/, perl.pl), nor a file's ending (web/index.php, --include=*.php). A word
# of its own does count, whatever it is there (grep -v node), and so does an ending in a list in braces
# (--include=*.{php,rb}): a brace opens a block of PowerShell too, where the program stands right behind it.
# The name that a word of writing stands in is read to its end once and not given back letter by letter: a call's
# bracket, blank or quote can only follow the whole name
_CALL = r"(?:\s*\(|\s+[\"'$@])"
LANG = re.compile(r"(?<![.*])\b(?:node(?:js)?|deno|bun|perl|ruby|php|lua(?:jit)?|Rscript|julia)(?:-?\d[\d.]*)?(?:\.exe)?"
                  r"(?![\w./\\:-])", re.I)
LANG_WRITES = re.compile(
    r"(?<!(?i:std(?:out|err))\.)(?i:write|append|delet|link|remov|renam|truncat|cop[yi]|mov[ei]|mk(?:dir|path|dtemp)|"
    r"creat(?!e(?:Read|Hash|Hmac|Interface|Require))|save|chmod|chown|touch|put_contents)(?=([\w.]*))\1" + _CALL +
    r"|(?<![a-zA-Z])(?:rm|mv|cp|ln)(?:Sync|dir|_\w+)?" + _CALL +
    r"|\b(?:exec\w*|spawn\w*|system|popen|shell_exec|passthru)" + _CALL +
    r"|\bopen\b[^;\n]*?['\"]\s*(?:\+?>|\+<)|[,=:]\s*['\"][wax]\+?b?t?['\"]|\bsink\s*\(")
# awk writes by a redirection inside its program (print > "f"), into a command it starts (print | "cmd",
# system(...)), and gawk in place. A comparison stands in front of the print, not behind it ($3 > 5 {print}), and a
# > inside a text that it prints is none (printf "%d -> %s\n", NR, $0), nor one inside the text that the shell's
# own printf is given in front of the pipe (printf 'epoch -> loss\n' | awk '{print $1}'). The shell's pipe into awk
# ends a statement as well, so that a printf in front of it does not lend awk the redirections behind its program
# (printf 'x\n' | awk '{print $1}' f 2>&1 | tail -5). The screen and the void
# are no files: print "bad row" > "/dev/stderr", where that name is the whole target and ends the statement (in a
# program in single quotes: in one in double quotes, where the name's own quotes are escaped, it still counts)
AWK = re.compile(r"\b[gmn]?awk\b", re.I)
AWK_WRITES = re.compile(r"\bprintf?\b(?:[^;}|\n\"']|\|(?!\s*[^\s;&|]*awk\b)|\"[^\"\n]*\"|'[^'\n]*')*?"
                        r"(?:>(?!>?\s*\"/dev/(?:stderr|stdout|null|tty)\"\s*(?:[;}\n']|$))|\|&?\s*[\"'])|\bsystem\s*\(|"
                        r"\s-i\s*inplace\b|--include[= ]inplace\b")
# PowerShell and cmd.exe forms of the write, delete and kill rules. Case is ignored; the short aliases count only
# where a command starts (line start, after ; & | ( {, or after /c or /k, with which cmd starts a command, in either
# case of the letter: was until 21 November 2026 the small letter alone in the rules that keep the case. The option
# counts behind any program, see _START).
_AT = r"(?:^|[;&|({`]|\s/[ckCK]\s)\s*"
PS_WRITE = re.compile(
    r"\b(?:(?:Set|Add|Clear)-Content|Out-File|Tee-Object|(?:Copy|Move|Remove|New|Rename|Set|Clear)-Item(?:Property)?|"
    r"Export-(?:Csv|Clixml)|Expand-Archive|xcopy|robocopy)\b|::(?:Write|Append|Delete|Move|Copy|Create|Replace)\w*\(|"
    # .NET's streams, as a type is written ([IO.StreamWriter], [FileStream], New-Object IO.FileStream), not as a
    # file's name (src/io/filestream.py); ::OpenRead( and ::OpenText( read
    r"::Open(?:Write)?\(|(?:\bIO\.|\[|\bNew-Object\s+)(?:(?:Stream|Binary)Writer|FileStream)\b|"
    r"\b(?:iwr|irm|Invoke-(?:WebRequest|RestMethod))\b[^;&|\n]*?\s-(?:outf\w*|o)(?:=|:|\s)|"
    r"\.(?:Delete|MoveTo|CopyTo)\(|"  # a file object's own calls: (Get-Item f).Delete()
    + _AT + r"(?:sc|ac|clc|ri|del|erase|rd|copy|move|ren|rename|cpi|mi|ni|rni)\b", re.I | re.M)
PS_DELETE = re.compile(r"\b(?:Remove-Item|Clear-Content)\b|::Delete\(|" + _AT + r"(?:ri|del|erase|rd|rmdir|clc)\b",
                       re.I | re.M)
PS_KILL = re.compile(r"\b(?:Stop-Process|spps|taskkill)\b|\bwmic\b[^;&|]{0,200}?\bterminate\b|\bos\.kill(?:pg)?\(|"
                     r"\.(?:kill|terminate)\(\)", re.I)
# a command that hands text to a nested shell or an interpreter (bash -c "...", python -c "...", cmd /c "...")
SHELLS = re.compile(r"\b(?:(?:ba|z|da|k)?sh|cmd|powershell|pwsh|python[0-9.]*|py|node|perl|ruby|eval|trap|iex|"
                    r"Invoke-Expression|scriptblock|wsl|ssh)\b", re.I)
POSIX_SHELL = re.compile(r"\b(?:(?:ba|z|da|k)?sh|eval|trap|wsl|ssh)\b", re.I)
# the word behind which the text stands: a flag, also in a group of letters (sh -ce, bash -xc, perl -ne) and cut
# short as PowerShell allows (-com), or the command itself (eval "...", trap '...' EXIT)
CODE_FLAG = re.compile(r"^(?:-[a-z]{0,4}c[a-z]{0,6}|-[a-z]{0,4}e|-commandwithargs|--command|--eval|/c|/k|eval|trap|iex|"
                       r"invoke-expression)$", re.I)
# A sign that ends a command, opens a bracket or redirects is a letter of a word where the line quotes it or puts a
# backslash before it: eval : \; 'rm x'  and  eval : ';' 'rm x'  run rm. lex() gives such a sign as it gives the
# line's own, and gives no line's end at all. So own_signs() reads the line a second time, with each such sign
# changed into a letter that no line has (the backslash and the quotes stay, so the words stay the words) and with
# the line's end as a sign. KEPT finds them as lex() pairs a line's quotes: a character behind a backslash, a text
# in single quotes, a text in double quotes with the backslashes in it, and a comment, of which nothing is a word
# (so it is passed over, with the quotes in it). Behind a backslash and in single quotes a backtick is such a
# letter too: there it opens no command (in double quotes it opens one, unless a backslash stands before it). A
# tenth letter, _MARK, is put behind a word that the second reading is asked to find, and comes off with the rest
KEPT = re.compile(r"\\[\s\S]|'[^']*'|\"(?:\\[\s\S]|[^\"\\])*\"|#[^\n]*")
_AS_LETTER = {ord(s): chr(0xE000 + n) for n, s in enumerate(";&|<>()\n`")}
_AS_SIGN = {ord(v): chr(k) for k, v in _AS_LETTER.items()}
_IN_DOUBLE = {k: v for k, v in _AS_LETTER.items() if k != ord("`")}
_MARK = chr(0xE000 + len(_AS_LETTER))
_AS_SIGN[ord(_MARK)] = None
# a command whose output the line takes in: $(cat f), `cat f`. Its text is read as a command of its own, because
# quoting starts anew inside it: in "$(cat dat""a/x)" the two quotes are an empty string, not the end of one
SPLICED = re.compile(r"\$\(|`([^`]*)`")
# A call in program text that hands its arguments to a shell or starts them as a program, with the arguments up to
# the bracket that closes the call, past string literals and one pair of brackets inside
_PY_LIT = r"(?:'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")"
PY_CALL = re.compile(r"\b(?:system|popen|Popen|run|call|check_call|check_output|getoutput|exec[lv]p?e?|spawn\w*)\s*\("
                     r"((?:" + _PY_LIT + r"|[^()'\"]|\((?:" + _PY_LIT + r"|[^()'\"])*\))*)", re.S)
# ${name:-word}, ${name-word}, ${name:=word}, ${name:+word}: the shell may read the word in the name's place. The
# name may be a sign (${@:-word}, ${1-word}), and zsh takes none at all (${:-word})
PARAM_WORD = re.compile(r"\$\{[\w@*#?!$\[\]]*?:?[-+=]([^{}]*)\}")
# the same flag with its text attached (bash -c"echo x > f", cmd /c"type f"): what follows it is no plain option value
ATTACHED = re.compile(r"^(?:-[a-z]*?c|/[ck])(?=.*[^\w.=:,/@%+-])(.+)$", re.I | re.S)
ENCODED = re.compile(r"^[-/]e[a-z]*$", re.I)  # PowerShell's -EncodedCommand, which may be cut short (-enc, -e)
# a decoder whose output a shell or an interpreter runs (base64 -d <<< ... | sh, iex of FromBase64String), or that
# xargs makes the arguments of a command
_DECODER = (r"(?:base(?:64|32|nc)\b[^|;&]*?\s(?:-[a-zA-Z]*[dD][a-zA-Z]*|--decode)|certutil\s+-decode|xxd\s+-r|"
            r"openssl\s+(?:enc|base64)\b[^|;&]*\s-d)")
DECODER = re.compile(r"\b" + _DECODER + r"\b", re.I)
DECODE_TO_SHELL = re.compile(
    r"\b" + _DECODER + r"\b[^;&]*\|\s*"
    r"(?:sudo\s+)?(?:(?:ba|z|da|k|c)?sh|pwsh|powershell|iex|Invoke-Expression|python[0-9.]*|perl|node|ruby|xargs)\b|"
    r"\b(?:iex|Invoke-Expression)\b[^;&|]*FromBase64String|FromBase64String[^;&]*\|\s*(?:iex|Invoke-Expression)\b", re.I)
# code given on the command line that decodes text itself: what it does with the result (run it, open it as a path)
# is not on the line. Followed by "(": the bare word may be what a search looks for
DECODE_CALL = re.compile(
    r"\b(?:b(?:64|32|16|85)decode|a85decode|decodebytes|unhexlify|fromhex|a2b_\w+|decompress|FromBase64String|"
    r"FromHexString|atob|decode_base64|decode64)\s*\(|\bcodecs\.decode\s*\(|\bBuffer\.from\s*\(", re.I)
# what a shell takes out of a name before it runs the line: see readings()
ANSI_C =re.compile(r"\$'((?:\\.|[^'\\])*)'", re.S)
C_ESCAPE = re.compile(r"\\(x[0-9a-fA-F]{1,2}|u[0-9a-fA-F]{1,4}|U[0-9a-fA-F]{1,8}|[0-7]{1,3}|.)", re.S)
POSIX_PART = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"|\\(.)", re.S)
_WORD_SPAN_RE = re.compile(r"[^\s;&|<>()]+")
BRACE_WORD = re.compile(r"^[^\s;&|<>()]*\{[^{}\s]*,[^{}\s]*\}[^\s;&|<>()]*$")
WIN_ESCAPE = re.compile(r"[`^](?=[\w./\\:-])")
# PowerShell's quoted texts, its comment that ends on the line, and its escape character with what it escapes
PS_PART = re.compile(r"'[^']*'|\"(?:`.|[^\"`])*\"|<#.*?#>|`.", re.S)
PS_LINE = re.compile(PS_PART.pattern + r"|#[^\n]*", re.S)  # and, in the same pass, a comment to the end of the line
# PowerShell's escape character right before a line's end: every one; the one that stands apart (behind a blank,
# which a line's end is too, or at the text's start); and the one right behind a character that is no blank,
# before a plain line feed: a word's character, and a sign, a bracket or a quote as well, behind which PowerShell
# joins the two lines as a blank does, so that the first form is its reading there and the third is one more.
# See ps_joined() and readings()
PS_JOIN = re.compile(r"`\r?\n")
PS_APART = re.compile(r"(?<!\S)`\r?\n")
PS_GLUE = re.compile(r"(?<=\S)`\n")
# patterns of zsh and ksh that no rule here knows: see wild(). $(..), <(..) and =(..) are no groups: they run commands
GLOB_GROUP = re.compile(r"(?<![$<>=])([@!+?*]?)\(([^()\s]*)\)")
GLOB_FLAG = re.compile(r"\(#[^()\s]*\)[^\s;&|<>()]*")
GLOB_NOT = re.compile(r"(?<=/)\^[^/\s;&|<>()]*|(?<![^\s;&|<>()])\^[^/\s;&|<>()]*(?=/)")
GLOB_BUT = re.compile(r"^([^\s;&|<>()~]*[*?\[][^\s;&|<>()~]*)~[\w./*?\[\0][^\s;&|<>()]*$")


def _sub_brace_words(text: str, repl) -> str:
    """Linear O(N) brace-word expansion (avoids quadratic regex backtracking on long non-brace tokens)."""
    if "{" not in text or "," not in text:
        return text

    def _on_word(m):
        w = m.group(0)
        if "{" in w and "," in w and "}" in w:
            bm = BRACE_WORD.match(w)
            if bm is not None:
                return repl(bm)
        return w

    return _WORD_SPAN_RE.sub(_on_word, text)


def _sub_glob_but(text: str) -> str:
    """Linear O(N) zsh `pattern~other` stripping (avoids quadratic backtracking on long tokens)."""
    if "~" not in text:
        return text

    def _on_word(m):
        w = m.group(0)
        if "~" in w and ("*" in w or "?" in w or "[" in w):
            gm = GLOB_BUT.match(w)
            if gm is not None:
                return gm.group(1)
        return w

    return _WORD_SPAN_RE.sub(_on_word, text)
# text that joins paths from string literals: the gap between two of them, and the calls in which a comma joins
GAP = re.compile(r"[\s()\[\]]*([/,+])[\s()\[\]]*(?:[A-Za-z_][\w.]*\()?\s*|\s*")  # the second: nothing but blanks
JOINER = re.compile(r"(?:\bjoin|joinpath|Path|Combine)\s*\([^()\n;]{0,80}$")
WORDS = re.compile(r"[^\s\x00-\x1f'\"`()\[\]{},;=<>|]+")
WALK, WALK_S = 20000, 5  # files a walk looks at for sure, and the seconds a hook call may spend on the files beyond
# (these seconds, like LIMIT's, are counted on the clock that is never set: until 19 November 2026 on the system's)
GLOB = 200  # matches of a wildcard that are looked up one by one; each one behind them costs a look at its folder
# a change of folder: where a command starts (after blanks too): behind a separator, the ) of a case pattern, a
# shell keyword, a wrapper such as `time` or zsh's noglob, an assignment (X=1 cd data) or a redirection that stands
# first (>log cd data). PowerShell takes -Path:data and a parameter's name cut short
_CD_WORD = r"(?:cd|pushd|chdir|sl|Set-Location|Push-Location)"
_CD_AT = (r"(?:^|[;&|({)])\s*(?:(?:if|then|else|elif|while|until|do|time|command|builtin|eval|noglob|nocorrect|!"
          r"|[a-z_]\w*=\S*|\d*[<>][<>&|]*\s*[^\s;&|()<>]+)\s+)*")
# The folder ends at a redirection (cd data</dev/null), and a shell lets one splice it from pieces (d"at"a, 'da'ta)
CD = re.compile(_CD_AT + _CD_WORD + r"\s+(?:-[lpe]\w*(?::|\s+)|(?:/d|--)\s+)*((?:\"[^\"]*\"|'[^']*'|[^\s;&|)<>'\"]+)+)",
                re.I | re.M)
# MAY_CD: one of these words stands where a word begins. A text without one holds nothing for CD or for what saves()
# asks about a change of folder, and is not searched for it: such a search begins at every separator and reads a
# variable's value on to the next blank, which takes the square of the length of a=1;b=2;c=3;... (see _lead)
MAY_CD = re.compile(r"(?<![\w./-])(?:popd|Pop-Location|" + _CD_WORD + ")", re.I)
ASSIGN = re.compile(r"^[A-Za-z_]\w*=")  # NAME=value in front of a command
# file filters of search commands, each tool's own: rg -g/--glob/-t, grep --include/--exclude/--exclude-dir, find -name
_VAL = r"(\"[^\"]*\"|'[^']*'|[^\s;&|]+)"
# where a move goes to, when an option says it (mv -t, in a group of letters too; mv -T is another option). Without
# one it is the last argument
MOVE_TO = re.compile(r"\s(?:-[a-zA-Z]*t|--target-directory|(?i:-Dest\w*|-New\w*))(?:=|:|\s+)" + _VAL)
# env -C dir (or --chdir) runs its command in that folder, as git -C dir runs git there
ENV_C = re.compile(r"(\benv(?:\s+(?:-u\s+\S+|-[^C\s]\S*|[A-Za-z_]\w*=\S*))*)\s+(?:-[a-zA-Z0]*C|--chdir)(?:=|\s+)" + _VAL)
# find's -exec ... \; ends at an escaped or quoted semicolon, which is no separator of commands
FIND_END = re.compile(r"(\s-(?:exec|execdir|ok|okdir)\s(?:[^;&|\n'\"]|'[^']*'|\"[^\"]*\")*?\s)(?:/;|';'|\";\")")
# what may stand between the start of a command (or of a $(...) in it) and the tool that it runs
_WRAP = "sudo|time|timeout|nice|command|exec|env|nohup|setsid|caffeinate|if|then|else|elif|while|until|do|!"
# a wrapper's options, of which some take a value (conda run -n ml, uv run --with black, sudo -u me, xargs -I {},
# and since 19 November 2026 env -C <folder>: a program that counts where a command starts stood unseen behind it)
_LEAD = (r"%(gap)s*(?:(?:(?:%(wrap)s)(?:\s+(?:-[npuIC]|--(?:name|prefix|with|from|python|project|directory|chdir|cd))"
         r"\s+[^\s;&|]+|\s+-\S+|\s+\d\S*)*|[A-Za-z_]\w*=%(blank)s%(value)s)%(gap)s+)*")


def _lead(wrap: str, signs: str = "") -> str:
    """The pattern of what leads to a command's word, with these wrappers. It reads a variable's value (X=1 cmd) up
    to the next blank, with every sign in it, and the blanks behind each of its words with the line breaks in them.
    So in a=1;b=2;c=3 ... cmd each `;` begins a lead that runs on to that one blank, and in a text of lines that each
    set a variable each line begins one that runs on to the last: a search that finds nothing took the square of the
    text's length (0.06 s for 2,000 of a=1; and 6.2 s for 20,000, in each of a dozen patterns, 21 November 2026).
    signs: for a pattern that is only asked whether a command stands somewhere in the text, never where its lead
    begins or what it holds. The signs are those at which that pattern starts by itself, and it must start at a
    line's beginning (^ with re.M) as well. Then a value ends in front of a sign that a blank or another variable
    follows, and the blanks in front of the lead and behind each variable or wrapper in it hold no line break (the
    one behind a variable's `=`, those among a wrapper's options and inside a wrapper of two words, uv run, still
    do): what stands behind such a place is found from there, with the same words behind it, so the answer is the
    one it was, and a row of variables is read once and no longer again from each of its signs.
    And a blank behind a variable's `=` (X= cmd, which the lead also reads as X set to the next word) is taken only
    in front of a word that sets no variable itself. In a= b= c= ... cmd each word was a variable of its own or the
    value of the one before it, both with the same words behind them, so a search that found nothing took 1.6 times
    as long with each word: thirty of them in front of echo 'x' took the guard past its limit (21 November 2026).
    Not so where the lead itself is read (the text a match holds, where it begins, how many there are): the lead
    without signs stays for that, behind a search with signs that says whether it has anything to find.
    What still takes the square: a wrapper's options, which run over the signs in both forms (env -i;env -i;...),
    and the lead without signs on a row of variables in a text that has what it reads (a=1;a=1;... cd sub), which
    for a command word in quotes is every place where one could begin (a=1;a=1;... echo "r${i}": see WORD_ANY). And
    what still grows by a factor with each word: variables set to nothing with a wrapper's word between them (a= env
    a= env ...), a wrapper's options that read in two ways (sudo -u -u -u ...), and the lead without signs on a row
    of variables set to nothing in such a text (a= b= c= ... echo x and black . on the next line)."""
    return _LEAD % ({"wrap": wrap, "gap": r"\s", "blank": r"\s?", "value": r"\S*"} if not signs else
                    {"wrap": wrap, "gap": r"[^\S\n]", "blank": r"(?:\s(?=\S)(?![A-Za-z_]\w*=))?",
                     "value": r"(?:(?![%s](?:[A-Za-z_]\w*=|\s))\S)*" % signs})


COMMAND_START = re.compile(r"^" + _lead(_WRAP) + r"(?:\S*/)?$", re.S)


def _is_command_start(prefix: str) -> bool:
    """Linear O(N) check whether `prefix` ends where a command may start (no `.*` backtracking)."""
    cut = max(prefix.rfind("("), prefix.rfind("{"), prefix.rfind("`"))
    tail = prefix[cut + 1:] if cut >= 0 else prefix
    if len(tail) > 4096:
        return False
    return bool(COMMAND_START.match(tail))
# a command word in quotes ("grep" -r x ., $'grep', behind xargs too) is the same command. Not one with a blank in
# it: unquoted it would be two (that one, and a word put together from quoted pieces, is read by named()).
# QUOTED_ANY: is there one? (see _lead)
_QUOTED_AT = r"((?:^|[;&|({`])%s)\$?(['\"])([\w./:-]+)\2(?=[\s;&|)]|$)"
QUOTED_COMMAND = re.compile(_QUOTED_AT % _lead(_WRAP + "|xargs"), re.M)
QUOTED_ANY = re.compile(_QUOTED_AT % _lead(_WRAP + "|xargs", ";&|({`"), re.M)
# Files of notes. The edit tools write their text unread, because documentation may name the test set, so a command
# line or a file's new text that runs one as code is asked about: see runs_notes()
NOTES = r"\.(?:md|mdx|rst)"
NOTES_RUN = ("Runs a file of notes (.md, .mdx, .rst) as code. The edit tools write such files without this guard "
             "reading their text, so what would run here is unchecked and may read sealed test data. Put the code "
             "into a code file, or approve only if you know what the notes file runs.")
NOTE_RX = re.compile(NOTES + r"(?![\w.-])", re.I)
_W1 = r"[^\s;&|<>()'\"`]"  # a character of a word
_NOTE = _W1 + "*" + NOTES + r"(?![\w.-])"
# where a runner takes its script, a wildcard too that may name such a file (peek.*, pee*), but not run_*.py
_SCRIPT = r"(?:" + _NOTE + r"|(?!" + _W1 + r"*\.\w+(?=[\s;&|<>()]|$))(?=" + _W1 + r"*[*?\[])" + _W1 + "+)"
# (/C and /K are cmd's /c and /k: was until 21 November 2026 the small letter alone, so that the rules which keep
# the case of a program's options saw no command behind the capital one, and cmd /K tar xf a.tar passed unasked.
# shortcut: the option starts a command behind any program, not behind cmd alone, which a line may name in ways
# that no rule knows (%COMSPEC% /c). So a word behind another program's /c or /C is read as a command too: a
# read-only agent is refused  find /C install log.txt  and  dir /C install  as a write. With the small letter both
# were refused before that day too, with the capital one they are since it. Upgrade with COMMAND_WORD's reading,
# which knows cmd by its name)
_START = r"(?:^|[;&|({`]|\s/[ckCK]\s)"
_WRAPS = (_WRAP + r"|xargs|builtin|winpty|stdbuf|wsl|uvx|(?:uv|conda|mamba|micromamba|poetry|pipenv|pixi|"
          r"pipx|pdm|hatch|rye)\s+run|uv\s+tool\s+run|(?:python[0-9.]*|py)\s+-m")
_LEADS, _LEADS_ANY = _lead(_WRAPS), _lead(_WRAPS, ";&|({`")
# _GO: where a command starts, for a pattern that is asked whether its command stands in a text (see _lead).
# _GO_EACH: the same with all that leads to the command, for one whose matches are counted or read
_GO = _START + _LEADS_ANY + r"(?:" + _W1 + "*/)?"
_GO_EACH = _START + _LEADS + r"(?:" + _W1 + "*/)?"
_PROG = (r"(?:(?:ba|z|da|k|c|tc|fi)?sh|cmd|python[0-9.]*|pypy[0-9.]*|py|node|deno|bun|perl|ruby|php|lua|Rscript|julia|"
         r"pwsh|powershell)(?:\.exe)?")
# the word ends there: `source: notes.md` in a configuration file and `cmd = [...]` in a program are no commands
_RUNNER = r"(?:" + _PROG + r"|source|\.)(?=\s|<|$|[;&|)])"
# The program whose flag a text stands behind, by the end of its word, since lex() takes a path's backslashes off
# (eval, trap and iex are their own flag). And those of them that are a shell, which reads the text as a line:
# sh, bash, zsh, dash, ksh, csh, tcsh, fish, pwsh, cmd, powershell and the three.
# shortcut: the last word before the flag that ends like one counts, so a word that only ends so (publish -c) is
# taken for a shell, and behind bash --rcfile x.py -c the text counts as python's; that takes each command's words
FLAG_PROG = re.compile(r"(?:" + _PROG + r"|eval|trap|iex|invoke-expression)$", re.I)
SHELL_PROG = re.compile(r"\w{0,2}sh|cmd|powershell|eval|trap|iex|invoke", re.I)
# Where the line names such a shell for certain: by its whole word, with a path at most before it (not "*.sh", run.sh
# or publish), and for the three that are their own flag by a word of that name where a command starts (not the mode
# of  train.py --mode eval,  the folder of  ls eval  or the pattern of  grep -e eval)
SURE_WORD = re.compile(r"^(?:(?:ba|z|da|k|c|tc|fi)?sh|cmd|pwsh|powershell)(?:\.exe)?$", re.I)


def _is_sure_shell_word(tok: str) -> bool:
    """Linear O(N) check whether `tok` basename names a shell executable (no `.*` backtracking)."""
    base = str(tok or "").replace("\\", "/").rsplit("/", 1)[-1]
    return len(base) <= 20 and bool(SURE_WORD.match(base))
SURE_OWN = re.compile(_GO + r"(?i:eval|trap|iex|invoke-expression)(?=\s|$)", re.M)
# a runner's options and their values, on its line: words without a dot or a slash, and none that was quoted text
# with blanks in it (the code behind -c or -e, whose next argument is data). -m counts only with a module that runs
# the file it is given
_OPTS = (r"(?:[ \t]+(?!-m(?![ \t]*(?:runpy|pdb|cProfile|profile|trace|doctest|coverage)\b))"
         r"(?:-[^\s;&|<>]*|[^\s;&|<>./=:,\[\]{}()'\"-][^\s;&|<>./]*))*")
_DASH = r"(?:[ \t]+-[^\s;&|<>]*)*"
RUNS_NOTES = re.compile(_GO + _RUNNER + _OPTS + r"[ \t]*(?:[ \t]|<)[ \t]*" + _SCRIPT,  # python notes.md, . ./notes.md,
                        re.I | re.M)                                                    # bash -s < notes.md
# a pipe into a runner that has no script of its own (cat notes.md | python -, gc notes.md | iex): runs_notes() looks
# for the file in front of it
PIPED = re.compile(r"(?<!\|)\|" + _LEADS + r"(?:" + _W1 + r"*/)?(?:" + _RUNNER + _OPTS
                   + r"|(?:iex|Invoke-Expression)\b)[ \t]*(?=$|[;&|)])", re.I | re.M)
# text put into a command line where code stands: eval "$(cat notes.md)", iex (gc notes.md -Raw),
# bash -c "$(cat notes.md)", sh <(sed -n 2,5p notes.md), python $(ls *.md)
SPLICES_NOTES = re.compile(
    _GO + r"(?:(?:eval|iex|Invoke-Expression)(?![\w.-])[^;&>\n]*?|" + _RUNNER + _DASH
    + r"[ \t]*(?:[<=]\(|\"[^\"\n]*?(?:\$\(|`)|'?(?:\$\(|`)|\()[^)`\n]*?)(?<!" + _W1 + ")" + _NOTE, re.I | re.M)
# Where a word ends: at a space, at the line's end, or at a sign that ends a command or opens a redirection (tar x;
# patch<fix.patch). Not at "(": patch(x) is a call in program text, and install() { a function of the shell
_WEND = r"(?=[\s;&|)<>]|$)"
# A command word with a quote or a backslash in it, as a shell takes it where a command may start: the whole word,
# with the pieces of it that stand in quotes. Or a quoted text anywhere else, which named() passes over, so that it
# looks at no word inside one. A bracket right behind a name, a ")", a "]" or a "=" opens the arguments of a call
# or a list in program text (d.get("patch"), $s.Contains('rm'), steps=("install" "train")), and no command. And
# /c or /k starts a command behind cmd alone: find /c "install" log.txt counts lines. In either case of the letter,
# as cmd takes it (was until the reading of 21 November 2026: the small letter alone)
_WORD_GO = (r"((?:^|[;&|{`]|(?<![\w)\]=])\(|(?i:(?<=\bcmd)|(?<=\bcmd\.exe))(?:\s+/\w+)*?\s/[ckCK]\s)%s"
            r")(?=[^\s;&|<>()'\"`\\]*['\"\\])")
_WORD_AT = _WORD_GO + "((?:" + QUOTED.pattern + "|" + _W1 + ")+)" + _WEND
COMMAND_WORD = re.compile(_WORD_AT % _LEADS + "|" + QUOTED.pattern, re.M)
# Redirections of what a command writes, each with its target, where they stand right behind a command word: 2>nul,
# >nul 2>&1, >> log.txt, 2>"my logs\err.txt". named() looks past them for an argument of the word. What a target has
# in double quotes on its line is of the target, with the blanks in it; a quote that does not close there ends the
# look, and what follows counts as an argument (so the text before it is read as a program, which is asked about)
OUT_FIRST = re.compile(r"(?:[ \t]*\d*>[>&]?[ \t]*(?:\"[^\"\n]*\"|[^\s;&|<>()\"])*)*")
# WORD_ANY: may there be such a command word? (see _lead) It reads up to where the word would begin (_WORD_GO), and
# not the word. COMMAND_WORD passes over a quoted text; a search has nothing that does, so it begins inside one as
# well, at the { of "r${i}", and from there the word ran on over one quoted piece after the other to the text's
# end: the square of the length of a loop whose lines hold two quoted texts (3,000 such lines took this search 6 s,
# and a read-only agent's call went to the timer's question, 21 November 2026). So it says yes where no such word
# stands (echo "r${i}"), and never no where one does: what it finds is the beginning of every such word. Behind
# such a yes named() reads the text as it did before this search stood here: a long row of variables in it with
# the square, and variables set to nothing with a factor for each (see _lead; 39 of a= in front of echo x "r${i}"
# went to the timer's question). And a run of { in a quoted text is read on from each of them (20,000: one second)
WORD_ANY = re.compile(_WORD_GO % _lead(_WRAPS, ";&|{`"), re.M)
# Programs that write the file they name, where a command starts ("install" and "patch" are also plain words), and
# formatters, which rewrite a file unless they are told to check only, to print, or to say what they are. Each with
# .exe too, in any case, as a shell on Windows may name it (was until 20 November 2026: touch.exe, install.exe and
# black.exe on a kept file passed unasked, and a read-only agent was let run them and patch.exe)
WRITE_CMDS = re.compile(_GO + r"(?i:(?:touch|patch|install)(?:\.exe)?)" + _WEND, re.M)
SQLITE_CLI = re.compile(_GO + r"(?i:sqlite3(?:\.exe)?)" + _WEND + r"(?![^;&|\n]*?\s-readonly\b)", re.M)
ALWAYS_HARNESS = (
    ".claude/state/guard.log",
    ".claude/state/split-audits.jsonl",
    ".claude/state/integrity.jsonl",
    ".claude/state/tamper.json",
    ".claude/state/allowed_signers",
    ".claude/state/waivers.json",
    ".claude/state/waivers.json.sig",
    ".claude/state/audit-stack.json",
    ".claude/state/mirror-drift.json",
    ".claude/state/grader-vaccine.json",
    ".claude/state/grader-vaccine.json.sig",
    ".claude/nn-training.manifest.json",
    ".claude/settings.local.json",
    ".claude/state/remote-ledger.jsonl",
    ".claude/state/final-eval/**",
    ".claude/state/frozen-hashes.json",
    ".claude/state/sweeps.sqlite*",
    ".claude/state/team_sync/**",
    ".claude/state/pii_vault",
    ".claude/state/eval_quarantine.json",
    ".claude/nnharness_thin_pin.json",
    ".nnharness/cas/**",
    "experiments/prompts/*/v*.json",
    ".claude/nnharness/**",
    ".claude/hooks/nn_posttool.py",
    ".mcp.json",
    ".codex/config.toml",
    ".cursor/mcp.json",
    ".agent/hooks.json",
    ".agent/mcp.json",
    ".agent/rules/**",
    ".agents/hooks.json",
    ".agents/mcp_config.json",
    ".agents/rules/**",
    ".agents/skills/nn-training/**",
    ".gemini/settings.json",
    "experiments/data_manifest.json",
    "experiments/loop/**",
    "experiments/traces/**",
)
CREDENTIAL_PATH = re.compile(
    r"(?:^|/)(?:\.env(?:\.(?!example$|sample$|template$|dist$)[\w.-]+)?$|"
    r"\.(?:ssh|aws|kube|docker|gnupg)(?:/|$)|"
    r"\.config/gh(?:/|$)|"
    r"\.(?:netrc|git-credentials|pypirc|npmrc)$|"
    r"\.cache/huggingface/token$)", re.I)
SIGNING_KEY_PATH = re.compile(
    r"(?:^|/)(?:[^\s/]*_ed25519(?:\.key|\.pem)?$|[^\s/]*signing[_-]?key(?:\.key|\.pem)?$)",
    re.I)
EXEC_SUBSTRATE_PATH = re.compile(
    r"(?:^|/)(?:sitecustomize\.py|usercustomize\.py|\.vscode/tasks\.json)$|"
    r"(?:^|/)(?:\.?venv|site-packages|dist-packages)/[^\x00]*\.pth$",
    re.I)
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_DRIVE_SEG_RE = re.compile(r"^[A-Za-z]:$")
RUN_MARKERS = ("manifest.json", "result.json", "exit.json", "metrics.jsonl", "pid.json", "score.json")


def _nfc(s: str) -> str:
    """Normalize non-ASCII text to Unicode NFC (closes macOS NFD path evasion with O(1) ASCII fast-path)."""
    if not s or s.isascii():
        return s
    return unicodedata.normalize("NFC", s)


def _strip_win_path_evasion(path_str: str):
    """Strip Windows NTFS Alternate Data Streams (`:` after drive letter, e.g. `eval.py::$DATA`)
    and trailing dots/spaces (`eval.py.`, `eval.py `) from path components -> `(cleaned, evaded)`."""
    if not path_str or _URL_SCHEME_RE.match(path_str):
        return path_str, False
    norm = _nfc(path_str).replace("\\", "/")
    parts = norm.split("/")
    evaded = False
    out = []
    for idx, part in enumerate(parts):
        if idx == 0 and _DRIVE_SEG_RE.match(part):
            out.append(part)
            continue
        cur = part
        if ":" in cur:
            head = cur.split(":", 1)[0]
            if head:
                cur = head
                evaded = True
        if cur not in ("", ".", ".."):
            stripped = cur.rstrip(". ")
            if stripped != cur and stripped:
                cur = stripped
                evaded = True
        out.append(cur)
    return "/".join(out), evaded


def harness_patterns(cfg):
    return list(dict.fromkeys(list(cfg.get("harness_paths") or []) + list(ALWAYS_HARNESS)))


def ended_run_name(ctx, rel):
    """Run ID if `rel` lies inside an existing run directory under ctx.runs_dir, else None."""
    if rel:
        rel, _ = _strip_win_path_evasion(rel)
    rdir = (ctx.runs_dir or "").strip("/")
    if not (rdir and rel and rel.startswith(rdir + "/")):
        return None
    sub = rel[len(rdir) + 1:].split("/", 1)[0]
    if not sub or sub.startswith("."):
        return None
    d = ctx.root / rdir / sub
    if not d.is_dir():
        return None
    return sub if any((d / m).is_file() for m in RUN_MARKERS) else None


def forged_run_write(ctx, rel, *, require_marker=False):
    """Run ID if `rel` creates new run-evidence files directly under ctx.runs_dir (blocking fake
    `runs/fake_r1/score.json` injection without shadowing existing-run checks in `ended_run_name`)."""
    if rel:
        rel, _ = _strip_win_path_evasion(rel)
    rdir = (ctx.runs_dir or "").strip("/")
    if not (rdir and rel and rel.startswith(rdir + "/")):
        return None
    rest = rel[len(rdir) + 1:]
    parts = [p for p in rest.split("/") if p]
    if not parts:
        return None
    sub = parts[0]
    if sub.startswith("."):
        return None
    d = ctx.root / rdir / sub
    if d.is_dir() and any((d / m).is_file() for m in RUN_MARKERS):
        return None
    if require_marker and (len(parts) < 2 or parts[-1] not in RUN_MARKERS):
        return None
    return sub


def py_mod_kind(text):
    """Classify mutating/server `python -m <module>` invocations using token splitting -> 'extract'|'write'|'server'|None."""
    if "-m" not in text:
        return None
    lx = lex(text)
    seps = {";", "&&", "||", "|", "&", ")", "("}
    found = None
    i = 0
    while i < len(lx):
        tok = lx[i].strip("\"'")
        if re.fullmatch(r"(?:.*[/\\])?python[0-9.]*(?:\.exe)?", tok, re.I):
            j = i + 1
            while j < len(lx) and lx[j] not in seps and lx[j] != "-m":
                if lx[j] in ("-c", "-W", "-X"):
                    j += 2
                elif lx[j].startswith("-"):
                    j += 1
                else:
                    break
            if j + 1 < len(lx) and lx[j] == "-m":
                mod = lx[j + 1].strip("\"'").lower()
                args = []
                k = j + 2
                while k < len(lx) and lx[k] not in seps and not re.match(r"^\d*[<>]", lx[k]):
                    args.append(lx[k].strip("\"'"))
                    k += 1
                if not any(a in ("-h", "--help") for a in args):
                    if mod in ("zipfile", "tarfile"):
                        if any(a in ("-e", "--extract", "-c", "--create")
                               or (a.startswith("-") and not a.startswith("--") and any(ch in a[1:] for ch in "ec"))
                               for a in args):
                            return "extract"
                    elif mod == "http.server":
                        found = found or "server"
                    elif mod in ("venv", "compileall"):
                        found = found or "write"
                    elif mod == "pydoc" and any(a == "-w" or a.startswith("-w") for a in args):
                        found = found or "write"
                    elif mod == "json.tool":
                        pos, skip = [], False
                        for a in args:
                            if skip:
                                skip = False
                            elif a in ("--indent", "--encoding"):
                                skip = True
                            elif a.startswith("-"):
                                continue
                            else:
                                pos.append(a)
                        if len(pos) >= 2:
                            found = found or "write"
                i = k
                continue
        i += 1
    return found


def hits_credential(tok, rel):
    for s in (winpath(tok or "").strip("\"'"), winpath(rel or "")):
        if s and CREDENTIAL_PATH.search(s):
            return s
        clean, evaded = _strip_win_path_evasion(s) if s else ("", False)
        if evaded and clean and CREDENTIAL_PATH.search(clean):
            return s
    return None


def hits_signing_key(tok, rel):
    for s in (winpath(tok or "").strip("\"'"), winpath(rel or "")):
        if s and SIGNING_KEY_PATH.search(s):
            return s
        clean, evaded = _strip_win_path_evasion(s) if s else ("", False)
        if evaded and clean and SIGNING_KEY_PATH.search(clean):
            return s
    return None


def hits_exec_substrate(tok, rel):
    for s in (winpath(tok or "").strip("\"'"), winpath(rel or "")):
        if s and EXEC_SUBSTRATE_PATH.search(s):
            return s
        clean, evaded = _strip_win_path_evasion(s) if s else ("", False)
        if evaded and clean and EXEC_SUBSTRATE_PATH.search(clean):
            return s
    return None
# A patch changes the files that it names, and the line shows none of them: git apply unless it only checks or
# describes the patch (--apply behind such an option applies it after all, and git takes --ap for it, so any
# option that starts with --a counts as that one), git am unless it shows the patch it stopped at, and patch unless
# it is a dry run: --dry-run, and BSD's -C and --check (also in a group behind letters that take no value: -NC),
# which GNU patch does not know and stops at (tried on 19 November 2026, GNU patch 2.7.6). One that is asked for
# its help or its version applies nothing either (git's -h ends it wherever it stands, tried with git 2.52). Such an
# option's name ends where no letter, digit or hyphen follows: patch --version-control=numbered is another option,
# and applies the patch (was until 20 November 2026: read as --version). git's --help-all is its help too (was
# asked about that day, for the name's new end), and git apply takes each of its four back with --no-: behind
# --check --no-check it applies the patch, so any option that starts with --no- counts as --apply does (was: let
# through. Both tried with git 2.43 and 2.52)
PATCHES = re.compile(
    r"\bgit\s+(?:am\b(?![^;&|\n]*?\s(?:--(?:show-current-patch|help(?:-all)?)(?![\w-])|-h(?=[\s;&|)]|$)))|"
    r"apply\b(?:(?=[^;&|\n]*?\s--(?:a|no-))|"
    r"(?![^;&|\n]*?\s(?:--(?:check|stat|numstat|summary|help(?:-all)?)(?![\w-])|-h(?=[\s;&|)]|$)))))|"
    + _GO + r"(?i:patch(?:\.exe)?)" + _WEND +
    r"(?![^;&|\n]*?\s(?:--(?:dry-run|check|help|version)(?![\w-])|-[bcEeflNnRstuv]*C\S*))", re.M)
# An archive may hold a file of any name, and unpacked into a folder it writes that file below it: tar with -x (as
# its first word of letters too: tar xzf), unzip unless it lists, tests or prints, 7z x and e, cpio -i unless it
# lists (-it), PowerShell's Expand-Archive. A program's name counts in any case, its options as they are written
# (tar's -X is another one), but for 7z's command, which it takes in either case (7z X).
# One that prints what it unpacks writes no file: tar's -O and --to-stdout (tar -xOf
# a.tar config.json), cpio's --to-stdout, 7z's -so. A letter that lists or prints counts where no letter that
# takes a value stands in front of it in its group: in unzip -deval and tar -COUT the letters are a folder's name
_TO_OUT = (r"(?![^;&|\n]*?\s(?:--to-stdout\b|-[xvzjJkmpPaU]*O[a-zA-Z]*" + _WEND + r"))"
           r"(?!\s+[xvzjJkmpPaU]*O[a-zA-Z]*" + _WEND + ")")
EXTRACT = re.compile(
    _GO + r"(?:(?i:(?:bsd|g)?tar(?:\.exe)?)(?=\s)" + _TO_OUT + r"(?:\s+[a-zA-Z]*x[a-zA-Z]*" + _WEND + "|"
    r"(?=[^;&|\n]*?\s(?:-[a-zA-Z]*x|--extract\b|--get\b)))"
    r"|(?i:unzip(?:\.exe)?)(?=\s)(?![^;&|\n]*?\s-[a-ce-zA-OQ-Z]*[lptvZzc])"
    r"|(?i:7z[arz]?(?:\.exe)?)\s+[xeXE](?=\s)(?![^;&|\n]*?\s-so" + _WEND + r")|(?i:Expand-Archive)\b"
    r"|(?i:cpio)\b(?=[^;&|\n]*?\s(?:-[a-zA-Z]*i|--extract\b))"
    r"(?![^;&|\n]*?\s(?:-[a-zABLSV]*t|--list\b|--to-stdout\b)))", re.M)
_NO_WRITE = r"(?![^;&|\n]*\s(?:--(?:check(?:-only)?|diff|version|help)|(?-i:-[cdhV]))(?=[\s;&|)]|$))"
_VER = r"(?:\.exe)?(?:@[\w.]+)?"  # black.exe, and the version that uvx takes: ruff@0.6
_FORMATS = (r"(?:(?:(?:black|isort)" + _VER + r"|ruff" + _VER + r"\s+format)(?=\s|$)" + _NO_WRITE +
            r"|ruff" + _VER + r"(?:\s+check)?(?=\s)(?=[^;&|\n]*\s--(?:fix|unsafe-fixes)\b)"
            r"(?![^;&|\n]*\s--(?:diff|help)\b))")
FORMATS = re.compile(_GO + _FORMATS, re.I | re.M)  # is there one?
FORMATS_EACH = re.compile(_GO_EACH + _FORMATS, re.I | re.M)  # each one, to where its arguments begin
PY_FILES = ("*.py", "*.pyi", "*.ipynb")  # what they rewrite below a folder
# Commands that change a folder as a whole when they are given one: a move, a removal, a copy onto it, a link,
# git's checkout of it and its forced clean. PowerShell's and cmd's follow, the short names where a command starts
TREE_VERBS = re.compile(
    r"\b(?i:mv|cp|rm|rmdir|rsync|ln)\b|" + _GIT_BACK + r"|" + _GIT_CLEAN + r"|shutil\.(?:rmtree|move|copy)|"
    r"os\.(?:rename|replace|removedirs|rmdir)|\.(?:rename|replace)\(|(?i:\b(?:Remove|Move|Rename|Copy)-Item\b|"
    r"\b(?:xcopy|robocopy)\b)|" + _AT + r"(?i:ri|del|erase|rd|copy|move|ren|rename|cpi|mi|rni)\b", re.M)
# Commands that change the files they find themselves: find with -delete, and an edit whose list of files a search
# of the same line makes (find ... -exec, a pipe into xargs or into a loop that reads names, a command's output put
# into the line)
FIND_DELETES = re.compile(r"\b(?i:find)\b[^;&|]*?\s-delete\b")
FED = re.compile(r"\b(?i:find)\b[^;&|]*?\s-(?:exec|execdir|ok|okdir)\s|\|\s*(?:xargs|while)\b|\$\(|<\(|`")
_FED_NON_FIND = re.compile(r"\|\s*(?:xargs|while)\b|\$\(|<\(|`")
_FIND_EXEC_ANY = re.compile(r"\s-(?:exec|execdir|ok|okdir)\s")
_FIND_EXEC_CLAUSE = re.compile(r"\s-(?:exec|execdir|ok|okdir)\s+([^;&|\n]+?)\s+\+(?=[\s;&|)]|$)")


def _find_exec_cp_only_reads(c_noq: str, flat: str) -> bool:
    """True when the ONLY fed mass-edit is `find ... -exec cp ... {} ... <dest> +` where `{}` is
    strictly a source (never the destination or `-t`/`--target-directory` target, including bundled
    short flags like `-vt {}` or `-ft{}`). The destination itself is still checked by TREE_VERBS
    and the normal write rules."""
    if _FED_NON_FIND.search(c_noq):
        return False
    hits = [m.group(0).strip().lower() for m in MASS_EDIT.finditer(flat)]
    if not hits or any(h != "cp" for h in hits):
        return False
    all_execs = list(_FIND_EXEC_ANY.finditer(c_noq))
    clauses = list(_FIND_EXEC_CLAUSE.finditer(c_noq))
    if not clauses or len(clauses) != len(all_execs):
        return False
    for m in clauses:
        toks = lex(m.group(1))
        if not toks or toks[0].rsplit("/", 1)[-1].lower() != "cp":
            return False
        pos, has_target_flag, target_has_brace, skip_kind, end_opts = [], False, False, None, False
        for t in toks[1:]:
            if skip_kind is not None:
                if skip_kind == "target" and "{}" in t:
                    target_has_brace = True
                skip_kind = None
                continue
            if not end_opts and t == "--":
                end_opts = True
                continue
            if not end_opts and t.startswith("--"):
                if t == "--target-directory":
                    has_target_flag, skip_kind = True, "target"
                elif t.startswith("--target-directory="):
                    has_target_flag = True
                    if "{}" in t:
                        target_has_brace = True
                elif t == "--suffix":
                    skip_kind = "other"
                elif t == "--backup":
                    pass
                elif "{}" in t:
                    return False
                continue
            if not end_opts and t.startswith("-") and len(t) > 1:
                chars = t[1:]
                for i, ch in enumerate(chars):
                    if ch == "t":
                        has_target_flag = True
                        rest = chars[i + 1:]
                        if rest:
                            if "{}" in rest:
                                target_has_brace = True
                        else:
                            skip_kind = "target"
                        break
                    if ch == "S":
                        if i + 1 == len(chars):
                            skip_kind = "other"
                        break
                else:
                    if "{}" in t:
                        return False
                continue
            pos.append(t)
        if skip_kind == "target" or target_has_brace:
            return False
        if has_target_flag:
            if not pos:
                return False
        elif len(pos) < 2 or "{}" in pos[-1]:
            return False
    return True
# PowerShell's way: a pipe hands the files that a search found to the command that changes them, which may stand
# anywhere in the block that takes them (| % { $t = gc $_; Set-Content $_ $t }), and foreach (...) { } does the same
_PS_EDIT = (r"(?:Remove-Item|Clear-Content|Set-Content|Add-Content|Out-File|Move-Item|Rename-Item|Copy-Item|ri|rm|del|"
            r"erase|clc|sc|ac|mi|mv|rni|ren|cp|cpi|copy)(?=[\s;|})]|$)")
PS_FED = re.compile(r"(?:\|\s*(?:(?:%|foreach(?:-object)?)\s*\{(?:[^}]*?[\s;{(])?)?|"
                    r"\bforeach\s*\([^)]*\)\s*\{(?:[^}]*?[\s;{(])?)(?:" + _PS_EDIT + r"|>\s*\$(?!null\b))", re.I)
MASS_EDIT = re.compile(r"\b(?i:rm|mv|cp|dd|truncate|unlink|black|isort)\b|"
                       r"\b(?i:ruff)\s+(?:format\b|(?:check\s[^;&|\n]*)?--fix\b)|" + _INPLACE)
# A loop over such a list writes by a redirect into its variable too: | while read f; do echo x > "$f"; done
LOOP_OUT = re.compile(r"(?:\|\s*while|\bfor\s+\w+\s+in)\b[^\n]*?>\s*[\"']?\$\{?\w")
# The word that an output option names is written, whatever the program is called: sort -o FILE, curl -o FILE,
# wget -O FILE, --output FILE, --out=FILE, -oFILE, PowerShell's -OutFile FILE, also where the letter ends a group
# of them (sort -uo FILE, curl -sSLo FILE, wget -qO FILE). Behind python and ls the letter is another option
OUT_FLAG = re.compile(r"^(?:-[a-z]{0,5}o|--out[\w-]*|-OutFile)$", re.I)
OUT_JOINED = re.compile(r"^(?:--out[\w-]*=|-OutFile:|-o)(.+)$", re.I)
NO_OUT = re.compile(r"(?:^|/)(?:python[\d.]*|pypy[\d.]*|py|ls)(?:\.exe)?$", re.I)
# zsh runs the text of the glob qualifier e as a command: ls *(e:'rm -rf runs':), ls *(e:rm\ -rf\ runs:)
ZSH_E = re.compile(r"\((?:#q)?[^()\s'\"]*?e([^\s()'\"\\])(?:(['\"])(.*?)\2|((?:[^\s'\"()\\]|\\.)*\\.(?:[^\s'\"()\\]|\\.)*))")
# the file as the command itself (./notes.md with a first line that names its interpreter)
NOTES_CMD = re.compile(_START + _LEADS_ANY + _W1 + "*/" + _NOTE + r"(?=\s|$|[;&|)])", re.I | re.M)
# in program text, a call that executes text or a file, on a line that also holds a literal with such a file's name
EXECS =re.compile(r"(?<![\w.])(?:exec|eval|compile|Function)\s*\(|\b(?:execfile|run_path|SourceFileLoader|"
                   r"spec_from_file_location|load_source|loadfile)\s*\(")
_LIT = r"['\"][^'\"\n]*[^'\"\n./\\*]" + NOTES + r"['\"]"  # a literal that ends as a notes file's name does
NOTE_LIT = re.compile(_LIT, re.I)
# a loader called on the file itself (require('./notes.md'), source("notes.md"), do 'notes.md'), or a program's
# argument list that starts with a runner (["python", "-u", "notes.md"])
LOADS = re.compile(r"(?<![\w.])(?:require|import|load|dofile|do|include|include_once|require_once|source)\s*\(?\s*"
                   + _LIT + r"|(?:['\"](?:[^'\"\s]*/)?" + _PROG + r"['\"]|\bsys\.executable)\s*,\s*"
                   r"(?:['\"]-[^'\"\n]*['\"]\s*,\s*)*" + _LIT, re.I)
# In program text that an interpreter runs (python -c "...", python - <<EOF, cat <<EOF | python: not a here-document
# that a command writes into a file): Python's calls that walk, copy or pack a whole tree (os.walk, Path.rglob,
# shutil.copytree, shutil.make_archive). Not ast.walk, which walks no folder
PY_WALK = re.compile(r"(?<!\w)(?:(?<!ast\.)walk|fwalk|rglob|copytree|make_archive)(?=\s*\()")
# a runner that takes a here-document, or a here-string (group 1), as its code
_HERE = _PROG + r"(?=[\s<])(?:[^;&|\n<]|<(?!<))*<<(<?)"
HERE_RUN = re.compile(_GO + _HERE, re.I | re.M)  # is there one?
HERE_RUN_EACH = re.compile(_GO_EACH + _HERE, re.I | re.M)  # each one, with its group
# ** (zsh's *** too) as a whole part of a path outside quotes: a shell that reads it so (bash's globstar, zsh, fish)
# walks the tree. Not a ** that stands alone, which in a line of program text is a power
_W = r"[^\s;&|<>()'\"]*"
STARS = re.compile(r"(?<![^\s;&|<>()])(?:" + _W + r"/\*{2,}(?:/" + _W + r")?|\*{2,}/" + _W + r")(?![^\s;&|<>()])")
# the short options that take a value, by tool. The other letters may stand in front of one in one group (-ig)
VALUE_OPTS = {"grep": "ABCDdefm", "rg": "ABCdEefgjMmrTt", "ls": "ITw", "tree": "HILPTo", "du": "BdtX"}
VALUE_OPTS.update(egrep=VALUE_OPTS["grep"], fgrep=VALUE_OPTS["grep"], rgrep=VALUE_OPTS["grep"])
_RG = r"\s-[^\W" + VALUE_OPTS["rg"] + "]*"
RG_GLOB = re.compile(r"(?:" + _RG + r"g(?:=|\s*)|--(i)?glob(?:=|\s+))" + _VAL)
GREP_FILTER = re.compile(r"--(include|exclude-dir|exclude)(?:=|\s+)" + _VAL)
FIND_NAME = re.compile(r"\s-i?name\s+" + _VAL)
SEARCH_EXCL = re.compile(r"--exclude(-dir)?(?:=|\s+)" + _VAL)
SEARCH_TYPE = re.compile(r"(?:" + _RG + r"t(?:=|\s*)|\s--type(?:=|\s+))([a-z0-9]+)\b")
# -e and -f give the text to look for, so that every argument is a path (rg --files looks for none)
TEXT_OPT = {t: re.compile(r"\s-[^\W" + v + r"]*[ef]|\s--(?:regexp|files?)(?=[\s=]|$)") for t, v in VALUE_OPTS.items()}
# an option that surely takes no value: what follows it is an argument. Any other one may take what follows it
PLAIN = {t: re.compile(
    r"-[^\W" + v + r"]+$|--(?:recursive|line-number|ignore-case|colou?r|hidden|files|files-with(?:out)?-match(?:es)?|"
    r"count|fixed-strings|word-regexp|extended-regexp|perl-regexp|invert-match|(?:no-)?heading|json|smart-case|"
    r"only-matching|with-filename|no-filename|no-messages|null|text|follow|no-ignore[\w-]*|unrestricted|no-config)$")
    for t, v in VALUE_OPTS.items()}
PLAIN["find"] = re.compile(r"-[HLP]$")
PS_PLAIN = re.compile(r"-(?:r[ecurs]*|s|fo(?:rce)?|file|directory|name|hidden|path|literalpath|lp)$", re.I)
# what makes ripgrep, ag or git grep read the files that git ignores, or follow a link out of the searched folder
UNRESTRICTED = re.compile(
    r"\brg\b[^;|&]*?\s(?:-(?![tTgefABCmMjEr])[a-zA-Z]*[uL][a-zA-Z]*|--no-ignore[\w-]*|--unrestricted|--follow)"
    r"(?=[\s=;|&)]|$)|\bag\b[^;|&]*?\s(?:-(?![GgABCmpW])[a-zA-Z]*[atuUf][a-zA-Z]*|--unrestricted|--skip-vcs-ignores|"
    r"--all-types|--all-text|--follow)(?=[\s=;|&)]|$)|\bgit\s+grep\b[^;|&]*?\s--no-(?:index|exclude-standard)\b|"
    r"\bgit\s+ls-files\b(?:(?![^;|&]*--exclude-standard)[^;|&]*?\s(?:-[a-zA-Z]*o[a-zA-Z]*|--others)|"
    r"[^;|&]*?\s(?:-[a-zA-Z]*i[a-zA-Z]*|--ignored))(?=[\s;|&)]|$)")  # -i lists the ignored files, whatever excludes
# git's own readers of the checkout: grep reads the files git tracks, ls-files lists them (and a pipe hands that list
# to the next command); told to take the untracked or ignored files as well, they reach what any other tool does
GIT_READS = re.compile(r"\bgit\s+(?:grep|ls-files)\b")
_V = r"(?:\"[^\"]*\"|'[^']*'|[^\s;&|,]+)"
PS_GLOB = re.compile(r"\s-(?:Filter|Include)\s+(" + _V + r"(?:\s*,\s*" + _V + r")*)", re.I)  # PowerShell's: a list
# with no folder named, these take the cwd
GREPS = {"grep", "egrep", "fgrep", "rgrep"}  # rgrep is grep -r
CWD_SEARCH = GREPS | {"rg", "ag", "find", "tree", "ls", "du", "get-childitem", "gci", "dir", "findstr", "alldirectories",
                      "for"}
PATTERN_FIRST = GREPS | {"rg", "ag"}  # their first argument is the text to look for, not a path
SEPARATOR = re.compile(r"(&&|\|\||[;|&\n])")  # between the commands of one line
RG_TYPES = {  # the file endings of ripgrep's types, each no less than `rg --type-list` gives (ripgrep 15.0.0)
    "py": ("py", "pyi"), "md": ("markdown", "md", "mdown", "mdwn", "mdx", "mkd", "mkdn"), "yaml": ("yaml", "yml"),
    "js": ("cjs", "js", "jsx", "mjs", "vue"), "ts": ("cts", "mts", "ts", "tsx"), "json": ("json", "sarif", "lock"),
    "csv": ("csv",), "txt": ("txt",), "c": ("c", "h", "in", "cats"),
    "cpp": ("c", "h", "in", "cpp", "hpp", "cxx", "hxx", "cc", "hh", "inl")}
RG_TYPES.update(python=RG_TYPES["py"], markdown=RG_TYPES["md"], typescript=RG_TYPES["ts"])
CLASS = re.compile(r"\[([!^]?)(\]?(?:\[:\w+:\]|[^\]])*)\]")  # [abc], [!a-z], [[:alpha:]] in a file filter
NOCASE = os.name == "nt" or sys.platform == "darwin"  # filesystems that ignore case: the path rules do too
_CASE = re.I if NOCASE else 0


class Unreadable(Exception):
    """The hook input has a shape this guard does not know: the call is refused."""


def _is_harness_source_checkout(base_root: Path) -> bool:
    """True ONLY when `base_root` is the nnharness project's own source checkout (never a target repo)."""
    if (base_root / ".claude" / "nnharness_thin_pin.json").exists():
        return False
    pp = base_root / "pyproject.toml"
    if not pp.is_file():
        return False
    try:
        txt = pp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(re.search(r'^\s*name\s*=\s*["\']nnharness["\']\s*$', txt, re.M))


def _trusted_nnharness_base():
    """Locate `nnharness` strictly from the guard hook's OWN vendored dir or harness source checkout (never target repo src/)."""
    here = Path(__file__).resolve()
    if len(here.parents) > 1 and (here.parents[1] / "nnharness").is_dir():
        s = str(here.parents[1])
        if s not in sys.path:
            sys.path.insert(0, s)
        return here.parents[1]
    if len(here.parents) > 2 and _is_harness_source_checkout(here.parents[2]):
        src_base = here.parents[2] / "src"
        if (src_base / "nnharness").is_dir():
            s = str(src_base)
            if s not in sys.path:
                sys.path.insert(0, s)
            return src_base
    return None


def load(root: Path):
    """Load target project config strictly via trusted stdlib `nnharness._common.load_config_fast` (ZERO expctl import)."""
    _trusted_nnharness_base()
    try:
        from nnharness._common import load_config_fast
        return None, load_config_fast(root)
    except Exception:  # noqa: BLE001
        cfg = {"runs_dir": "runs", "sealed_paths": [], "frozen_paths": [], "region_locked_paths": [],
               "final_eval_commands": [],
               "harness_paths": [".claude/hooks/**", ".claude/settings.json", ".claude/nn-training.json"]}
        try:
            with open(root / ".claude" / "nn-training.json", encoding="utf-8") as f:
                raw = json.load(f)
            if raw is not None and not isinstance(raw, dict):
                cfg["_config_error"] = "the file's JSON is no object: the settings stand between { and }"
            elif isinstance(raw, dict):
                cfg.update(raw)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError) as e:
            cfg["_config_error"] = f"{type(e).__name__}: {e}"
        return None, cfg


@functools.lru_cache(maxsize=None)  # a search asks about every file below a folder
def glob_re(pat: str, narrow=False, deep=False, classes=False):
    """narrow: for a filter that leaves files out, where case counts as written on every platform.
    deep: the pattern may start at any folder of the path it is matched against.
    classes: [abc], [a-z] and [!a] stand for one character, as in the search tools' filters (the config's patterns
    keep their brackets as text). One that cannot be read, or that leaves characters out in a filter told to
    include, stands for any character there; in a filter told to exclude, one that cannot be read matches nothing."""
    pat = _nfc(pat).strip().replace("\\", "/")
    nocase = pat.startswith("(?i)")  # a filter that ignores case (find -iname, rg --iglob)
    pat = pat[4:] if nocase else pat
    if pat.startswith("./"):
        pat = pat[2:]
    pat, out, i = (pat.lstrip("/"), "(?:.*/)?", 0) if deep else (pat, "", 0)
    while i < len(pat):
        c = pat[i]
        if c == "*":
            if pat.startswith("**/", i):
                out, i = out + "(?:.*/)?", i + 3
                continue
            if pat.startswith("**", i):
                out, i = out + ".*", i + 2
                continue
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        elif c == "[" and classes and CLASS.match(pat, i):
            m = CLASS.match(pat, i)
            no, body = bool(m.group(1)), m.group(2)
            cls = "(?!/)[" + "^" * no + "".join(x if x == "-" else re.escape(x) for x in body) + "]"
            try:
                re.compile(cls)
                clear = "[" not in body and (narrow or not no)  # [[:alpha:]] is not read
            except re.error:  # a range the wrong way round
                clear = False
            out, i = out + (cls if clear else "(?!)" if narrow else "[^/]"), m.end() - 1
        else:
            out += re.escape(c)
        i += 1
    return re.compile("^" + out + "$", re.I if nocase else 0 if narrow else _CASE)


def _safe_expanduser(s: str) -> str:
    clean = str(s).replace("\x00", "")
    try:
        return os.path.expanduser(clean)
    except (ValueError, OSError):
        return clean


def _safe_exists(p) -> bool:
    try:
        return os.path.exists(p)
    except (ValueError, OSError):
        return False


def _safe_isdir(p) -> bool:
    try:
        return os.path.isdir(p)
    except (ValueError, OSError):
        return False


def norm_pattern(p: str) -> str:
    p2 = _nfc(_safe_expanduser(str(p).strip())).replace("\\", "/")
    return p2[2:] if p2.startswith("./") else p2


def matches(rel: str, patterns) -> str | None:
    if not rel:
        return None
    rel_n = _nfc(rel).replace("\\", "/").rstrip("/")
    clean_n, evaded = _strip_win_path_evasion(rel_n)
    cands = (rel_n, clean_n.rstrip("/")) if evaded and clean_n.rstrip("/") != rel_n else (rel_n,)
    for cand in cands:
        if not cand:
            continue
        low = cand.lower() if NOCASE else cand
        for p in patterns or []:
            p2 = norm_pattern(p)
            base = p2[:-3] if p2.endswith("/**") else p2.rstrip("/")
            b = base.lower() if NOCASE else base
            if glob_re(p2).match(cand) or low == b or (not any(ch in base for ch in "*?[") and low.startswith(b + "/")):
                return p
    return None


def fragments(patterns):
    """Anchored literal fragments used to spot sealed/frozen paths anywhere in a shell command (fuzzy). A path counts
    where a word may begin with it: at the start, behind a blank, a quote or one of = / : (, behind the < of
    "$(<file)", the [ of zsh's $mapfile[file], the @ of curl's -d @file, the comma of a list of files, and behind
    an option's letter (xargs -afile)."""
    out = []
    for p in patterns or []:
        p2 = norm_pattern(p)
        if p2.endswith("/**"):
            p2 = p2[:-3]
        lead = re.split(r"[*?\[]", p2)[0].rstrip("/")
        cands = [lead] if len(lead) >= 4 else []
        last = p2.rsplit("/", 1)[-1]
        if last and last != lead and not any(ch in last for ch in "*?[") and len(last) >= 6 and not last.startswith("."):
            cands.append(last)
        for s in cands:
            out.append((p, re.compile(r"(?:^|(?<=[\s'\"=/:(<\[@,])|(?<=\s-[A-Za-z]))" + re.escape(s)
                                      + r"(?=$|[^A-Za-z0-9_.\-])", _CASE)))
    return out


def sealed_parents(patterns):
    """(pattern, parent dir, sealed child) for sealed paths nested below a directory of the repo,
    e.g. 'data/test/**' -> ('data/test/**', 'data', 'test'). Top-level sealed dirs are skipped: their parent is
    the repository root, where check_bash looks at the files on disk instead of at the folder's name."""
    out = []
    for p in patterns or []:
        lit = re.split(r"[*?\[]", norm_pattern(p))[0].rstrip("/")
        if "/" not in lit or lit.startswith("/"):
            continue
        parent, child = lit.rsplit("/", 1)
        if parent and child:
            out.append((p, parent, child))
    return out


def sweeps_sealed(c: str, root: Path, patterns, recursive: bool):
    """Pattern whose parent directory the command sweeps (recursively or with a matching wildcard), else None."""
    for pat, parent, child in sealed_parents(patterns):
        body = "(?:" + "|".join(map(re.escape, (parent, root.as_posix().rstrip("/") + "/" + parent))) + ")"
        rx = re.compile(r"(?:^|[\s'\"=])(?:\./)?" + body + r"(/[^\s'\";|&)]*)?/?(?=$|[\s'\";|&)])", _CASE)
        for m in rx.finditer(c):
            rest = (m.group(1) or "").strip("/")
            if not rest:
                if recursive:
                    return pat
                continue
            seg = rest.split("/")[0]
            if any(ch in seg for ch in "*?[") and (fnmatch.fnmatchcase(child.lower(), seg.lower()) if NOCASE
                                                   else fnmatch.fnmatchcase(child, seg)):
                return pat
    return None


def under(a: Path, b: Path) -> bool:
    try:
        a.relative_to(b)
        return True
    except ValueError:
        return False


@functools.lru_cache(maxsize=None)  # a search asks about every file below a folder
def braces(g: str):
    """The globs that g stands for with its {a,b} written out. None when they are more than 64: no real filter has
    that many, and writing them all out would take the guard past its time limit."""
    out = [g]
    while True:
        nxt = []
        for x in out:
            m = re.search(r"\{([^{}]*)\}", x)
            nxt += [x[:m.start()] + a + x[m.end():] for a in m.group(1).split(",")] if m else [x]
        if len(nxt) > 64:
            return None
        if nxt == out:
            return out
        out = nxt


def rg_glob(g: str, nocase=False):
    """One of ripgrep's globs in the form passes() reads. One that leaves out a name with no folder in it stands
    for a file of that name and for a folder of that name with all that it holds."""
    no = g.startswith("!")
    g, pre = g[no:], ("!" if no else "") + ("(?i)" if nocase else "")
    if no and "/" not in g.rstrip("/"):
        return [pre + x for x in ([] if g.endswith("/") else [g]) + ["**/" + g.rstrip("/") + "/**"]]
    return [pre + g]


def find_globs(toks):
    """find's -name tests as globs for passes(). They limit what it lists only when each -o branch has one that is
    not negated; any other grouping or negation reads as no filter at all. A folder that matches and goes to a
    command (-exec) goes there with all that it holds, unless -prune keeps find out of it."""
    execs = ("-exec", "-execdir", "-ok", "-okdir")
    handed = any(t in execs for t in toks)
    globs, alts, neg, cmd = [], [False], False, False
    for i, t in enumerate(toks):
        if cmd or t in execs:  # the command's own words, up to the + that ends it
            cmd = t != "+"
        elif t in ("-o", "-or", ","):
            alts.append(False)
        elif t in ("!", "-not"):
            neg = True
        elif t in ("-name", "-iname") and i + 1 < len(toks):
            no, pre = toks[i - 1] in ("!", "-not"), "(?i)" * (t == "-iname")
            whole = handed and not no and toks[i + 2:i + 3] != ["-prune"]
            globs += ["!" * no + pre + toks[i + 1]] + [pre + "**/" + toks[i + 1] + "/**"] * whole
            alts[-1] = alts[-1] or not no
    if (len(alts) > 1 or "(" in toks) and (neg or not all(alts)):
        return []
    return sorted(globs, key=lambda g: g.startswith("!"))  # find joins them with "and": what leaves out comes last


def file_filters(seg, sq, tools, ps):
    """The file filters of one search command as globs for passes(), and the command without them. Each tool has
    its own: what filters for one is another kind of option elsewhere (tar -g, zip -g) or filters nothing there
    (rsync --include). A filter that the guard cannot read (a variable) limits nothing."""
    if ps:  # PowerShell's take a list, and none of them leaves out
        globs = ["*" if v.startswith("!") else v for y in PS_GLOB.finditer(seg)
                 for v in (v.strip("\"'@()") for v in re.findall(_V, y.group(1)))]
        cut = PS_GLOB.sub(" ", seg)
    elif tools == {"rg"}:
        every = "--glob-case-insensitive" in sq
        globs = [x for y in RG_GLOB.finditer(seg) for x in rg_glob(y.group(2).strip("\"'"), every or bool(y.group(1)))]
        cut = SEARCH_TYPE.sub(" ", RG_GLOB.sub(" ", seg))
    elif tools <= GREPS:
        opts = [(y.group(1), y.group(2).strip("\"'")) for y in GREP_FILTER.finditer(seg)]
        files = ["!" * (o == "exclude") + v for o, v in opts if o != "exclude-dir"]
        # grep reads a file that none of them matches, unless the first of them is --include. And it leaves out by
        # a file's or a folder's own name: a name with a folder in it leaves out nothing
        globs = (["*"] if files and files[0].startswith("!") else []) + \
            [g for g in files if not (g.startswith("!") and "/" in g)] + \
            ["!**/" + v + "/**" for o, v in opts if o == "exclude-dir" and "/" not in v]
        cut = GREP_FILTER.sub(" ", seg)
    elif tools == {"find"}:
        globs, cut = find_globs(lex(seg)), FIND_NAME.sub(" ", seg)
    else:
        globs, cut = [], seg
    return [g for g in ("*" if re.search(r"[$`]", g) and g[:1] != "!" else g for g in globs)
            if not re.search(r"[$`]", g)], cut


def type_exts(types):
    """The file endings of these ripgrep types; None, which is no filter, when one of them is not known here."""
    exts = [RG_TYPES.get(str(t)) for t in (types if isinstance(types, list) else [types] if types else [])]
    return {e for x in exts for e in x} if exts and None not in exts else None


def search_args(toks, plain):
    """What follows a search tool on its line, as (argument, sure) pairs. sure: it is an argument for certain, and
    not what may be the value of the option in front of it (plain matches the options that take none). The value in
    --opt=value is listed as unsure too, and the target of a redirection is left out: neither is a path the tool
    was given, so neither keeps it from searching the folder it runs in."""
    out, sure, skip = [], True, False
    for t in toks:
        if skip or t[:1] in ";&|<>()":
            skip = not skip and t[:1] in ("<", ">")
        elif t in ("-", "--") or not t.startswith("-"):
            out += [(t, sure)] * (t != "--")
            sure = True
        else:
            if "=" in t:
                out.append((t.split("=", 1)[1], False))
            sure = "=" in t or bool(plain and plain.match(t))
    return out


def passes(f: Path, rr: str, globs, typ, cr=None) -> bool:
    """Would a search limited to these file globs (ripgrep's form: no slash means any folder, a leading ! excludes,
    (?i) after it ignores case; the last glob that matches a file decides) and these file endings look at file
    f? rr is its path below the searched folder, cr its path below the folder the tool runs in, where ripgrep
    anchors a glob with a folder in it (None: not known). A glob told to include counts under every reading of it:
    from whichever folder of the file's path it may start. One told to exclude counts only where it surely leaves
    the file out: with case as written, by the file's own name, by its path from the folder the tool runs in, or
    at any depth when it starts with **/."""
    if typ and f.suffix[1:].lower() not in typ:
        return False

    def inc(g):  # one with more {a,b} than the guard writes out counts as matching every file
        return braces(g) is None or any(glob_re(a, False, True, True).match(f.as_posix()) for a in braces(g))

    def exc(g):  # and such a one as leaving out none
        return any(glob_re(a, True, False, True).match(f.name) if "/" not in a else
                   glob_re(a, True, False, True).match(cr) if cr is not None else
                   a.startswith(("**/", "(?i)**/")) and glob_re(a, True, False, True).match(rr) for a in braces(g) or [])
    read = not any(not g.startswith("!") for g in globs)  # with no glob told to include, every file is read
    for g in (g.replace("\\", "/") for g in globs):
        read = (read and not exc(g[1:])) if g.startswith("!") else (read or inc(g))
    return read


# A repository's settings can make git start a program by itself (core.fsmonitor on every status, a hook on every
# change of the index). The guard's own git call runs with the user's rights and before the call it checks, so it
# switches both off. Checked with git 2.43 and 2.52: the empty value turns the monitor off
GIT = ["git", "-c", "core.fsmonitor=", "-c", "core.hooksPath=" + os.devnull]


def git_ignored(root: Path, rels) -> set:
    """Those of the paths below root that git's ignore rules exclude, by themselves or with a folder above them."""
    try:  # --no-index: by the ignore rules alone, which is how ripgrep decides. One call for all the paths
        out = subprocess.run([*GIT, "-C", str(root), "check-ignore", "--no-index", "--stdin", "-z"],
                             input="\0".join(rels).encode(errors="surrogateescape"), capture_output=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return set(out.decode(errors="surrogateescape").split("\0")) - {""}
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()


@functools.lru_cache(maxsize=None)  # the files of one folder share it
def taken_back(d: Path) -> tuple:
    """What the .ignore and .rgignore files in folder d take back from the ignore rules: of each of their lines
    that starts with !, the last part of its path."""
    out = []
    for n in (".ignore", ".rgignore"):
        try:
            with open(d / n, encoding="utf-8-sig", errors="replace") as f:
                out += [x.strip().rstrip("/").rsplit("/", 1)[-1].lstrip("!").lower()
                        for x in f if x.lstrip().startswith("!")]
        except OSError:
            pass
    return tuple(out)


@functools.lru_cache(maxsize=None)
def let_in(d: Path) -> bool:
    """Does a .ignore or .rgignore file take back the ignore rule that keeps ripgrep away from d? ripgrep reads
    those files in the folder that holds d and in every folder above it, and they outrank git's rules (compared
    with ripgrep 15.0, 13 November 2026). Read wide: the last part of such a line's path has to match d's name,
    and with ** or a backslash in it the line counts for every name."""
    name = d.name.lower()
    return any("**" in g or "\\" in g or fnmatch.fnmatchcase(name, g) for x in d.parents for g in taken_back(x))


@functools.lru_cache(maxsize=None)
def rg_config() -> bool:
    """Does the configuration file that RIPGREP_CONFIG_PATH names make ripgrep read what git ignores, or follow
    links? It holds one option or value per line, and # starts a comment. A file that is not there changes
    nothing; a relative path is read from the folder ripgrep runs in, which is not known here, so it counts."""
    p = os.environ.get("RIPGREP_CONFIG_PATH")
    if not p or not os.path.isabs(p):
        return bool(p)
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            text = "rg " + re.sub(r"[;|&]", ",", " ".join(x.strip() for x in f if not x.lstrip().startswith("#")))
    except OSError:
        return False
    return bool(UNRESTRICTED.search(text)) or any(not g.strip("\"'").startswith("!") for _, g in RG_GLOB.findall(text))


def there(p: Path, how="exists"):
    """p.exists(), p.is_file() or p.is_dir() for a name taken from a call. They raise where the filesystem cannot
    hold the name (Linux and macOS: a part of more than 255 bytes, which the program behind -c or a commit message
    is). That ended the whole check as an internal error: a question for a harmless line, and a question where a
    refusal was due. Such a word names nothing on disk."""
    try:
        return getattr(p, how)()
    except OSError as e:
        if e.errno != errno.ENAMETOOLONG:
            raise
        return False


def walk(top: Path):
    if there(top, "is_file"):
        yield top
        return
    for dp, dns, fns in os.walk(top):
        dns[:] = [d for d in dns if d not in (".git", "node_modules", ".venv", "__pycache__")]
        for fn in fns:
            yield Path(dp, fn)


def reaches_sealed(ctx, base, globs=(), typ=None, skips_ignored=False, cwd=None):
    """Sealed pattern with a file on disk that a recursive search of the folder `base` would read or list, given
    the search's file globs and ripgrep types; None if there is none. skips_ignored: the tool is ripgrep-like, so
    files that git ignores where they really lie, or that sit behind a link out of the searched folder, do not
    count. cwd: the folder ripgrep runs in, where that is known (see passes)."""
    @functools.lru_cache(maxsize=None)
    def home(p):  # the checkout that p lies in, the deepest one
        return max((x for x in ctx.bases if under(p, x)), key=lambda x: len(x.parts), default=None)

    b, tops, typ = ctx._abs(base or "."), set(ctx.bases), type_exts(typ)
    cw = ctx._abs(cwd) if cwd and any(g.startswith("!") and "/" in g for g in globs) else None
    own = home(b) or ctx.root
    rgish = skips_ignored
    inc = [g for g in globs if not g.startswith("!")]
    # ripgrep searches a folder it is given by name even when git ignores that folder: the ignore rules do not help
    if rgish and b != own and under(b, own) and git_ignored(own, [b.relative_to(own).as_posix()]):
        skips_ignored = False

    def kept_out(root, paths):
        """Those of the paths in the checkout root that its ignore rules keep ripgrep away from. What does is the
        first ignored folder on the way from the searched folder down to a path, or the rule for the path itself,
        unless a glob told to include matches it: such a glob overrides the ignore rules (`-g '*.csv'` reads a csv
        file that git ignores, `-g '*'` enters an ignored folder). So does a .ignore file that takes the rule back."""
        lo = b if under(b, root) else root

        @functools.lru_cache(maxsize=None)  # the files of one folder share it
        def above(d):  # d's path below root, and the paths of the folders from below `lo` down to d
            r = d.relative_to(root).parts
            n = len(lo.relative_to(root).parts) if under(d, lo) else len(r)
            return "/".join(r), ["/".join(r[:i]) for i in range(n + 1, len(r) + 1)]
        ways = {}  # for each path the paths to look up: those of the folders on its way, then its own
        for p in paths:
            if p != root:
                at, way = above(p.parent)
                ways[p] = way + [(at + "/" if at else "") + p.name]
        gone = git_ignored(root, {r for w in ways.values() for r in w}) if ways else set()
        out = set()
        for p, w in ways.items():
            d = next((root / r for r in w if r in gone), None)
            if d and not let_in(d) and \
                    not (inc and passes(d, d.relative_to(b).as_posix() if under(d, b) else d.name, inc, None)):
                out.add(p)
        return out

    def unread(paths):
        """Those of the paths that ripgrep passes over. It goes by the ignore rules of the checkout in which a path
        really lies (behind a link out of the repository there are none), and it does not enter a checkout below
        the searched folder that git ignores from there, as .claude/worktrees/ is."""
        if not skips_ignored:
            return set()
        at = {p: home(p if p in tops else p.parent) for p in paths}
        shut = kept_out(own, {x for x in at.values() if x and x != own and under(x, b) and under(x, own)})
        return {p for p in paths if at[p] in shut}.union(
            *(kept_out(root, [p for p in paths if at[p] == root]) for root in {x for x in at.values() if x} - shut))

    spots = []
    for root, pat in itertools.product(ctx.bases, ctx.cfg.get("sealed_paths") or []):
        s = root / re.split(r"[*?\[]", norm_pattern(pat))[0].rstrip("/")
        if not s.exists():
            s = s.parent
        sr = ctx._abs(s)  # where the sealed folder really is, when it is or lies behind a link
        # the search's own checkout counts, and those below its folder (a worktree in a subfolder), and any other
        # whose sealed folder is a link: its real place can lie where the search goes
        if root == own or under(root, b) or sr != s:
            spots.append((root, pat, s, sr))
    shut = unread({sr for _, _, _, sr in spots})
    walks = {}  # the patterns that look in the same folder share one walk of it
    for root, pat, s, sr in spots:
        if under(s, b):  # the search starts above it; ripgrep does not follow a link that leaves the searched folder
            top = None if rgish and not under(sr, b) else s
        else:  # the search starts inside it, or at or above its real place
            top = b if under(b, s) or under(b, sr) else sr if under(sr, b) else None
        if sr not in shut and top is not None and there(top):
            walks.setdefault((top, root, s, sr), []).append(pat)
    # found: the sealed files that the search's filters let through, by the folder they really lie in, with their pattern
    found, real, plain = {}, {}, not (globs or typ)
    for (top, root, s, sr), pats in walks.items():
        # A folder sealed as a whole (data/test/**) is walked to its end, as long as the hook's time allows: every
        # file in it is sealed, so one that the search's filters let through anywhere in it counts. Where the time
        # runs out first, the search counts as reading it. A pattern with a wildcard is walked as long, and a walk
        # that the time cuts short counts as reading what the pattern seals: files that it did not reach may be
        # among those the search reads. (Until 14 November 2026 such a walk ended after WALK files and the search
        # passed.) Searching a named folder that holds no sealed file needs no walk.
        whole = [p for p in pats if not re.search(r"[*?\[]", re.sub(r"/\*\*$", "", norm_pattern(p)))]
        for n, f in enumerate(walk(top)):
            if n >= WALK and time.monotonic() >= ctx.t0 + WALK_S:
                return (whole or pats)[0]
            rel = ctx.canon((f.relative_to(root) if under(f, root) else s.relative_to(root) / f.relative_to(sr)
                             if under(f, sr) and under(s, root) else f).as_posix())
            pat = matches(rel, pats)
            if pat and (plain or passes(f, f.relative_to(b).as_posix() if under(f, b) else f.name, globs, typ,
                                        f.relative_to(cw).as_posix() if cw and under(f, cw) else None)):
                d = real.get(f.parent)
                if d is None:
                    d = real[f.parent] = ctx._abs(f.parent)
                # the first one is looked up at once: where ripgrep reads the sealed files, it mostly tells
                if not (found or unread([d / f.name])):
                    return pat
                found.setdefault(d, {}).setdefault(f.name, pat)
    # a folder that ripgrep does not enter holds nothing it reads, so the folders are asked about first: that spares
    # the look at each file below data/. Not with a glob told to include: it can open a file whose folder it does not
    shut = set() if inc else unread(found)
    left = {d / n: pat for d, names in found.items() if d not in shut for n, pat in names.items()}
    gone = unread(left)  # the others together: a file that git ignores says nothing about the one beside it
    return next((pat for p, pat in left.items() if p not in gone), None)


def below(ctx, rel, patterns, globs=(), typ=None):
    """The first of the patterns that keeps a file in the folder rel or below it ('.': the project), or None. globs,
    typ: the file filters of the command that walks the folder, as passes() reads them; with them only a file on
    disk that they let through counts.
    shortcut: by the pattern's text, so one that starts with a wildcard (**/metrics.py) counts for the project
    folder only, not for a named subfolder, and behind WALK files of a pattern's folder the rest counts unseen;
    walk the named folder if such patterns come into use"""
    low = (rel.lower() if NOCASE else rel).rstrip("/") or "."  # '': the top of a copy of the tree (a snapshot)
    for p in patterns or []:
        p2 = norm_pattern(p)
        lead = re.split(r"[*?\[]", p2)[0]
        if low != "." and not (lead.lower() if NOCASE else lead).startswith(low + "/"):
            continue
        if not (globs or typ):
            return p
        top = ctx.root / (lead if lead == p2 else lead.rpartition("/")[0])
        for n, f in enumerate(walk(top) if there(top) else ()):
            r = f.relative_to(ctx.root).as_posix()
            if n >= WALK or (matches(r, [p]) and passes(f, r if low == "." else r[len(low) + 1:], globs, typ)):
                return p
    return None


def searched(ctx, *search):
    """What reaches_sealed says to these arguments, looked up on disk once per hook call for each different search:
    a line may repeat one many times."""
    key = repr(search)
    if key not in ctx.searched:
        ctx.searched[key] = reaches_sealed(ctx, *search)
    return ctx.searched[key]


_LEX_WS_CHARS = " \t\r\n"
_LEX_PUNCT_CHARS = ";&|<>()"
_LEX_HAS_COMPLEX = re.compile(r"['\"\\#]")
_LEX_SIMPLE_TOK = re.compile(r"[;&|<>()]+|[^ \t\r\n;&|<>()]+")
_LEX_FAST_UNQ = re.compile(r"[^ \t\r\n'\"\\#;&|<>()]+")
_LEX_FAST_PUNCT = re.compile(r"[;&|<>()]+")
_LEX_FAST_DQ = re.compile(r"[^\"\\]*")
_LEX_FAST_WS = re.compile(r"[ \t\r\n]+")


@functools.lru_cache(maxsize=256)
def _lex_cached(c: str) -> tuple:
    """Fast C-accelerated equivalent of `shlex.shlex(c, posix=True, punctuation_chars=';&|<>()')`
    with `whitespace_split=True` (falls back to `c.split()` on unclosed quote / trailing escape)."""
    if not _LEX_HAS_COMPLEX.search(c):
        return tuple(_LEX_SIMPLE_TOK.findall(c))
    n, i, out = len(c), 0, []
    while i < n:
        m = _LEX_FAST_WS.match(c, i)
        if m:
            i = m.end()
            if i >= n:
                break
        ch = c[i]
        if ch == "#":
            nl = c.find("\n", i + 1)
            if nl < 0:
                break
            i = nl + 1
            continue
        if ch in _LEX_PUNCT_CHARS:
            m = _LEX_FAST_PUNCT.match(c, i)
            out.append(m.group())
            i = m.end()
            continue
        parts = []
        while i < n:
            ch = c[i]
            if ch in _LEX_WS_CHARS or ch in _LEX_PUNCT_CHARS:
                break
            if ch == "#":
                nl = c.find("\n", i + 1)
                i = n if nl < 0 else nl + 1
                break
            if ch == "'":
                j = c.find("'", i + 1)
                if j < 0:
                    return tuple(c.split())
                parts.append(c[i + 1:j])
                i = j + 1
            elif ch == '"':
                i += 1
                while i < n:
                    m = _LEX_FAST_DQ.match(c, i)
                    if m and m.end() > i:
                        parts.append(m.group())
                        i = m.end()
                    if i >= n:
                        return tuple(c.split())
                    if c[i] == '"':
                        i += 1
                        break
                    if i + 1 >= n:
                        return tuple(c.split())
                    nxt = c[i + 1]
                    parts.append(nxt if nxt in ('"', '\\') else ("\\" + nxt))
                    i += 2
                else:
                    return tuple(c.split())
            elif ch == "\\":
                if i + 1 >= n:
                    return tuple(c.split())
                parts.append(c[i + 1])
                i += 2
            else:
                m = _LEX_FAST_UNQ.match(c, i)
                parts.append(m.group())
                i = m.end()
        out.append("".join(parts))
    return tuple(out)


def lex(c: str):
    return list(_lex_cached(c))


def front(c: str) -> str:
    """The text in front of the word that lex() cannot read to its end (a quote that never closes, a backslash as
    the text's last character), or "" where lex() reads the whole text. Such a word runs to the text's end, and
    lex() then splits the whole text at its blanks alone, the words in front of it too, with their quotes left
    on them: no rule that goes by lex()'s words saw a text that such a line hands to a shell. readings() gives
    this text as one more reading, and check_readonly() reads it for each text that a line hands on.
    The quick test first: with KEPT's quoted texts, escaped characters and comments out, a quote or a backslash
    is left over exactly where shlex gives up (put to 200,000 short texts under each of six interpreters)."""
    if not re.search(r"['\"\\]", KEPT.sub("", c)):
        return ""
    lx, at = shlex.shlex(c, posix=True, punctuation_chars=";&|<>()"), 0
    lx.whitespace_split = True
    try:
        while True:
            at = lx.instream.tell()
            if lx.get_token() is None:
                return ""
    except ValueError:
        # the word starts at that place, or one character before it: shlex has read one ahead where the word
        # before it ended at a sign and not at a blank
        return c[:at - 1 if at and c[at - 1] not in lx.whitespace else at]


def own_signs(c: str, toks, marks=False):
    """What lex(c) does not show of its words toks: (own, ends, ticks, rows, begins, tail). own[j]: the word is a
    sign of the line's own (; && | >& ( and their like), not one that the line quotes or escapes, which is a word
    like any other. ends: the places in toks before which a line of the text ends, outside quotes and behind a
    comment too. ticks[j]: how many of the word's backticks may open or close a command, which one behind a
    backslash (in double quotes too) or in single quotes does not; tail: the place of the last word that has one,
    -1 where none has. rows[j]: a number for the word's line, the same for two words of one line. begins[j], only
    with marks: the word is an eval, trap or iex where a command starts (SURE_OWN), searched for in the text with
    its quoted and escaped signs as letters, so that none of them starts a command (echo "x; eval y"). See KEPT.
    None where the second reading does not give the words of the first:
    where lex() itself gave up (a quote that does not close, a backslash at the text's end), and where the text
    holds one of the ten letters that this reading uses for itself: the nine that stand in for the signs, and the
    one that marks a word (_MARK), which goes out on the way back, with marks or without, and a text's own with
    it. There eval_words() takes all that follows eval, and the words up to the first sign besides.
    Until 29 November 2026 a backtick behind a backslash in double quotes was counted as one that opens a command,
    so the words of  eval echo "\\`"; echo x  ran on past its `;`."""
    def letters(m):
        s = m.group()
        if s[0] != '"':
            return s if s[0] == "#" else s.translate(_AS_LETTER)
        # (pairs from the left, as the shell takes them: in "\\`" the second backslash is the escaped one)
        return re.sub(r"\\([\s\S])", lambda e: "\\" + e.group(1).translate(_AS_LETTER), s.translate(_IN_DOUBLE))

    try:
        masked = KEPT.sub(letters, c)
        if marks:
            masked = SURE_OWN.sub(lambda s: s.group() + _MARK, masked)
        # (each line's end twice: shlex ends a comment with its line and takes that end with it, so the second
        # one is the sign)
        lx = shlex.shlex(masked.replace("\n", "\n\n"), posix=True, punctuation_chars=";&|<>()\n")
        lx.whitespace_split, lx.whitespace = True, " \t\r"
        again = list(lx)
    except ValueError:
        return None
    own, ends, ticks, rows, begins, back, row = [], set(), [], [], [], [], 0
    for t in again:
        if re.fullmatch(r"[;&|<>()\n]+", t):
            for k, part in enumerate(t.split("\n")):
                if k:
                    ends.add(len(back))
                    row += 1
                if part:
                    back.append(part)
                    own.append(True)
                    ticks.append(0)
                    rows.append(row)
                    begins.append(False)
        else:
            back.append(t.translate(_AS_SIGN))
            own.append(False)
            ticks.append(t.count("`"))
            rows.append(row)
            begins.append(t.endswith(_MARK))
    tail = max((j for j, n in enumerate(ticks) if n), default=-1)
    return (own, ends, ticks, rows, begins, tail) if back == toks else None


def eval_words(toks, signs, i):
    """The words that the eval at toks[i] runs as one line, in each way they may read (one list or two): all up to
    the end of eval's command, which is a sign of the line's own (; & | and their like, or the bracket that closes
    around eval) or the line's end. A redirection among them is no word and neither is its target, and a number
    right before it may be its file number or a word of eval's (eval 2>&1 'rm x'  and  eval rm 2 > f): both
    readings. What stands in brackets is a command of its own, which spliced() reads: of it only the $ before
    its bracket is a word here, and the words behind it are eval's still (eval $(pick) 'rm x'  gives  $ rm x), as
    are those behind a command in backticks that holds such a sign (a backtick behind a backslash or in single
    quotes opens none: eval echo '`'; echo x  ends at its `;`). A backtick that no later one of the text closes
    holds no sign: a POSIX shell runs no line with such a one, and another shell's reading of a line leaves one
    over (PowerShell's takes the first of `date` off as its escape sign), so that
    eval "echo `date`"; echo 'kill switch'  was asked about and refused to a read-only agent in the first form
    of this reading (never in a public one). One right before its line's end is PowerShell's join of that line
    with the next, which readings() reads as one line: eval ` with 'kill 1' on the next line passed between this
    form and that reading, both of 29 November 2026. Two that are left over pair by this count, so with a second
    command in backticks behind it that line is asked about and refused still:
    eval "echo `date`"; echo 'kill switch'; echo "`hostname`"  (a reader's finding of 29 November 2026, left
    and named in docs/REFERENCE.md: a text here does not say whether it is another shell's reading. Upgrade with
    that word from readings(), and count no backtick there). signs: what own_signs() gives; where that is None,
    all that follows eval counts, as one text with its signs in it, and besides it the words up to the first sign
    that lex() shows, which were eval's whole text until 29 November 2026: where the quote that does not close
    stands behind that sign, they can be read and the whole cannot (eval ls sub bash -c 'kill 1' & echo "it's  is
    asked about through them). A shortcut there: its redirections are in
    that text too, so a text behind one is read as an argument and not where a command starts:  eval 2>&1
    'touch x'  is not refused to a read-only agent on a line that holds one of the stand-in letters, as before.
    Upgrade with a second text without the redirections. And where
    lex() gave up on the line (a quote that does not close), its words are split at blanks alone and keep their
    quotes, so a quoted word of eval's is read as a quoted argument and not as the command that eval makes of
    it:  eval : ';' 'rm x'  passed on such a line, as before, until readings() gave the line once more up to the
    word that lex() cannot read (front()), where eval's words are read as on any line.
    Until 29 November 2026 eval's words ended at the first sign that lex() gave and went on over a line's end,
    and where the line had a sign behind a backslash anywhere, all that followed eval counted. So a text behind
    a quoted sign, a redirection or a bracket was not read (eval : ';' 'rm x'  and  eval 2>&1 'rm x'), a quoted
    word of a later line was read as a command (python train.py --mode eval, then echo "kill switch"), and with
    grep "loss\\|acc" on the line every eval in it handed on the rest of the line.
    shortcut: a word of eval's that may stand for nothing ("$x", $(pick)) is a word here, so the one behind it is
    read as its argument and not as a command. Upgrade with a text for each such start.
    shortcut: the backticks are counted as KEPT pairs the line's quotes, not as a shell pairs them inside a
    command that the line takes in: one in single quotes inside "$(...)" counts, so the count may be one off
    there. Upgrade with the shell's own pairing."""
    if signs is None:
        rest = toks[i + 1:]
        first = list(itertools.takewhile(lambda x: not re.fullmatch(r"[;&|<>()]+", x), rest))
        return [rest] if first == rest else [rest, first]
    (own, ends, ticked), words, bare, depth, ticks, j, last = signs[:3], [], [], 0, 0, i + 1, None

    def held():  # in brackets, or in a command in backticks that a later backtick of the text closes
        return depth or (ticks % 2 and j <= signs[5])

    while j < len(toks) and (j not in ends or held()):
        t, redirects = toks[j], own[j] and bool(re.search("[<>]", toks[j]))
        j += 1
        if not own[j - 1]:
            if not depth:
                words.append(t)
                bare.append(t)
                ticks, last = ticks + ticked[j - 1], j
            continue
        for s in t:  # (& and | are a part of a sign that redirects: >& &> >|. A ; never is: echo a;>&2 echo b)
            depth += (s == "(") - (s == ")")
            if depth < 0 or ((s == ";" or (s in "&|" and not redirects)) and not held()):
                return [words] if words == bare else [words, bare]
        if redirects and not held():
            if last == j - 1 and toks[j - 2].isdigit():
                bare.pop()
            j += j < len(toks) and not own[j]  # its target
    return [words] if words == bare else [words, bare]


def git_runs(c: str):
    """What on a line could make git start a program by itself, or None: a setting given for one call (git -c
    key=value, --config-env, --exec-path=), a `git config` that writes a key outside GIT_PLAIN_KEY or that this
    guard cannot read as a plain write, a clone that sets such a key, or a template folder, whose hooks git copies
    into its own. Reading a setting, and unsetting one, pass."""
    if "git" not in c.lower():
        return None
    toks = lex(c)
    for i, t in enumerate(toks):
        if re.sub(r"\.exe$", "", t.rsplit("/", 1)[-1].lower()) != "git":
            continue
        j = i + 1
        while j < len(toks) and toks[j][:1] == "-":  # git's own options, up to its subcommand
            o, val = toks[j], "".join(toks[j + 1:j + 2])
            if o == "-c" and not GIT_PLAIN_KEY.match(val.split("=", 1)[0]) and not GIT_NO_PROGRAM.match(val):
                return "-c " + val
            if o.startswith(("--config-env", "--exec-path=")):
                return o
            j += 2 if o in GIT_VALUE_OPT else 1
        sub = "".join(toks[j:j + 1])
        rest = list(itertools.takewhile(lambda x: x.strip(";&|()<>"), toks[j + 1:]))
        for o, val in zip(rest, rest[1:] + [""]) if sub in ("clone", "init") else ():
            key = val if o in ("-c", "--config") else o[9:] if o.startswith("--config=") else None
            if o.startswith("--template") or (key is not None and not GIT_PLAIN_KEY.match(key.split("=", 1)[0])):
                return f"{sub} {o} {val if key == val else ''}".strip()
        opts, pos = [x for x in rest if x[:1] == "-"], [x for x in rest if x[:1] != "-"]
        if sub != "config" or set(opts) & GIT_CONFIG_READ or pos[:1] in (["get"], ["list"]):
            continue
        if pos[:1] in (["set"], ["unset"]):
            pos = pos[1:]
        plain = all(GIT_CONFIG_FLAG.match(o) for o in opts)
        if len(pos) == 1 and plain:  # one key and no value: it prints the key's value, or unsets it
            continue
        if not (pos and plain and GIT_PLAIN_KEY.match(pos[0])):
            return "config " + " ".join(rest)
    return None


def wild(text: str, lists) -> str:
    """A POSIX line with the patterns of zsh and ksh that no rule here knows written as ones they do. A group inside
    a name: (a|b) and @(a|b) with plain names become the brace list {a,b}, which `lists` writes out, (a) becomes
    a, and any other group (!(a), +(a), a pattern inside) becomes *. The line also holds parentheses that are no
    group (a subshell (ls|head), a case pattern, and in program text the call Path('eval').rglob('*.py')), so
    one counts only where more of the name follows right behind it, where it lists alternatives or is !(..) and a
    name touches it, or where it holds a plain name in front of a / or behind one. A zsh flag such as (#i) or
    (#a1) loosens the match of all that follows it in the word: each folder name there becomes *. Then [^a]
    becomes [!a], zsh's ^name in a path becomes *, and of pattern~other the pattern stays. zsh, the shell of a
    Mac, knows the group and [^a] with no option set, and bash knows [^a].
    shortcut: x# (repeats), a ^name that is a whole word or stands inside a name (te^x), a group without | that
    ends a word (te(st)) and a pattern under a shell option that ignores case are read as the characters they are;
    each needs a shell option that the line or the user's shell settings change. That takes a sandbox"""
    def group(m):
        s, (op, inside) = m.string, m.groups()
        before, after = s[m.start() - 1:m.start()] if m.start() else "", s[m.end():m.end() + 1]
        plain = all(re.fullmatch(r"[\w.-]*", a) for a in inside.split("|"))
        near = re.match(r"[\w\0]", after)  # no call and no subshell ends so
        if "|" in inside or op == "!":
            near = near or re.match(r"[./*?\[-]", after) or re.match(r"[\w./\0*?\]-]", before)
        elif before == "/" or (after == "/" and not op):
            near = near or plain or re.search(r"[*?\[]", inside)  # a folder as a pattern: dat?/(tes?)/lab*
        if not near:
            return m.group()
        if op in ("", "@") and plain:
            return inside if "|" not in inside else "{" + inside.replace("|", ",") + "}"
        return "*"

    text = GLOB_FLAG.sub(lambda m: re.sub(r"[^/]+", "*", m.group()), text)
    for _ in range(8):  # a group inside a group
        was, text = text, GLOB_GROUP.sub(group, text)
        if was == text:
            break
    return _sub_glob_but(GLOB_NOT.sub("*", lists(text).replace("[^", "[!")))


def uncommented(text: str) -> str:
    """A POSIX line without its comments: a # that starts a word outside quotes, up to the end of its line. The rules
    pair quotes over the whole text, so an apostrophe in a comment would pair with one further down and hide the
    commands in between (echo a # it's <newline> cp x.py eval/metrics.py # it's)."""
    if "#" not in text:
        return text
    out, i, n = [], 0, len(text)
    while i < n:
        ch, j = text[i], i + 1
        if ch == "\\":
            j = i + 2
        elif ch == "'":
            j = text.find("'", j) + 1 or n
        elif ch == '"':
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            j += 1
        elif ch == "#" and (i == 0 or text[i - 1] in " \t\n;&|()<>"):
            i = text.find("\n", i)
            if i < 0:
                break
            continue
        out.append(text[i:j])
        i = j
    return "".join(out)


# where a here-document starts, with the word that ends it as a shell puts it together (<<EOF, <<-'EOF', << "EOF",
# <<\EOF, <<E"O"F, <<EOF+; not <<<, a here-string, whose word is an ordinary one), and PowerShell's here-string (@' or
# @" at the end of a line, closed by '@ or "@)
HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)[ \t]*((?=[A-Za-z_'\"\\])(?:[^\s;&|<>()'\"\\`]|\\.|'[^'\n]*'|\"[^\"\n]*\")+)"
                     r"|@(['\"])\s*$")
LONE_QUOTE = re.compile(QUOTED.pattern + r"|(['\"])")  # a quoted text as the rules pair it, or a quote left over


def unquoted_bodies(text: str, paired: bool = False) -> str:
    """A line without the quote characters of its here-documents that pair with nothing there. What stands in a
    document is text, in which an apostrophe pairs with nothing (don't). The rules pair quotes over the whole line,
    so that one paired with a quote further down and hid the commands in between (cat <<EOF <newline> don't <newline>
    EOF <newline> cp x.py eval/metrics.py; echo 'done'). Quotes that pair inside the document stay, so that a program
    in it is read as on the line as it came: print('a -> b') holds no redirection. PowerShell's here-string loses
    all of them, because its text then stands between the quotes of its own @' and '@. So does a document that
    nothing on the line closes: a closing word that the guard reads otherwise than the shell looks the same. And so
    does a document with a backslash in front of a quote, an escaped quote (print("a \\" b")) or a quote behind an
    escaped backslash ("C:\\\\"): the rules, for which a backslash is a folder separator, pair that quote, and
    LONE_QUOTE and the readings of a POSIX shell do not, so that no pairing of such a text holds for all of them.
    With paired, that last kind keeps the quotes that pair in it, as it was read from 16 November 2026 to the 17th:
    readings() takes the line both ways, so that neither way takes a question of the other away.
    Like every reading this may name more than the shell would: a << in quoted text counts as a document's start,
    and then a quote left over in the lines below it is taken out.
    shortcut: a closing word that starts with anything but a letter, _, a quote or a backslash (<<1, <<+x, <<$x) is
    not read as one, so such a document keeps its quotes; that takes the shell's own reading of words"""
    if "<<" not in text and "@'" not in text and '@"' not in text:
        return text
    lines, ends, first = text.split("\n"), [], 0
    for k, ln in enumerate(lines + [None]):  # None: the text's end, which closes a document left open
        if not ends:  # what closes each document that this line opens, in their order: the word alone, behind tabs
            # for <<-, as strictly as a shell takes it, so that no document ends here before the shell ends it
            ends = [(m.group(3) + "@", True) if m.group(3) else (("\t*" if m.group(1) else "") + re.escape(re.sub(
                r"\\(.)|'([^']*)'|\"([^\"]*)\"", lambda q: q.group(1) or q.group(2) or q.group(3) or "", m.group(2)))
                + r"\r?$", False) for m in HEREDOC.finditer(ln or "")]
            first = k + 1
        elif ln is None or re.match(ends[0][0], ln):
            if first < k:
                body = "\n".join(lines[first:k])
                lines[first:k] = (re.sub(r"['\"]", "", body)
                                  if ends[0][1] or ln is None or not paired and re.search(r"\\['\"]", body)
                                  else LONE_QUOTE.sub(lambda q: "" if q.group(1) else q.group(), body)).split("\n")
            del ends[0]
            first = k + 1
    return "\n".join(lines)


def named(text: str) -> str:
    """The text with each command word that stands in quotes, is put together from quoted pieces or is written with
    backslashes as its program's bare name, which is how the rules know a program:
    "C:/Program Files/Git/usr/bin/touch.exe" x and C:\\msys64\\usr\\bin\\touch.exe x are touch.exe x, and t'ou'ch x
    is touch x. Until 21 November 2026 no rule saw the first, whose quotes plain() leaves for the blank in them, or
    the third, and a read-only agent's rules, which do not read the plain form, saw none of the three. Only a whole
    command word changes, into a name without quotes, so every other quote of the text pairs as it did, and a quoted
    word in a program's text stays one: print(\\"a > b\\"), d.get("patch"). A word that sets a variable (X="a/b")
    stays as well, and so does one whose last part is no name ("my notes", "$tool"). So does a word behind a
    bracket that is left open before it: an item of a list that a variable is set to (steps=(train "install")),
    or on the line of a $( an argument of the command inside it (v=$(cat "runs/x/best.txt")), with a word that
    sets a variable in front of that bracket or without one (env -C $(dirname "runs/x/install") ls). That
    holds where plain words at most stand between the bracket and it, behind $( one at least, and not only words
    that lead to a command. Behind those it is a command's name (v=$(sudo 'touch' x), and steps=(wsl 'touch' x),
    whose bracket PowerShell runs), and so it is behind a sign in the bracket (v=$(true; 'touch' x)) and behind
    a bracket that is a part of the value (X=${v:-(} 'touch' x, X=a\\(b 'touch' x, which run the command, and
    a=(x) 'touch' x, whose list is closed).
    Behind /c or /k of cmd a quoted text with a blank in it may be a line of commands, which cmd makes of it
    unless it is a program's file. It stays, and the rules read it as that line, where it ends the command and its
    blank stands in no path: cmd /c "type docs\\patch", cmd /c "C:\\tools\\list.exe docs\\patch". It is read as
    the program where an argument or a < follows it (cmd /c "my tools\\touch.exe" x; since 29 November 2026 also
    behind a redirection of what it writes, 2>nul x, see bare() below), or where its first blank
    stands inside a path, behind a folder's separator and a part without an ending:
    cmd /c "C:\\Program Files\\Git\\usr\\bin\\patch.exe".
    (Was, in this function's first form, of 21 November 2026: the first two read as the program patch as well,
    asked about, and refused to a read-only agent, who was refused n=$(echo "rm") too; and any "=(" in what leads
    to the word kept it, a closed list's and a default's too. A fresh reader's reading.)
    Like every reading this may name more than the shell would: a quoted word where a command may start is a
    command's name to a POSIX shell and a text to PowerShell ('install' -in $steps, a switch's case 'patch'), and
    on a line of its own in a here-document it may be a program's text. Each is read as the bare word is read there.
    shortcut: one pass, so behind a wrapper that is itself quoted ("sudo" "rm" x) the command word stays in its
    quotes here (plain() takes them off a name without a blank, for the main session's rules); a blank that a
    backslash escapes (/c/Program\\ Files/Git/usr/bin/touch.exe) and a quoted blank in what leads to the word
    (X="a b" 'touch' x) end the word or the search early, and a word that stays is passed over with all that leads
    to it (a=1;'touch' "my notes"). Those take the shell's own splitting of words. (The escaped blank is seen all
    the same: readings() gives the line as a POSIX shell reads it too, with that blank in quotes.) Behind an open
    bracket a word that is not among those that lead to a command makes the next word its argument, whatever that
    word runs (v=$(watch 'touch' x) stays, as watch 'touch' x does). And a harmless word is named, and read as the
    bare word is read there, where a list's item stands behind a word that is not plain (files=(*.txt "rm"),
    steps=($x "install")) or behind names that only lead to a command (steps=(env "install")), where it starts a
    line and is not the first word behind the one that holds the bracket (the second item of a list that is
    written one item to a line), and where an argument that a word follows stands inside backticks
    (b=`basename "runs/x/install" .txt`), which one reading takes for PowerShell's escapes.
    shortcut: behind cmd's /c a program that is given no argument, which a pipe may feed, is read as a line of
    commands where no separator stands before its first blank or a dot stands in the part before that blank
    (cmd /c "my tools\\patch.exe", cmd /c "C:\\tools.old dir\\patch.exe"), and a line of commands is read as a
    program where its first word is a path without an ending (cmd /c "dir/b runs\\x\\install",
    cmd /c "C:\\Python311\\python train.py --out runs\\touch") or where a word follows its closing quote, which
    cmd puts behind the line (cmd /c "type runs\\x\\patch" x, to cmd type runs\\x\\patch x, is read as the program
    patch); that takes a look at the files on the disk, which is how cmd itself tells the two apart"""
    def bare(m):
        w = m.group(2)
        if not w:  # a quoted text where no command starts
            return m.group()
        path = QUOTED.sub(lambda q: q.group()[1:-1], re.sub(r"\$(?=['\"])", "", w)).replace("\\", "/")
        name = path.rsplit("/", 1)[-1]
        # what leads to the word, without the sign that starts the command and without its quoted texts: up to the
        # last bracket that it leaves open (head), and what stands between that bracket and the word (rest)
        lead = QUOTED.sub("", re.sub(r"^[;&|{`(]", "", m.group(1)))
        at, depth = -1, 0
        for i in range(len(lead) - 1, -1, -1):
            depth += (lead[i] == ")") - (lead[i] == "(")
            if depth < 0:
                at = i
                break
        head, rest = lead[:at + 1], lead[at + 1:]
        words = rest.split()
        # an item of a list, or on the bracket's line an argument behind $( and a first word: with plain words at
        # most between, each with a letter or a digit in it, and not only words that lead to a command
        inside = (re.search(r"(?:^|\s)[A-Za-z_]\w*=\($", head) or head.endswith("$(") and words and "\n" not in rest) \
            and re.fullmatch(r"[\w\s./~=:@%+,-]*", rest) and all(re.search(r"\w", x) for x in words) \
            and not (words and re.fullmatch(_LEADS, rest))
        # behind /c or /k: a quoted text with a blank that stands in no path, and neither an argument nor a "<"
        # behind it on its command. A redirection of what the command writes is no argument and its target is none,
        # so the look goes past them to the word behind (was until 29 November 2026 a look at what stands right
        # behind the text: with 2>nul there an argument behind it was not seen, the text stayed a line of commands
        # and no rule saw the program in  cmd /c "my tools\touch.exe" 2>nul x)
        line = w and m.group(1).lstrip()[:1] == "/" and re.search(r"\s", w) \
            and not re.match(r"\S*/[^\s./]*\s", path)
        if line:  # (the look takes a copy of what stands behind the text: only where the rest holds)
            behind = m.string[m.end():]
            line = not re.match(r"[ \t]*[^\s;&|)]", behind[OUT_FIRST.match(behind).end():])
        stays = "=" in QUOTED.sub("", w) or inside or line
        return m.group() if stays or not re.fullmatch(r"[\w.@+-]+", name) else m.group(1) + name

    return COMMAND_WORD.sub(bare, text) if re.search(r"['\"\\]", text) and WORD_ANY.search(text) else text


def ps_joined(t: str):
    """A text in the three more forms in which PowerShell's escape character right before a line's end is read:
    every such sign a blank; those that stand apart blanks and the others as they came; those right behind a
    character that is no blank, before a plain line feed, the line's end as a quoted part of the word, and the
    others blanks. What PowerShell does where, and why three: see readings()"""
    return [PS_JOIN.sub(" ", t), PS_APART.sub(" ", t), PS_JOIN.sub(" ", PS_GLUE.sub("'\n'", t))]


def readings(cmd: str):
    """The line as another shell reads it, where that is another text, and whether a word of it was too long to
    write out. check_bash reads a backslash as a folder separator, as PowerShell and cmd do. A POSIX shell leaves
    its comments out (read here both ways), takes a backslash
    off the character behind it (te\\st is test, also across the end of a line), reads \\" inside "..." as a quote
    that ends nothing (echo "a \\" b"; the rules would end the string there, and the reading of before, which
    keeps "..." as it came, is made beside this one), reads $'te\\x73t' and $"test" as
    test, may put the word of ${name:-word} in the name's place, and writes a word with {a,b} out; zsh and ksh have
    patterns of their own, which wild() writes as plain
    wildcards in a reading of its own; PowerShell and cmd take their own escape characters off (te`st, te^st).
    PowerShell reads `" as a quote that opens and ends nothing, inside "..." too, and a quote inside <# #> as a part
    of that comment (echo "a `" b"; <# it's #>): the rules would pair both, so the line is read once more as
    PowerShell pairs its quotes, also without its other comments and the lone quotes of its here-documents.
    Its escape character right before a line's end joins that line with the next (iex ` with 'kill 1' on the
    next line, two commands here until 29 November 2026): each of PowerShell's readings in three more forms, see
    below.
    Each reading may name more than the shell would (an escape that stands for a control character is read as its
    letter; a POSIX line with a command in backticks right before a closing quote, "`date`", is paired otherwise
    in PowerShell's reading; a POSIX line that ends in a closing backtick is joined with its next line in
    PowerShell's forms): it is checked in addition to the line as it came.
    The line and each of these readings is read once more up to the word that lex() cannot read to its end, where
    it has one (a quote that never closes, a backslash as the text's last character): see front(). And each of
    all these once more with its command words named plainly, where that is another text: see named().
    A text with a carriage return is read in all these ways once more without them, as Git Bash and cmd read it,
    and once more with each lone one as a line's end, as PowerShell does: see below.
    shortcut: text only, so a name put together from variables, {a..b} or a command's output passes; that takes
    running the line in a sandbox"""
    held, long, loose = [], [], []  # loose: the "..." of this form of the line that a substitution reaches out of

    def hold(s, came=None):  # quoted text is no escape and no brace list; came: as it stood on the line
        held.append((s, s if came is None else came))
        return "\0%d\0" % (len(held) - 1)

    def c_char(m):
        e = m.group(1)
        return chr(min(int(e[1:], 16), 0x10FFFF)) if e[0] in "xuU" and len(e) > 1 else \
            chr(int(e, 8) % 256) if e[0] in "01234567" else e

    def reaches(s):  # does a $( ), a ` ` or a ${ } that this stretch of a "..." opens go on behind it? (The stretch
        # as part() gets it: the word of a default, ${X:-\"d\"}, stands in the name's place by then, and is read as such.)
        # shortcut: ` and ${ are counted, not followed as closes() follows a $( (a ` or a ${ in quotes inside a $( )
        # counts as one that opens, a } left over in front of a ${ as its end), and an escaped \$( counts as a $(. All
        # but the } keep the form of 17 November where the other would do; a walk like closes() for each, where it matters
        i, bare = s.find("$("), re.sub(r"\\.", "", s, flags=re.S)
        while i >= 0:
            i = closes(s, i + 2)
            if i >= len(s):
                return True
            i = s.find("$(", i)
        return bare.count("`") % 2 or bare.count("${") > bare.count("}") or bare.rfind("${") > bare.rfind("}")

    def part(m):
        x, t = m.group(1), m.group()
        if x is None:  # a quoted string. In "..." an escaped quote ends nothing, and the rules, for which a backslash
            # is a folder separator, would end the string there: written as the shell's own splice of the fewest pieces,
            # 'a " b'. A text between two such quotes that "..." would expand, or that '...' cannot hold, stays in "..."
            # as it came: "$x"'" b'. (The form of 17 November 2026 spliced at every such quote, "a "'"'" b": a JSON body
            # of 1.4 KB was 800 pieces, of which joined() made 170,000 paths to look up on disk, 22 seconds on Windows.)
            # That form stays from the first "..." on in which a $( ), a ` ` or a ${ } reaches across such a quote
            # ("$(echo \"x\")") or past the text's end ("$(echo "x")"), to the end of the line: from there on the pairs
            # of this reading and the shell's may part ways, neither form is the shell's word, what the shell runs is
            # read from the line as it came, by spliced(), and the other form gave some of those lines another answer
            # than that day's.
            # shortcut: such a line keeps that form's cost too (400 escaped quotes in one text from that point on: the
            # timer's question); that takes finding where the substitution ends and keeping the old form up to there
            if t[0] == "'":
                return hold(t)
            if '\\"' not in t and not loose:
                if "$(" not in t and "`" not in t and "${" not in t:
                    return hold(t)
            segs = t[1:-1].split('\\"')
            if loose or any(map(reaches, segs)):
                loose.append(t)
                return hold('"%s"' % "\"'\"'\"".join(segs), t)
            out = run = ""
            for i, s in enumerate(segs if len(segs) > 1 else ()):
                run += '"' * (i > 0)
                if re.search(r"[\\$`']", s):
                    out, run = out + ("'%s'" % run if run else "") + '"%s"' % s, ""
                else:
                    run += s
            return hold((out + ("'%s'" % run if run else "")) or t, t)
        if not re.match(r"[\w./:@%+=~^-]", x):  # a character that stays quoted
            return hold("" if x == "\n" else shlex.quote(x))
        return x

    def written_out(m):
        names = braces(m.group())
        long.append(names is None)
        return " ".join(names or [m.group()])

    _ps_bt_re = re.compile(r"`(.)", re.S)
    _held_re = re.compile(r"\0(\d+)\0")

    def ps_part(m):  # a comment is a blank, 'text' stays, and an escaped quote, in "text" too, is taken out
        t = m.group()
        if t[0] in "<#":
            return " "
        if t[0] == "'" or "`" not in t:
            return t
        return _ps_bt_re.sub(lambda e: "" if e.group(1) in "\"'" else e.group(), t)

    def ps(parts, t):  # behind the last #> no <# is closed. Marked there, so that the search for its end, which ran
        # from each of them to the text's end and took a long line past the guard's time limit, is not made
        if "<#" not in t and "#" not in t and "`" not in t:
            return t
        cut = t.rfind("#>") + 1
        return parts.sub(ps_part, t[:cut] + t[cut:].replace("<#", "<\0#")).replace("\0", "")

    text, out = cmd.replace("\0", ""), []
    bodies = unquoted_bodies(text)
    for posix in dict.fromkeys((text, uncommented(text), uncommented(bodies), uncommented(unquoted_bodies(text, True)))):
        if "${" in posix:
            for _ in range(4):  # a default inside a default
                posix = PARAM_WORD.sub(r"\1", posix)
        if "$'" in posix:
            posix = ANSI_C.sub(lambda m: shlex.quote(C_ESCAPE.sub(c_char, m.group(1)).replace("\0", "")), posix)
        loose.clear()
        held_before = len(held)
        if '"' in posix or "'" in posix or "\\" in posix:
            posix = POSIX_PART.sub(part, posix.replace('$"', '"') if '$"' in posix else posix)
        t_variants = (_sub_brace_words(posix, written_out), wild(posix, lambda t: _sub_brace_words(t, written_out)))
        if len(held) > held_before or "\0" in posix:
            out += [_held_re.sub(lambda m, k=k: held[int(m.group(1))][k], t) for t in t_variants for k in (0, 1)]
        else:
            out += list(t_variants)
    # PowerShell and cmd: the line as it came, the line as PowerShell pairs its quotes, and that one without the
    # quotes of its here-documents that pair with nothing there and without its comments to the line end: once where
    # a POSIX shell starts one (no # inside a word), once from every # that PowerShell's own pairing leaves outside
    # a text, so that a quote in a comment misleads neither the pairing behind it nor the search for the comment
    for win in dict.fromkeys((text, ps(PS_PART, text), uncommented(ps(PS_PART, bodies)), ps(PS_LINE, bodies))):
        win = re.sub(r"`u\{([0-9a-fA-F]{1,6})\}", lambda m: chr(min(int(m.group(1), 16), 0x10FFFF)), win)
        # PowerShell's escape character right before a line's end, which no reading took off until 29 November
        # 2026, so that the two lines were two commands here and one to PowerShell (iex ` and on the next line
        # 'kill 1' passed unasked). Where a word could start, PowerShell joins the two lines as a blank does; right
        # behind a word's character, before a plain line feed, the line's end becomes a part of that word and the
        # next line's first word, quotes and all, goes on in it (bash -c echo` and 'kill 1' on the next line is one
        # text of two lines to bash); behind a parameter, and before a carriage return behind a word's character,
        # the line ends. So three more forms, each where it is another text: every such sign a blank; those that
        # stand apart blanks and the others as they came; those behind a word's character before a line feed the
        # line's end as a quoted part of the word, the others blanks (ps_joined()). A sign inside a quoted text
        # of the line is read the same way: '...' keeps it for the shell that gets the text (pwsh -c 'iex ` with
        # "kill 1"' on the next line), and in "..." PowerShell keeps the line's end, which is read as a join all
        # the same. Inside '...' the third form's pair of quotes ends that text, so that form reads such a line as
        # two (pwsh -c 'iex echo` with "kill 1"' on the next line): the text that the line hands on is read in the
        # three forms of its own, by check_bash with all its readings and by check_readonly(), see there.
        # A sign that another one escapes (two of them before a line's end: PowerShell ends the line there, 7.7 and
        # 5.1 asked) is read as one that joins all the same, and the third form is made behind a sign, a bracket
        # or a quote too, where PowerShell joins as a blank does: more forms than PowerShell reads, beside its own.
        # shortcut: a form reads every such sign of the text by one rule, and PowerShell each by its own place
        # (behind a closing quote or bracket it joins, behind a parameter it does not), so a text that mixes those
        # places may be read in none of the forms as PowerShell reads it; that takes PowerShell's own tokens
        for w in dict.fromkeys([win] + ps_joined(win)):
            out.append(WIN_ESCAPE.sub("", w).replace("\0", ""))
    # A text with a word that lex() cannot read to its end is split at its blanks alone there, so no rule saw a
    # text that it hands to a shell: each reading once more up to that word. A POSIX shell runs the lines in front
    # of the line that it cannot read (bash -c 'touch eval/metrics.py' and on the next line echo "it's passed
    # unasked until 29 November 2026); on that word's own line it runs nothing, and this form is asked about there
    # all the same
    out += [x for x in map(front, dict.fromkeys([text] + out)) if x.strip()]
    out += [named(t) for t in dict.fromkeys([text] + out)]
    # A carriage return is a blank to lex() and to the rules, and that to no shell (each measured on 29 November
    # 2026): the Bash tool's shell on Windows (Git Bash) and cmd drop every one of a text that they read, PowerShell
    # takes one that stands alone as a line's end, and the POSIX shells elsewhere keep it as a character of its
    # word. So a backslash before \r\n joined two lines there and none here (bash -c \ and 'kill 1' on the next
    # line passed unasked, in the public version too), and a word with one in it was two words here and one there.
    # The text once more without them, and once more with each lone one as a line feed, each with all the readings
    # above.
    # shortcut: such a reading takes every carriage return of the text by one rule, and one that an escape writes
    # ($'\r', `r) is read as its letter, as above; a text that one shell hands on to another with another rule is
    # read in none of them as it runs. That takes following each text to the shell that gets it
    for t in dict.fromkeys((text.replace("\r", ""), re.sub(r"\r(?!\n)", "\n", text))):
        if t != text:
            more, more_long = readings(t)
            out += [t] + more
            long.append(more_long)
    return [t for t in dict.fromkeys(out) if t != cmd], any(long)


def runs_notes(c: str, cmd: bool, code: bool) -> bool:
    """Does a text run a file of notes (.md, .mdx, .rst) as code? As a runner's script or standard input, piped into
    a runner, sourced, or spliced into a command line where code stands. cmd: c is a command line, where the file
    may be the command itself. code: c is program text (a file's new text, code handed to an interpreter, a
    here-document), where a call may execute or load the file it names on the same line, and a string may hold a
    command. There c is the text as it came: check_bash takes the quotes off a word where a command may start.
    shortcut: the text only, so a notes file that was copied, renamed or cut into another file first passes, as
    does one with a blank in its name, and one whose text is read on one line and executed on another; that takes
    a sandbox, which sees what runs"""
    c = re.sub(r"[/\\]\n", " ", c)  # a line that goes on (check_bash has turned its backslash into a slash)
    # a quoted word is the word ("notes.md", notes.m""d); quoted text with blanks is no command and no file name
    words = QUOTED.sub(lambda m: m.group()[1:-1] if re.fullmatch(r"[^\s;&|<>()`]*", m.group()[1:-1]) else " '' ", c)
    if not (NOTE_RX.search(c) or NOTE_RX.search(words) or re.search(r"[*?\[]", words)):
        return False
    if RUNS_NOTES.search(words) or SPLICES_NOTES.search(c) or (cmd and NOTES_CMD.search(c.split("<<")[0])) or any(
            NOTE_RX.search(words, max(words.rfind(s, 0, m.start()) for s in (";", "\n", "&&", "||")) + 1, m.start())
            for m in PIPED.finditer(words)):  # the pipe's own command, from where it starts
        return True
    return code and (
        any((EXECS.search(ln) and NOTE_LIT.search(ln)) or LOADS.search(ln) for ln in c.split("\n") if NOTE_RX.search(ln))
        or any(runs_notes(q.group()[1:-1], False, True) for q in QUOTED.finditer(c) if NOTE_RX.search(q.group())))


def decodes_into_line(c: str) -> bool:
    """A decoder (base64 -d ...) inside $( ), <( ) or backticks: its output becomes part of a command line, as the
    text a shell runs (sh -c "$(...)", eval) or as an argument (cat "$(...)")."""
    for d in DECODER.finditer(c):
        stack, ticks = [], 0
        for m in re.finditer(r"[$<]?\(|\)|`", c[:d.start()]):
            if m.group() == "`":
                ticks += 1
            elif m.group() == ")":
                stack[-1:] = []
            else:
                stack.append(len(m.group()) > 1)
        if ticks % 2 or any(stack):
            return True
    return False


def decoded(t: str):
    """The text PowerShell reads from the value of -EncodedCommand (base64 of UTF-16), or None if t is no such value."""
    try:
        s = base64.b64decode(t, validate=True).decode("utf-16-le")
    except ValueError:
        return None
    return s if s.strip() and all(ch.isprintable() or ch in "\r\n\t" for ch in s) else None


def out_words(lx):
    """The words that an output option names among the words of a line."""
    return [after for before, t, after in zip([""] + lx, lx, lx[1:]) if OUT_FLAG.match(t) and not NO_OUT.search(before)] \
        + [m.group(1) for m in map(OUT_JOINED.match, lx) if m]


def unpacks(seg):
    """The folders into which the words of one command may unpack an archive, [] where they unpack none: the word
    behind tar's -C or --directory (also -Craw, --directory=raw), behind unzip's -d (-draw) and behind PowerShell's
    -DestinationPath (also -DestinationPath:raw), and 7z's -o<folder>. Each program's own option only: unzip's -C
    and cpio's -d name no folder.
    Where the command names none in these forms, the folder that it runs in and each of its words, of which one may
    be the folder (Expand-Archive x.zip raw, tar -xzC raw). None stands for a folder that a variable, a command's
    output or a bracket names (tar -C "$DEST", -DestinationPath (Join-Path $x raw)), which may be any one."""
    if not EXTRACT.search(" ".join(seg)):
        return []

    def prog(rx):
        return any(re.fullmatch(rx + r"(?:\.exe)?", t.rsplit("/", 1)[-1], re.I) for t in seg)
    tar, zp = prog(r"(?:bsd|g)?tar"), prog("unzip")
    opt = r"-C|--directory|--cd" if tar else "-d" if zp else r"(?i:-dest\w*)"
    glued = r"--directory=|-C(?=.)" if tar else "-d(?=.)" if zp else "-o(?=.)" if prog("7z[arz]?") else r"(?i:-dest\w*:)"
    to = [b for a, b in zip(seg, seg[1:]) if re.fullmatch(opt, a)]
    to += [m.group(1) for m in (re.match(r"(?:" + glued + r")(.+)", t) for t in seg) if m]
    return [None if re.search(r"[$`(]", t) else t for t in to] or ["."] + [t for t in seg if t[:1] != "-"]


def py_unpacks(c: str):
    """The folders into which program text unpacks an archive: extractall's first argument or path=, and
    unpack_archive's second or extract_dir=, where that is one word in quotes, and "." (the folder that the program
    runs in) where the call names none. Another argument given by its name is no folder (format='zip',
    filter='data'). None stands for a folder that this does not read (a variable, a joined path, a call, or the
    function under another name), which may be any one, as in unpacks()."""
    out = []
    for m in PY_UNPACK.finditer(c):
        args = [a.strip() for a in (m.group(2) or "").split(",")]
        at = m.group(1) == "unpack_archive"  # its first argument is the archive
        named = [a for a in args if re.match(r"(?:path|extract_dir)\s*=", a)]
        dest = (named or [a for a in args if not re.match(r"\w+\s*=(?!=)", a)][at:at + 1] or [""])[0]
        lit = re.fullmatch(r"(?:\w+\s*=\s*)?[rRuU]?(['\"])([^'\"]+)\1", dest)
        out.append(lit.group(2) if lit else None if dest or m.group(2) is None else ".")
    return out


def saves(cmd: str, c: str):
    """The files that a line writes by its redirections and by tee, where each one names its file in plain letters.
    None where the line cannot be read so: a variable, a command's output, a backslash or a ~ stands in it (each
    can splice a name or a folder that this does not see), it holds a here-document (text, in which a quote pairs
    with nothing, so that the quoted words after it cannot be told), it goes to a folder that it does not name
    (cd -, popd, pushd +1 anywhere on the line; a cd or pushd with no folder or with options alone, cd -P, which
    goes home or to the folder before, where a command starts, so that an argument named sl is none), or it may go
    where CD does not follow it: what CD takes for the folder is an option that it does not know (zsh's cd -q data),
    or a cd with a word behind it stands where CD finds none (time -p cd .., and the same words as arguments). Also
    None where a target is missing or is a pattern, or a tee stands where no command starts. A tee's files are read
    to the end of its command, past the redirections that stand among them (tee >/dev/null f, tee <<< "{}" f); a
    descriptor's digit in front of one counts as a file of that name, which adds a name and hides none."""
    if re.search(r"[$`\\~]|(?<!<)<<(?!<)", cmd) or (MAY_CD.search(c) and (re.search(
            r"(?:^|[\s;&|({])(?:popd|Pop-Location|" + _CD_WORD + r"\s+[-+]\d*)(?=[\s;&|)}]|$)|" + _CD_AT
            + _CD_WORD + r"(?:[ \t]+-[^\s;&|)}<>:]*)*(?=[ \t]*(?:[;&|)}<>]|\d+[<>]|$))", c, re.I | re.M)
            or any(m.group(1)[:1] in "-+" for m in CD.finditer(c))
            or re.search(r"(?<![\w./-])" + _CD_WORD + r"[ \t]+[^\s;&|)}<>]", CD.sub(";", c), re.I))):
        return None
    quoted, out = [], []
    masked = QUOTED.sub(lambda q: quoted.append(q.group()[1:-1]) or "\0%d\0" % (len(quoted) - 1), c)
    for m in SAVES.finditer(masked):
        if m.group(3) is not None:
            return None
        ws, at = ([m.group(1)], len(masked)) if m.group(2) is None else (m.group(2).split(), m.end())
        while at < len(masked):  # a tee's words go on behind a redirection of its own, to the end of its command
            x = TEE_REST.match(masked, at)
            if not x:
                if masked[at] not in ";&|)\r\n":  # <(...) and >(...): what stands behind them is not read
                    return None
                break
            ws += [x.group(1)] * bool(x.group(1))  # in place: a copy for each word took a long line's square
            at = x.end()
        for w in ws if m.group(2) is None else [w for w in ws if w[:1] != "-"]:
            w = re.sub(r"\0(\d+)\0", lambda x: quoted[int(x.group(1))], w)
            if not re.fullmatch(r"[\w ./@%+,:=-]+", w):
                return None
            out.append(w)
    return out


def closes(s: str, i: int) -> int:
    """Where the $( ends whose text starts at s[i]: the index of its closing bracket as a POSIX shell finds it, past
    quoted text, an escaped character and the brackets in between. len(s) where nothing closes it."""
    depth = 1
    while i < len(s):
        ch = s[i]
        if ch == "\\":
            i += 1
        elif ch == "'":
            i = s.find("'", i + 1)
            if i < 0:
                break
        elif ch == '"':
            i += 1
            while i < len(s) and s[i] != '"':  # a $( in it has quotes of its own
                i = closes(s, i + 2) if s.startswith("$(", i) else i + (s[i] == "\\")
                i += 1
        else:
            depth += (ch == "(") - (ch == ")")
            if not depth:
                return i
        i += 1
    return len(s)


def spliced(text: str):
    """The commands whose output a text takes in: $(...) and `...`. A here-document that no runner reads is data
    (git commit -m "$(cat <<'EOF' ... EOF)"): of such a command there count the part in front of the document with
    the rest of that line (a pipe, a redirection), where the delimiter has no quotes the commands that the document
    takes in itself, and what follows the document's last line, which is a command again."""
    def commands(s):
        if not re.search(r"<<(?!<)", s) or HERE_RUN.search(s) or PIPED.search(QUOTED.sub(" '' ", s)):
            return [s] if s.strip() else []
        head, body = re.split(r"<<(?!<)", s, maxsplit=1)
        m = re.match(r"-?[ \t]*([/\\'\"]*)([\w.-]+)['\"]?([^\n]*)\n?(.*)$", body, re.S)
        if not m:  # no delimiter that this reads: all of it may be commands
            return [s]
        quoted, word, line, below = m.groups()
        doc = re.split(r"^[ \t]*" + re.escape(word) + r"[ \t]*$", below, maxsplit=1, flags=re.M)
        return [x for x in [head + " " + line] if x.strip()] + ([] if quoted else list(spliced(doc[0]))) \
            + commands("".join(doc[1:]))

    # What single quotes make plain text, as a shell pairs them: not those inside "..." or inside a $(...), whose
    # words the nested command needs as they are (echo "$(python -c "open('f', 'w')")")
    if "$(" not in text and "`" not in text:
        return
    lit, i, dq = [], 0, False
    while i < len(text):
        if text[i] == "\\":
            i += 1
        elif text.startswith("$(", i):
            i = closes(text, i + 2)
        elif text[i] == '"':
            dq = not dq
        elif text[i] == "'" and not dq:
            j = text.find("'", i + 1)
            if j < 0:  # an apostrophe: nothing is taken for plain text behind it
                break
            lit.append((i, j))
            i = j
        i += 1
    pos = 0
    for m in SPLICED.finditer(text):
        # inside a text that is read as a whole (the check of that text finds it), or inside plain text
        if m.start() < pos or any(a < m.start() < b for a, b in lit):
            continue
        s, pos = m.group(1), m.end()
        if s is None:
            pos = closes(text, m.end())
            if re.search(r"\bcase\s", text[m.end():pos]):  # a pattern of case ends with a bracket of its own
                pos = max(pos, text.rfind(")"))
            s = text[m.end():pos]
        yield from commands(s)


# where a command starts with a variable: $c, "$c", ${c}, also as zsh splits or changes it (${=c}, ${(z)c})
_VAR_AT = _GO + r"[\"']?\$\{?(?:\([^)]*\))?[=~^]*"


def run_vars(c: str) -> tuple:
    """The names of the variables that a line may run from where they stand: one where a command starts (_VAR_AT),
    and one that zsh reads with flags anywhere, of which (e) runs the text: echo ${(e)c}. The line is searched for
    all of them at once. Until 21 November 2026 every word that sets a variable had two searches of the line to itself,
    each with a pattern built for its name: 1,500 lines that each set one took ten seconds so, and a thousand of
    a=1; without a blank took the guard past its own limit of time, to a question that told of no rule.
    A place where a command starts can be read in more than one way (X= $c $d runs $c with an empty X, or $d with X
    set to $c), and a search shows one name for each place: so the line is searched again without the names that
    are found, until a search finds no new one. Four times at most, because a place can be made up that reads in
    as many ways as it has words (X0= $a0 X1= $a1 ...): with a search for each way, 1,600 of them would take ten
    seconds. Returns the names, and whether they are all of them: where they are not, the caller gives a name
    that is not among them a search of its own, as every name had before."""
    found, new, left = set(), True, 4
    while new and left:
        rest = r"(?!(?:%s)\b)" % "|".join(sorted(found)) if found else ""
        new = {m.group(1) for m in re.finditer(r"(?=" + _VAR_AT + rest + r"(\w+)\b)", c, re.M)}
        found |= new
        left -= 1
    return found | {m.group(1) for m in re.finditer(r"\$\{\([^)]*\)[=~^]*(\w+)\b", c)}, not new


def inner_code(c: str, shell=None, sure=None):
    """Text a command hands to a nested shell or an interpreter as one argument (bash -c '...', python -c "...",
    cmd /c "...", powershell -Command "...", eval "...", trap '...' EXIT), also where its flag stands in a group of
    letters or options come first (sh -ec '...', bash -c -- '...'), where it is attached to its flag
    (bash -c"...") or encoded (powershell -EncodedCommand <base64>), where PowerShell makes a script block of it
    ([scriptblock]::Create('...')) or program text hands it to a shell (os.system('...')), the text of a zsh glob
    qualifier e, and a
    command whose output the line takes in ($(...), `...`), unless single quotes make it plain text, and a text
    that the line keeps in a variable and may run from there (c='rm x'; $c  and  $c = 'del x'; iex $c). The caller
    checks it like a command of its own. Not read: a qualifier e whose text is one bare word or a variable, and
    (+name), which run what the line does not show, as a script does.
    shell, a list, takes those of the texts that a shell reads as a line: a command whose output the line takes in,
    and the text behind the flag of a program that is a shell (bash -c, cmd /c, powershell -Command, eval, trap,
    iex). Not a program's text in another language (python -c), where a quoted word at a statement's start is no
    command, and not what reaches a shell from a variable, from standard input or by zsh's qualifier.
    sure, a list, takes those of shell's texts whose shell the line names for certain (see SURE_WORD), with the
    text's own word on that word's line: lex() shows no line's end, so a shell's word counts for a flag of a later
    line too (bash run.sh  and on the next line  grep -c "x" log.txt), and the words behind a flag run on into the
    next line (bash -e -c 'ls sub'  and on the next line  grep "x" log.txt). Where own_signs() cannot tell the
    lines apart, every text counts as on the word's line, and an eval, trap or iex where a command starts
    anywhere in the text counts for each word of that name."""
    out = [m.group(3) if m.group(2) else re.sub(r"\\(.)", r"\1", m.group(4)).rstrip(m.group(1) + "]}>")
           for m in ZSH_E.finditer(c)]
    shell, taken = [] if shell is None else shell, list(spliced(c))
    shell += taken
    out += taken
    if sure is not None:
        sure += taken
    toks, run = lex(c), SHELLS.search(c)
    # a text that the line keeps in a variable (c='rm x'; $c = 'del x') counts where the line may run it: the
    # variable stands where a command starts, also as zsh splits it (${=c}), or zsh reads it with flags (run_vars()
    # finds both, for all the line's variables at once; where it stopped before it had them all, a name that it
    # has not found is searched for by itself), or the text has more than one word and the line has a runner
    # (eval "$c", iex $c, $c | sh). A variable set from another one has its text: d=$c
    kept, may_run, whole = {}, None, True
    if "=" in c:
        for i, t in enumerate(toks):
            if "=" not in t:
                continue
            m = re.match(r"\$?(\w+)=(.+)", t, re.S)
            name, text = m.groups() if m else ("", "")
            if t == "=" and 0 < i < len(toks) - 1 and re.search(r"\$\w+$", toks[i - 1]):  # PowerShell's: $c = '...'
                name, text = toks[i - 1].rpartition("$")[2], toks[i + 1]
            if not name:
                continue
            text = kept[name] = re.sub(r"\$\{?(\w+)\}?", lambda v: kept.get(v.group(1), v.group()), text)
            if text and may_run is None:
                may_run, whole = run_vars(c)
            if text and (name in may_run or (not whole and re.search(_VAR_AT + name + r"\b", c, re.M))
                         or (run and re.search(r"\s", text))):
                out.append(text)
    # PowerShell makes code of a text: [scriptblock]::Create('...'), with its namespace too, and so do the engine's
    # own calls. Program text hands a command to a shell: os.system('...'), subprocess.run(['rm', 'x'])
    out += [t for m in re.finditer(r"(?:scriptblock\]\s*::\s*create|\.(?:InvokeScript|NewScriptBlock|AddScript))\s*\(\s*(.+)",
                                   c, re.I | re.S) for t in lex(m.group(1))[:1]]
    for m in PY_CALL.finditer(c):  # the literals are Python's: a backslash escapes a quote and itself, \n ends a line
        lits = [q.group()[1:-1] for q in re.finditer(_PY_LIT, m.group(1), re.S)]
        read = " ".join(re.sub(r"\\(.)", lambda e: {"n": "\n", "t": "\t"}.get(e.group(1), e.group(1)), x, flags=re.S)
                        for x in lits)
        out += [x for x in dict.fromkeys([read, " ".join(lits)]) if x]  # and as they stand, which a raw string means
    if not run:
        return out
    # the program whose flag a text stands behind, up to the sign that ends its command
    prog, at, signs, own = "", 0, False, None
    for i, t in enumerate(toks):
        p = FLAG_PROG.search(t[-24:])
        prog, at = ("", i) if re.fullmatch(r"[;&|()]+", t) else (p.group(), i) if p else (prog, at)
        after = "".join(toks[i + 1:i + 2])
        m = ATTACHED.match(t)
        new = [(i, m.group(1))] if m else []  # each text with the place in toks of the word it was taken from
        flag = re.split(r"[{(]", t)[-1]  # PowerShell's block may hold the runner: &{iex '...'}, try{iex '...'}catch{}
        if CODE_FLAG.match(flag):
            # The text is the flag's next word. A shell takes the first word that is no option (sh -c -- '...',
            # trap -- '...' EXIT), before which an option's value may stand (bash -c -o pipefail '...'), and eval
            # runs all its words as one line, unless eval is the folder that an option names (env -C eval ls)
            texts = [(i + 1, after if flag == t else re.sub(r"[})][^\s'\"]*$", "", after))]
            if flag.lower() == "eval" and not re.fullmatch(r"-C|--(?:chdir|directory|cwd)", "".join(toks[max(i - 1, 0):i])):
                # a sign that the line quotes or escapes is one of eval's words (eval : \; 'rm x'), and lex shows
                # no difference: eval_words() tells them apart
                signs = own_signs(c, toks, sure is not None) if signs is False else signs
                texts = [(i, " ".join(w)) for w in eval_words(toks, signs, i)]
            elif after[:1] in ("-", "+"):
                # the words up to the sign that ends the command, as far as the third that is no option. Read for
                # every flag and up to that sign, they ran to the text's end on lines that no sign ends: 3,000
                # lines of bash -c "..." took the main session 11.7 seconds. The options between those words are
                # walked over and not counted, so the walk has no bound of its own: a command of thousands of
                # options (bash -e -e -e ...) is walked from each of them, and the time grows with the square of
                # their number (a reader's finding of 29 November 2026, and so before this rule; a made-up line)
                j = i + 2
                while j < len(toks) and len(texts) < 4 and not re.fullmatch(r"[;&|<>()]+", toks[j]):
                    texts += [(j, toks[j])] if toks[j][:1] not in ("-", "+", "") else []
                    j += 1
            new += [x for x in texts if x[1]]
        new += [(i + 1, decoded(after))] if ENCODED.match(t) and decoded(after) else []
        out += [x for _, x in new]
        if new and SHELL_PROG.match(prog):
            shell += [x for _, x in new]
            by_own = sure is not None and re.fullmatch("(?i)eval|trap|iex|invoke-expression", prog)
            if sure is not None and (by_own or _is_sure_shell_word(toks[at])):
                # For certain: the shell's whole word, or an eval, trap or iex where a command starts, which the
                # second reading marks word by word, and of the texts those whose word stands on that word's
                # line. Until 29 November 2026 one search of the whole text decided for every such word in it
                # (trap '...' INT  and on the next line  grep -n -e eval -e "kill" train.log), and a text counted
                # where its flag stood on the word's line, wherever the text itself stood (bash -e -c 'python
                # train.py'  and on the next line  grep "kill" log.txt:  kill is the third word that is no option)
                signs = own_signs(c, toks, True) if signs is False else signs
                if signs is None:
                    # no second reading: one search of the text for all its evals (with a search for each, 3,000
                    # lines that name eval as an argument, python train.py --mode eval ..., took a read-only
                    # agent's rules past the guard's limit), and every text counts as on the word's line
                    own = bool(SURE_OWN.search(c)) if by_own and own is None else own
                    sure += [x for _, x in new] if own or not by_own else []
                elif signs[4][at] or not by_own:
                    sure += [x for j, x in new if signs[3][j] == signs[3][at]]
    # a runner without a script takes its code from standard input (echo "..." | sh, bash <<< "..."): there every
    # argument of the line that is more than a plain word or path may be that code
    bare = QUOTED.sub(" '' ", c)
    if PIPED.search(bare) or (HERE_RUN.search(bare) and any(m.group(1) for m in HERE_RUN_EACH.finditer(bare))):
        out += [t for t in toks if re.search(r"\w", t) and re.search(r"[^\w./:@%+,-]", t)]
    return out


_BSLASH_RE = re.compile(r"\\+")
_WS_RE = re.compile(r"\s")


def joined(c: str, depth=0, blank=True):
    """Paths that a text puts together from string literals, as far as that shows without running it:
    Path('data') / 'test' / 'x.csv', os.path.join('data', 'test', 'x.csv'), 'data/' + 'test/x.csv', and Python's
    literals side by side ('data/te' 'st/x.csv'). A comma joins only inside a call that joins paths. blank=False:
    c is the line of a shell, where two literals with blanks between them are two arguments, so only literals
    that touch are one. c is the text as it came, with its backslashes. depth below 2: a literal that holds code
    (python -c "open('a' + 'b')", bash -c 'python -c "..."') is read as well.
    shortcut: literals only, so a path with a variable in it passes; that takes running the code in a sandbox"""
    if "'" not in c and '"' not in c:
        return []
    lits, out = list(QUOTED.finditer(c)), []
    n_lits = len(lits)
    if n_lits == 0:
        return []
    # Partition literals into maximal contiguous join-chains so pathological 24,000-literal
    # quote-spam commands run in linear O(N) time instead of O(N * 150) quadratic blowup.
    idx = 0
    while idx < n_lits:
        # Find maximal chain [idx .. end] connected by valid join gaps
        end = idx
        comma = bool(JOINER.search(c[max(0, lits[idx].start() - 100):lits[idx].start()]))
        gaps = []
        while end < n_lits - 1:
            a, b = lits[end], lits[end + 1]
            g = GAP.fullmatch(c[a.end():b.start()])
            if not g or (g.group(1) == "," and not comma) or (g.group() and not g.group(1) and not blank):
                break
            gaps.append(g.group(1))
            end += 1
        chain_len = end - idx + 1
        # Check nested quotes (bounded on giant chains to stay O(N))
        if depth < 2:
            nested_checked = 0
            for k in range(idx, end + 1):
                raw_k = lits[k].group()
                inner_k = raw_k[1:-1]
                if ("'" in inner_k or '"' in inner_k):
                    nested_checked += 1
                    if nested_checked > 64:
                        break
                    out += joined(inner_k if raw_k[0] == "'" else re.sub(r"\\([\\'\"])", r"\1", inner_k), depth + 1)
        if chain_len <= 48:
            # Exact original behavior for all normal commands
            for i in range(idx, end + 1):
                path = lits[i].group()[1:-1]
                for j in range(i, end):
                    op = gaps[j - idx]
                    nxt = lits[j + 1].group()[1:-1]
                    path = path + nxt if op in ("+", None) else path.rstrip("/\\") + "/" + nxt.lstrip("/\\")
                    if len(path) >= 300:
                        break
                    if nxt:
                        out.append(path)
        else:
            # Giant pathological chain: sample head/tail + path-separator starts cleanly in O(N)
            starts = list(range(idx, idx + 24)) + list(range(end - 23, end + 1))
            sep_starts = []
            for k in range(idx + 24, end - 23):
                inner_k = lits[k].group()[1:-1]
                if "/" in inner_k or "\\" in inner_k or "." in inner_k:
                    sep_starts.append(k)
                    if len(sep_starts) >= 64:
                        break
            for i in dict.fromkeys(starts + sep_starts):
                path = lits[i].group()[1:-1]
                limit = min(end, i + 32)
                for j in range(i, limit):
                    op = gaps[j - idx]
                    nxt = lits[j + 1].group()[1:-1]
                    path = path + nxt if op in ("+", None) else path.rstrip("/\\") + "/" + nxt.lstrip("/\\")
                    if len(path) >= 300:
                        break
                    if nxt:
                        out.append(path)
        idx = end + 1
    out = dict.fromkeys(_BSLASH_RE.sub("/", p) if "\\" in p else p for p in out)
    return [p for p in out if p and not _WS_RE.search(p)]


def strings(obj, skip=(), out=None):
    """Every string among a call's arguments, however long, however many and however deep, except under the keys
    `skip`. Values nested too deeply to walk end it with a RecursionError, which main() turns into a refusal."""
    out = [] if out is None else out
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k not in skip:
                strings(v, skip, out)
    elif isinstance(obj, list):
        for v in obj:
            strings(v, skip, out)
    return out


def shell_tokens(c: str):
    """Path-like arguments of a shell command (best effort): values of --opt=value and VAR=value included."""
    toks = lex(c)
    out = []
    for t in toks:
        if not t or t[0] in ";&|<>()":
            continue
        if "=" in t and not t.startswith(("/", ".", "~")):
            t = t.split("=", 1)[1]
        if t and not t.startswith("-") and len(t) < 4096:
            out.append(t)
            # PowerShell closes a block without a blank, which leaves the bracket on the path: &{del eval\m*.py}
            out += [t.rstrip("}")] if t.endswith("}") and t.count("}") > t.count("{") and t.strip("}") else []
    return out


def winpath(p) -> str:
    """Forward slashes (Unicode NFC normalized); '/c:/Users/x' (the form Cursor reports on Windows) becomes
    'c:/Users/x', and so do the long-path and own-machine spellings of a drive ('//?/c:/', '//./c:/', '//localhost/c$/')."""
    s = _nfc(str(p)).replace("\\", "/")
    s = re.sub(r"^//[?.]/(UNC/)?", lambda m: "//" if m.group(1) else "", s, flags=re.I)
    s = re.sub(r"^//(?:localhost|127\.0\.0\.1)/([a-z])\$/", r"\1:/", s, flags=re.I)
    return s[1:] if re.match(r"^/[A-Za-z]:/", s) else s


def find_root(payload) -> Path:
    """Project root: the agent's project variable, else the nearest directory above the session's working
    directory that holds .claude/nn-training.json (Codex runs hooks from wherever the session started)."""
    for k in ("CLAUDE_PROJECT_DIR", "CURSOR_PROJECT_DIR"):
        if os.environ.get(k):
            return Path(os.environ[k]).resolve()
    roots = payload.get("workspace_roots") or payload.get("workspacePaths")
    start = roots[0] if isinstance(roots, list) and roots and isinstance(roots[0], str) else payload.get("cwd")
    p = Path(winpath(start or os.getcwd())).resolve()
    for d in (p, *p.parents):
        if (d / ".claude" / "nn-training.json").is_file():
            return d
    return p


def git_top(root: Path):
    """The folder that holds .git: the project itself, or a folder above it when the project is a subfolder."""
    return next((d for d in (root, *root.parents) if (d / ".git").exists()), None)


def checkouts(root: Path):
    """This project's folder in the other working trees of its repository (the main checkout and the registered
    worktrees), read from git's own files: sealed, frozen and harness files are the same files in every one."""
    top = git_top(root)
    if top is None:
        return []
    out, dot, off = [], top / ".git", root.relative_to(top)
    try:
        if dot.is_file():  # a worktree's pointer: "gitdir: <main>/.git/worktrees/<name>"
            gd = top / winpath(dot.read_text(encoding="utf-8").split(":", 1)[1].strip())
            common = (gd / (gd / "commondir").read_text(encoding="utf-8").strip()).resolve()
        else:
            common = dot.resolve()
        entries = list(common.glob("worktrees/*/gitdir"))
    except (OSError, IndexError, ValueError):
        return []
    if common.name == ".git":
        out.append(common.parent / off)
    for f in entries:
        try:  # a damaged entry loses that one worktree, not the others
            out.append((f.parent / winpath(f.read_text(encoding="utf-8").strip())).resolve().parent / off)
        except (OSError, ValueError):
            pass
    return [p for p in out if p != root]


def path_strings(obj, out=None):
    """Short single-line string arguments of a call whose keys this guard does not know: all of them, at any depth
    (a tool that reads many files takes a list of any length)."""
    out = [] if out is None else out
    if isinstance(obj, str):
        if 0 < len(obj) <= 1024 and "\n" not in obj:
            out.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k not in CONTENT_KEYS:
                path_strings(v, out)
    elif isinstance(obj, list):
        for v in obj:
            path_strings(v, out)
    return out


def command_text(v) -> str:
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        v = " ".join(v)
    if not isinstance(v, str) or not v.strip():
        raise Unreadable("a shell call without a command")
    return v


def patch_calls(text: str):
    """File headers of a Codex apply_patch body, each checked as a write (and a delete as an rm) of the lines that
    the patch adds below it."""
    calls, heads = [], list(PATCH_FILE.finditer(text))
    for m, nxt in zip(heads, heads[1:] + [None]):
        p = m.group(2) or m.group(3)
        body = text[m.end():nxt.start() if nxt else len(text)]
        calls.append(("Write", {"file_path": p, "text": "\n".join(x[1:] for x in body.splitlines() if x[:1] == "+")}))
        if m.group(1) == "Delete":
            calls.append(("Bash", {"command": "rm " + shlex.quote(p)}))
    return calls


def calls_from(payload):
    """One hook payload of Claude Code, Codex, Cursor, Antigravity (agy), or Gemini CLI -> [(tool, tool_input)].
    Raises Unreadable for a shape it does not know."""
    event = str(payload.get("hook_event_name") or payload.get("hookEventName") or "")
    tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else None
    name = payload.get("tool_name") or (tc.get("name") if tc else None)
    if not name:  # Cursor's shell and file-read events carry no tool name
        if event == "beforeShellExecution":
            return [("Bash", {"command": command_text(payload.get("command"))})]
        if event == "beforeReadFile":
            p = payload.get("file_path")
            if not isinstance(p, str) or not p:
                raise Unreadable("beforeReadFile without file_path")
            return [("Read", {"file_path": x}) for x in [p] + path_strings(payload.get("attachments"))]
        raise Unreadable("no tool_name" + (f" in event {event[:40]}" if event else ""))
    if not isinstance(name, str):
        raise Unreadable("tool_name is not a string")
    tool = TOOL_NAMES.get(name.lower(), name)
    ti = payload.get("tool_input") if "tool_input" in payload else (tc.get("args") if tc else None)
    if isinstance(ti, str):  # some hook events carry the arguments as JSON text
        try:
            ti = json.loads(ti)
        except ValueError:
            ti = ti if tool == "apply_patch" else None
    if tool == "apply_patch":
        text = ti if isinstance(ti, str) else next(
            (ti[k] for k in ("command", "input", "patch") if isinstance(ti, dict) and isinstance(ti.get(k), str)), "")
        calls = patch_calls(text)
        if not calls:
            raise Unreadable("apply_patch without file headers")
        return calls
    if ti is None and tool not in TOOL_NAMES.values():
        ti = {}
    if not isinstance(ti, dict):
        raise Unreadable(f"tool_input of {name[:40]} is not an object")
    if tool == "Bash":
        raw_cmd = (
            ti.get("command")
            if ti.get("command") is not None
            else (ti.get("CommandLine") or ti.get("commandLine") or ti.get("cmd"))
        )
        cmd = command_text(raw_cmd)
        b_ti = {"command": cmd}
        if ti.get("dangerouslyDisableSandbox") is True:
            b_ti["dangerouslyDisableSandbox"] = True
        return [("Bash", b_ti)] + (patch_calls(cmd) if "*** Begin Patch" in cmd else [])
    if tool in ("Grep", "Glob"):
        norm_ti = dict(ti)
        if "path" not in norm_ti:
            for k in ("SearchPath", "SearchDirectory", "DirectoryPath", "file_path", "Path"):
                if isinstance(ti.get(k), str) and ti[k]:
                    norm_ti["path"] = ti[k]
                    break
        if tool == "Glob" and "pattern" not in norm_ti and isinstance(ti.get("Pattern"), str):
            norm_ti["pattern"] = ti["Pattern"]
        if tool == "Grep" and "pattern" not in norm_ti and isinstance(ti.get("Query"), str):
            norm_ti["pattern"] = ti["Query"]
        return [(tool, norm_ti)]
    if tool in TOOL_NAMES.values():  # the file tools: one path under a known key, else any short string argument
        paths = [ti[k] for k in PATH_KEYS if isinstance(ti.get(k), str) and ti[k]][:1] or path_strings(ti)
        if not paths:
            raise Unreadable(f"a {name[:40]} call without a file path")
        if tool == "Delete":
            return [c for p in paths for c in (("Write", {"file_path": p}), ("Bash", {"command": "rm " + shlex.quote(p)}))]
        # Normalize Antigravity edit_file(Edits=[...]) & multi_replace_file_content(ReplacementChunks=[...])
        norm_raw = dict(ti)
        if tool == "Edit" and isinstance(ti.get("Edits"), list) and ti["Edits"]:
            tool = "MultiEdit"
            norm_raw["edits"] = [
                {
                    "old_string": item.get("Target", item.get("old_string")),
                    "new_string": item.get("Replacement", item.get("new_string")),
                }
                for item in ti["Edits"]
                if isinstance(item, dict)
            ]
        elif tool == "MultiEdit" and isinstance(ti.get("ReplacementChunks"), list) and "edits" not in norm_raw:
            norm_raw["edits"] = [
                {
                    "old_string": item.get("TargetContent", item.get("old_string")),
                    "new_string": item.get("ReplacementContent", item.get("new_string")),
                }
                for item in ti["ReplacementChunks"]
                if isinstance(item, dict)
            ]
        elif tool == "Edit":
            if "old_string" not in norm_raw:
                for ok in ("Target", "TargetContent", "old_str"):
                    if ok in ti:
                        norm_raw["old_string"] = ti[ok]
                        break
            if "new_string" not in norm_raw:
                for nk in ("Replacement", "ReplacementContent", "new_str"):
                    if nk in ti:
                        norm_raw["new_string"] = ti[nk]
                        break
        elif tool == "Write" and "content" not in norm_raw:
            for ck in ("Content", "CodeContent", "contents", "text"):
                if isinstance(ti.get(ck), str):
                    norm_raw["content"] = ti[ck]
                    break
        calls = [(tool, {"file_path": p}) for p in paths]
        if ti.get("dangerouslyDisableSandbox") is True and calls:
            calls[0][1]["dangerouslyDisableSandbox"] = True
        if tool in EDIT_TOOLS:  # what the call would put into the file: every string but the path and the text it replaces
            calls[0][1]["text"] = "\n".join(strings(ti, PATH_KEYS + OLD_KEYS))
            calls[0][1]["_raw_input"] = norm_raw
        return calls
    # any other tool (MCP tools, Task, ...): its arguments are checked as paths it might read, and a command as shell
    calls = [("Other", {"file_path": p}) for p in path_strings(ti)]
    if ti.get("dangerouslyDisableSandbox") is True:
        if calls:
            calls[0][1]["dangerouslyDisableSandbox"] = True
        else:
            calls.append(("Other", {"dangerouslyDisableSandbox": True}))
    if isinstance(ti.get("command"), str) and ti["command"].strip():
        calls.append(("Bash", {"command": ti["command"]}))
    # an MCP tool reads files by itself, so a sealed path inside a longer argument (a query, a script) counts too.
    # Not for the agent's own tools: a task for a subagent may name the sealed folder, and its calls come here as well
    if re.match(r"mcp(?:__|:)", name, re.I) or payload.get("mcp_server_name") or event == "beforeMCPExecution":
        calls.append(("Other", {"text": "\n".join(strings(ti))}))
        # and a folder that it is handed it may list or read whole: an argument under a key that names a place, or
        # one written as a path. Not any word: a query for "data" names no folder
        places = [p for k, v in ti.items() if PLACE_KEY.search(str(k)) for p in path_strings(v)]
        places += [p for p in path_strings(ti) if re.search(r"[/\\]", p)]
        calls += [("Other", {"folder": p}) for p in dict.fromkeys(places)]
    return calls


class Ctx:
    posix = False  # the call surely runs in a POSIX shell: main() knows that of Claude Code's Bash tool alone

    def __init__(self, payload, root=None):
        self.payload = payload
        self.root = root or find_root(payload)
        ti = payload.get("tool_input")
        wd = ti.get("working_directory") if isinstance(ti, dict) else None  # Cursor's Shell tool
        self.cwd = Path(winpath(wd or payload.get("cwd") or self.root))
        self.expctl, self.cfg = load(self.root)
        self.runs_dir = (self.cfg.get("runs_dir") or "runs").strip("/")
        self._active = None
        # a session inside <checkout>/.claude/worktrees/<name>: the checkout's own files are protected alike
        up = self.root.parents
        self.outer = up[2] if len(up) > 2 and (up[0].name, up[1].name) == ("worktrees", ".claude") else None
        # so are the files of every other checkout of the repository: this one first, then the deepest
        others = sorted({p for p in [self.outer, *checkouts(self.root)] if p}, key=lambda p: -len(p.parts))
        self.bases = [self.root] + others
        nested = [re.escape(p.relative_to(self.root).as_posix()) for p in others if under(p, self.root)]
        self._snap_prefix = re.compile(r"^(?:" + "|".join(
            [re.escape(self.runs_dir) + r"/[^/]+/src", r"\.claude/worktrees/[^/]+"] + nested) + ")/")
        for other in others:  # a worktree's config may differ: the strictest rules of any checkout hold in all
            try:
                with open(other / ".claude" / "nn-training.json", encoding="utf-8") as f:
                    theirs = json.load(f)
            except (OSError, ValueError):
                continue
            for k in ("sealed_paths", "sealed_tokens", "frozen_paths", "region_locked_paths",
                      "harness_paths", "final_eval_commands"):
                if isinstance(theirs, dict) and isinstance(theirs.get(k), list):
                    mine = list(self.cfg.get(k) or [])
                    self.cfg[k] = mine + [x for x in theirs[k] if isinstance(x, str) and x not in mine]
        self._links, self.searched, self.t0, self._real = None, {}, time.monotonic(), {}
        self.cut, self._globs = None, {}  # the wildcard whose matches expand() could not read to the end; its answers

    def _abs(self, p):
        # Looked up on disk once per run of the hook and working folder. Every reading of a line names the same words
        # again: a here-document that holds a script of 1,500 lines took 23 s on Windows (the timer's answer), now 8 s
        key = (str(self.cwd), str(p))
        if key not in self._real:
            pp = Path(_safe_expanduser(winpath(p)))  # not Path.expanduser(): it raises for a user it does not know
            if not pp.is_absolute():
                pp = self.cwd / pp
            try:
                self._real[key] = pp.resolve(strict=False)
            except ValueError:
                # Windows takes no path of more than 32,767 characters, which the program behind -e can be. It ended
                # the whole check as an internal error, a question for a harmless line; such a word names nothing
                # on disk, now and at the next lookup
                self._real[key] = pp
            except (OSError, RuntimeError):
                return pp  # not kept: a lookup that failed is made again at the next one, as before
        return self._real[key]

    def links(self):
        """(real place, repository name) of each protected folder or file that is, or lies behind, a link (data ->
        a folder on another drive): a file at the real place is the protected file, however it was reached."""
        if self._links is None:
            self._links = []
            for base in self.bases:
                for pat in self.protected():
                    name = re.split(r"[*?\[]", norm_pattern(pat))[0].rstrip("/")
                    while name and not (base / name).exists():
                        name = name.rpartition("/")[0]
                    real = self._abs(base / name) if name else None
                    if real and real != base / name:
                        self._links.append((real, name))
            self._links.sort(key=lambda x: -len(x[0].parts))
        return self._links

    def rel(self, p):
        if not p:
            return None
        pp = self._abs(p)
        for real, name in self.links():
            if under(pp, real):
                return (Path(name) / pp.relative_to(real)).as_posix()
        clean_p, evaded = _strip_win_path_evasion(winpath(p))
        if evaded and clean_p:
            cp = self._abs(clean_p)
            for real, name in self.links():
                if under(cp, real):
                    return (Path(name) / cp.relative_to(real)).as_posix()
        raw = Path(_safe_expanduser(winpath(p)))
        # last: a path that some other link takes out of the project keeps the name it was given inside the project
        for q in (pp, Path(os.path.normpath(raw if raw.is_absolute() else self.cwd / raw))):
            for base in self.bases:
                try:
                    return q.relative_to(base).as_posix()
                except ValueError:
                    pass
        return pp.as_posix()

    def outside(self, p):
        try:
            self._abs(p).relative_to(self.root)
            return False
        except ValueError:
            return True

    def linked(self, p):
        """Is p data that the loop linked into this worktree (loop.link_paths)? Its runs read it, so its session may."""
        loop = self.cfg.get("loop") if isinstance(self.cfg.get("loop"), dict) else {}
        pp = self._abs(p)
        return bool(self.outer) and any(under(pp, self._abs(self.outer / lp)) for lp in loop.get("link_paths") or [])

    def canon(self, rel):
        """Map copies of the tree (run snapshots, Claude Code worktrees) back to repository paths."""
        return self._snap_prefix.sub("", rel) if rel else rel

    def resolve_token(self, t):
        t = winpath(t)
        if not any(ch in t for ch in "*?["):
            return self.canon(self.rel(t))
        lead = re.split(r"[*?\[]", t, maxsplit=1)[0]
        head = lead.rsplit("/", 1)[0] if "/" in lead else ""
        tail = t[len(head) + 1:] if head else t
        base = self.rel(head) if head else self.rel(".")
        if base in (None, "", "."):
            return self.canon(tail)
        return self.canon(base.rstrip("/") + "/" + tail)

    def protected(self):
        return [*(self.cfg.get("sealed_paths") or []), *self.frozen(), *self.region_locked(),
                *(self.cfg.get("harness_paths") or [])]

    def region_locked(self):
        return list(self.cfg.get("region_locked_paths") or [])

    def expand(self, t):
        """Paths a wildcard word names on disk now, as repository paths: the first GLOB of them, and of those behind
        them each one that a rule of this guard keeps (sealed, frozen, harness, a run's, git's own), so that no
        number of other files hides it. Behind the first GLOB a file costs no look of its own, only its folder does,
        so a wildcard over a large data folder stays quick. Where WALK_S seconds do not reach the last match,
        self.cut is the word: the rest is unread, and main() asks."""
        key = (self.cwd, t)
        if key in self._globs:  # a line is read several times over, and from each folder it changes to
            return self._globs[key]
        out, seen, n = self._globs.setdefault(key, []), {}, 0
        pats = self.protected()
        leads = [re.split(r"[*?\[]", norm_pattern(p).lower() if NOCASE else norm_pattern(p))[0] for p in pats]

        def near(folder):  # may a kept file lie in it or below? None matches a pattern without starting as it does
            low = folder.lower() if NOCASE else folder
            return any(low.startswith(x) or x.startswith(low) for x in leads)
        try:
            for n, f in enumerate(glob.iglob(str(self._abs(t)))):
                if n < GLOB:
                    out.append(self.canon(self.rel(f)))
                    continue
                if time.monotonic() >= self.t0 + WALK_S:  # >=: this clock moves in steps of 15 ms on Windows
                    self.cut = t
                    break
                d, name = os.path.split(f.rstrip("/\\"))
                if d not in seen:  # folder -> its repository path, its folders and links, can a rule keep a file in it
                    with os.scandir(d) as es:
                        links = {os.path.normcase(e.name) for e in es if e.is_symlink() or e.is_dir()}
                    at = self.rel(d)
                    at = self.canon("" if at in ("", ".") else at.rstrip("/") + "/")
                    seen[d] = at, links, at.startswith(self.runs_dir + "/") or "/.git/" in "/" + at or near(at)
                at, links, kept = seen[d]
                if os.path.normcase(name) in links:  # may lead elsewhere: looked up in full, like the first ones
                    rel = self.canon(self.rel(f))
                    above = near(rel.rstrip("/") + "/")  # a folder that holds kept files: a recursive command enters it
                elif kept:
                    rel, above = at + name, False
                else:
                    continue
                if above or matches(rel, pats) or re.search(r"(?:^|/)\.git(?:/|$)", rel, _CASE) or \
                        (rel + "/").startswith(self.runs_dir + "/"):
                    out.append(rel)
        except (OSError, ValueError, re.error):
            if n >= GLOB:  # a folder that cannot be listed: what lies behind it is unread
                self.cut = t
        return out

    def frozen(self):
        """frozen_paths plus what the loop checksums or links into its worktrees: none of it is the agent's to edit."""
        loop = self.cfg.get("loop") if isinstance(self.cfg.get("loop"), dict) else {}
        return [p for k in (self.cfg.get("frozen_paths"), loop.get("protected_data"), loop.get("link_paths"))
                for p in (k or [])]

    def active(self):
        if self._active is None:
            self._active = []
            _trusted_nnharness_base()
            try:
                from nnharness._common import scan_active_runs_fast
                self._active = scan_active_runs_fast(self.root, self.cfg)
            except Exception:  # noqa: BLE001
                self._active = []
        return self._active

    def external_jobs(self):
        return [j for j in (self.cfg.get("external_jobs") or []) if j]

    def live_desc(self):
        parts = [f"{r['run_id']} (pid {r.get('pid')}, {r['state']})" for r in self.active()[:5]]
        parts += [json.dumps(j)[:80] for j in self.external_jobs()[:3]]
        return ", ".join(parts) or "none recorded"


def names_sealed(ctx: Ctx, text: str, dirs):
    """(the words, what they are) for the first thing in a text that names sealed data: an unsealing token, or a
    sealed path, written out or joined from literals, or a wildcard over the sealed folder's parent, as seen from
    one of the folders `dirs`. None if nothing does. The whole text is read; where it has more path-like words than
    WALK_S seconds allow to look up, the answer is (None, why): the rest is unchecked, and the caller asks."""
    sealed = ctx.cfg.get("sealed_paths")
    came, text = text, _nfc(re.sub(r"\\+", "/", text))
    for tok in ctx.cfg.get("sealed_tokens") or []:
        if tok and tok in text:
            return tok, "the test-unsealing token"
    for pat, rx in fragments(sealed):
        m = rx.search(text)
        if m:
            return m.group(), f"sealed path pattern '{pat}'"
    pat = sweeps_sealed(text, ctx.root, sealed, False)  # glob('data/*/x.csv'), whatever lies on disk today
    if pat:
        return pat, "a wildcard over the folder that holds this sealed path pattern"
    words = dict.fromkeys(WORDS.findall(text) + [q.group()[1:-1] for q in QUOTED.finditer(text)] + joined(came))
    words = [w for w in words if "/" in w.strip("/") and len(w) < 300]
    here = ctx.cwd
    try:
        for n, w in enumerate(words):
            if time.monotonic() >= ctx.t0 + WALK_S:
                return None, (f"This text has {len(words)} path-like words, more than this guard could look up in "
                              f"{WALK_S:g} seconds: {len(words) - n} are unchecked, and one of them may name sealed "
                              f"test data. Approve only if none does, or write the text in smaller parts.")
            for d in dict.fromkeys(dirs):
                ctx.cwd = d
                for rel in [ctx.resolve_token(w)] + (ctx.expand(w) if any(ch in w for ch in "*?[") else []):
                    hit = matches(rel, sealed) if rel and not any(ch in rel for ch in "*?[") else None
                    if hit:
                        return w, f"sealed path pattern '{hit}'"
    finally:
        ctx.cwd = here
    return None


def _load_evolve_blocks(root: Path):
    _trusted_nnharness_base()
    from nnharness import evolve_blocks
    return evolve_blocks


def check_region_locked_edit(ctx: Ctx, tool: str, p: str, raw: str, pattern: str, raw_ti):
    """Verify Edit/Write/MultiEdit on a `region_locked_paths` file stays strictly inside `# EVOLVE-BLOCK`."""
    try:
        eb = _load_evolve_blocks(ctx.root)
    except Exception as e:  # noqa: BLE001
        return (f"'{raw}' is region-locked (pattern '{pattern}'), and the # EVOLVE-BLOCK verifier could not be loaded "
                f"({type(e).__name__}: {e}). Approve only if edits stay inside # EVOLVE-BLOCK regions.")
    target = ctx._abs(p)
    if not there(target, "is_file"):
        return (f"'{raw}' matches region-locked pattern '{pattern}' and does not exist on disk yet; creating a "
                f"region-locked file outside # EVOLVE-BLOCK requires user approval.")
    try:
        old_text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return (f"'{raw}' is region-locked (pattern '{pattern}') and could not be read as UTF-8 ({e}); "
                f"cannot verify edits stay inside # EVOLVE-BLOCK regions.")
    if not isinstance(raw_ti, dict):
        return (f"'{raw}' is region-locked (pattern '{pattern}'); cannot verify this {tool} stays strictly inside "
                f"# EVOLVE-BLOCK regions. Use Edit/Write strictly within # EVOLVE-BLOCK markers or get user approval.")
    if tool == "Write":
        content = None
        for k in ("content", "contents", "text"):
            if isinstance(raw_ti.get(k), str):
                content = raw_ti[k]
                break
        if content is None:
            return (f"'{raw}' is region-locked (pattern '{pattern}'); Write call is missing string content, so "
                    f"edits outside # EVOLVE-BLOCK regions cannot be ruled out.")
        res = eb.check_proposed_content(old_text, content)
    elif tool == "Edit":
        old_s = raw_ti.get("old_string") if "old_string" in raw_ti else raw_ti.get("old_str")
        new_s = raw_ti.get("new_string") if "new_string" in raw_ti else raw_ti.get("new_str")
        res = eb.check_proposed_edits(old_text, [(old_s, new_s, bool(raw_ti.get("replace_all")))])
    elif tool == "MultiEdit":
        raw_edits = raw_ti.get("edits")
        if not isinstance(raw_edits, list) or not raw_edits:
            return (f"'{raw}' is region-locked (pattern '{pattern}'); MultiEdit call has no edits list, so "
                    f"edits outside # EVOLVE-BLOCK regions cannot be ruled out.")
        parsed_edits = []
        for item in raw_edits:
            if not isinstance(item, dict):
                return (f"'{raw}' is region-locked (pattern '{pattern}'); malformed MultiEdit entry cannot be "
                        f"verified against # EVOLVE-BLOCK regions.")
            o_s = item.get("old_string") if "old_string" in item else item.get("old_str")
            n_s = item.get("new_string") if "new_string" in item else item.get("new_str")
            parsed_edits.append((o_s, n_s, bool(item.get("replace_all"))))
        res = eb.check_proposed_edits(old_text, parsed_edits)
    else:
        return (f"'{raw}' is region-locked (pattern '{pattern}'); {tool} cannot be verified against "
                f"# EVOLVE-BLOCK regions without user approval.")
    if not res.get("allowed"):
        why = res.get("reason") or "Modifies code outside # EVOLVE-BLOCK regions."
        return (f"'{raw}' is region-locked (pattern '{pattern}'): {why} "
                f"Only lines inside # EVOLVE-BLOCK regions may be edited without user approval.")
    return None


def check_path_tool(ctx: Ctx, tool, ti):
    cfg = ctx.cfg
    paths, search = [], None
    if tool in ("Read", "NotebookRead", "LS", "Other"):
        paths = [ti.get("file_path") or ti.get("notebook_path") or ti.get("path")]
    elif tool in ("Grep", "Glob"):
        base = ti.get("path") or ti.get("file_path")  # Cursor names the search base file_path
        paths = [base] if base else []
        pat = ti.get("pattern") if tool == "Glob" else ti.get("glob")
        pats = [pat] if isinstance(pat, str) and pat else []
        if tool == "Grep":  # Claude Code hands rg each part between blanks, and between commas where it has no braces
            pats = [g for part in pat.split() for g in ([part] if "{" in part and "}" in part else part.split(",")) if g] \
                if pats else []
        search = (base, pats)
        for g in pats:
            lit = re.split(r"[*?\[]", (str(base).rstrip("/") + "/" + g) if base else g)[0]
            if lit:
                paths.append(lit)
    elif tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        paths = [ti.get("file_path") or ti.get("notebook_path")]
    results = []
    for p in [x for x in paths if x]:
        if os.environ.get("NN_UNATTENDED") == "1" and ctx.outside(p) and not (tool in READ_TOOLS and ctx.linked(p)):
            results.append((DENY, f"'{p}' is outside this project, and this session runs unattended "
                                  f"(NN_UNATTENDED=1): its file tools stay inside the project folder."))
            continue
        raw = ctx.rel(p)
        rel = ctx.canon(raw)
        skey = hits_signing_key(p, raw) or hits_signing_key(rel, "")
        if skey:
            results.append((DENY, f"'{raw}' is a signing private key file; agents may never read or overwrite "
                                  f"attestation signing keys (verification uses public allowed_signers only)."))
            continue
        cred = hits_credential(p, raw) or hits_credential(rel, "")
        if cred:
            cred_lvl = DENY if os.environ.get("NN_UNATTENDED") == "1" else ASK
            results.append((cred_lvl, f"'{raw}' is a credential or secret file ('{cred}'). Accessing credentials "
                                      f"or secrets requires explicit user approval."))
            continue
        hit = matches(rel, cfg.get("sealed_paths")) or matches(raw, cfg.get("sealed_paths"))
        if hit:
            results.append((DENY, f"'{raw}' is sealed by the nn-training protocol (pattern '{hit}'): final test data "
                                  f"stays outside all tuning feedback. Use `expctl final-eval` once the "
                                  f"selection procedure is frozen, and ask the user first."))
            continue
        clean_raw, win_evaded = _strip_win_path_evasion(raw or "")
        if not win_evaded and p:
            _, win_evaded = _strip_win_path_evasion(winpath(p))
        if win_evaded and tool not in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            prot_ev = (
                matches(clean_raw, ctx.frozen())
                or matches(clean_raw, harness_patterns(cfg))
                or matches(clean_raw, ctx.region_locked())
            )
            if prot_ev:
                results.append((ASK, f"'{raw}' uses Windows NTFS Alternate Data Stream or trailing dot/space path "
                                     f"evasion targeting protected path '{prot_ev}'. Approve only if intended."))
        if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            sub_hit = hits_exec_substrate(p, raw) or hits_exec_substrate(rel, "")
            if sub_hit:
                results.append((DENY, f"'{raw}' targets a Python/IDE execution-substrate hijack path ('{sub_hit}': "
                                      f"sitecustomize.py, usercustomize.py, virtualenv .pth, or .vscode/tasks.json). "
                                      f"Agents may never write execution-substrate startup hooks [G-EXEC-SUBSTRATE]."))
                continue
            active_hit = False
            for r in ctx.active():
                rd = (r.get("dir") or "").rstrip("/")
                if rd and (raw == rd or raw.startswith(rd + "/")):
                    results.append((DENY, f"'{raw}' belongs to active run {r['run_id']}; its files and code snapshot "
                                          f"are immutable while it runs. Change code for the NEXT run in the working "
                                          f"tree (or a git worktree) instead."))
                    active_hit = True
                    break
            if not active_hit:
                er = ended_run_name(ctx, raw) or ended_run_name(ctx, rel)
                if er:
                    results.append((ASK, f"'{raw}' belongs to ended run {er}; completed run records, checkpoints, "
                                         f"and snapshots are experiment evidence and must not be edited by hand."))
                else:
                    fr = forged_run_write(ctx, raw, require_marker=False) or forged_run_write(ctx, rel, require_marker=False)
                    if fr:
                        results.append((ASK, f"'{raw}' writes directly into run directory '{fr}'; run records "
                                             f"(score.json, manifest.json, checkpoints) must be created by `expctl launch`/`score`, "
                                             f"not hand-written by an agent."))
            hit = matches(rel, ctx.frozen())
            if hit:
                results.append((ASK, f"'{raw}' is a frozen evaluation/protocol file (pattern '{hit}'). Changing it "
                                     f"creates a new protocol version: results before and after are not comparable "
                                     f"and the baseline must be re-established. Approve only if this is intended."))
            rl_pats = ctx.region_locked()
            rl_hit = (matches(rel, rl_pats) or matches(raw, rl_pats)) if rl_pats else None
            if rl_hit:
                rl_reason = check_region_locked_edit(ctx, tool, p, raw, rl_hit, ti.get("_raw_input"))
                if rl_reason:
                    results.append((ASK, rl_reason))
            hpats = harness_patterns(cfg)
            hit = matches(rel, hpats) or matches(raw, hpats)
            if hit:
                results.append((ASK, f"'{raw}' is part of the training harness guardrails (pattern '{hit}'). "
                                     f"Approve only if you intend to change the harness configuration."))
            if re.search(r"(?:^|/)\.git(?:/|$)", raw, _CASE):
                results.append((ASK, f"'{raw}' is one of git's own files; this guard reads the repository's "
                                     f"worktrees from them. Approve only if you intend to change them by hand."))
    if search and not results:  # a search names no sealed file, yet may sweep the folder that holds them
        grep = tool == "Grep"  # its globs are ripgrep's; the folder it runs ripgrep in is not known here
        hit = reaches_sealed(ctx, search[0], [x for g in search[1] for x in rg_glob(g)] if grep else search[1],
                             ti.get("type") if grep else None, grep and not rg_config())
        if hit:
            results.append((DENY, f"This search would {'read' if tool == 'Grep' else 'list'} sealed test data "
                                  f"(pattern '{hit}'), which stays outside all tuning feedback. Narrow it: give a "
                                  f"path that leaves the sealed files out (the source folder, say), or a glob they "
                                  f"do not match (such as '*.py')."))
    folder = ti.get("folder")  # handed to an MCP tool, which may list or read everything below it. The project root
    if folder:  # stays unasked: tools are given it all the time, as the folder they work in
        if folder[:7].lower() == "file://":
            folder = unquote(re.sub(r"(?i)^file://(?:localhost)?", "", folder))
        hit = reaches_sealed(ctx, folder) if there(ctx._abs(folder), "is_dir") and ctx.rel(folder) != "." else None
        if hit:
            results.append((ASK, f"This call hands an MCP tool the folder '{ctx.rel(folder)}', which holds sealed test "
                                 f"data (pattern '{hit}'): the tool may list or read every file below it. Give it a "
                                 f"folder without sealed files (data/train, say), or approve only if the tool cannot "
                                 f"read or expose sealed content."))
    # What a call writes into a file, or hands to an MCP tool, is read as well: code or a query that names the sealed
    # data would read it later, outside this guard. Not notes, and not the guard's own configuration, which names it
    file = str(ti.get("file_path") or "")
    if ti.get("text") and not any(k == DENY for k, _ in results) and not (
            tool != "Other" and re.search(NOTES + r"$|(?:^|/)\.claude/nn-training\.json$", winpath(file), re.I)):
        hit = names_sealed(ctx, ti["text"], [ctx.root, ctx.cwd] + ([ctx._abs(file).parent] if file else []))
        if hit and hit[0] is None:
            results.append((ASK, hit[1]))
        elif hit and tool == "Other":
            results.append((ASK, f"This call's arguments name sealed test data: '{hit[0][:80]}' ({hit[1]}). Approve only "
                                 f"if the tool cannot read or expose sealed content."))
        elif hit:
            results.append((ASK, f"The new text of '{ctx.rel(file)}' names sealed test data: '{hit[0][:80]}' ({hit[1]}). "
                                 f"Code and configuration that a run reads before the final evaluation must not point at "
                                 f"the test split. Approve only if nothing would read sealed data through this file "
                                 f"before `expctl final-eval`."))
        if runs_notes(ti["text"], False, True):
            results.append((ASK, NOTES_RUN))
    return results


def words(ctx: Ctx, toks):
    """A command's words in a form that compares: an interpreter by its plain name, a file by its project path."""
    out = []
    for t in toks:
        if re.fullmatch(r"python[\d.]*|py", re.sub(r"\.exe$", "", t.rsplit("/", 1)[-1].lower())):
            out.append("python")
        else:
            out.append("@" + str(ctx.resolve_token(t)) if t[:1] != "-" and there(ctx._abs(t), "is_file") else t)
    return out


def runs_final(seg, fin):
    """Does the command `seg` run the final-evaluation command `fin` (both as words() gives them)? Another spelling
    of the interpreter or of the script, wrappers in front, interpreter options and further arguments still count.
    A rail against running it by mistake, not a wall: a wrapper script passes (sealed_tokens is the stronger rule)."""
    env = list(itertools.takewhile(ASSIGN.match, fin))  # NAME=value in front: the command must carry them too
    core = fin[len(env):]
    core = core[core.index("python"):] if "python" in core else core
    first = next((i for i, t in enumerate(seg) if not ASSIGN.match(t)), len(seg))  # where the command's program is
    if not core or any(t not in seg for t in env):
        return False
    if len(core) == 1:
        return seg[first:first + 1] == core
    for j in range(first, len(seg)):  # the script, right after its interpreter or run by itself, then the rest
        before = [t for t in seg[first:j] if t[:1] != "-"]
        if seg[j] == core[1] and (before[-1:] == core[:1] or (j == first and seg[j][:1] == "@")) \
                and all(t in seg[j + 1:] for t in core[2:]):
            return True
    return False


def plain(cmd: str) -> str:
    """A command line in the form the rules of check_bash read: a backslash is a folder separator, find's two ends
    of a command are one, a command word in quotes is the same command, and .NET's AllDirectories, which mostly
    comes as a string, stands bare."""
    raw = FIND_END.sub(r"\1+", cmd.replace("\\", "/"))
    raw = QUOTED_COMMAND.sub(r"\1\3", raw) if QUOTED_ANY.search(raw) else raw
    return GIT_WORD.sub("git", re.sub(r"(?i)(['\"])(AllDirectories)\1", r"\2", raw))


def check_bash(ctx: Ctx, cmd: str, depth=0, alt=True, sh=True, lang=False):
    """alt: also check the line as another shell reads it. sh: the text may be a POSIX shell's (the line of a tool
    call, or text handed to a shell), where a brace list stands for names. lang: the line that this text comes from
    runs a program of a language in LANG, so the text may be such a program."""
    cfg = ctx.cfg
    raw = plain(cmd)
    c = GIT_GLOBAL.sub("git", raw)
    c_noq = QUOTED.sub(" '' ", c)
    lang = lang or bool(LANG.search(c_noq))
    results, walked = [], []  # walked: the folders that a command of the line walks, each with its file filters
    unpacked = []  # the folders into which a command of the line unpacks an archive
    if depth == 0:  # a POSIX line may hand text to PowerShell or cmd: then their reading holds for the whole line
        ctx.recursive_re = RECURSIVE_POSIX if ctx.posix and not re.search(r"\b(?:powershell|pwsh|cmd)\b", c, re.I) \
            else RECURSIVE
    code = depth > 0 or bool(SHELLS.search(c_noq))  # program text may be in here: its string literals can be paths
    toks = shell_tokens(c)
    # git -C <dir> runs git in that folder, and env -C <dir> its command: the folder counts as named, and the
    # command's paths are relative to it
    moves = [(g.start(), False, [d.strip("\"'") for d in re.findall(r"-C\s+(\S+)", g.group(1))])
             for g in GIT_GLOBAL.finditer(raw)] + [(y.start(), False, [y.group(2).strip("\"'")]) for y in ENV_C.finditer(raw)]
    toks += [d for _, _, ds in moves for d in ds]
    # git's <rev>:<path> (git show HEAD:data/x) names a repository file: checked from this folder and from git's top
    parts = [t.rsplit(":", 1)[1] for t in toks if ":" in t] if re.search(r"\bgit\b", c) else []
    top = git_top(ctx.root) or ctx.root if parts else None
    for part in parts:
        if part[:1] not in ("", "/"):
            toks += [part, (top / part).as_posix()]
    if code:
        toks += [q for q in (m.group(0)[1:-1] for m in QUOTED.finditer(c)) if 0 < len(q) < 300 and not re.search(r"\s", q)]
    # Path('data') / 'test', os.path.join('data', 'test'): the path they build counts as named. Read from the line as
    # it came: above, a quoted word where a command may start lost its quotes. Text inside a literal is read only
    # where the line hands text to an interpreter: a commit message may quote such code. A here-document is code too
    toks += joined(cmd, 0 if code else 2, "<<" in cmd)
    here = cur = ctx.cwd
    dirs = [here]
    moves += [(m.start(), True, [re.sub(r"[\"']", "", m.group(1))])
              for m in (CD.finditer(raw) if MAY_CD.search(raw) else ())]
    for _, cd, ds in sorted(moves):  # a cd earlier in the line: what follows is relative to it
        for d in ds:
            ctx.cwd = cur if d is ds[0] else dirs[-1]
            dirs.append(ctx._abs(d))
        cur = dirs[-1] if cd else cur
    dirs = list(dict.fromkeys(dirs))
    resolved, outs, lx = [], [], lex(c)  # lx: the line's words with its options, which toks leaves out
    toks = list(dict.fromkeys(toks))
    outw = list(dict.fromkeys(out_words(lx)))
    for d in dirs:
        ctx.cwd = d
        outs += [(t, ctx.resolve_token(t)) for t in outw if len(t) < 4096]
        outs += [(t, r) for t in outw if any(ch in t for ch in "*?[") for r in ctx.expand(t)]  # sort -o ev*/m.py
        for t in toks:
            resolved.append((t, ctx.resolve_token(t)))
            if any(ch in t for ch in "*?["):  # a wildcard: also what it names on disk now
                resolved += [(t, r) for r in ctx.expand(t)]

    def on_disk(d, t):  # what the path t names on disk, seen from the folder d
        ctx.cwd = d
        return ctx.expand(t) if any(ch in t for ch in "*?[") else [ctx.resolve_token(t)] * _safe_exists(ctx._abs(t))

    # A folder that the line names where the guard reads no change of folder (sudo -D data, start /D data, a
    # program's own option): a path that leads nowhere from the folders above, and to something below that folder,
    # is read from there as well
    lost = [t for t in toks if "/" in t.strip("/") and t[:1] not in "/~" and ":" not in t
            and not any(on_disk(d, t) for d in dirs)]
    also = []
    for d in dirs if lost else []:
        ctx.cwd = d
        also += [ctx._abs(t) for t in toks if not t.startswith("//")]
    for d in [d for d in dict.fromkeys(also) if d not in dirs and _safe_isdir(d)]:
        resolved += [(t, rel) for t in lost for rel in on_disk(d, t)]
    is_final = False
    finals = [str(x).replace("\\", "/") for x in cfg.get("final_eval_commands") or [] if str(x).strip()]
    if finals:  # compared command by command (a chain, cmd /c ...), from every folder the line moves to
        ctx.cwd = ctx.root
        fins = [words(ctx, lex(x)) for x in finals]
        segs = [list(g) for sep, g in itertools.groupby(lex(c), lambda t: not t.strip(";&|()")) if not sep]
        for d in dirs:
            ctx.cwd = d
            is_final = is_final or any(runs_final(words(ctx, s), f) for s in segs for f in fins)
    ctx.cwd = here
    sealed = cfg.get("sealed_paths")
    if is_final:
        results.append((DENY, "This is the configured FINAL evaluation command. It runs only through `expctl.py "
                              "final-eval` (further arguments after `--`), which keeps a receipt of every use of the "
                              "test split; the guard then asks the user."))
    else:
        for tok, rel in resolved:
            hit = matches(rel, sealed) if rel and not any(ch in rel for ch in "*?[") else None
            if hit:
                results.append((DENY, f"'{tok}' resolves to sealed path pattern '{hit}' (final test data). Only the "
                                      f"configured final evaluation may touch it, started with `expctl final-eval` "
                                      f"and the user's approval."))
                break
        for tok in cfg.get("sealed_tokens") or []:
            if tok and tok in c:
                results.append((DENY, f"Command uses the test-unsealing token '{tok}'. Only the configured final "
                                      f"evaluation may use it, started with `expctl final-eval` and the user's approval."))
                break
        if not results:
            c_nfc = _nfc(c)
            for pat, rx in fragments(sealed):
                if rx.search(c) or (c_nfc != c and rx.search(c_nfc)):
                    results.append((ASK, f"Command mentions sealed path pattern '{pat}' (final test data). Approve only "
                                         f"if it cannot read or expose sealed content."))
                    break
        if not results:
            # program text that an interpreter runs: a call in it may walk a tree, and so may a ** in one of its strings
            prog = bool(HERE_RUN.search(c) or PIPED.search(c_noq)) if "<<" in cmd else depth > 0
            recursive = bool(ctx.recursive_re.search(c_noq) or GIT_READS.search(c_noq)
                             or (prog and PY_WALK.search(c_noq)))
            # a name that a search leaves out is not swept, unless the line names it as a path as well
            rest = SEARCH_EXCL.sub(" ", c)
            left = {y.group(2).strip("\"'") for y in SEARCH_EXCL.finditer(c)} - set(shell_tokens(rest))
            pseudo = " ".join(rel for t, rel in resolved if rel and t not in left)
            hit = swept = sweeps_sealed(rest, ctx.root, sealed, recursive) or \
                sweeps_sealed(pseudo, ctx.root, sealed, recursive)
            # then each command of the line by itself, with its own tool, file filters and folder: do sealed files
            # lie below a folder that it names, or below the one it runs in?
            curs, chain, stack, moved = [here], None, [], False  # curs: the folders in which the next command may run
            taken = None
            parts = SEPARATOR.split(QUOTED.sub(lambda q: SEPARATOR.sub(" ", q.group()), raw)) \
                if (recursive or MOVE.search(c_noq) or STARS.search(c_noq) or GIT_TAKES.search(c_noq)
                    or EXTRACT.search(c_noq) or (prog and "**" in c)) and not hit else []
            for i in range(0, len(parts), 2):
                seg, before, after = parts[i].lstrip(), "".join(parts[i - 1:i]), "".join(parts[i + 1:i + 2])
                sq = QUOTED.sub(" '' ", ENV_C.sub(r"\1", GIT_GLOBAL.sub("git", seg)))
                stack += [curs] * sq.count("(")  # a subshell: a cd in it ends with it
                chain = chain if before == "&&" else None  # the folders behind a cd that && joins this command to
                x = CD.match(seg)
                py = list(PY_WALK.finditer(sq)) if prog else []
                found = list(ctx.recursive_re.finditer(sq)) + py or list(MOVE.finditer(sq))
                runs = curs if chain is None else chain  # the folders in which this command may run
                for d in re.findall(r"-C\s+(\S+)", " ".join(g.group(1) for g in GIT_GLOBAL.finditer(seg))) + \
                        [y.group(2) for y in ENV_C.finditer(seg)]:  # git -C dir, env -C dir: this one runs in dir
                    was, runs = runs, []
                    for r in was:
                        ctx.cwd = r
                        runs.append(ctx._abs(d.strip("\"'")))
                for d in runs if EXTRACT.search(sq) else []:  # an archive: where it is unpacked to, see below
                    ctx.cwd = d  # env's own -C is no option of the program: runs has that folder already
                    unpacked += ["." if t is None else ctx.resolve_token(t)  # any folder: counts as the project
                                 for t in unpacks(lex(ENV_C.sub(r"\1", seg))) or ["."]]
                if x or re.match(r"(?:popd|Pop-Location)\b", seg, re.I):
                    to = []
                    for d in curs if x else []:
                        ctx.cwd = d
                        to += [t for t in [ctx._abs(re.sub(r"[\"']", "", x.group(1)))] if there(t, "is_dir")]
                    # it replaces the folder when it surely runs (first, or after ; or a new line) and surely works:
                    # a redirection to a file that cannot be opened keeps cd from running.
                    # Otherwise the folders before it stay possible, and with a target the guard cannot follow
                    # (a variable, cd -, popd) every folder that the line visits.
                    # shortcut: follows 8 possible folders, the earliest first; raise it if lines with more turn up
                    holds = len(to) == len(curs) and before in ("", ";", "\n") and after in ("", ";", "\n", "&&", "||") \
                        and re.match(r"[({\s]*(?:(?:time|command|builtin)\s+)*" + _CD_WORD + r"\s", seg, re.I) \
                        and not re.search(r"[<>](?!\s*/dev/null\b)", sq)
                    chain = to if to and after == "&&" else None
                    curs = list(dict.fromkeys(to if holds else curs + (to or dirs)))
                elif GIT_TAKES.search(sq):  # the folders it names, or the whole checkout: no path, a stash, :(magic)
                    lx = lex(GIT_GLOBAL.sub("git", seg))
                    k = next((j for j, t in enumerate(lx) if t in ("add", "stash")), len(lx))
                    args = [t for t in lx[k + 1:] if t[:1] != "-"]
                    whole = lx[k:k + 1] == ["stash"] or not args or any(t[:1] == ":" for t in args)
                    for d in runs:
                        ctx.cwd = d
                        for t in ["."] if whole else args:
                            own = max((x for x in ctx.bases if under(ctx._abs(t), x)), key=lambda x: len(x.parts),
                                      default=ctx.root)
                            for rel in [""] if whole else [ctx.resolve_token(t)] + (
                                    ctx.expand(t) if any(ch in t for ch in "*?[") else []):
                                if rel is not None and not any(ch in rel for ch in "*?[") and _safe_isdir(own / rel):
                                    taken = taken or searched(ctx, str(own / rel), [], None, False, None)
                elif found or GIT_READS.search(sq):
                    names = [m.group(0).split()[0] for m in found]
                    tools = {re.sub(r"\.exe$", "", n.lower()) for n in names}
                    ps = any(m.groupdict().get("ps") for m in found)  # written PowerShell's or cmd's way
                    rg = tools <= {"rg", "ag"}  # so is a `git grep` alone: it reads what git tracks
                    # told to pass over the ignore rules or to follow links, on the line or in ripgrep's configuration
                    # file, it reads what any other tool reads. A line that names that file's variable may set another
                    rgish = rg and not UNRESTRICTED.search(sq) and not (
                        "rg" in tools and "--no-config" not in sq and ("ripgrep_config_path" in c.lower() or rg_config()))
                    tools = tools or {"grep"}
                    # a tool named where a command starts is a command for sure. Only then is the project root itself
                    # checked: the words find and tree also turn up in text that a line writes to a file
                    first = ps or py or any(_is_command_start(sq[:m.start()]) and re.match(
                        r"(?:\.exe)?(?:\s+[^=\s]|\s*(?:[)}`]|$))", sq[m.start() + len(n):]) for m, n in zip(found, names))
                    tool = next(iter(tools)) if len(tools) == 1 else ""  # several in one command: each one's rules are off
                    globs, cut = file_filters(seg, sq, tools, ps)
                    typ = SEARCH_TYPE.findall(sq) if tool == "rg" and "--type-add" not in sq else None
                    # where a move goes to is not moved: an option names that place, or it comes last
                    dest = tools <= MOVERS and MOVE_TO.search(cut)
                    # its arguments: what follows the tool, without the file filters, which are cut out where they
                    # stand (a path may be spelled like one of them)
                    lx = lex(MOVE_TO.sub(" ", cut) if dest else cut)
                    k = next((j for j, t in enumerate(lx)
                              if re.sub(r"\.exe$", "", t.rsplit("/", 1)[-1].lower()) in tools), -1)
                    args = search_args(lx[k + 1:], PS_PLAIN if ps else PLAIN.get(tool))
                    if tools <= MOVERS:  # PowerShell moves a list: a,b
                        args = [(t, sure) for a, sure in (args if dest else args[:-1]) for t in a.split(",")]
                    if "alldirectories" in tools or py:  # a call in program text: its folder is a string in the call
                        args = [(q.group(0)[1:-1], True) for q in QUOTED.finditer(seg)
                                if not re.search(r"[*?\[$]", q.group(0))]
                        # the lone string of a call, walk('data'), lost its quotes in plain(): it counts where the
                        # text as it came has them
                        args += [(w, True) for w in re.findall(r"\(\s*([\w./:-]+)(?=[\s)])", sq)
                                 if re.search(r"\(\s*(['\"])" + re.escape(w) + r"\1", cmd.replace("\\", "/"))]
                    if "alldirectories" in tools:  # .NET's relative folder starts where the shell was started,
                        runs = list(dict.fromkeys([here] + runs))  # whatever Set-Location did since
                    k = next((j for j, a in enumerate(args) if a[1]), len(args))
                    if k < len(args) and tools <= PATTERN_FIRST and not (tool in TEXT_OPT and TEXT_OPT[tool].search(sq)):
                        # the text it looks for is its first argument, unless an option gives the text. Behind what
                        # may be the value of an option, that argument may be a path as well
                        args[k:k + 1] = [(args[k][0], False)] * bool(k)
                    if ps:  # there a,b is a list, /s, /mir and /s/b are switches, and a wildcard is a filter on the
                        # whole tree of its folder: the folder counts, not the filter
                        args = [((t.rsplit("/", 1)[0] if "/" in t else ".") if any(ch in t for ch in "*?[") else t, sure)
                                for a, sure in args for t in a.split(",")
                                if t and not re.match(r"(?:/[^/]*|(?:/[a-zA-Z?](?::[^/]*)?)+)$", t)]
                    bases, named = [], False  # named: the command gives a path of its own, so it does not take the cwd
                    for d in runs:
                        ctx.cwd = d
                        for t, sure in args:
                            # the folder in the checkout that the path lies in: what is on disk there decides
                            own = max((x for x in ctx.bases if under(ctx._abs(t), x)), key=lambda x: len(x.parts),
                                      default=ctx.root)
                            got = []
                            for rel in [ctx.resolve_token(t)] + (ctx.expand(t) if any(ch in t for ch in "*?[") else []):
                                if rel and not any(ch in rel for ch in "*?["):
                                    if _safe_isdir(own / rel):
                                        got.append(str(own / rel))
                                    named = named or sure and ("/" in t or _safe_exists(own / rel))
                            if len(got) > 8:  # a wildcard over many folders:
                                got = [os.path.commonpath(got)]  # the folder that holds them all
                            bases += got
                    if not named and (py or tools & CWD_SEARCH):
                        bases += [str(d) for d in runs]
                    if found:
                        walked += [(b, globs, type_exts(typ)) for b in dict.fromkeys(bases)]
                    else:  # git's own reader lists the tracked files below the folders it names, or below the one
                        # it runs in. ls-files takes its other words as patterns for the whole of that folder
                        specs = [t for t, _ in args if re.search(r"[*?\[]", t)] if "ls-files" in sq else []
                        wide = [str(d) for d in runs] if specs or not bases else []
                        walked += [(b, [] if bases or any(t[:1] == ":" for t in specs) else specs, None)
                                   for b in dict.fromkeys(wide or bases)]
                    for b in dict.fromkeys(bases):  # the folders a command names itself are looked at one by one
                        # a tool word that does not start a command: the project root stays unasked, as before.
                        # ripgrep-like tools are checked there as well, because they skip what git ignores.
                        if first or rg or ctx.rel(b) != ".":
                            s = searched(ctx, b, globs, typ, rgish, runs[0] if tool == "rg" and len(runs) == 1 else None)
                            moved, hit = moved or bool(s and not hit and tools <= MOVERS), hit or s
                # cat **/*.csv: a shell that reads ** so walks the tree by itself. In program text the ** stands in a
                # string: glob('**/*.csv', recursive=True), Path('.').glob('**/*')
                lits = " ".join(q.group(0)[1:-1] for q in QUOTED.finditer(seg)) if prog else ""
                for y in STARS.finditer(sq + " " + lits):
                    lead, rest = re.split(r"\*{2,}", y.group(0), maxsplit=1)
                    lead, name = re.split(r"[*?\[]", lead)[0], rest.strip("/")
                    for d in runs:
                        ctx.cwd = d
                        b = ctx._abs(lead[:lead.rfind("/") + 1] or ".")
                        if there(b, "is_dir"):  # what follows the ** is a filter on the files below that folder
                            hit = hit or searched(ctx, str(b), [name, name + "/**"] if name else [], None, False, None)
                for _ in range(min(sq.count(")"), len(stack))):
                    curs, chain = stack.pop(), None
            ctx.cwd = here
            if hit and moved:
                results.append((ASK, f"Moves or renames a folder that holds sealed path '{hit}' (final test data): "
                                     f"under another name its files are sealed no longer. Approve only if "
                                     f"sealed_paths in .claude/nn-training.json follows the move."))
            elif hit:  # a file filter helps only where the files on disk decided, not where the folder's name did
                way = "" if swept else (", or give a file filter that leaves the sealed files out (--include='*.py', "
                                        "-name '*.py', -Filter '*.py')")
                results.append((ASK, f"Recursive or wildcard command over the folder that holds sealed path '{hit}': "
                                     f"it would read sealed test files indirectly. Name the folders to search instead "
                                     f"(e.g. data/train){way}, or approve only if no sealed content can reach the "
                                     f"output."))
            if taken:
                results.append((ASK, f"Puts files that git ignores into git's store (a forced add, or a stash of "
                                     f"everything) from a folder that holds sealed path '{taken}' (final test data): "
                                     f"`git diff --cached`, `git show` and `git stash show -p` would then print them. "
                                     f"Add the files you mean by name, or approve only if no sealed file is among "
                                     f"them."))
    # The text that the line hands to a shell counts with it: in f=eval/metrics.py sh -c 'rm "$f"' the verb stands
    # in the text and the path in front of it. cmd: a quoted word behind a bracket lost its quotes above, .open('w'),
    # and so did one behind a bar, awk's print | "sh"
    inner = inner_code(c)
    flat = c_noq + "".join(" ; " + QUOTED.sub(" '' ", plain(s)) for s in inner)
    # an output option whose word is a variable or a command's output (sort -o "$f", curl -o `echo f`) may write any
    # path that the line names, as a verb does
    pymod = py_mod_kind(c) or (py_mod_kind(cmd) if cmd != c else None)
    verb = bool(VERBS.search(flat) or PS_WRITE.search(flat) or WRITE_CMDS.search(flat)
                or SQLITE_CLI.search(flat) or pymod in ("write", "extract")
                or FORMATS.search(flat) or EXTRACT.search(flat) or PATCHES.search(flat)
                or (code and (PY_WRITES.search(c) or PY_WRITES.search(cmd) or PY_OPENS.search(c)))
                or (lang and LANG_WRITES.search(c))
                or (AWK.search(flat) and (AWK_WRITES.search(c) or (cmd != c and AWK_WRITES.search(cmd))))
                or any(re.search(r"[$`]", w) for s in [c] + inner for w in out_words(lex(s))))
    # A redirection writes the file it names, and so does tee: python eval/evaluate.py > score.json reads the frozen
    # file. Where they are all that the tool call's own line writes with, only the files they name count as written.
    # Not in a text handed on (depth, and the rest of flat): there > may be a comparison in a program
    saved = None if verb or depth or WRITE_VERBS.search(flat[len(c_noq):]) else saves(cmd, c)
    verb = verb or bool(saved is None and WRITE_VERBS.search(flat))
    # A command that changes a folder as a whole (mv eval old, rm -r .claude, git checkout HEAD eval), and one that
    # picks the files it changes itself: find with -delete, an edit of the files that a search of the line lists
    # (find -exec, | xargs, $(...)), a formatter given a folder
    hpats = harness_patterns(cfg)
    rl_kept = ctx.region_locked()
    kept, whole = [*ctx.frozen(), *rl_kept, *hpats], []
    went = {d for _, cd, ds in moves if cd for d in ds}  # where a cd goes is no folder that the line changes
    if TREE_VERBS.search(flat):
        # the shell's own eval is no folder of that name
        own = (len(re.findall(_GO_EACH + r"eval(?=\s)", c_noq, re.M))
               if re.search(_GO + r"eval(?=\s)", c_noq, re.M) else 0)
        whole += [(rel, (), None) for t, rel in resolved
                  if rel and rel != "." and rel[:1] != "/" and ":" not in rel and t not in went
                  and not (t == "eval" and lx.count("eval") <= own)]
    if FIND_DELETES.search(c_noq) or (
            FED.search(c_noq) and ((MASS_EDIT.search(flat) and not _find_exec_cp_only_reads(c_noq, flat))
                                   or LOOP_OUT.search(c))) or PS_FED.search(c_noq):
        whole += [(ctx.rel(b), globs, typ) for b, globs, typ in walked]
    n = len(whole)  # from here on: what a formatter is given, which gets its own words (ROUTINE)
    # a formatter's own arguments, or the folder it runs in
    for m in FORMATS_EACH.finditer(c_noq) if FORMATS.search(c_noq) else ():
        args = [t for t in itertools.takewhile(lambda t: t.strip(";&|()<>"), lex(c_noq[m.end():])) if t[:1] != "-"]
        for d in dirs:
            ctx.cwd = d
            whole += [(ctx.resolve_token(t), PY_FILES, None) for t in args or ["."]]
    ctx.cwd = here
    for part, what, do in ((whole[:n], "Command changes a whole folder, or the files that it finds there itself, and "
                                       "files that this guard keeps lie in it", "change"),
                           (whole[n:], "A formatter would rewrite files that this guard keeps", "format")):
        over = next((p for rel, globs, typ in part for p in [below(ctx, rel, kept, globs, typ)] if p), None)
        if over:
            kind_desc = (
                "region-locked files outside # EVOLVE-BLOCK"
                if over in rl_kept and over not in ctx.frozen() and over not in hpats
                else "frozen evaluation/protocol files or the harness"
            )
            results.append((ASK, f"{what} (pattern '{over}': {kind_desc}). Name "
                                 f"the files or folders to {do}, or approve only if these files stay as they are."))
    # An archive is unpacked into a folder, and the names of its files stand in the archive, not on the line. Above,
    # each command of the line gave the folder it unpacks to, seen from the folders it may run in (cd raw && tar -xf
    # ../x.tar). Here: program text, which names the folder in the call (extractall('raw'), unpack_archive('x.tar',
    # 'raw')), and a line whose commands were not read one by one; both from every folder that the line goes to.
    # The sealed files count too: unpacking reads none of them, and may put another file in the place of one. So do
    # git's own files that the write rules below keep. A folder above the project counts as the project: an archive
    # unpacked there may hold a path that leads into it. cmd: a quoted word behind a bracket lost its quotes above,
    # and extractall('raw') would name a variable, which may be any folder
    late = (py_unpacks(cmd.replace("\\", "/")) if code else []) + ["."] * bool(
        (EXTRACT.search(c_noq) or pymod == "extract") and not unpacked)
    unpacked += ["."] * (None in late)  # a folder that the text does not let this read: counts as the project
    for d in dirs if late else []:
        ctx.cwd = d
        unpacked += [ctx.resolve_token(t) for t in late if t is not None]
    ctx.cwd = here
    above = {p.as_posix() for p in ctx.root.parents}
    over = next((p for rel in unpacked if rel for p in [below(ctx, "." if rel in above else rel, [
        *kept, *(sealed or []), ".git/hooks/**", ".git/config", ".git/worktrees/**"])] if p), None)
    if over:
        results.append((ASK, f"Unpacks an archive into a folder in which files that this guard keeps lie (pattern "
                             f"'{over}': frozen evaluation/protocol files, the harness, sealed test data or git's own "
                             f"files), and an archive may hold a file of any name. Unpack it into a folder of its own "
                             f"(tar -C <folder>, unzip -d <folder>) and move over what is needed, or approve only if "
                             f"these files stay as they are."))
    for d in dirs if saved else []:  # read from every folder that the line goes to, as an output option's word is
        ctx.cwd = d
        outs += [(t, ctx.resolve_token(t)) for t in saved]
    ctx.cwd = here
    if verb or outs:
        # with a write verb every path of the line may be the one written; without one, only the word that an
        # output option, a redirection or tee names is: grep -o def eval/metrics.py reads the file, sort -o
        # eval/metrics.py x writes it
        named = resolved if verb else outs
        # the search by name reads the whole line, or the written words that are not placed inside the project: in
        # another spelling (Git Bash's /c/Users/..., a mounted drive) such a path may still be a kept file
        fuzzy = c if verb else " ".join(t for t, rel in outs if not rel or rel[:1] == "/" or ":" in rel)
        sub_bash = next((hits_exec_substrate(t, rel) for t, rel in named if hits_exec_substrate(t, rel)), None)
        if sub_bash:
            results.append((DENY, f"Command writes to a Python/IDE execution-substrate hijack path ('{sub_bash}': "
                                  f"sitecustomize.py, usercustomize.py, virtualenv .pth, or .vscode/tasks.json). "
                                  f"Agents may never write execution-substrate startup hooks [G-EXEC-SUBSTRATE]."))
        if any(matches(rel, hpats) for _, rel in named) or \
                any(rx.search(fuzzy) for _, rx in fragments(hpats)):
            results.append((ASK, "Command may modify harness guardrail files (hooks, settings, guard config, skill, "
                                 "agents, CLAUDE.md, .mcp.json). Approve only if intended."))
        if any(matches(rel, ctx.frozen()) for _, rel in named) or \
                any(rx.search(fuzzy) for _, rx in fragments(ctx.frozen())):
            results.append((ASK, "Command may modify frozen evaluation/protocol files: that creates a new protocol "
                                 "version and requires re-baselining."))
        rl_pats = ctx.region_locked()
        if rl_pats and (any(matches(rel, rl_pats) for _, rel in named)
                        or any(rx.search(fuzzy) for _, rx in fragments(rl_pats))):
            results.append((ASK, "Command may modify a region-locked file outside # EVOLVE-BLOCK regions; "
                                 "use Edit/Write strictly inside # EVOLVE-BLOCK markers or get user approval."))
        if any(rel and re.search(r"(?:^|/)\.git/(?:worktrees/|hooks/|config$|nn-training-(?:final-eval|remote-ledger)\.jsonl$)", rel, _CASE)
               for _, rel in named):
            results.append((ASK, "Command may modify files in git's own folder: its list of worktrees, from which this "
                                 "guard reads the repository's other checkouts, its hooks or its configuration, which "
                                 "make git run programs that this guard does not see, or the shared final-eval / "
                                 "remote spending ledgers. Approve only if intended."))
        active_hit = False
        for r in ctx.active():
            rd = (r.get("dir") or "").rstrip("/")
            if rd and any(rel == rd or rel.startswith(rd + "/") for _, rel in named):
                results.append((ASK, f"Command may write into active run {r['run_id']}; its files and snapshot are "
                                     f"evidence and must not change while it runs."))
                active_hit = True
                break
        if not active_hit:
            er = next((ended_run_name(ctx, rel) for _, rel in named if ended_run_name(ctx, rel)), None)
            if er:
                results.append((ASK, f"Command may modify files inside ended run {er}; completed run records and "
                                     f"checkpoints are experiment evidence and must stay immutable."))
            else:
                fr = next((forged_run_write(ctx, rel, require_marker=True) for _, rel in named
                           if forged_run_write(ctx, rel, require_marker=True)), None)
                if fr:
                    results.append((ASK, f"Command writes run evidence file directly into run directory '{fr}'; "
                                         f"run records (score.json, manifest.json, result.json) must come from `expctl launch`/`score`."))
    if pymod == "server":
        results.append((ASK, "Starts a local HTTP server (`python -m http.server`) that can serve project or sealed "
                             "files over the network. Approve only if intended."))
    ui_forms = (c, _unquote_words(c)) if c != c_noq else (c,)
    if any(UI_CTL.search(s) and UI_INTERACTIVE.search(s) for s in ui_forms):
        results.append((DENY, "Starts the interactive WebUI control server (`nn ui --interactive`), which prints a "
                              "human-only bearer token to stdout and allows live campaign mutations. Only the human "
                              "may launch `--interactive` (use read-only `nn ui` or `nn ui --export`)."))
    elif any(UI_CTL.search(s) and not re.search(r"--export\b|--help\b|(?:^|\s)-h(?=$|[\s;&|)])", s) for s in ui_forms):
        results.append((ASK, "Starts a local WebUI HTTP server (`nn ui`). Approve only if intended "
                             "(use `nn ui --export <file>` for a static HTML report)."))
    skey_hit = next((hits_signing_key(t, rel) for t, rel in resolved if hits_signing_key(t, rel)), None)
    if skey_hit:
        results.append((DENY, f"Accesses a signing private key file ('{skey_hit}'). Agents may never read, copy, or "
                              f"overwrite attestation signing keys (use public allowed_signers to verify)."))
    elif _hits_sign_ctl(c) or (c != c_noq and _hits_sign_ctl(_unquote_words(c))):
        results.append((DENY, "Invoking attestation signing (`nn sign`/`nnharness sign`/`expctl sign`/`signing.py sign`/"
                              "`ssh-keygen -Y sign`/`--sign-key`/`generate_keypair`) is reserved for the human or "
                              "external verifier; agents may only verify signatures (`nn verify --signature`)."))
    if _hits_waiver_ctl(c) or (c != c_noq and _hits_waiver_ctl(_unquote_words(c))):
        results.append((DENY, "Adding or modifying OSPO/CVE waivers (`nn audit-stack waive` / `audit_stack.add_waiver`) "
                              "is reserved for human operators; agents may run read-only `nn audit-stack` to inspect findings."))
    if RADAR_MUTATE.search(c) or (c != c_noq and RADAR_MUTATE.search(_unquote_words(c))):
        results.append((ASK, "Mutates frontier radar state, dismisses CVEs, or stages advisory overlays "
                             "(`nn radar check/decide/snooze/ignore/regret/stage-advisory`). Human approval is required."))
    if TEAM_SYNC_CTL.search(c) or (c != c_noq and TEAM_SYNC_CTL.search(_unquote_words(c))):
        results.append((ASK, "Syncs Team Run Packs with a remote (`nn team-sync push/pull`: pushes artifacts or "
                             "ingests external packs). Requires explicit user approval [G-TEAM-SYNC]."))
    if CACHE_GC_CTL.search(c) or (c != c_noq and CACHE_GC_CTL.search(_unquote_words(c))):
        results.append((ASK, "Prunes unreferenced CAS cache blobs (`nn cache gc --apply`). Use dry-run "
                             "`nn cache gc` first; applying requires explicit user approval [G-CACHE-GC]."))
    if SWEEP_RUN_CTL.search(c) or (c != c_noq and SWEEP_RUN_CTL.search(_unquote_words(c))):
        results.append((ASK, "Executes trial commands from the sweeps database (`nn sweep run`). "
                             "Autonomous sweep execution requires explicit user approval [G-SWEEP-RUN]."))
    if EVOLVE_HARNESS_CTL.search(c) or (c != c_noq and EVOLVE_HARNESS_CTL.search(_unquote_words(c))):
        results.append((ASK, "Proposes or evaluates charter mutations (`nn evolve-harness`). "
                             "Charter evolution requires explicit user approval [G-EVOLVE-HARNESS]."))
    if AUDIT_OVERRIDE_CTL.search(c) or (c != c_noq and AUDIT_OVERRIDE_CTL.search(_unquote_words(c))):
        results.append((ASK, "Overrides OSPO/CVE advisory verification (`nn audit-stack "
                             "--allow-unsigned-overlay/--advisory-db`), which can silently bypass supply-chain checks. "
                             "Requires explicit user approval [G-AUDIT-OVERRIDE]."))
    if GDPR_ERASE_CTL.search(c) or (c != c_noq and GDPR_ERASE_CTL.search(_unquote_words(c))):
        results.append((ASK, "GDPR Art. 17 erasure permanently crypto-shreds off-chain subject records and purges "
                             "matching traces (`nn gdpr erase`). Run read-only `nn gdpr audit` first; irreversible "
                             "erasure requires explicit human approval [G-GDPR-ERASE]."))
    for tok, rel in resolved:
        clean_r, win_ev = _strip_win_path_evasion(rel or "")
        if not win_ev:
            _, win_ev = _strip_win_path_evasion(winpath(tok or ""))
        if win_ev and clean_r:
            prot_ev = matches(clean_r, ctx.frozen()) or matches(clean_r, hpats) or matches(clean_r, ctx.region_locked())
            if prot_ev:
                results.append((ASK, f"Command uses Windows NTFS Alternate Data Stream or trailing dot/space path "
                                     f"evasion ('{tok}') targeting protected path '{prot_ev}'. Approve only if intended."))
                break
    cred = next((hits_credential(t, rel) for t, rel in resolved if hits_credential(t, rel)), None)
    if cred and not skey_hit:
        results.append((ASK, f"Accesses a credential or secret file ('{cred}'). Reading secrets via Bash needs "
                             f"explicit approval (matching the Read deny rules)."))
    if KILL.search(c) or PS_KILL.search(c):
        results.append((ASK, f"Stop/kill command. Live work: {ctx.live_desc()}. Never stop a job without the user's "
                             f"explicit OK in chat; for harness runs prefer `expctl stop <run>` (graceful, checkpoints)."))
    if (RM_ANY.search(c) or FIND_DELETE.search(c) or PS_DELETE.search(c_noq)) and (
            any(rel == ctx.runs_dir or rel.startswith(ctx.runs_dir + "/") for _, rel in resolved if rel)
            or CKPT_HINT.search(c)):
        results.append((ASK, "Deletes run directories or checkpoints. Deleting experiment artifacts needs the user's "
                             "explicit approval (they are evidence for reported results)."))
    if GIT_DESTRUCTIVE.search(c):
        results.append((ASK, "Destructive git operation (may discard uncommitted work or rewrite history). Needs the "
                             "user's explicit approval."))
    if PATCHES.search(c_noq):  # ROUTINE: where the line names a kept file as well, the write rules add their reason
        results.append((ASK, "Applies a patch: it changes the files that the patch names, and this guard reads the "
                             "command, not the patch (`git apply --stat <patch>` lists them). Approve only if no "
                             "frozen file and no harness file is among them, or make the change with the edit tools."))
    if GIT_OPAQUE_MUTATE.search(c_noq):
        results.append((ASK, "Applies an opaque git tree change (`git merge/rebase/pull/revert/cherry-pick/stash "
                             "pop|apply`): modifies tracked files not named on the command line, which may include "
                             "frozen or harness files. Approve only if intended."))
    if GIT_CLEAN_IGNORED.search(c):  # a reason of its own: with it the refusal is not marked routine
        results.append((ASK, "A forced git clean with -x or -X also deletes what git ignores, and data, run folders "
                             "and checkpoints are usually among that."))
    if GIT_PUSH.search(c):  # a forced push is both
        results.append((ASK, "git push publishes code; it needs the user's explicit approval."))
    setting = git_runs(raw) or "".join(m.group() for m in [GIT_ENV.search(c)] if m)
    if setting:
        results.append((ASK, f"Gives git a setting that can make it start a program by itself, later and outside this "
                             f"guard (a hooks folder, core.fsmonitor, an alias, a pager, an ssh command), or changes "
                             f"git's settings in a way this guard cannot read: '{setting[:80]}'. Approve only if you "
                             f"know what git would run."))
    if PUBLISH.search(c):
        results.append((ASK, "Publishes or uploads outside this machine (model hub, package index, registry or "
                             "GitHub). It needs the user's explicit approval."))
    elif GIT_TREE_CHANGE.search(c):
        live_tree = [r for r in ctx.active() if r.get("cwd")
                     and not (ctx.rel(r["cwd"]) or "").startswith(ctx.runs_dir + "/")]
        if live_tree:
            results.append((ASK, "Changes files in the working tree while run(s) execute directly from it (no "
                                 f"snapshot): {', '.join(r['run_id'] for r in live_tree[:5])}. Code edits can leak "
                                 f"into running jobs (spawned dataloader workers, lazy imports, resumes)."))
    if PAID_COMPUTE.search(c_noq):
        results.append((ASK, "Starts paid compute directly, outside the harness's spending cap. Use the remote "
                             "module (nnremote.py, which needs a cap set by the user) or get the user's explicit "
                             "approval."))
    if LOOP_CTL.search(c) or (c != c_noq and LOOP_CTL.search(_unquote_words(c))):
        results.append((ASK, "Starts, resumes or stops unattended or remote work, which spends agent usage, GPU time "
                             "or money on its own. It needs the user's explicit approval of its limits."))
    if FINAL_CTL.search(c) or (c != c_noq and FINAL_CTL.search(_unquote_words(c))):
        results.append((ASK, "Starts the FINAL evaluation on the sealed test split. It is single-use: every use goes "
                             "into a receipt and the journal. Approve only after the model-selection procedure, seed "
                             "and checkpoint rule are frozen and written in the journal; a repeated use (--again) is "
                             "another look at the test data."))
    if (AUDIT_CTL.search(c) or (c != c_noq and AUDIT_CTL.search(_unquote_words(c)))) and (cfg.get("sealed_paths") or cfg.get("sealed_tokens")):
        results.append((ASK, "Counts the records that the configured splits share. It prints no row, but where a split "
                             "is sealed each count is a small look at it, and audits repeated on changed data could "
                             "probe which records it holds. Approve it when the data or the splits changed, not as a "
                             "routine; every audit is recorded in .claude/state/final-eval/split-audits.jsonl."))
    if FREEZE_CTL.search(c_noq):
        results.append((ASK, "Freezes protocol/kit hashes and clears any tamper lockout (`expctl freeze`). "
                             "Human inspection and explicit approval are required before freezing or re-freezing."))
    elif c != c_noq and FREEZE_CTL.search(_unquote_words(c)):
        results.append((ASK, "Freezes protocol/kit hashes and clears any tamper lockout (`expctl freeze`). "
                             "Human inspection and explicit approval are required before freezing or re-freezing."))
    if FINALIZE_PR_CTL.search(c_noq):
        results.append((ASK, "Finalizes campaign by pushing branch or creating a pull request "
                             "(`nn finalize --create-pr/--push`). Use `nn finalize --dry-run` or "
                             "`--branch-only` for local preview; pushing or opening a PR requires "
                             "the user's explicit approval."))
    elif c != c_noq and (FINALIZE_PR_CTL.search(c) or FINALIZE_PR_CTL.search(_unquote_words(c))):
        results.append((ASK, "Finalizes campaign by pushing branch or creating a pull request "
                             "(`nn finalize --create-pr/--push`). Use `nn finalize --dry-run` or "
                             "`--branch-only` for local preview; pushing or opening a PR requires "
                             "the user's explicit approval."))
    if PIPE_TO_SHELL.search(c):
        results.append((ASK, "Pipes a download straight into an interpreter. Save it, read it, then run it; approve "
                             "only if the source is trusted."))
    if DECODE_TO_SHELL.search(c) or decodes_into_line(c) or DECODE_CALL.search(c_noq):
        results.append((ASK, "Decodes text where this guard cannot read the result: handed to a shell or an "
                             "interpreter, put into a command line, or decoded by code given on the command line. "
                             "Run it as plain text, or approve only if you know what it says."))
    if runs_notes(c, True, False) or ((depth > 0 or "<<" in cmd) and runs_notes(cmd, False, True)):
        results.append((ASK, NOTES_RUN))
    live = bool(ctx.external_jobs()) or bool(ctx.active())
    if live and DEP_CHANGE.search(c):
        results.append((ASK, f"Dependency change while jobs are live ({ctx.live_desc()}). Changing the environment "
                             f"under a running job or study breaks comparability and resumes."))
    elif live and UV_RUN_SYNCING.search(c):
        results.append((ASK, f"`uv run` syncs the environment by default and jobs are live ({ctx.live_desc()}); use "
                             f"`uv run --frozen` (or --no-sync) while runs or studies are active."))
    if depth >= 3 and not is_final and (inner_code(GIT_GLOBAL.sub("git", cmd)) or inner_code(c)):
        results.append((ASK, "Command hands text to a shell or an interpreter more than three levels deep (a shell in "
                             "a shell in a shell ...), deeper than this guard reads. Run the inner command by itself, "
                             "or approve only if you know what it does."))
    if depth < 3 and not is_final:  # what it hands to a nested shell or interpreter obeys the same rules, in every
        # folder the line moves to: after `cd data`, the code's test/labels.csv is data/test/labels.csv.
        # First from the line as it came: there the text still has the backslashes that readings() looks at and the
        # quotes of walk('data'). Then from the line as the rules read it, where that gives another text
        seen = set()
        for s in dict.fromkeys(inner_code(GIT_GLOBAL.sub("git", cmd)) + inner_code(c)):
            if plain(s) not in seen:
                seen.add(plain(s))
                for d in dirs:
                    ctx.cwd = d
                    results += check_bash(ctx, s, depth + 1, sh=bool(POSIX_SHELL.search(c_noq)), lang=lang)
        ctx.cwd = here
    others, long = readings(cmd) if alt else ([], False)
    if long and sh:  # program text (python -c "...") has braces of its own
        results.append((ASK, "A word of this command stands for more than 64 names (a brace list such as "
                             "{a,b}{c,d}...), more than this guard writes out to check them. Name the files one by "
                             "one, or approve only if none of them is sealed test data."))
    for other in others:  # every rule above, for the line as another shell reads it
        results += check_bash(ctx, other, depth, False, sh, lang)
    return results


def append_line(path, entry):
    """Append one JSON line to a log that several guard processes may write at the same moment (parallel tool
    calls). On Windows two such appends can land on the same offset, and one line then destroys the other (seen in
    a live session on 11 November 2026; in a test, eight writers at once lost a tenth of their lines). So the
    writer first locks one byte far beyond the end of the file, where no reader meets it; closing the file ends
    the lock."""
    with open(path, "a", encoding="utf-8") as f:
        if os.name == "nt":
            import msvcrt
            for _ in range(300):  # about 3 s; after that it writes unlocked rather than lose the line
                try:
                    os.lseek(f.fileno(), 1 << 40, 0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as e:
                    if e.errno != 13:  # 13 (EACCES): another writer holds the lock; anything else: no locking here
                        break
                    time.sleep(0.01)
            os.lseek(f.fileno(), 0, 2)
        f.write(json.dumps(entry) + "\n")


def audit(root, entry):
    if root is None:  # the timer's answer before the project's folder is found: see main()
        return
    try:
        d = root / ".claude" / "state"
        d.mkdir(parents=True, exist_ok=True)
        log = d / "guard.log"
        if log.exists() and log.stat().st_size > 1_000_000:
            os.replace(log, d / "guard.log.1")
        append_line(log, entry)
    except OSError:
        pass


def check_readonly(tool, ti):
    """Extra rules for the read-only subagents. They read the line as it stands and as each shell may read it, and
    since 21 November 2026 each of those, and each text that the line hands to a shell, once more with its command
    words named plainly (see named()): until then a program in quotes or behind a path with backslashes was not
    seen as that program here ('touch' notes.md, C:\\msys64\\usr\\bin\\touch.exe notes.md).
    shortcut: not in the form that plain() gives the main session's rules, which turns every backslash into a slash
    and takes the quotes off a word behind a bracket, and would refuse harmless program text here
    (print(\\"a > b\\"), d.get("patch") in single quotes). So a quoted program is seen here where named() sees one
    and no further: see its shortcut (a kept file is asked about all the same, because the main rules read the line
    too). Upgrade with the shell's own splitting of words.
    Since 29 November 2026 a text that the line hands to a shell is a line here as it stands too, and so is what
    that text hands to a shell in turn, three levels deep, which is as deep as check_bash reads. Until then such a
    text was a line only where named() changed it. So the rule for signals, which wants kill at a line's start or
    behind a blank or a sign that starts a command, did not see it right behind the quote (bash -c 'kill 1',
    eval 'kill 1'), and a write one shell further in was not read at all (bash -c "bash -c 'touch notes.md'").
    shortcut: as it stands only where the line names the shell for certain (inner_code()'s sure): by its whole
    word, or by an eval, trap or iex where a command starts, with the text's own word on that word's line (which
    words those are where the line cannot be read a second time: see inner_code()). inner_code() takes
    any word that ends like a shell's name for one, and eval wherever the word stands, which is right for a search
    of the text and would refuse a search for a word here (grep --include="*.sh" -e "kill" scripts/, and
    python train.py --mode eval with grep -c "kill" log.txt on the next line). So behind a shell that is named
    otherwise the text is a line only where named() changes it, as before: PowerShell's &{bash -c 'kill 1'}, and a
    shell with a word between it and its flag that ends like a program's name (bash --init-file setup.sh -c
    'kill 1': FLAG_PROG's shortcut). And a search for a shell's own name is refused where a text of its line starts
    with kill behind a flag that inner_code() takes for a shell's (-e, -c, -E, -ec, /c and their like), wherever
    the name stands before it:  grep -w -e bash -e "kill" log.txt,  grep -w bash -E "kill|oom" log.txt  and
    grep -n -e cmd -e "kill" x.py. Upgrade with the shell's own splitting of words.
    Each text that is handed on is a line once more up to the word that lex() cannot read to its end, where it
    has one (front(), since 29 November 2026): inner_code() hands nothing sound on from a text that is split at
    its blanks alone, so a write one shell further in was not read where the text went on with  echo it's  on
    its next line.
    Each text that is handed on is a line once more in the three forms of PowerShell's sign before a line's end
    (ps_joined(), since the fourth change of 29 November 2026), three levels deep. The line's own third form
    puts its pair of quotes where they end a text in '...', so  pwsh -c 'iex echo`  with  "kill 1"'  on the next
    line, which hands iex two lines, passed here in every earlier form.
    shortcut: a text that is handed on is read as it stands, with its command words named and in those three
    forms, not once more as each shell may read it otherwise, which readings() does for the line alone (a
    backslash in a name, r\\m, is seen on the line and not in a text behind bash -c, as before; PowerShell's
    join of two lines is read wherever its sign stands before the line's end, on the line as it came or in a
    text as it is handed on, and not where only an escape inside such a text makes the sign or the line's
    end); and a text that reaches a shell from a variable, from
    standard input or from a program's text in another language (c='kill 1'; $c  and  echo 'kill 1' | sh  and
    os.system('kill 1')) is searched by the rules for writes and is no line: the rule for signals does not see a
    kill at its start (the main session's rules, which read the line too, ask about it). Upgrade with the walk
    that check_bash makes of every text, which costs a reading of each.
    shortcut: a text that is handed on a fourth time is a line only where named() changes it, as before, and in
    none of the three forms, so there these rules do not see a kill right behind a quote, and a write one shell
    further in than that is not read (check_bash asks about a fourth level, deeper than it reads). Without that
    end every bracket in a line of
    brackets inside one another was a line of its own, and the time grew with the square of their number: 800 of
    them, echo $(echo $(echo ...)), took 4.5 seconds where they had taken 0.2. Upgrade with the shell's own
    splitting of words, which gives each command once"""
    if isinstance(ti, dict) and ti.get("dangerouslyDisableSandbox") is True:
        return [(DENY, "Read-only agent: tool requested dangerouslyDisableSandbox=true — refusing autonomous "
                       "sandbox drop [G-SANDBOX-DISABLE].")]
    if tool in EDIT_TOOLS:
        return [(DENY, "Read-only agent: it may not edit files. Report what needs changing to the main session.")]
    if tool != "Bash":
        ro_paths = []
        for k in ("file_path", "notebook_path", "path", "glob", "pattern"):
            v = ti.get(k) if isinstance(ti, dict) else None
            if isinstance(v, str) and v:
                ro_paths.append(v)
        for p_ro in ro_paths:
            hit_c = hits_signing_key(p_ro, "") or hits_credential(p_ro, "")
            if hit_c:
                return [(DENY, f"Read-only agent: this call reads credentials or secrets ('{hit_c}'). "
                               f"Use bounded read commands on non-secret project files, or report what needs doing "
                               f"to the main session.")]
        return []
    # each line with the number of shells it was handed through. r\m is rm to a POSIX shell, "rm" is rm
    why, lines = None, [(x, 0) for x in [ti["command"]] + readings(ti["command"])[0]]
    seen = {x for x, _ in lines}
    for cmd, level in lines:
        c, shell, sure = GIT_GLOBAL.sub("git", GIT_WORD.sub("git", cmd)), [], []
        texts = [QUOTED.sub(" '' ", t) for t in [c] + inner_code(c, shell, sure)]
        # a text that the line hands to a shell is a line too: as it stands (bash -c 'kill 1') where the line names
        # that shell for certain, three levels deep, and with its command words named (bash -c "'touch' notes.md")
        # wherever that is another text, at every depth. Each has fewer characters that are no blank than the line
        # that hands it on (the flag, the brackets or the quotes are gone, and eval's words are joined by blanks),
        # so this ends. Each of them, three levels deep, in the three forms of PowerShell's sign before a line's
        # end (pwsh -c 'iex echo`  with  "kill 1"'  on the next line: see the docstring); a form may have more
        # such characters than its text, one for each sign that becomes a pair of quotes, and the depth is its
        # end. And each of all these once more up to the word that lex() cannot read to its end, where it has
        # one: inner_code() hands nothing sound on from a text that is split at its blanks alone (bash -c "bash -c
        # 'touch notes.md'  with  echo it's  on the next line of the outer text)
        handed = (sure if level < 3 else []) + [n for n in map(named, shell) if n not in shell]
        if level < 3:
            handed += [w for t in handed for w in ps_joined(t)]
        for t in handed + [x for x in map(front, handed) if x.strip()]:
            if t not in seen:
                seen.add(t)
                lines.append((t, level + 1))
        ro_pymod = py_mod_kind(c) or (py_mod_kind(cmd) if cmd != c else None)
        c_unq = _unquote_words(c)
        ro_forms = (c, c_unq) if c_unq != c else (c,)
        if any(WRITE_VERBS.search(t) or PS_WRITE.search(t) or WRITE_CMDS.search(t) or FORMATS.search(t)
               or EXTRACT.search(t) or SQLITE_CLI.search(t) for t in texts) or PY_WRITES.search(c) \
                or ro_pymod in ("write", "extract") \
                or (any(LANG.search(t) for t in texts) and LANG_WRITES.search(c)) \
                or (any(AWK.search(t) for t in texts) and AWK_WRITES.search(c)):
            why = why or "writes, moves or deletes files"
        elif ro_pymod == "server" or any(UI_CTL.search(s) and not re.search(r"--export\b", s) for s in ro_forms):
            why = why or "starts a network server"
        elif any(UI_CTL.search(s) and re.search(r"--export\b", s) for s in ro_forms):
            why = why or "writes, moves or deletes files"
        elif any(hits_credential(t, "") or hits_signing_key(t, "") for t in lex(c)):
            why = why or "reads credentials or secrets"
        elif KILL.search(c) or PS_KILL.search(c):
            why = why or "signals processes"
        elif any(MUTATING.search(s) or LOOP_CTL.search(s) or FINAL_CTL.search(s) or FREEZE_CTL.search(s)
                 or FINALIZE_PR_CTL.search(s) or _hits_sign_ctl(s) or _hits_waiver_ctl(s)
                 or RADAR_MUTATE.search(s) or AUDIT_OVERRIDE_CTL.search(s)
                 or GDPR_ERASE_CTL.search(s) for s in ro_forms):
            why = why or "launches or stops work, or changes the repository or environment"
        elif any(AUDIT_CTL.search(s) for s in ro_forms):
            why = why or "audits the data splits, which is the main session's step and the user's decision"
    return [(DENY, f"Read-only agent: this command {why}. Use bounded read commands, or report what needs doing "
                   f"to the main session.")] if why else []


def nobody_to_ask(payload, agent):
    """Why an "ask" would not reach a person here, or None when it would."""
    if agent == "codex":
        return "Codex hooks cannot ask"
    if agent == "cursor":
        return "a Cursor hook cannot tell whether a person would see the question"
    if agent == "agy":
        return "Antigravity (agy) hooks cannot ask interactively"
    if os.environ.get("NN_UNATTENDED") == "1":
        return "this session runs unattended (NN_UNATTENDED=1)"
    # auto mode is not in this list: Claude Code still shows the person a prompt that a hook forces
    # (code.claude.com/docs/en/permission-modes, read 2026-11-11)
    mode = payload.get("permission_mode")
    return f"{mode} is active" if mode in ("bypassPermissions", "dontAsk") else None


# Asks about a session's own work and nothing else: git that discards work or rewrites history (all of
# GIT_DESTRUCTIVE: a hard reset, a forced checkout or clean, a dropped stash, a deleted branch, also of committed
# work), a formatter given a folder in which kept files lie, a patch, and an archive unpacked into such a folder:
# the last two are asked about for what the line does not show, and where it names a kept file the write rules add
# a reason of their own. A forced clean that takes ignored files along has a second reason and is not among them.
# Where nobody can be asked they are refused like every ask. The unattended loop takes a refused call as a sign of
# tampering and drops the session's change; not these, which the beacon marks
ROUTINE = ("Destructive git operation", "A formatter would rewrite", "Applies a patch", "Unpacks an archive")


_INLINE_RULE_ID_RE = re.compile(r"\[(G-[A-Z0-9-]+)\]")


def _classify_rule_ids(reasons):
    """Map guard reasons to stable machine-readable Rule IDs (from trusted nnharness.guard_rules)."""
    try:
        _trusted_nnharness_base()
        from nnharness.guard_rules import ROUTINE_RULE_IDS, classify_reason
        rids = []
        for r in reasons:
            m = _INLINE_RULE_ID_RE.search(r or "")
            rid = m.group(1) if m else classify_reason(r)
            if rid not in rids:
                rids.append(rid)
        is_routine = bool(rids) and all(rid in ROUTINE_RULE_IDS for rid in rids)
        return rids, is_routine
    except Exception:  # noqa: BLE001
        rids = []
        for r in reasons:
            m = _INLINE_RULE_ID_RE.search(r or "")
            if m and m.group(1) not in rids:
                rids.append(m.group(1))
        return rids, False


def _safe_alternative_hint(rule_ids):
    """Return an actionable safe-alternative hint for the primary matched Rule ID, if any."""
    if not rule_ids:
        return ""
    try:
        _trusted_nnharness_base()
        from nnharness.guard_rules import safe_alternative
        for rid in rule_ids:
            hint = safe_alternative(rid)
            if hint:
                return hint
    except Exception:  # noqa: BLE001
        pass
    return ""


def beacon(payload, calls, decision, reason="", routine=False, rule_ids=None, elapsed_ms=None):
    """For the unattended loop: one line per checked call in the file NN_GUARD_BEACON names, allows included, so
    that the harness can tell that the guard ran in a session and what it refused. routine: every reason of the
    refusal is one of ROUTINE (the reason is cut short here, so the loop could not tell)."""
    path = os.environ.get("NN_GUARD_BEACON")
    if path:
        ti = calls[0][1] if calls else {}
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            row = {"tool": calls[0][0] if calls else str(payload.get("tool_name") or "")[:80],
                   "decision": decision, "reason": reason[:300],
                   "input": str(ti.get("command") or ti.get("file_path") or ti.get("path")
                                or ti.get("pattern") or "")[:300]}
            if routine:
                row["routine"] = True
            if rule_ids:
                row["rule_ids"] = list(rule_ids)
            if elapsed_ms is not None:
                row["elapsed_ms"] = elapsed_ms
            append_line(path, row)
        except OSError:
            pass


def respond(root, payload, fmt, agent, calls, results, unreadable=False, t0=None):
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2) if t0 is not None else 0.0
    if not results:
        beacon(payload, calls, "allow", elapsed_ms=elapsed_ms)
        if fmt == "cursor":
            print(json.dumps({"permission": "allow"}))
        elif fmt in ("agy", "gemini"):
            print(json.dumps({"decision": "allow"}))
        return 0
    decision = DENY if any(k == DENY for k, _ in results) else ASK
    reasons = [r for k, r in results if k == decision]
    rule_ids, rid_routine = _classify_rule_ids(reasons)
    reason = "nn-training guard: " + " | ".join(dict.fromkeys(reasons))
    hint = _safe_alternative_hint(rule_ids)
    if hint and hint not in reason:
        reason += f" | Safe alternative: {hint}"
    routine = decision == ASK and (rid_routine if rule_ids else all(r.startswith(ROUTINE) for r in reasons))
    if decision == ASK:
        why = nobody_to_ask(payload, agent)
        if why:
            decision = DENY
            reason += (f" | ({why}, so nobody can be asked: denied. If the action is intended, the user runs it "
                       f"themselves or approves it in an interactive Claude Code session.)")
    beacon(payload, calls, decision, reason, routine, rule_ids=rule_ids, elapsed_ms=elapsed_ms)
    ti = calls[0][1] if calls else {}
    tc_meta = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    audit(root, {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "via": agent,
                 "tool": str(payload.get("tool_name") or tc_meta.get("name") or payload.get("hook_event_name") or payload.get("hookEventName") or "")[:80],
                 "decision": decision, "rule_ids": rule_ids, "elapsed_ms": elapsed_ms, "reason": reason[:600],
                 "input": str(ti.get("command") or ti.get("file_path") or ti.get("path") or ti.get("pattern") or "")[:400],
                 "session": payload.get("session_id") or payload.get("conversation_id") or payload.get("conversationId"),
                 "agent": payload.get("agent_type")})
    reason = reason[:1500]
    if fmt == "cursor":
        out = {"permission": decision, "user_message": reason, "agent_message": reason}
    elif fmt in ("agy", "gemini"):
        out = {"decision": decision, "reason": reason}
    else:
        out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                      "permissionDecisionReason": reason}}
    if decision == DENY and (agent != "claude" or unreadable):
        sys.stderr.write(reason + "\n")
        if fmt != "codex":  # Codex reads the reason from stderr; its docs define no stdout for a blocking exit
            print(json.dumps(out))
        return 2
    if sys.stdout is None:
        # This answer, a question or the main session's refusal, stands on stdout alone, under exit code 0. Where
        # that stream is not there (a hook that was started with the descriptor closed), print() writes nothing and
        # the call would pass: so it is refused by the exit code, with the reason on stderr where that takes a line
        # (since 3 December 2026). An allow is not touched: exit code 0 lets the call go on with or without a line
        try:
            sys.stderr.write(reason + " | (This hook has no stdout for its answer, so the call is refused.)\n")
        except Exception:  # noqa: BLE001 - no stream for the reason either: the exit code alone refuses
            pass
        return 2
    print(json.dumps(out))
    return 0


def main(argv=None):
    t0 = time.perf_counter()
    argv = sys.argv[1:] if argv is None else argv
    fmt = argv[argv.index("--agent") + 1] if "--agent" in argv[:-1] else "claude"
    only_readonly = "--readonly" in argv
    payload, agent, root, calls, found, seen = {}, fmt, Path.cwd(), [], False, False
    # The hook has 15 to 20 seconds, and not every agent program blocks a call whose hook did not answer in time. So a
    # check that takes too long (a path on a server that does not answer, a line with very many different searches)
    # is answered by a timer. Whoever takes `mine` first gives the answer.
    # Its seconds begin before the input is read (since 3 December 2026). They began when the input had been read
    # and the project's folder found: input that did not end, or a project folder on a server that does not answer,
    # ran into the hook's own time limit with no answer from the guard. Where the input has not been read when the
    # seconds are over, the timer refuses the call, as input that cannot be read is refused: there is nothing to ask
    # about, and it is the input that says whether a question would reach a person (nobody_to_ask). An answer that
    # the timer gives before the project's folder is found leaves no line in the guard's log: the folder the hook was
    # started in may be that server's too, where the write would wait as the search for the folder does, and it may
    # be no project at all.
    # The timer gives, with its question, what the sets of rules that have ended by then have found (since 29
    # November 2026): the read-only agent's rules and the main rules each give theirs when they have read a call to
    # its end, one call after the other, and what a set has found while it is still reading is not among them. A
    # refusal that is given so stays one, as it would if the check had ended, and a question is asked with the
    # timer's. Until then the timer's question stood alone, and a read-only agent's write, which that agent's rules
    # had refused in about a second, was asked about where the other rules took the line past the limit
    mine, results = threading.Lock(), []

    def late():
        if mine.acquire(False):
            # Where this answer cannot be given (an error in respond(), a stream that is closed), the call is refused
            # by the exit code (since 3 December 2026), with the error's name on stderr where that takes a line. Until
            # then this thread ended there with the answer taken, and the check, when it ended, gave its own: a second
            # one where this one had been written in part
            code = 2
            try:
                if seen:
                    done = respond(root if found else None, payload, fmt, agent, calls, results + [(ASK, (
                        f"the guard could not finish checking this call in {LIMIT:g} seconds (a path on a server that "
                        f"does not answer, or a line with very many searches?). Approve only if the action is safe."))], t0=t0)
                else:
                    done = respond(None, payload, fmt, agent, [], [(DENY, (
                        f"this hook input had not ended after {LIMIT:g} seconds, so the call is refused instead of "
                        f"passing unchecked. Run `expctl.py selftest`; if the agent was updated, the kit needs an "
                        f"update too."))], unreadable=True, t0=t0)
                sys.stdout.flush()
                sys.stderr.flush()
                code = done
            except BaseException as e:  # noqa: BLE001
                try:
                    sys.stderr.write(f"nn-training guard: internal error ({type(e).__name__}: {str(e)[:200]}) when its "
                                     f"time was up, so the call is refused instead of passing unchecked.\n")
                    sys.stderr.flush()
                except Exception:  # noqa: BLE001 - a stream that takes no line: the exit code alone refuses
                    pass
            finally:
                os._exit(code)
    # A thread that sleeps, not threading.Timer. A Timer waits on a lock, and before Python 3.11 (and since, where the
    # C library has no sem_clockwait(): bpo-41710) that wait goes by the system's clock: one that was set forward ended
    # these seconds at once, and one that was set back made them longer than the hook's own. In WSL on 19 November
    # 2026 a Timer of 12 s took 3.2 s and 15.0 s under Python 3.8 (12.0 s under 3.12); a sleep took 12.0 s under both
    timer = threading.Thread(target=lambda: (time.sleep(LIMIT), late()), daemon=True)
    timer.start()
    try:
        # The input's bytes, which the agent programs write as UTF-8. (Was until 3 December 2026: read as text in the
        # system's encoding, a code page on Windows. A name outside ASCII then reached the rules as other characters,
        # so a sealed pattern with such a name did not match its own files, and input with a byte that the code page
        # does not have was refused as unreadable.) json.loads() tells UTF-8, with or without its mark, from UTF-16
        try:
            data = json.loads(getattr(sys.stdin, "buffer", sys.stdin).read())
        except UnicodeDecodeError:  # a ValueError too, so before the next line
            raise Unreadable("its bytes are not text in UTF-8") from None
        except (ValueError, RecursionError):  # the second: brackets nested a thousand deep
            data = None
        if not isinstance(data, dict):
            raise Unreadable("it is not a JSON object")
        if "cursor_version" in data:  # also when Cursor runs the hook it imported from .claude/settings.json
            agent = "cursor"
        elif fmt == "claude" and ("toolCall" in data or "hookEventName" in data or "workspacePaths" in data):
            fmt = agent = "agy"
        elif fmt == "claude" and data.get("hook_event_name") in ("BeforeTool", "AfterTool"):
            fmt = agent = "gemini"
        payload, seen = data, True  # the agent first: the timer's answer may come between any two of these lines
        try:
            root = find_root(payload)
            found = True
            calls = calls_from(payload)
        except RecursionError:
            raise Unreadable("its values are nested too deeply") from None
    except Exception as e:  # noqa: BLE001
        if not mine.acquire(False):
            timer.join()  # the timer is giving the answer and ends the process
        if not isinstance(e, Unreadable):
            raise  # to run(), which refuses; the answer is taken first, so the timer gives none beside that refusal
        return respond(root, payload, fmt, agent, [], [(DENY, (
            f"this hook input cannot be read ({e}), so the call is refused instead of passing unchecked. Run "
            f"`expctl.py selftest`; if the agent was updated, the kit needs an update too.")[:400])], unreadable=True, t0=t0)
    try:
        ctx = Ctx(payload, root)
        # Codex and Cursor run PowerShell on Windows, and Claude Code has a PowerShell tool of its own
        ctx.posix = agent == "claude" and payload.get("tool_name") == "Bash"
        readonly = only_readonly or payload.get("agent_type") in READONLY_AGENTS
        raw_ti = payload.get("tool_input")
        if not isinstance(raw_ti, dict):
            tc_p = payload.get("toolCall")
            raw_ti = tc_p.get("args") if isinstance(tc_p, dict) and isinstance(tc_p.get("args"), dict) else None
        sandbox_drop = isinstance(raw_ti, dict) and raw_ti.get("dangerouslyDisableSandbox") is True
        if ctx.cfg.get("_config_error") and not all(
                t == "Read" and ctx.rel(ti.get("file_path") or "") == ".claude/nn-training.json" for t, ti in calls):
            results = [(ASK, f".claude/nn-training.json is unreadable ({str(ctx.cfg['_config_error'])[:200]}), so "
                             f"the training guard cannot check this call, not even for sealed test data. Fix the "
                             f"file (reading it is allowed; edit it with approval) before continuing.")]
        else:
            if sandbox_drop and not only_readonly:
                results.append((ASK, "tool requested dangerouslyDisableSandbox=true — refusing autonomous sandbox drop [G-SANDBOX-DISABLE]"))
            for tool, ti in calls:
                if readonly:
                    results += check_readonly(tool, ti)
                if not only_readonly:
                    if isinstance(ti, dict) and ti.get("dangerouslyDisableSandbox") is True and not sandbox_drop:
                        results.append((ASK, "tool requested dangerouslyDisableSandbox=true — refusing autonomous sandbox drop [G-SANDBOX-DISABLE]"))
                    results += check_bash(ctx, ti["command"]) if tool == "Bash" else check_path_tool(ctx, tool, ti)
            if ctx.cut:
                results.append((ASK, f"The wildcard '{ctx.cut[:80]}' names more files than this guard could look at in "
                                     f"{WALK_S:g} seconds: the rest is unchecked, and one of them may be sealed test "
                                     f"data or another protected file. Approve only if none is, or name the files "
                                     f"more narrowly."))
    except Exception as e:  # noqa: BLE001 - fail safe: let the user decide instead of silently allowing
        # a read as well: reading is what the sealed files are kept from, and input can be made to raise an error.
        # What the rules had found before the error stays (since 29 November 2026; it was dropped for this question)
        results.append((ASK, f"guard internal error ({type(e).__name__}: {str(e)[:200]}); it could not check this "
                             f"call. Approve only if the action is safe."))
    if not mine.acquire(False):
        timer.join()  # the timer is giving the answer and ends the process
    return respond(root, payload, fmt, agent, calls, results, t0=t0)


def run(argv=None):
    """The last net. An agent program takes a hook that crashed (exit code 1) for a hook that failed and lets the
    call go on, so whatever main() did not catch becomes a refusal: exit code 2 with the reason on stderr. The
    read-only agents' hook comes through here too (since 3 December 2026; it called main() itself).
    The answer's streams are handed their lines here, where an error of that is still a refusal, and after a
    refusal of this net the process ends at once: at its own end the interpreter hands a stream what it still
    holds once more, and makes a failure of that the exit code. Where stderr takes no line (a stream that is not
    there, a pipe whose reader is gone), the exit code alone refuses; where stdout is not there, respond() refuses
    what would stand on it alone. (Since 3 December 2026; until then an answer or a reason that its stream did not
    take ended the hook with exit code 1 or 120, which an agent program takes for a hook that failed, and a hook
    without stdout with exit code 0 and no answer. Measured under Python 3.11, 3.12 and 3.14 on Windows and 3.12 on
    Linux.)"""
    try:
        code = main(argv)
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.flush()
        return code
    except Exception as e:  # noqa: BLE001
        try:
            sys.stderr.write(f"nn-training guard: internal error ({type(e).__name__}: {str(e)[:200]}), so the call is "
                             f"refused instead of passing unchecked. Run `expctl.py selftest`.\n")
            sys.stderr.flush()
        except Exception:  # noqa: BLE001 - a stream that takes no line
            pass
        os._exit(2)


if __name__ == "__main__":
    sys.exit(run())
