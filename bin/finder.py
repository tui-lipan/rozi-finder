#!/usr/bin/env python3
"""Find a file or directory in a rozi picker, then insert, visit, open, or copy its path."""

from __future__ import annotations

import json
import os
import queue
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

ROZI = os.environ.get("ROZI_BIN", "rozi")

# rozi keeps at most this many rows of a snapshot; the rest are reached by searching.
MAX_ROWS = 512
# Entries read from a directory tree that is not a Git repository.
MAX_WALK = 50_000
PREVIEW_BYTES = 32 * 1024

TABS = [
    {"id": "files", "label": "Files"},
    {"id": "dirs", "label": "Directories"},
    {"id": "changed", "label": "Changed"},
    {"id": "jump", "label": "Jump"},
]
TAB_IDS = tuple(tab["id"] for tab in TABS)
LOADING = [{"label": "Loading…", "disabled": ""}]

# Tabs whose rows are sent ranked for the search text, on a rozi that reports it.
RANKED_TABS = {"files", "dirs"}

# Shells whose prompt takes `cd -- 'path'` with POSIX single quoting.
SHELLS = {"sh", "bash", "zsh", "fish", "dash", "ksh", "mksh", "ash"}

CLIPBOARD_TOOLS = [
    ("WAYLAND_DISPLAY", ["wl-copy"]),
    ("DISPLAY", ["xclip", "-selection", "clipboard"]),
    ("DISPLAY", ["xsel", "--clipboard", "--input"]),
    (None, ["pbcopy"]),
]


class FinderError(RuntimeError):
    """A failure worth one line in a notification."""


@dataclass(frozen=True)
class Entry:
    path: str  # absolute
    label: str
    is_dir: bool
    description: str = ""
    group: str = ""

    def row(self) -> dict[str, object]:
        row: dict[str, object] = {"id": self.path, "label": self.label}
        if self.description:
            row["description"] = self.description
        if self.group:
            row["group"] = self.group
        return row


def settings() -> dict[str, object]:
    try:
        value = json.loads(os.environ.get("ROZI_EXTENSION_CONFIG", "{}"))
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def run(argv: list[str], cwd: str | None = None) -> str | None:
    """A command's stdout, or None when it is missing or fails."""
    try:
        result = subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, errors="replace", check=False
        )
    except OSError:
        return None
    return result.stdout if result.returncode == 0 else None


def rozi(*args: str) -> bool:
    try:
        result = subprocess.run([ROZI, *args], stdout=subprocess.DEVNULL, check=False)
        return result.returncode == 0
    except OSError:
        return False


def notify(message: str, error: bool = False) -> None:
    rozi("notify", message, "--title", "Finder", *(["--level", "error"] if error else []))


def picker_capabilities() -> set[str]:
    try:
        description = json.loads(run([ROZI, "api", "describe"]) or "")
    except json.JSONDecodeError:
        return set()
    capabilities = description.get("capabilities") if isinstance(description, dict) else None
    if not isinstance(capabilities, list):
        return set()
    return {c for c in capabilities if isinstance(c, str)}


def repository_root(cwd: str) -> str | None:
    output = run(["git", "-C", cwd, "rev-parse", "--show-toplevel"])
    root = output.strip() if output else ""
    if not root:
        path = Path(cwd)
        if any((parent / ".git").exists() for parent in (path, *path.parents)):
            raise FinderError("Cannot read this repository. Check that git is installed here")
    return root or None


def age(seconds: float) -> str:
    for limit, unit, size in (
        (60, "now", 0),
        (3600, "m", 60),
        (86_400, "h", 3600),
        (14 * 86_400, "d", 86_400),
        (60 * 86_400, "w", 7 * 86_400),
        (365 * 86_400, "mo", 30 * 86_400),
    ):
        if seconds < limit:
            return f"{int(seconds // size)}{unit}" if size else unit
    return f"{int(seconds // (365 * 86_400))}y"


def home_relative(path: str) -> str:
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    return "~" + path[len(home) :] if path.startswith(home + os.sep) else path


def git_paths(base: str) -> list[str] | None:
    """Tracked and untracked-but-not-ignored paths under `base`, relative to it."""
    output = run(
        ["git", "-C", base, "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    )
    if output is None:
        return None
    return list(dict.fromkeys(path for path in output.split("\0") if path))


def walk_paths(base: str, hidden: bool) -> tuple[list[str], list[str]]:
    """Files and directories under `base`, nearest first, relative to it.

    A Git repository met on the way is listed by Git, so what it ignores stays out.
    """
    files: list[str] = []
    dirs: list[str] = []
    queue = deque([""])
    while queue and len(files) + len(dirs) < MAX_WALK:
        relative = queue.popleft()
        try:
            children = sorted(os.scandir(os.path.join(base, relative)), key=lambda e: e.name)
        except OSError:
            continue
        for child in children:
            if child.name == ".git" or (not hidden and child.name.startswith(".")):
                continue
            path = os.path.join(relative, child.name)
            try:
                if not child.is_dir(follow_symlinks=False):
                    files.append(path)
                    continue
            except OSError:
                continue
            dirs.append(path)
            if not os.path.exists(os.path.join(child.path, ".git")):
                queue.append(path)
            else:
                tracked = git_paths(child.path) or []
                room = max(0, MAX_WALK - len(files) - len(dirs))
                files.extend(os.path.join(path, inner) for inner in tracked[:room])
    return files, dirs


def tree_entries(base: str, in_repository: bool, hidden: bool) -> tuple[list[Entry], list[Entry]]:
    """Files and directories under `base`, each most recently changed first."""
    extra_dirs: list[str] = []
    if in_repository:
        listed = git_paths(base)
        if listed is None:
            raise FinderError("Git could not list this repository")
    else:
        listed, extra_dirs = walk_paths(base, hidden)

    now = time.time()
    files: list[tuple[float, Entry]] = []
    newest: dict[str, float] = {relative: 0.0 for relative in extra_dirs}
    for relative in listed:
        path = os.path.join(base, relative)
        try:
            status = os.stat(path)
        except OSError:
            continue  # deleted in the worktree, or a dangling link
        modified = status.st_mtime
        if stat.S_ISDIR(status.st_mode):  # a submodule or nested repository
            newest[relative] = max(newest.get(relative, 0.0), modified)
        else:
            files.append((modified, Entry(path, relative, False, age(now - modified))))
        parent = os.path.dirname(relative)
        while parent:
            if newest.get(parent, -1.0) >= modified:
                break  # every ancestor is already at least this recent
            newest[parent] = modified
            parent = os.path.dirname(parent)

    files.sort(key=lambda item: -item[0])
    dirs = [Entry(base, ".", True, home_relative(base))]
    for relative, modified in sorted(newest.items(), key=lambda item: (-item[1], item[0])):
        path = os.path.join(base, relative)
        if not modified:
            try:
                modified = os.stat(path).st_mtime
            except OSError:
                continue
        dirs.append(Entry(path, relative + "/", True, age(now - modified)))
    return [entry for _, entry in files], dirs


def change_kind(code: str) -> tuple[int, str, str]:
    """Sort rank, group, and description of a two-letter `git status` code."""
    if code == "??":
        return 3, "Untracked", "untracked"
    if "U" in code or code in {"AA", "DD"}:
        return 0, "Conflicts", "conflict"
    index, worktree = code[0], code[1]
    words = {"M": "modified", "D": "deleted", "A": "added", "R": "renamed", "T": "type changed"}
    if worktree != " ":
        return 1, "Changed", words.get(worktree, "changed")
    return 2, "Staged", words.get(index, "staged")


def changed_entries(root: str, base: str) -> list[Entry]:
    output = run(["git", "-C", root, "status", "--porcelain=v1", "-z"])
    if output is None:
        return []
    fields = output.split("\0")
    ranked: list[tuple[int, Entry]] = []
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if len(field) < 4:
            continue
        code, relative = field[:2], field[3:]
        if code[0] in "RC":
            index += 1  # the path it was renamed or copied from
        rank, group, description = change_kind(code)
        path = os.path.join(root, relative.rstrip("/"))
        is_dir = relative.endswith("/")
        label = os.path.relpath(path, base) + ("/" if is_dir else "")
        ranked.append((rank, Entry(path, label, is_dir, description, group)))
    ranked.sort(key=lambda item: item[0])
    return [entry for _, entry in ranked]


def session_panes() -> list[dict[str, object]]:
    output = run([ROZI, "list-panes", "--format", "json"])
    try:
        document = json.loads(output) if output else None
    except json.JSONDecodeError:
        return []
    data = document.get("data") if isinstance(document, dict) else document
    panes = data.get("panes") if isinstance(data, dict) else data
    return [pane for pane in panes if isinstance(pane, dict)] if isinstance(panes, list) else []


def jump_entries(panes: list[dict[str, object]], cwd: str) -> list[Entry]:
    """Directories away from here: where the session's other panes are, then zoxide's list."""
    entries: dict[str, Entry] = {}
    for pane in panes:
        path = pane.get("cwd")
        if not isinstance(path, str) or not os.path.isabs(path):
            continue
        path = os.path.normpath(path)
        if path == cwd or path in entries:
            continue
        program = pane.get("foreground_program")
        description = program if isinstance(program, str) else ""
        entries[path] = Entry(path, home_relative(path), True, description, "Panes")
    for path in (run(["zoxide", "query", "--list"]) or "").splitlines():
        if path and path != cwd and path not in entries:
            entries[path] = Entry(path, home_relative(path), True, "", "Frequent")
    return list(entries.values())


def is_subsequence(term: str, text: str) -> bool:
    characters = iter(text)
    return all(character in characters for character in term)


def search(entries: list[Entry], query: str) -> list[Entry]:
    """Entries matching every word of `query`, best first.

    A name that is the query comes first, then names starting with it, names containing it, paths
    containing it, and paths with its letters in order. Within one kind the given order holds.
    """
    terms = query.lower().split()
    if not terms:
        return entries
    ranked: list[tuple[int, int, int, Entry]] = []
    for position, entry in enumerate(entries):
        label = entry.label.lower()
        name = os.path.basename(label.rstrip("/"))
        length = 0
        if all(term in name for term in terms):
            if len(terms) == 1 and terms[0] in (name, name.rsplit(".", 1)[0]):
                rank = 0
            else:
                rank = 1 if name.startswith(terms[0]) else 2
        elif all(term in label for term in terms):
            rank = 3
        elif all(is_subsequence(term, label) for term in terms):
            rank, length = 4, len(label)
        else:
            continue
        ranked.append((rank, length, position, entry))
    ranked.sort(key=lambda item: item[:3])
    return [item[3] for item in ranked]


def typed_path(entry: Entry, cwd: str, base: str) -> str:
    """The path as typed into the pane: relative when it is under the pane's project."""
    path = entry.path
    inside = any(path == top or path.startswith(top.rstrip(os.sep) + os.sep) for top in (cwd, base))
    if inside:
        path = os.path.relpath(path, cwd)
        if path.startswith("-"):
            path = "./" + path
    if entry.is_dir and not path.endswith("/"):
        path += "/"
    return shlex.quote(path)


def copy_to_clipboard(text: str) -> None:
    for variable, argv in CLIPBOARD_TOOLS:
        if variable and not os.environ.get(variable):
            continue
        if not shutil.which(argv[0]):
            continue
        try:
            subprocess.run(
                argv,
                input=text,
                text=True,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except (OSError, subprocess.CalledProcessError):
            continue
    raise FinderError("No clipboard tool found: install wl-clipboard, xclip, or xsel")


def diff_preview(entry: Entry, root: str) -> tuple[str, str]:
    args = ["git", "-C", root, "--literal-pathspecs", "diff", "--no-color",
            "--no-ext-diff", "--no-textconv"]
    if entry.group == "Staged":
        args.append("--cached")
    with subprocess.Popen(
        [*args, "--", entry.path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as diff:
        assert diff.stdout is not None
        data = diff.stdout.read(PREVIEW_BYTES)
    if b"\nBinary files " in data:
        return "text", "Binary file"
    if data:
        return "diff", data.decode("utf-8", "replace")
    return "text", "No diff available"


def preview(entry: Entry, root: str | None) -> tuple[str, str]:
    """Return a short text or diff preview, without following links to special files."""
    path = entry.path
    try:
        try:
            status = os.lstat(path)
        except FileNotFoundError:
            if root and entry.description == "deleted":
                return diff_preview(entry, root)
            raise
        if stat.S_ISDIR(status.st_mode):
            with os.scandir(path) as children:
                names = sorted(
                    child.name + ("/" if child.is_dir(follow_symlinks=False) else "")
                    for child in islice(children, 200)
                )
            return "text", "\n".join(names) or "Empty directory"
        if not stat.S_ISREG(status.st_mode):
            return "text", "No preview for links or special files"
        if status.st_size > 2 * 1024 * 1024:
            return "text", "File too large to preview"
        # A file can be replaced between lstat and open. Don't block on a FIFO or read a device.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return "text", "No preview for special files"
            data = os.read(fd, PREVIEW_BYTES)
        finally:
            os.close(fd)
        if b"\0" in data:
            return "text", "Binary file"
        if root and entry.group != "Untracked":
            return diff_preview(entry, root)
        return "text", data.decode("utf-8", "replace")
    except OSError:
        return "text", "Cannot read this path"


class Finder:
    def __init__(self, cwd: str, tab: str, pane: str, remote: bool = False) -> None:
        config = settings()
        self.cwd = cwd
        self.pane = pane
        self.remote = remote
        self.editor = str(config.get("editor") or "")
        self.root = repository_root(cwd)
        self.base = self.root if self.root and config.get("root") != "directory" else cwd
        self.hidden = config.get("hidden") is True
        self.tab = tab if tab in TAB_IDS else "files"
        self.entries: dict[str, list[Entry]] = {}
        self.capabilities = picker_capabilities()
        self.live = "pick-query-events" in self.capabilities
        if not self.live:
            # The legacy search action must be declared up front if any tab overflows.
            for name in TAB_IDS:
                self.load(name)

    def load(self, tab: str) -> None:
        if tab in self.entries:
            return
        if tab in ("files", "dirs"):
            self.entries["files"], self.entries["dirs"] = tree_entries(
                self.base, self.root is not None, self.hidden
            )
        elif tab == "changed":
            self.entries[tab] = changed_entries(self.root, self.base) if self.root else []
        elif tab == "jump":
            panes = session_panes()
            if not self.remote and os.environ.get("ROZI_REMOTE_HOST"):
                panes = [pane for pane in panes if pane.get("workspace") == 0]
            self.entries[tab] = jump_entries(panes, self.cwd)

    def oversized(self, tab: str) -> bool:
        return len(self.entries[tab]) > MAX_ROWS

    def answers_query(self, tab: str) -> bool:
        # Small grouped tabs keep their order and let rozi filter the complete list.
        return tab in RANKED_TABS or self.oversized(tab)

    def rows(self, tab: str, query: str = "") -> list[dict[str, object]]:
        return [entry.row() for entry in search(self.entries[tab], query)[:MAX_ROWS]]

    def request(self) -> dict[str, object]:
        copy = {"id": "copy", "key": "ctrl-y", "label": "copy", "close": True}
        if "pick-copy" in self.capabilities:
            copy["copy"] = True
        request: dict[str, object] = {
            "title": f"Find in {os.path.basename(self.base) or self.base}",
            # A preview needs the room that long paths would otherwise take.
            "width": 70 if "pick-preview" in self.capabilities else 90,
            "empty": "Nothing here",
            "tabs": TABS,
            "tab": self.tab,
            "rows": LOADING if self.live else self.rows(self.tab),
            "actions": [
                {"id": "go", "key": "ctrl-g", "label": "go", "close": True},
                {"id": "open", "key": "ctrl-o", "label": "open", "close": True},
                copy,
            ],
        }
        if "pick-preview" in self.capabilities:
            request["preview"] = True
        if "pick-multi" in self.capabilities:
            request["multi"] = True
        if self.live:
            request["report_query"] = True
        elif any(self.oversized(tab) for tab in self.entries):
            # An older rozi does not say what is typed: offer the whole tree behind a key.
            request["actions"].append(
                {
                    "id": "search",
                    "key": "ctrl-f",
                    "label": "search all",
                    "prompt": {"title": "Search every entry", "from_query": True},
                }
            )
            total = len(self.entries["files"])
            if total > MAX_ROWS:
                request["placeholder"] = f"Search recent files, or Ctrl+F for all {total:,}…"
        return request

    # Actions

    def insert(self, entries: list[Entry]) -> None:
        text = "".join(typed_path(entry, self.cwd, self.base) + " " for entry in entries)
        target = ["--target", self.pane] if self.pane else []
        if not rozi("send-text", *target, text):
            raise FinderError("Could not type into the pane")

    def at_shell_prompt(self) -> bool:
        for pane in session_panes():
            if str(pane.get("id")) == self.pane:
                # rozi names no foreground program while the pane's own shell waits at its prompt.
                program = pane.get("foreground_program")
                return program is None or program in SHELLS
        return False

    def go(self, entry: Entry) -> None:
        directory = entry.path if entry.is_dir else os.path.dirname(entry.path)
        if not os.path.isdir(directory):
            raise FinderError(f"{home_relative(directory)} is not a directory")
        if self.pane and self.at_shell_prompt():
            command = "cd -- " + shlex.quote(directory)
            if rozi("send-text", "--target", self.pane, command) and rozi(
                "send-keys", "--target", self.pane, "Enter"
            ):
                return
            raise FinderError("Could not type into the pane")
        # Something other than a shell has the pane: never type a command into it.
        if not rozi("split", "--cwd", directory, "--focus"):
            raise FinderError("Could not open a pane")

    def open(self, entries: list[Entry]) -> None:
        files = [entry.path for entry in entries if not entry.is_dir]
        for entry in entries:
            if entry.is_dir and not rozi("split", "--cwd", entry.path, "--focus"):
                raise FinderError("Could not open a pane")
        if not files:
            return
        editor = self.editor or os.environ.get("VISUAL") or os.environ.get("EDITOR") or ""
        argv = shlex.split(editor)
        if not argv:
            raise FinderError("Set $VISUAL or $EDITOR on this host, or `editor` in [extensions.finder]")
        if not rozi("split", "--cwd", self.base, "--focus", "--argv", *argv, *files):
            raise FinderError("Could not open a pane")

    def act(self, tab: str, event: dict[str, object]) -> None:
        action = event.get("action") or ("go" if tab == "jump" else "insert")
        selected = event.get("selected")
        marked = event.get("marked") if "pick-multi" in self.capabilities else None
        paths = marked if isinstance(marked, list) and marked else [selected]
        by_path = {entry.path: entry for entry in self.entries[tab]}
        entries = [by_path[p] for p in paths if isinstance(p, str) and p in by_path]
        if not entries:
            return
        if action == "go":
            self.go(by_path.get(selected, entries[0]))
        elif action == "insert":
            self.insert(entries)
        elif action == "open":
            self.open(entries)
        elif action == "copy":
            if "pick-copy" not in self.capabilities or event.get("copied") is not True:
                if self.remote:
                    raise FinderError("Update rozi on both machines to copy from a picker over SSH")
                copy_to_clipboard("\n".join(entry.path for entry in entries))
                label = home_relative(entries[0].path) if len(entries) == 1 else f"{len(entries)} paths"
                notify(f"Copied {label}")

    # Picker stream

    def serve(self) -> None:
        try:
            process = subprocess.Popen(
                [ROZI, "pick", "--json"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as error:
            raise FinderError("rozi picker unavailable") from error
        assert process.stdin is not None and process.stdout is not None

        def send(payload: dict[str, object]) -> bool:
            try:
                process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                process.stdin.flush()
                return True
            except (BrokenPipeError, OSError, ValueError):
                return False

        # Replies are read on a thread so that search text typed faster than it can be answered
        # is answered once, for the newest text.
        replies: queue.Queue[dict[str, object] | None] = queue.Queue()

        def read_replies() -> None:
            for line in process.stdout:
                try:
                    reply = json.loads(line)
                except json.JSONDecodeError:
                    continue
                replies.put(reply if isinstance(reply, dict) else None)
            replies.put(None)

        threading.Thread(target=read_replies, daemon=True).start()
        waiting: list[dict[str, object] | None] = []

        # A slow filesystem must not hold up query replies. Only the main loop writes to rozi.
        highlights: queue.SimpleQueue[dict[str, object] | None] = queue.SimpleQueue()
        latest = None

        def read_previews() -> None:
            while (request := highlights.get()) is not None:
                if request is not latest:
                    continue
                tab = request["tab"]
                entry = next((e for e in self.entries[tab] if e.path == request["highlighted"]), None)
                if entry:
                    kind, text = preview(entry, self.root if tab == "changed" else None)
                    replies.put({
                        "request": request,
                        "tab": tab,
                        "preview": {"id": entry.path, "kind": kind, "text": text},
                    })

        if "pick-preview" in self.capabilities:
            threading.Thread(target=read_previews, daemon=True).start()

        def next_reply() -> dict[str, object] | None:
            reply = waiting.pop() if waiting else replies.get()
            while reply is not None and "query" in reply:
                try:
                    later = replies.get_nowait()
                except queue.Empty:
                    break
                if later is not None and "query" in later and later.get("tab") == reply.get("tab"):
                    reply = later
                else:
                    waiting.append(later)
                    break
            return reply

        # rozi keeps each tab's rows and query across switches. Send its initial rows once,
        # even when another tab already populated the shared file and directory cache.
        shown: set[str] = set()

        def show(tab: str) -> bool:
            if tab != self.tab and tab not in self.entries:
                if not send({"tab": tab, "rows": LOADING}):
                    return False
            self.load(tab)
            shown.add(tab)
            snapshot = {"tab": tab, "rows": self.rows(tab)}
            if self.live and self.answers_query(tab):
                # Discard the unfiltered snapshot if the user typed during the scan.
                snapshot["query_seq"] = 0
            return send(snapshot)

        try:
            alive = send(self.request())
            if self.live:
                alive = alive and show(self.tab)
            else:
                shown.add(self.tab)
                for tab in TAB_IDS:
                    if alive and tab != self.tab:
                        alive = show(tab)
            while alive:
                event = next_reply()
                if event is None or event.get("cancelled"):
                    break
                tab = event.get("tab")
                if tab not in TAB_IDS:
                    continue
                if "preview" in event:
                    if latest is not None and event.get("request") is latest:
                        alive = send({"tab": tab, "preview": event["preview"]})
                    continue
                if latest and latest["tab"] != tab:
                    latest = None
                if tab not in shown and not show(tab):
                    break
                action = event.get("action")
                query = event.get("query", event.get("input") if action == "search" else None)
                if "highlighted" in event and "pick-preview" in self.capabilities:
                    latest = event
                    highlights.put(event)
                elif isinstance(query, str):
                    if self.answers_query(tab):
                        answer: dict[str, object] = {"tab": tab, "rows": self.rows(tab, query)}
                        if "query_seq" in event:
                            # rozi drops an answer to text that has since changed.
                            answer["query_seq"] = event["query_seq"]
                        alive = send(answer)
                elif action is not None or "selected" in event:
                    self.act(tab, event)
                    break
        finally:
            latest = None
            highlights.put(None)
            try:
                process.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
            process.wait()


def main(arguments: list[str]) -> int:
    if not os.environ.get("ROZI_EXTENSION"):
        print("run this through rozi: rozi run-action finder.files", file=sys.stderr)
        return 2
    try:
        tab = arguments[0] if arguments and arguments[0] in TAB_IDS else "files"
        remote = arguments[1:] == ["remote"]
        pane = os.environ.get("ROZI_SOURCE_PANE", "")
        if remote or os.environ.get("ROZI_REMOTE_HOST"):
            if remote:
                # Placed commands have no source pane. Pin both cwd and input to one focus.
                try:
                    layout = json.loads(run([ROZI, "layout", "get", "--format", "json"]) or "{}")
                    pane = str(layout["data"]["client"]["focused_pane"])
                except (ValueError, KeyError, TypeError):
                    raise FinderError("Focus a pane and try Finder again") from None
            matches = [p for p in session_panes() if str(p.get("id")) == pane]
            if len(matches) != 1:
                raise FinderError("Cannot identify the pane. Close scratchpad panes and try again")
            source = matches[0]
            if not remote and source.get("workspace") != 0:
                if not rozi("run-action", f"finder.remote-{tab}"):
                    raise FinderError("Could not start Finder on the session host")
                return 0
            cwd = source.get("cwd")
            if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
                raise FinderError("Pane directory unavailable. Change directory and try again")
        else:
            cwd = os.getcwd()
        Finder(cwd, tab, pane, remote).serve()
    except FinderError as error:
        # The notification is the report; a non-zero exit would add rozi's vaguer one.
        notify(str(error), error=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
