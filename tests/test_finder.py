"""Tests for the finder extension, with `rozi` replaced by a recorder and Git run for real.

Run from the repository root:

    python3 -m unittest discover tests -p 'test_*.py'
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))

import finder  # noqa: E402

REAL_RUN = subprocess.run
REAL_POPEN = subprocess.Popen


def git(root: Path, *args: str) -> None:
    REAL_RUN(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
    )


def write(root: Path, relative: str, age: float = 0, text: str = "x") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    stamp = path.stat().st_mtime - age
    os.utime(path, (stamp, stamp))


class TempDirTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()


class ListingTest(TempDirTest):
    def test_missing_git_never_exposes_ignored_files(self) -> None:
        write(self.root, "repo/.git/config")
        write(self.root, "repo/src/private.txt")
        with mock.patch.object(finder, "run", return_value=None):
            with self.assertRaisesRegex(finder.FinderError, "git"):
                finder.repository_root(str(self.root / "repo/src"))
            files, dirs = finder.tree_entries(str(self.root), False, hidden=True)
            self.assertFalse(files)
            self.assertEqual([entry.label for entry in dirs], [".", "repo/"])
            with self.assertRaisesRegex(finder.FinderError, "Git"):
                finder.tree_entries(str(self.root / "repo"), True, hidden=True)

    def test_a_repository_lists_what_git_does_newest_first(self) -> None:
        git(self.root, "init", "-q")
        write(self.root, ".gitignore", age=900, text="build/\n")
        write(self.root, "src/old.rs", age=600)
        write(self.root, "src/api/new.rs", age=10)
        write(self.root, "docs/gone.md", age=300)
        write(self.root, "build/out.bin")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "init")
        (self.root / "docs/gone.md").unlink()
        write(self.root, "notes.txt", age=60)  # untracked, not ignored

        files, dirs = finder.tree_entries(str(self.root), True, hidden=False)

        self.assertEqual(
            [entry.label for entry in files],
            ["src/api/new.rs", "notes.txt", "src/old.rs", ".gitignore"],
        )
        # A directory is as recent as the newest file anywhere under it.
        self.assertEqual([entry.label for entry in dirs], [".", "src/", "src/api/"])
        self.assertEqual(dirs[0].path, str(self.root))

    def test_outside_a_repository_dot_entries_are_listed_only_when_asked(self) -> None:
        write(self.root, "a.txt")
        write(self.root, ".cache/blob")
        write(self.root, ".git/config")
        (self.root / "empty").mkdir()

        files, dirs = finder.tree_entries(str(self.root), False, hidden=False)
        self.assertEqual([entry.label for entry in files], ["a.txt"])
        self.assertEqual([entry.label for entry in dirs], [".", "empty/"])

        files, _ = finder.tree_entries(str(self.root), False, hidden=True)
        self.assertEqual(sorted(entry.label for entry in files), [".cache/blob", "a.txt"])

    def test_a_repository_inside_a_plain_directory_keeps_its_ignored_files_out(self) -> None:
        project = self.root / "project"
        project.mkdir()
        git(project, "init", "-q")
        write(project, ".gitignore", text="target/\n")
        write(project, "src/main.rs")
        write(project, "target/debug/app")
        write(self.root, "notes.txt")

        files, dirs = finder.tree_entries(str(self.root), False, hidden=False)

        self.assertEqual(
            sorted(entry.label for entry in files),
            ["notes.txt", "project/.gitignore", "project/src/main.rs"],
        )
        self.assertEqual(sorted(entry.label for entry in dirs), [".", "project/", "project/src/"])

    def test_changes_are_grouped_and_a_rename_lists_only_its_new_path(self) -> None:
        git(self.root, "init", "-q")
        for name in ("keep.rs", "moved.rs", "staged.rs"):
            write(self.root, name, text=name * 20)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "init")
        write(self.root, "keep.rs", text="changed")
        git(self.root, "mv", "moved.rs", "renamed.rs")
        write(self.root, "staged.rs", text="staged")
        git(self.root, "add", "staged.rs")
        write(self.root, "new dir/file.rs")

        entries = finder.changed_entries(str(self.root), str(self.root))

        self.assertEqual(
            [(entry.group, entry.label, entry.description) for entry in entries],
            [
                ("Changed", "keep.rs", "modified"),
                ("Staged", "renamed.rs", "renamed"),
                ("Staged", "staged.rs", "modified"),
                ("Untracked", "new dir/", "untracked"),
            ],
        )
        self.assertTrue(entries[-1].is_dir)


class JumpTest(unittest.TestCase):
    def test_other_panes_come_before_zoxide_without_repeats(self) -> None:
        panes = [
            {"id": 1, "cwd": "/work/here", "foreground_program": None},
            {"id": 2, "cwd": "/work/api", "foreground_program": "nvim"},
            {"id": 3, "cwd": "/work/api", "foreground_program": None},
            {"id": 4, "cwd": None},
        ]
        with mock.patch.object(finder, "run", return_value="/work/api\n/work/here\n/srv/site\n"):
            entries = finder.jump_entries(panes, "/work/here")
        self.assertEqual(
            [(entry.group, entry.path, entry.description) for entry in entries],
            [("Panes", "/work/api", "nvim"), ("Frequent", "/srv/site", "")],
        )


class SearchTest(unittest.TestCase):
    def test_the_closest_name_ranks_first_and_ties_keep_their_order(self) -> None:
        labels = [
            "src/sidebar/tree.rs",
            "tests/my_sidebar.rs",
            "docs/s_i_d_e_bar.md",
            "src/sidebar_tree.rs",
            "docs/sidebar.md",
            "src/sidebar/rows.rs",
            "src/store/mod.rs",
        ]
        entries = [finder.Entry("/r/" + label, label, False) for label in labels]
        self.assertEqual(
            [entry.label for entry in finder.search(entries, "SideBar")],
            [
                "docs/sidebar.md",  # the name itself
                "src/sidebar_tree.rs",  # a name starting with it
                "tests/my_sidebar.rs",  # a name containing it
                "src/sidebar/tree.rs",  # paths containing it, in the order given
                "src/sidebar/rows.rs",
                "docs/s_i_d_e_bar.md",  # its letters in order
            ],
        )
        self.assertEqual(
            [entry.label for entry in finder.search(entries, "store mod")],
            ["src/store/mod.rs"],
        )
        self.assertEqual(finder.search(entries, "  "), entries)


class TypedPathTest(unittest.TestCase):
    def typed(self, path: str, is_dir: bool = False) -> str:
        return finder.typed_path(finder.Entry(path, "", is_dir), "/repo/src", "/repo")

    def test_paths_are_relative_inside_the_project_and_quoted_for_a_shell(self) -> None:
        self.assertEqual(self.typed("/repo/src/main.rs"), "main.rs")
        self.assertEqual(self.typed("/repo/docs/my notes.md"), "'../docs/my notes.md'")
        self.assertEqual(self.typed("/repo/src/-flag"), "./-flag")
        self.assertEqual(self.typed("/repo/src/api", is_dir=True), "api/")
        self.assertEqual(self.typed("/repo/src", is_dir=True), "./")
        # A sibling that only shares a name prefix is not inside the project.
        self.assertEqual(self.typed("/repo-old/x"), "/repo-old/x")


class FakeRozi:
    """Records every `rozi` call and answers `list-panes` with the given panes."""

    def __init__(self, panes: list[dict[str, object]], capabilities: list[str] = []) -> None:
        self.panes = panes
        self.capabilities = capabilities
        self.calls: list[list[str]] = []

    def __call__(self, argv, **_options):
        if argv[0] != finder.ROZI:
            return REAL_RUN(argv, **_options)
        self.calls.append(list(argv[1:]))
        stdout = ""
        if argv[1] == "list-panes":
            stdout = json.dumps({"ok": True, "data": self.panes})
        elif argv[1] == "layout":
            stdout = json.dumps({"data": {"client": {"focused_pane": 8}}})
        elif argv[1] == "api":
            stdout = json.dumps({"capabilities": self.capabilities})
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    def sent(self) -> list[list[str]]:
        return [call for call in self.calls if call[0] not in {"list-panes", "layout", "pick", "api"}]


class FakePicker:
    """A `rozi pick --json` process that replies with canned lines."""

    def __init__(self, replies: list[dict[str, object]]) -> None:
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("".join(json.dumps(reply) + "\n" for reply in replies))
        self.written = ""
        self.stdin.close = lambda: setattr(self, "written", self.stdin.getvalue())

    def launch(self, argv, **options):
        if argv == [finder.ROZI, "pick", "--json"]:
            return self
        return REAL_POPEN(argv, **options)

    def wait(self) -> int:
        return 0

    def lines(self) -> list[dict[str, object]]:
        return [json.loads(line) for line in self.written.splitlines()]


class RoutingTest(TempDirTest):
    def start(self, fake, *args, host="server", replies=()):
        picker = FakePicker(list(replies))
        env = {"ROZI_EXTENSION": "finder", "ROZI_SOURCE_PANE": "7", "ROZI_REMOTE_HOST": host}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(finder.subprocess, "run", fake),
            mock.patch.object(finder.subprocess, "Popen", picker.launch),
        ):
            self.assertEqual(finder.main(list(args)), 0)
        return picker.lines()

    def test_local_startup_does_not_query_panes(self):
        fake = FakeRozi([], ["pick-query-events"])
        with mock.patch.object(finder.os, "getcwd", return_value=str(self.root)):
            self.start(fake, "files", host="")
        self.assertEqual(fake.calls, [["api", "describe"]])

    def test_client_dispatches_each_tab_without_scanning_here(self):
        for tab in finder.TAB_IDS:
            fake = FakeRozi([{"id": 7, "workspace": 1, "cwd": "/remote"}])
            self.assertEqual(self.start(fake, tab), [])
            self.assertEqual(fake.sent(), [["run-action", f"finder.remote-{tab}"]])

    def test_scratch_uses_its_local_directory_and_skips_remote_jump_paths(self):
        write(self.root, "local")
        fake = FakeRozi([
            {"id": 7, "workspace": 0, "cwd": str(self.root)},
            {"id": 8, "workspace": 1, "cwd": "/remote"},
        ])
        event = {"selected": str(self.root / "local"), "tab": "files"}
        lines = self.start(fake, "files", replies=[event])
        self.assertEqual(fake.sent(), [["send-text", "--target", "7", "local "]])
        self.assertNotIn("/remote", [row["id"] for row in lines[-1]["rows"]])

    def test_placed_command_uses_current_focus_for_both_directory_and_input(self):
        write(self.root, "remote")
        fake = FakeRozi([{"id": 8, "workspace": 1, "cwd": str(self.root)}])
        self.start(fake, "files", "remote", host="",
                   replies=[{"selected": str(self.root / "remote"), "tab": "files"}])
        self.assertEqual(fake.sent(), [["send-text", "--target", "8", "remote "]])

    def test_ambiguous_source_and_missing_directory_never_scan(self):
        fake = FakeRozi([{"id": 7, "workspace": 0}, {"id": 7, "workspace": 1}])
        self.assertEqual(self.start(fake, "files"), [])
        self.assertIn("scratchpad", fake.sent()[0][1])
        fake = FakeRozi([{"id": 8, "cwd": str(self.root / "gone")}])
        self.assertEqual(self.start(fake, "files", "remote", host=""), [])
        self.assertIn("Change directory", fake.sent()[0][1])

    def test_remote_copy_never_uses_a_host_clipboard_tool(self):
        write(self.root, "file")
        fake = FakeRozi([{"id": 8, "cwd": str(self.root)}])
        with mock.patch.object(finder, "copy_to_clipboard") as copy:
            self.start(fake, "files", "remote", host="", replies=[
                {"action": "copy", "tab": "files", "selected": str(self.root / "file")}
            ])
        copy.assert_not_called()
        self.assertIn("copy from a picker", fake.sent()[0][1])


class FinderTest(TempDirTest):
    def finder(self, fake: FakeRozi, tab: str = "files", **config: object) -> finder.Finder:
        environment = {
            "ROZI_EXTENSION": "finder",
            "ROZI_SOURCE_PANE": "7",
            "ROZI_EXTENSION_CONFIG": json.dumps(config),
            "EDITOR": "vi",
        }
        patches = [
            mock.patch.dict(os.environ, environment),
            mock.patch.object(finder.subprocess, "run", fake),
            mock.patch.object(finder.shutil, "which", return_value=None),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return finder.Finder(str(self.root), tab, "7")

    def serve(self, instance: finder.Finder, *replies: dict[str, object]) -> FakePicker:
        picker = FakePicker(list(replies))
        with mock.patch.object(finder.subprocess, "Popen", picker.launch):
            instance.serve()
        return picker

    def test_picker_opens_before_scanning_and_only_loads_visited_tabs(self) -> None:
        git(self.root, "init", "-q")
        write(self.root, "src/main.rs")
        fake = FakeRozi([], capabilities=["pick-query-events"])
        picker = FakePicker([{"tab": "dirs"}, {"tab": "files"}, {"cancelled": True}])
        tree_entries = finder.tree_entries

        def scan(*args):
            self.assertTrue(picker.stdin.getvalue(), "the picker must open before the scan")
            opening = json.loads(picker.stdin.getvalue())
            self.assertEqual(opening["tab"], "files")
            self.assertIn("disabled", opening["rows"][0])
            return tree_entries(*args)

        with (
            mock.patch.object(finder, "tree_entries", side_effect=scan) as tree,
            mock.patch.object(finder, "changed_entries") as changed,
            mock.patch.object(finder, "jump_entries") as jump,
            mock.patch.object(finder.subprocess, "Popen", picker.launch),
        ):
            self.finder(fake).serve()

        tree.assert_called_once()
        changed.assert_not_called()
        jump.assert_not_called()
        self.assertFalse(any(call[0] == "list-panes" for call in fake.calls))
        _, files, dirs = picker.lines()
        self.assertEqual([row["label"] for row in files["rows"]], ["src/main.rs"])
        self.assertEqual([row["label"] for row in dirs["rows"]], [".", "src/"])

    def test_opening_jump_skips_the_tree_and_opens_the_selected_directory(self) -> None:
        fake = FakeRozi([{"id": 8, "cwd": "/other"}], capabilities=["pick-query-events"])
        with mock.patch.object(finder, "tree_entries", return_value=([], [])) as tree:
            picker = self.serve(
                self.finder(fake, "jump"),
                {"action": "open", "tab": "jump", "selected": "/other"},
            )
        tree.assert_not_called()
        self.assertEqual(picker.lines()[1]["rows"][0]["id"], "/other")
        self.assertEqual(fake.sent(), [["split", "--cwd", "/other", "--focus"]])

    def test_enter_types_the_quoted_path_into_the_source_pane(self) -> None:
        write(self.root, "my file.txt")
        fake = FakeRozi([{"id": 7, "cwd": str(self.root), "foreground_program": "claude"}])
        instance = self.finder(fake)
        picker = self.serve(
            instance, {"selected": str(self.root / "my file.txt"), "tab": "files"}
        )
        self.assertEqual(fake.sent(), [["send-text", "--target", "7", "'my file.txt' "]])
        request, *later = picker.lines()
        self.assertEqual([row["label"] for row in request["rows"]], ["my file.txt"])
        # Every other tab is filled without waiting for a switch.
        self.assertEqual({line["tab"] for line in later}, {"dirs", "changed", "jump"})

    def test_go_changes_directory_only_at_a_shell_prompt(self) -> None:
        write(self.root, "src/main.rs")
        target = str(self.root / "src")
        event = {"action": "go", "selected": str(self.root / "src/main.rs"), "tab": "files"}

        for program in (None, "zsh"):
            fake = FakeRozi([{"id": 7, "cwd": str(self.root), "foreground_program": program}])
            self.serve(self.finder(fake), event)
            self.assertEqual(
                fake.sent(),
                [
                    ["send-text", "--target", "7", f"cd -- {target}"],
                    ["send-keys", "--target", "7", "Enter"],
                ],
            )

        fake = FakeRozi([{"id": 7, "cwd": str(self.root), "foreground_program": "nvim"}])
        self.serve(self.finder(fake), event)
        self.assertEqual(fake.sent(), [["split", "--cwd", target, "--focus"]])

    def test_enter_on_the_jump_tab_goes_there(self) -> None:
        other = self.root / "other"
        other.mkdir()
        fake = FakeRozi(
            [
                {"id": 7, "cwd": str(self.root), "foreground_program": None},
                {"id": 8, "cwd": str(other), "foreground_program": None},
            ]
        )
        picker = self.serve(
            self.finder(fake, tab="jump"), {"selected": str(other), "tab": "jump"}
        )
        self.assertEqual(picker.lines()[0]["tab"], "jump")
        self.assertEqual(fake.sent()[0], ["send-text", "--target", "7", f"cd -- {other}"])

    def test_open_starts_the_editor_or_a_pane_in_a_directory(self) -> None:
        write(self.root, "src/main.rs")
        fake = FakeRozi([])
        self.serve(
            self.finder(fake, editor="code -w"),
            {"action": "open", "selected": str(self.root / "src/main.rs"), "tab": "files"},
        )
        self.assertEqual(
            fake.sent(),
            [
                [
                    "split",
                    "--cwd",
                    str(self.root),
                    "--focus",
                    "--argv",
                    "code",
                    "-w",
                    str(self.root / "src/main.rs"),
                ]
            ],
        )

        fake = FakeRozi([])
        self.serve(
            self.finder(fake),
            {"action": "open", "selected": str(self.root / "src"), "tab": "dirs"},
        )
        self.assertEqual(fake.sent(), [["split", "--cwd", str(self.root / "src"), "--focus"]])

    def test_open_uses_host_environment_or_explains_how_to_set_an_editor(self):
        write(self.root, "file")
        fake = FakeRozi([])
        instance = self.finder(fake)
        event = {"action": "open", "tab": "files", "selected": str(self.root / "file")}
        with mock.patch.dict(os.environ, VISUAL="nvim -p"):
            self.serve(instance, event)
        self.assertEqual(fake.sent()[0][-3:], ["nvim", "-p", str(self.root / "file")])
        with mock.patch.dict(os.environ, VISUAL="", EDITOR=""):
            with self.assertRaisesRegex(finder.FinderError, "on this host"):
                self.serve(instance, event)

    def test_search_all_reaches_entries_past_the_row_limit(self) -> None:
        for index in range(finder.MAX_ROWS + 5):
            write(self.root, f"pkg/mod_{index:04}.py", age=index)
        last = str(self.root / f"pkg/mod_{finder.MAX_ROWS + 4:04}.py")
        fake = FakeRozi([{"id": 7, "cwd": str(self.root), "foreground_program": None}])
        instance = self.finder(fake)

        picker = self.serve(
            instance,
            {"action": "search", "input": "0516", "tab": "files"},
            {"selected": last, "tab": "files"},
        )

        request = picker.lines()[0]
        self.assertEqual(len(request["rows"]), finder.MAX_ROWS)
        self.assertNotIn(last, [row["id"] for row in request["rows"]])
        self.assertIn("search", [action["id"] for action in request["actions"]])
        self.assertEqual(picker.lines()[-1], {"tab": "files", "rows": [mock.ANY]})
        self.assertEqual(picker.lines()[-1]["rows"][0]["id"], last)
        self.assertEqual(fake.sent(), [["send-text", "--target", "7", "pkg/mod_0516.py "]])

    def test_a_rozi_that_reports_search_text_is_answered_with_matching_rows(self) -> None:
        for index in range(finder.MAX_ROWS + 5):
            write(self.root, f"pkg/mod_{index:04}.py", age=index)
        last = str(self.root / f"pkg/mod_{finder.MAX_ROWS + 4:04}.py")
        fake = FakeRozi([], capabilities=["pick-query-events"])

        picker = self.serve(
            self.finder(fake),
            {"query": "05", "query_seq": 1, "tab": "files"},
            {"query": "0516", "query_seq": 2, "tab": "files"},
            # A grouped tab keeps its order, and the picker filters it.
            {"query": "pk", "tab": "changed"},
            {"selected": last, "tab": "files"},
        )

        request, *later = picker.lines()
        self.assertIs(request["report_query"], True)
        self.assertNotIn("search", [action["id"] for action in request["actions"]])
        self.assertEqual(later[0]["query_seq"], 0)
        answers = [line for line in later if line.get("query_seq")]
        self.assertEqual({line["tab"] for line in answers}, {"files"})
        self.assertEqual([row["id"] for row in answers[-1]["rows"]], [last])
        self.assertEqual(answers[-1]["query_seq"], 2)
        self.assertEqual(fake.sent(), [["send-text", "--target", "7", "pkg/mod_0516.py "]])

    def test_a_small_tree_offers_no_search_all(self) -> None:
        write(self.root, "a.txt")
        request = self.finder(FakeRozi([])).request()
        self.assertNotIn("search", [action["id"] for action in request["actions"]])
        self.assertNotIn("placeholder", request)

    def test_copy_without_a_clipboard_tool_says_so(self) -> None:
        write(self.root, "a.txt")
        fake = FakeRozi([])
        event = {"action": "copy", "selected": str(self.root / "a.txt"), "tab": "files"}
        with self.assertRaisesRegex(finder.FinderError, "clipboard"):
            self.serve(self.finder(fake), event)
        self.assertEqual(fake.sent(), [])

    def test_file_and_directory_previews_are_bounded(self) -> None:
        write(self.root, "dir/a", text="a" * 100_000)
        write(self.root, "dir/b/c")
        entry = finder.Entry(str(self.root / "dir/a"), "a", False)
        self.assertEqual(finder.preview(entry, None), ("text", "a" * finder.PREVIEW_BYTES))
        directory = finder.Entry(str(self.root / "dir"), "dir", True)
        self.assertEqual(finder.preview(directory, None), ("text", "a\nb/"))
        with mock.patch.object(finder.os, "open", side_effect=PermissionError):
            self.assertEqual(finder.preview(entry, None), ("text", "Cannot read this path"))
        (self.root / "dir/a").write_bytes(b"binary\0data")
        self.assertEqual(finder.preview(entry, None), ("text", "Binary file"))
        with (self.root / "dir/a").open("wb") as file:
            file.truncate(100_000_000)
        self.assertEqual(finder.preview(entry, None), ("text", "File too large to preview"))

    def test_preview_never_opens_special_files_or_follows_links_to_them(self) -> None:
        os.mkfifo(self.root / "pipe")
        (self.root / "link").symlink_to(self.root / "pipe")
        with mock.patch.object(finder.os, "open") as opened:
            for path in (self.root / "pipe", self.root / "link", "/dev/null"):
                entry = finder.Entry(str(path), "", False, "modified", "Changed")
                kind, text = finder.preview(entry, str(self.root))
                self.assertEqual(kind, "text")
                self.assertIn("special", text)
            opened.assert_not_called()

    def test_changed_previews_use_the_matching_diff_and_literal_path(self) -> None:
        git(self.root, "init", "-q")
        for name in ("*.txt", "other.txt", "gone", "staged"):
            write(self.root, name, text="old\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "init")
        (self.root / "gone").unlink()
        write(self.root, "*.txt", text="new\n")
        write(self.root, "other.txt", text="unrelated\n")
        write(self.root, "staged", text="index\n")
        git(self.root, "add", "staged")
        write(self.root, "untracked", text="fresh\n")
        root = str(self.root)
        previews = {e.label: finder.preview(e, root) for e in finder.changed_entries(root, root)}
        self.assertEqual(previews["*.txt"][0], "diff")
        self.assertIn("+new", previews["*.txt"][1])
        self.assertNotIn("unrelated", previews["*.txt"][1])
        self.assertIn("+index", previews["staged"][1])
        self.assertIn("-old", previews["gone"][1])
        self.assertEqual(previews["untracked"], ("text", "fresh\n"))

    def test_picker_capabilities_are_independent(self) -> None:
        for capability in ("pick-multi", "pick-preview", "pick-copy", "pick-query-events"):
            fake = FakeRozi([], [capability])
            request = self.finder(fake).request()
            self.assertEqual("multi" in request, capability == "pick-multi")
            self.assertEqual("preview" in request, capability == "pick-preview")
            self.assertEqual("copy" in request["actions"][2], capability == "pick-copy")
            self.assertEqual("report_query" in request, capability == "pick-query-events")
            self.assertEqual(fake.calls.count(["api", "describe"]), 1)

    def test_preview_requires_both_capability_and_highlight(self) -> None:
        write(self.root, "a")
        for capabilities, event in [
            ([], {"tab": "files", "highlighted": str(self.root / "a")}),
            (["pick-preview"], {"tab": "files", "selected": str(self.root / "a")}),
        ]:
            with mock.patch.object(finder, "preview") as preview:
                picker = self.serve(self.finder(FakeRozi([], capabilities)), event)
            preview.assert_not_called()
            self.assertFalse(any("preview" in line for line in picker.lines()[1:]))

    def test_a_slow_preview_does_not_block_queries_or_replace_a_newer_highlight(self):
        for name in ("old", "new"):
            write(self.root, name)
        fake = FakeRozi([], ["pick-query-events", "pick-preview"])
        instance = self.finder(fake)
        picker = FakePicker([])
        started, answered, shown = threading.Event(), threading.Event(), threading.Event()
        old, new = (str(self.root / name) for name in ("old", "new"))

        def replies():
            yield json.dumps({"tab": "files", "highlighted": old})
            if started.wait(3):
                yield json.dumps({"tab": "files", "highlighted": new})
                yield json.dumps({"tab": "files", "query": "new", "query_seq": 1})
                shown.wait(3)

        def read(entry, root):
            if entry.path == old:
                started.set()
                if not answered.wait(3):
                    shown.set()
            return "text", entry.label

        def flush():
            last = json.loads(picker.stdin.getvalue().splitlines()[-1])
            if last.get("query_seq") == 1:
                answered.set()
            if isinstance(last.get("preview"), dict):
                shown.set()

        picker.stdout = replies()
        picker.stdin.flush = flush
        with (
            mock.patch.object(finder.subprocess, "Popen", picker.launch),
            mock.patch.object(finder, "preview", side_effect=read),
        ):
            instance.serve()
        self.assertTrue(answered.is_set())
        self.assertEqual([line for line in picker.lines()[1:] if "preview" in line], [
            {"tab": "files", "preview": {"id": new, "kind": "text", "text": "new"}}
        ])

    def test_marks_override_highlight_and_survive_empty_search(self):
        for name in ("a", "b b", "c"):
            write(self.root, name)
        a, b, c = (str(self.root / name) for name in ("a", "b b", "c"))
        fake = FakeRozi([], ["pick-query-events", "pick-multi"])
        self.serve(self.finder(fake),
                   {"tab": "files", "query": "missing", "query_seq": 1},
                   {"tab": "files", "marked": [b, a], "selected": None})
        self.assertEqual(fake.sent(), [["send-text", "--target", "7", "'b b' a "]])
        fake = FakeRozi([], ["pick-multi"])
        self.serve(self.finder(fake, editor="vim -p"),
                   {"tab": "files", "action": "open", "marked": [b, a], "selected": c})
        self.assertEqual(fake.sent(), [
            ["split", "--cwd", str(self.root), "--focus", "--argv", "vim", "-p", b, a]
        ])

    def test_each_marked_directory_gets_its_own_shell(self):
        write(self.root, "a/b/file")
        paths = [str(self.root / name) for name in ("a/b", "a")]
        fake = FakeRozi([], ["pick-multi"])
        self.serve(self.finder(fake, "dirs"),
                   {"tab": "dirs", "selected": None, "action": "open", "marked": paths})
        self.assertEqual(fake.sent(), [["split", "--cwd", path, "--focus"] for path in paths])

    def test_go_uses_the_highlight_even_with_marks(self):
        write(self.root, "a/b/file")
        fake = FakeRozi([], ["pick-multi"])
        self.serve(self.finder(fake, "dirs"), {
            "tab": "dirs", "selected": str(self.root / "a"), "action": "go",
            "marked": [str(self.root / "a/b")],
        })
        self.assertEqual(fake.sent(), [["split", "--cwd", str(self.root / "a"), "--focus"]])

    def test_copy_uses_the_client_and_falls_back_locally_only_without_acknowledgement(self):
        write(self.root, "a")
        write(self.root, "b")
        paths = [str(self.root / name) for name in ("b", "a")]
        event = {"action": "copy", "tab": "files", "marked": paths, "selected": None}
        fake = FakeRozi([], ["pick-multi", "pick-copy"])
        instance = self.finder(fake)
        with mock.patch.object(finder, "copy_to_clipboard") as copy:
            instance.remote = True
            self.serve(instance, dict(event, copied=True))
            copy.assert_not_called()
            self.assertEqual(fake.sent(), [])  # rozi already says it copied
            with self.assertRaisesRegex(finder.FinderError, "over SSH"):
                self.serve(instance, event)
            copy.assert_not_called()
            instance.remote = False
            self.serve(instance, event)
            copy.assert_called_once_with("\n".join(paths))
            self.assertEqual(fake.sent()[-1][1], "Copied 2 paths")


if __name__ == "__main__":
    unittest.main()
