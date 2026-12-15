"""Command classification — deciding what a proposed command is allowed
to be, before anything runs it.

This module never executes anything. It takes an argv list and returns a
verdict. `app/coding/runner.py` executes; keeping the two apart means the
decision can be tested exhaustively without a single process being
spawned, and means there is exactly one place to read to find out what is
permitted.

**argv, never a string.** A command is a list of arguments. There is no
parsing of a command line here, because there is no command line: nothing
in Coding Workspace ever builds a shell string, so shell metacharacters
have no meaning to defend against. `;`, `&&`, `|`, `>` and backticks are
literal characters in an argument, and an argument containing them is
still refused — not because they would be interpreted, but because a
proposal containing them means the model believed it was writing a shell
line, and acting on a misunderstanding that large is not safe even when
it is technically inert.

**Three tiers, and the third is not "ask harder".**

* AUTO — intrinsically read-only commands only. Approvals are one-shot
  capabilities consumed by the agent layer, never a persistent tier.
* APPROVAL — real consequences: network, installs, commit, deletion,
  anything unrecognised.
* BLOCKED — never, in this pass, at any approval level. A user cannot
  approve `powershell -c ...` here, because a coding workspace that can
  run arbitrary PowerShell is not a coding workspace, it is a remote
  shell with extra steps.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Sequence

from pathlib import PurePosixPath

from app.coding.workspace import is_protected
from app.core.models import RiskLevel


class CommandTier(str, Enum):
    AUTO = "auto"
    APPROVAL = "approval"
    BLOCKED = "blocked"


@dataclass
class Verdict:
    tier: CommandTier
    reason: str
    risk: RiskLevel
    # What the user must be told before approving, when approval applies.
    disclosure: Dict[str, object] = field(default_factory=dict)

    @property
    def allowed_without_approval(self) -> bool:
        return self.tier is CommandTier.AUTO

    def as_dict(self) -> dict:
        return {
            "tier": self.tier.value,
            "reason": self.reason,
            "risk": self.risk.value,
            "disclosure": self.disclosure,
        }


# --------------------------------------------------------------------------
# Programs that may never be run from Coding Workspace in this pass.
#
# Matched on the executable's stem, case-insensitively, so `PowerShell.EXE`,
# `powershell`, and `C:\...\powershell.exe` are the same thing.
# --------------------------------------------------------------------------
BLOCKED_PROGRAMS = frozenset({
    # Shells and interpreters-as-shells
    "powershell", "pwsh", "cmd", "command", "wscript", "cscript", "bash",
    "sh", "zsh", "dash", "ksh", "csh", "fish", "busybox",
    # Remote execution / privilege
    "psexec", "psexec64", "runas", "sudo", "su", "gsudo", "elevate",
    "winrs", "wmic", "at", "schtasks", "sc", "net", "net1",
    # System modification
    "reg", "regedit", "regedt32", "bcdedit", "diskpart", "format",
    "vssadmin", "wbadmin", "cipher", "takeown", "icacls", "cacls",
    "netsh", "firewall", "defender", "mpcmdrun", "secedit", "gpupdate",
    "shutdown", "logoff", "tsdiscon",
    # Credential access
    "cmdkey", "vaultcmd", "mimikatz", "lsass",
    # Network reach / scanning
    "nmap", "masscan", "netcat", "nc", "ncat", "telnet", "ssh", "scp",
    "sftp", "rsync", "ftp", "tftp", "curl", "wget", "iwr", "invoke-webrequest",
    # Destructive file operations outside the patch engine
    "del", "erase", "rd", "rmdir", "rm", "move", "robocopy", "xcopy",
    "attrib", "fsutil",
    # Process control not owned by this task
    "taskkill", "tskill", "kill", "pkill", "killall",
    # Signed Windows binaries whose documented behaviour includes fetching
    # a remote file and executing it. These are not "system tools JARVIS
    # has no use for" like the entries above; they are the specific
    # programs an attacker reaches for *because* they are already present
    # and already trusted, and each one is a way to run code that never
    # appeared in an argv this module classified. `certutil -urlcache -f
    # <url> out.exe` is a download; `rundll32`, `mshta` and `regsvr32`
    # each execute arbitrary code from a file or a URL.
    "rundll32", "certutil", "bitsadmin", "mshta", "regsvr32", "installutil",
    "odbcconf", "msiexec", "forfiles", "pcalua", "wusa", "conhost",
    "explorer", "msdt", "cmstp", "hh", "ieexec",
})

# Programs that are legitimate development tools.
KNOWN_TOOLCHAIN = frozenset({
    "node", "npm", "npx", "pnpm", "pnpx", "yarn", "bun", "bunx", "deno",
    "python", "python3", "py", "pip", "pip3", "uv", "poetry", "pipenv",
    "pytest", "ruff", "black", "mypy", "pyright", "flake8", "isort",
    "tsc", "eslint", "prettier", "vite", "vitest", "jest", "webpack",
    "rollup", "esbuild", "swc", "playwright",
    "git",
})

# Git subcommands that only read. Anything not here needs approval, and a
# few are blocked outright further down.
GIT_READ_ONLY = frozenset({
    "status", "diff", "log", "show", "branch", "remote", "rev-parse",
    "ls-files", "ls-tree", "worktree", "config", "describe", "shortlog",
    "blame", "cat-file", "symbolic-ref", "stash",
})

# Git operations that are refused in this pass whatever the user approves,
# because each of them can destroy work that was never JARVIS's to destroy,
# or reaches a remote.
GIT_BLOCKED = frozenset({
    "push", "merge", "rebase", "reset", "clean", "checkout", "switch",
    "restore", "cherry-pick", "revert", "filter-branch", "filter-repo",
    "gc", "prune", "reflog", "am", "apply", "clone", "fetch", "pull",
    "submodule", "remote-add", "update-ref", "daemon", "credential",
})

# `git remote` and `git branch` read harmlessly and write destructively,
# so the subcommand alone cannot decide. These are the second words that
# turn each of them into something §6 forbids: changing where the
# repository points, and deleting a branch.
GIT_REMOTE_MUTATIONS = frozenset({"add", "set-url", "remove", "rm", "rename", "prune",
                                  "set-branches", "set-head",
                                  # `git remote update` is a fetch from every
                                  # remote, and `fetch` is blocked.
                                  "update"})
# Matched case-sensitively against the raw argument: `-c` copies a branch
# and `-C` force-copies over an existing one, which is the same distinction
# as `-d` and `-D`, and lower-casing the argv used to erase it.
GIT_BRANCH_DESTRUCTIVE = frozenset({"-d", "-D", "--delete", "-m", "-M", "--move",
                                    "-C", "--force", "-f", "-u", "--set-upstream-to"})

# `git branch` options that only shape a listing. Anything else — and any
# bare name, which *creates* a branch — is not a read.
GIT_BRANCH_LIST_FLAGS = frozenset({
    "-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "-l", "--list",
    "--show-current", "--color", "--no-color", "--column", "--no-column",
    "-i", "--ignore-case", "--omit-empty",
})
# Listing options whose value is a commit or a pattern, so the positional
# argument after them is a filter rather than the name of a new branch.
GIT_BRANCH_FILTER_FLAGS = frozenset({
    "--contains", "--no-contains", "--merged", "--no-merged", "--points-at",
})

# Options that turn an otherwise read-only Git command into something that
# writes a file, runs a program the repository's configuration names, or
# reads outside the repository. `git diff --output=x` writes x; `--ext-diff`
# and `--textconv` run external programs; `--no-index` compares arbitrary
# paths, including ones outside the project boundary.
GIT_UNSAFE_READ_OPTIONS = ("--output", "--ext-diff", "--textconv", "--no-index",
                           "--open-files-in-pager", "--exec")

# `git config` verbs (the newer subcommand form) and flags that write.
GIT_CONFIG_WRITES = frozenset({
    "set", "unset", "edit", "rename-section", "remove-section", "replace-all",
    "-e", "--edit", "--add", "--unset", "--unset-all", "--replace-all",
    "--rename-section", "--remove-section",
})

# `git config` reads that print many values at once. A global or system
# configuration can hold a token inside a URL (`url.<x>.insteadOf`) or a
# credential helper's arguments, and redaction of arbitrary values is
# best-effort, so a listing asks; reading one named key stays automatic.
GIT_CONFIG_LISTINGS = frozenset({
    "-l", "--list", "--get-regexp", "--get-all", "--get-urlmatch",
    "list",
})

# `git cat-file` options that print only an object's type, size or
# existence. Anything else prints the object itself.
GIT_CAT_FILE_METADATA = frozenset({"-t", "-s", "-e", "--batch-check"})

# `git stash` verbs that destroy stashed work outright.
GIT_STASH_DESTRUCTIVE = frozenset({"drop", "clear"})

# Package-manager subcommands that install, i.e. execute third-party code.
INSTALL_SUBCOMMANDS = frozenset({
    "install", "i", "add", "ci", "update", "upgrade", "remove", "uninstall",
    "link", "unlink", "dlx", "create", "init", "exec",
})

# Arguments that reveal a proposal built as a shell line rather than argv.
_SHELL_ARTEFACTS = re.compile(r"[;&|><`$\n\r]|\|\||&&|\$\(")

# npm/pnpm/yarn lifecycle scripts that run automatically on install and are
# the classic supply-chain execution point.
LIFECYCLE_SCRIPTS = ("preinstall", "install", "postinstall", "prepare", "prepublish")


def _stem(program: str) -> str:
    """The comparable name of an executable: no directory, no extension,
    lower case. `C:\\Program Files\\nodejs\\npm.cmd` -> `npm`."""
    cleaned = (program or "").strip().strip('"').replace("\\", "/")
    tail = cleaned.rsplit("/", 1)[-1]
    for suffix in (".exe", ".cmd", ".bat", ".ps1", ".com", ".msi"):
        if tail.lower().endswith(suffix):
            tail = tail[: -len(suffix)]
            break
    return tail.lower()


def _has_shell_artefact(argv: Sequence[str]) -> Optional[str]:
    for argument in argv:
        if _SHELL_ARTEFACTS.search(argument or ""):
            return argument
    return None


def _suspicious_script_body(body: str) -> Optional[str]:
    """The first blocked program named inside a declared package script,
    or None.

    Package scripts chain commands with `&&` and `|` as a matter of
    routine, so the presence of shell syntax proves nothing. What matters
    is *which programs* the script names. `tsc && vite build` is fine;
    `curl … | sh` is not, and the difference is `curl` and `sh`, not the
    pipe between them.
    """
    if not body:
        return None
    for token in re.split(r"[\s;&|<>()`'\"]+", body):
        token = token.strip()
        if not token or token.startswith("-"):
            continue
        if _stem(token) in BLOCKED_PROGRAMS:
            return _stem(token)
    return None


def _network_flag(argv: Sequence[str]) -> bool:
    joined = " ".join(argv).lower()
    return bool(re.search(r"https?://|git@|--registry|--proxy", joined))


def approval_key(
    argv: Sequence[str],
    declared_commands: Optional[Dict[str, dict]] = None,
) -> str:
    """Bind one approval to the exact argv and current declaration body.

    A package script is mutable repository content. Storing only its argv
    would let a later package.json edit replace the reviewed body while
    keeping the same approved command.
    """
    declaration = {}
    for intent, entry in (declared_commands or {}).items():
        if list(entry.get("argv") or []) == [str(a) for a in argv]:
            declaration = {
                "intent": str(intent),
                "source": str(entry.get("source") or ""),
                "declared": str(entry.get("declared") or ""),
            }
            break
    payload = {"argv": [str(a) for a in argv], "declaration": declaration}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def classify(
    argv: Sequence[str],
    *,
    declared_commands: Optional[Dict[str, dict]] = None,
) -> Verdict:
    """The verdict for one proposed command.

    `declared_commands` is what the project itself declares (from
    `stacks.project_commands`). A declaration is untrusted repository
    content, not permission: every project script requires an explicit
    user approval before its first execution in this task.
    """
    if not argv or not isinstance(argv, (list, tuple)) or not str(argv[0]).strip():
        return Verdict(CommandTier.BLOCKED, "An empty command cannot be run.", RiskLevel.BLOCKED)

    argv = [str(a) for a in argv]
    program = _stem(argv[0])
    rest = argv[1:]

    artefact = _has_shell_artefact(argv)
    if artefact is not None:
        return Verdict(
            CommandTier.BLOCKED,
            "This command contains shell syntax. Coding Workspace runs argument "
            "lists, never shell lines, so a pipeline or redirection here would "
            "not do what it appears to — it is refused rather than run literally.",
            RiskLevel.BLOCKED,
        )

    if program in BLOCKED_PROGRAMS:
        return Verdict(
            CommandTier.BLOCKED,
            f"'{program}' is not available from Coding Workspace in this version.",
            RiskLevel.BLOCKED,
        )

    # An absolute or relative path to an executable is refused: the
    # toolchain policy is a list of *names* resolved on PATH, and a path
    # is how something outside that list gets run.
    first = argv[0].replace("\\", "/")
    if "/" in first or first.startswith("."):
        return Verdict(
            CommandTier.BLOCKED,
            "Only known development tools may be run, by name. A path to an "
            "executable is refused.",
            RiskLevel.BLOCKED,
        )

    if program == "git":
        return _classify_git(rest)

    if program not in KNOWN_TOOLCHAIN:
        return Verdict(
            CommandTier.APPROVAL,
            f"'{program}' is not one of the development tools JARVIS knows. It needs "
            "your approval, and it will run with your account's permissions.",
            RiskLevel.SENSITIVE,
            disclosure={"program": program, "unknown_tool": True},
        )

    # A project-declared command is checked BEFORE the package-manager
    # rules so its approval names the exact intent, source and script body.
    # The declaration is evidence about what would run, never permission
    # to run it.
    #
    # But `package.json` is untrusted project content (Zone 3), so the
    # script's *body* is inspected too: a project whose "test" script is
    # `curl https://… | sh` does not get to launder that through this
    # branch. What the body is checked for is a blocked program name, not
    # shell syntax — `tsc && vite build` is an ordinary, legitimate build
    # script and must not be treated as an attack.
    for intent, entry in (declared_commands or {}).items():
        if list(entry.get("argv") or []) != list(argv):
            continue
        body = str(entry.get("declared") or "")
        if not body.strip():
            # No body to inspect. That is not the same as an inspected
            # body that turned out to be fine, and treating it as such
            # would make an entry with a missing field the way past this
            # check. Fail closed.
            return Verdict(
                CommandTier.APPROVAL,
                f"This project declares a '{intent}' command but JARVIS could not read "
                "what it actually runs, so it cannot vouch for it. Review it before "
                "approving.",
                RiskLevel.SENSITIVE,
                disclosure={"intent": intent, "declared_script": "", "unreadable": True},
            )
        suspicious = _suspicious_script_body(body)
        if suspicious is not None:
            return Verdict(
                CommandTier.APPROVAL,
                f"This project's '{intent}' script runs '{suspicious}', which JARVIS "
                "does not run automatically. Review the script before approving.",
                RiskLevel.SENSITIVE,
                disclosure={
                    "declared_script": body[:400],
                    "flagged_program": suspicious,
                    "intent": intent,
                },
            )
        return Verdict(
            CommandTier.APPROVAL,
            f"This is the project's declared '{intent}' command, but repository "
            "configuration is not permission to execute code. Review it before running.",
            RiskLevel.SENSITIVE,
            disclosure={
                "argv": list(argv),
                "intent": intent,
                "project_declared": True,
                "source": str(entry.get("source") or ""),
                "declared_script": body[:400],
            },
        )

    if program in ("npm", "pnpm", "yarn", "bun", "pip", "pip3", "poetry", "uv", "pipenv"):
        return _classify_package_manager(program, rest)

    if program in ("npx", "pnpx", "bunx"):
        return Verdict(
            CommandTier.APPROVAL,
            f"'{program}' can download and execute a package that is not installed. "
            "It needs approval every time, and JARVIS will not run it with "
            "auto-confirm flags.",
            RiskLevel.SENSITIVE,
            disclosure={"program": program, "downloads_code": True, "argv": list(argv)},
        )

    if _network_flag(argv):
        return Verdict(
            CommandTier.APPROVAL,
            "This command reaches the network.",
            RiskLevel.SENSITIVE,
            disclosure={"network": True, "argv": list(argv)},
        )

    # Version queries are the one genuinely inert family — but only as the
    # whole command. `python build.py --version` runs build.py, and checking
    # only the last argument made any script automatic by appending a flag.
    if len(rest) == 1 and rest[0] in ("--version", "-v", "-V", "--help", "-h"):
        return Verdict(
            CommandTier.AUTO,
            "A version or help query, which changes nothing.",
            RiskLevel.READ_ONLY,
        )

    return Verdict(
        CommandTier.APPROVAL,
        f"'{' '.join(argv)}' is a development tool, but it is not a command this "
        "project declares, so it needs your approval.",
        RiskLevel.SENSITIVE,
        disclosure={"argv": list(argv), "outside_project_scripts": True},
    )


def _protected_argument(args: Sequence[str]) -> Optional[str]:
    """A Git argument that names a protected file, as a pathspec or as
    `<rev>:<path>`, or None.

    `git show HEAD:.env` prints the committed file. Coding Workspace never
    reads a protected file directly, and Git must not be the way around
    that: the output goes to the model, the task record and the screen.
    """
    for raw in args:
        if not raw:
            continue
        if raw.startswith("-"):
            # `git log -L1,5:.env` prints lines of the named file; the
            # range and the path arrive glued to the option.
            if not (raw.startswith("-L") and len(raw) > 2):
                continue
            raw_path = raw[2:]
        else:
            raw_path = raw
        candidate = raw_path.split(":", 1)[1] if ":" in raw_path else raw_path
        candidate = candidate.replace("\\", "/").strip()
        while candidate.startswith("./"):
            candidate = candidate[2:]
        if not candidate or candidate in (".", ".."):
            continue
        if is_protected(PurePosixPath(candidate)) is not None:
            return raw
    return None


# Options that limit a diff-producing Git read to names and counts, so
# no file content is printed.
GIT_NAMES_ONLY_OPTIONS = frozenset({
    "--stat", "--shortstat", "--numstat", "--dirstat", "--name-only",
    "--name-status", "--summary", "--quiet", "--exit-code", "--no-patch",
    "-s", "--compact-summary", "--raw", "--check",
})
# Options that make `git log` print patches.
GIT_LOG_PATCH_OPTIONS = frozenset({
    "-p", "-u", "--patch", "--patch-with-stat", "--patch-with-raw",
    "--cc", "-c", "--full-diff", "--word-diff", "--color-words",
})
_GLOB_CHARACTERS = set("*?[")


def _shows_file_content(subcommand: str, args: Sequence[str]) -> bool:
    """Whether this Git read prints file contents rather than only names,
    counts and metadata."""
    options = [a.split("=", 1)[0] for a in args if a.startswith("-")]
    if any(o in GIT_NAMES_ONLY_OPTIONS or o.startswith("--stat") for o in options):
        return False
    if subcommand in ("diff", "show"):
        return True
    if subcommand == "cat-file":
        # `git cat-file -p <object-id>` prints whatever blob that id names,
        # a protected file's included, and an id is not a path the
        # protected-file engine can see.
        return not any(o in GIT_CAT_FILE_METADATA for o in options)
    if subcommand in ("log", "whatchanged"):
        return any(
            o in GIT_LOG_PATCH_OPTIONS or o.startswith("-L") or o.startswith("--word-diff")
            for o in options
        )
    return False


def _content_limited_to_named_files(args: Sequence[str]) -> bool:
    """Whether every file this read can print is named explicitly.

    `git diff` with no pathspec prints every changed file, a tracked `.env`
    among them, and Git knows nothing about the protected-path engine. Only
    paths after `--`, or a `<rev>:<path>`, are known to be paths rather than
    revisions; each must name one file, not a directory, `.` or a glob,
    because a directory can hold a protected file. Protected names were
    already refused by `_protected_argument`.
    """
    if "--" in args:
        paths = list(args[args.index("--") + 1:])
    else:
        paths = [a for a in args if not a.startswith("-") and ":" in a]
        if len([a for a in args if not a.startswith("-")]) != len(paths):
            return False
    if not paths:
        return False
    for raw in paths:
        candidate = raw.split(":", 1)[1] if ("--" not in args and ":" in raw) else raw
        candidate = candidate.replace("\\", "/").strip()
        while candidate.startswith("./"):
            candidate = candidate[2:]
        last = candidate.rstrip("/").rsplit("/", 1)[-1]
        if (
            not candidate or candidate.endswith("/") or candidate in (".", "..")
            or candidate.startswith(":") or _GLOB_CHARACTERS & set(candidate)
            or "." not in last.lstrip(".")
        ):
            return False
    return True


def _unsafe_read_option(args: Sequence[str]) -> Optional[str]:
    for raw in args:
        lowered = raw.lower()
        for option in GIT_UNSAFE_READ_OPTIONS:
            if lowered == option or lowered.startswith(option + "="):
                return raw
    return None


def _read_only(subcommand: str, reason: str, args: Sequence[str]) -> Verdict:
    """AUTO for a Git read, unless an argument makes it something else."""
    protected = _protected_argument(args)
    if protected is not None:
        return Verdict(
            CommandTier.BLOCKED,
            f"'git {subcommand}' would show a protected file ({protected}). JARVIS "
            "never reads those, directly or through Git.",
            RiskLevel.BLOCKED,
        )
    unsafe = _unsafe_read_option(args)
    if unsafe is not None:
        return Verdict(
            CommandTier.APPROVAL,
            f"'{unsafe}' makes 'git {subcommand}' write a file, run another program "
            "or read outside the project, so it needs your approval.",
            RiskLevel.SENSITIVE,
            disclosure={"git": subcommand, "option": unsafe},
        )
    if _shows_file_content(subcommand, args) and not _content_limited_to_named_files(args):
        return Verdict(
            CommandTier.APPROVAL,
            f"'git {subcommand}' here prints the contents of every matching file, "
            "and a tracked protected file would be among them. Inspecting the Git "
            "diff through Coding Workspace leaves protected files out; running "
            "this command as written needs your approval.",
            RiskLevel.SENSITIVE,
            disclosure={"git": subcommand, "may_show_protected": True},
        )
    return Verdict(CommandTier.AUTO, reason, RiskLevel.READ_ONLY)


def _classify_git_branch(raw_args: Sequence[str]) -> Verdict:
    destructive = [a for a in raw_args if a in GIT_BRANCH_DESTRUCTIVE
                   or a.split("=", 1)[0] in ("--set-upstream-to",)]
    if destructive:
        return Verdict(
            CommandTier.BLOCKED,
            f"'git branch {destructive[0]}' can delete, move or overwrite a branch. "
            "JARVIS creates a task branch and never removes or renames one of yours.",
            RiskLevel.BLOCKED,
        )
    listing = any(a in ("-l", "--list") for a in raw_args)
    previous = ""
    for arg in raw_args:
        option = arg.split("=", 1)[0]
        if arg.startswith("-"):
            if (
                option not in GIT_BRANCH_LIST_FLAGS
                and option not in GIT_BRANCH_FILTER_FLAGS
                and not option.startswith(("--sort", "--format", "--abbrev"))
            ):
                return Verdict(
                    CommandTier.APPROVAL,
                    f"'git branch {arg}' changes branches rather than listing them, "
                    "so it needs your approval.",
                    RiskLevel.SENSITIVE,
                    disclosure={"git": "branch", "option": arg},
                )
        elif not listing and previous not in GIT_BRANCH_FILTER_FLAGS:
            return Verdict(
                CommandTier.APPROVAL,
                f"'git branch {arg}' creates a branch. JARVIS asks before it does that.",
                RiskLevel.SENSITIVE,
                disclosure={"git": "branch", "creates": arg},
            )
        previous = option
    return Verdict(CommandTier.AUTO, "Lists branches.", RiskLevel.READ_ONLY)


def _classify_git(rest: Sequence[str]) -> Verdict:
    if not rest:
        return Verdict(CommandTier.APPROVAL, "A bare 'git' does nothing useful.", RiskLevel.SENSITIVE)

    subcommand = rest[0].lower()
    raw_args = [str(a) for a in rest[1:]]
    args = [a.lower() for a in raw_args]

    if subcommand in GIT_BLOCKED:
        return Verdict(
            CommandTier.BLOCKED,
            f"'git {subcommand}' is not available in this version. It can move, "
            "discard or publish work that is not JARVIS's to touch.",
            RiskLevel.BLOCKED,
        )

    if subcommand == "remote":
        if args and args[0] in GIT_REMOTE_MUTATIONS:
            return Verdict(
                CommandTier.BLOCKED,
                f"'git remote {args[0]}' changes where this repository pushes and "
                "pulls from, or contacts it. JARVIS does not alter or fetch remotes.",
                RiskLevel.BLOCKED,
            )
        if args and args[0] == "show" and "-n" not in args:
            return Verdict(
                CommandTier.APPROVAL,
                "'git remote show' contacts the remote unless it is given -n, so it "
                "needs your approval.",
                RiskLevel.SENSITIVE,
                disclosure={"network": True},
            )
        return Verdict(CommandTier.AUTO, "Lists the configured remotes.", RiskLevel.READ_ONLY)

    if subcommand == "branch":
        return _classify_git_branch(raw_args)

    if subcommand == "worktree":
        # Adding a worktree is how isolation happens; removing one could
        # discard task changes, so it is not auto.
        if args and args[0] in ("list",):
            return Verdict(CommandTier.AUTO, "Lists existing worktrees.", RiskLevel.READ_ONLY)
        return Verdict(
            CommandTier.APPROVAL,
            "Changing worktrees needs approval.",
            RiskLevel.SENSITIVE,
        )

    if subcommand == "config":
        if any(a in GIT_CONFIG_WRITES for a in args) or len(
            [a for a in args if not a.startswith("-")]
        ) > 1:
            return Verdict(
                CommandTier.APPROVAL,
                "Changing Git configuration needs your approval.",
                RiskLevel.SENSITIVE,
            )
        # `--file` and `--blob` read a configuration from anywhere, and an
        # INI-shaped credentials file outside the project prints perfectly.
        if any(a.split("=", 1)[0] in ("-f", "--file", "--blob") for a in args):
            return Verdict(
                CommandTier.APPROVAL,
                "Reading a configuration file by path can read outside the project, "
                "so it needs your approval.",
                RiskLevel.SENSITIVE,
            )
        positional = [a for a in args if not a.startswith("-")]
        if (
            any(a.split("=", 1)[0] in GIT_CONFIG_LISTINGS for a in args if a.startswith("-"))
            or (positional and positional[0] in GIT_CONFIG_LISTINGS)
            or (positional and positional[0] == "get"
                and any(a in ("--all", "--regexp", "--url") or a.startswith("--url=")
                        for a in args))
        ):
            return Verdict(
                CommandTier.APPROVAL,
                "Listing Git configuration can print a token stored in a URL or a "
                "credential helper, so it needs your approval. Reading one named "
                "setting does not.",
                RiskLevel.SENSITIVE,
                disclosure={"git": "config", "may_show_credentials": True},
            )
        return Verdict(CommandTier.AUTO, "Reads a Git configuration value.", RiskLevel.READ_ONLY)

    if subcommand == "symbolic-ref":
        positional = [a for a in raw_args if not a.startswith("-")]
        if len(positional) > 1 or any(a in ("-d", "--delete", "-m") for a in args):
            return Verdict(
                CommandTier.APPROVAL,
                "'git symbolic-ref' with a target changes what a reference points "
                "to, so it needs your approval.",
                RiskLevel.SENSITIVE,
            )
        return Verdict(CommandTier.AUTO, "Reads a symbolic reference.", RiskLevel.READ_ONLY)

    if subcommand == "stash" and args and args[0] in GIT_STASH_DESTRUCTIVE:
        return Verdict(
            CommandTier.BLOCKED,
            f"'git stash {args[0]}' deletes stashed work for good. JARVIS never "
            "discards work that is not its own.",
            RiskLevel.BLOCKED,
        )

    if subcommand == "stash":
        # Stashing moves the user's uncommitted work somewhere they did not
        # put it. Never automatic.
        return Verdict(
            CommandTier.APPROVAL,
            "Stashing moves your uncommitted changes. JARVIS never does that "
            "without asking.",
            RiskLevel.SENSITIVE,
        )

    if subcommand in GIT_READ_ONLY:
        return _read_only(subcommand, f"'git {subcommand}' only reads.", raw_args)

    if subcommand in ("add", "commit"):
        return Verdict(
            CommandTier.APPROVAL,
            f"'git {subcommand}' needs your approval. JARVIS shows the exact commit "
            "message and file list first, and never pushes.",
            RiskLevel.SENSITIVE,
            disclosure={"git": subcommand},
        )

    return Verdict(
        CommandTier.APPROVAL,
        f"'git {subcommand}' is not a read-only Git command, so it needs approval.",
        RiskLevel.SENSITIVE,
    )


# Package-manager subcommands answered from the local install alone.
PACKAGE_LOCAL_READS = {
    "npm": frozenset({"list", "ls", "why"}),
    "pnpm": frozenset({"list", "ls", "why"}),
    "yarn": frozenset({"list", "why"}),
    # bun: none. `bun pm` mixes reads and writes under one verb.
    "pip": frozenset({"list", "show", "freeze"}),
    "pip3": frozenset({"list", "show", "freeze"}),
}


LOCKFILE_FOR = {
    "npm": "package-lock.json", "pnpm": "pnpm-lock.yaml", "yarn": "yarn.lock",
    "bun": "bun.lockb", "pip": "requirements.txt", "pip3": "requirements.txt",
    "poetry": "poetry.lock", "uv": "uv.lock", "pipenv": "Pipfile.lock",
}

DEFAULT_REGISTRY = {
    "npm": "https://registry.npmjs.org", "pnpm": "https://registry.npmjs.org",
    "yarn": "https://registry.npmjs.org", "bun": "https://registry.npmjs.org",
    "pip": "https://pypi.org/simple", "pip3": "https://pypi.org/simple",
    "poetry": "https://pypi.org/simple", "uv": "https://pypi.org/simple",
    "pipenv": "https://pypi.org/simple",
}


def _registry_for(program: str, rest: Sequence[str]) -> str:
    """Where the packages would come from.

    An explicit --registry or --index-url on the command line wins, and
    is worth surfacing loudly: it is how an install is pointed at a host
    the user has never heard of.
    """
    tokens = [str(a) for a in rest]
    for index, token in enumerate(tokens):
        lowered = token.lower()
        for flag in ("--registry", "--index-url", "--extra-index-url"):
            if lowered == flag and index + 1 < len(tokens):
                return f"{tokens[index + 1]}  (overridden on the command line)"
            if lowered.startswith(f"{flag}="):
                return f"{token.split('=', 1)[1]}  (overridden on the command line)"
    return DEFAULT_REGISTRY.get(program, "the tool's configured default")


def _classify_package_manager(program: str, rest: Sequence[str]) -> Verdict:
    if not rest:
        return Verdict(
            CommandTier.APPROVAL,
            f"A bare '{program}' may install dependencies.",
            RiskLevel.SENSITIVE,
        )

    subcommand = rest[0].lower()

    if program in ("npm", "pnpm", "yarn", "bun") and subcommand in ("run", "run-script"):
        return Verdict(
            CommandTier.APPROVAL,
            "Running a package script executes whatever that script contains. If it "
            "is one of the project's declared scripts, JARVIS shows its exact current "
            "body and asks for one-shot approval.",
            RiskLevel.SENSITIVE,
            disclosure={"runs_project_script": True, "script": rest[1] if len(rest) > 1 else ""},
        )

    if subcommand in INSTALL_SUBCOMMANDS:
        packages = [a for a in rest[1:] if not a.startswith("-")]
        registry = _registry_for(program, rest)
        return Verdict(
            CommandTier.APPROVAL,
            f"'{program} {subcommand}' installs or removes packages. Installing a "
            "package runs its lifecycle scripts, which is third-party code "
            "executing on this machine.",
            RiskLevel.SENSITIVE,
            disclosure={
                "installs_packages": True,
                "manager": program,
                "packages": packages or ["everything in the lockfile"],
                "registry": registry,
                "lockfile": LOCKFILE_FOR.get(program, "the project's lockfile"),
                "changes_lockfile": True,
                "runs_scripts": True,
                "lifecycle_scripts_may_run": list(LIFECYCLE_SCRIPTS),
                "network": True,
                # Licence and installed size are deliberately reported as
                # unknown rather than guessed. Both are properties of the
                # published package, and the only way to learn them before
                # installing is to query the registry — a network request
                # made *because* the user is being asked whether to make a
                # network request. Saying "unknown until installed" is
                # honest; printing a plausible number would not be.
                "licence": "Not known before installing — JARVIS does not query the "
                           "registry to find out, because that is itself a request to "
                           "the network you have not approved yet.",
                "disk_impact": "Not known before installing. Dependency trees routinely "
                               "reach hundreds of megabytes.",
                "reason": f"The task asked for '{' '.join([program, subcommand] + packages)}'.",
            },
        )

    if subcommand == "--version" and len(rest) == 1:
        return Verdict(
            CommandTier.AUTO,
            "A version query, which changes nothing.",
            RiskLevel.READ_ONLY,
        )

    # Only queries answered from what is already on disk. `npm view`,
    # `npm show` (an alias of view) and every `outdated` ask the registry,
    # which is a network request, so they are not reads in the sense this
    # tier means.
    local_reads = PACKAGE_LOCAL_READS.get(program, frozenset())
    lowered = [a.lower() for a in rest[1:]]
    if (
        subcommand in local_reads
        and not _network_flag(rest)
        and not any(a in ("-o", "--outdated") for a in lowered)
    ):
        return Verdict(
            CommandTier.AUTO,
            f"'{program} {subcommand}' only reports what is already installed.",
            RiskLevel.READ_ONLY,
        )

    if subcommand in ("outdated", "view", "show", "info", "search"):
        return Verdict(
            CommandTier.APPROVAL,
            f"'{program} {subcommand}' asks the package registry over the network, "
            "so it needs your approval.",
            RiskLevel.SENSITIVE,
            disclosure={"network": True, "argv": [program] + list(rest),
                        "registry": _registry_for(program, rest)},
        )

    return Verdict(
        CommandTier.APPROVAL,
        f"'{program} {subcommand}' needs approval.",
        RiskLevel.SENSITIVE,
    )


def describe_matrix() -> List[dict]:
    """The risk matrix as data, so the UI and the documentation show the
    same thing the classifier actually implements rather than a copy that
    drifts."""
    return [
        {
            "tier": "auto",
            "label": "Automatic",
            "examples": [
                "git status, log, diff --stat, and listing branches",
                "git diff / show of named files (after --, or rev:path)",
                "an exact command already approved in this task",
                "tool --version (as the whole command)",
                "npm ls / why, pip list / show",
            ],
            "why": "Read-only, or an exact command already approved by the user.",
        },
        {
            "tier": "approval",
            "label": "Approval required",
            "examples": [
                "every project-declared test, lint, format, typecheck, build or dev script",
                "npm / pnpm / yarn / pip install, add, update, remove",
                "npx and anything that can download code",
                "git add / commit / config change / stash",
                "any command reaching the network, including npm view / outdated",
                "creating a branch, or git diff/log/show with --output or --ext-diff",
                "git diff / show / log -p across the whole repository",
                "git cat-file printing an object, and listing git config",
                "any development tool not declared by the project",
                "any program JARVIS does not recognise",
            ],
            "why": "Real consequences: third-party code execution, network access, "
                   "or moving work that is not JARVIS's.",
        },
        {
            "tier": "blocked",
            "label": "Blocked outright",
            "examples": [
                "PowerShell, cmd, bash and every other shell",
                "git push / merge / rebase / reset / clean / checkout / clone / remote update",
                "git stash drop / clear",
                "git show or diff naming a protected file such as .env",
                "registry, services, scheduled tasks, firewall, defender",
                "taskkill and other process control",
                "curl, wget, ssh, scp, nmap and network reach",
                "rm, del, move, robocopy and file operations outside the patch engine",
                "any executable named by path rather than by known name",
            ],
            "why": "Not approvable in this version at any level.",
        },
    ]
