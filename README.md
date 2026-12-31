# rozi-finder

A picker for the files and directories around the pane you are in. Find a path by typing part of
it, then type it into the pane, `cd` to it, open it, or copy it. It works the same whatever runs
in the pane: a shell, an editor, or a coding agent's prompt.

![The Finder picker over two rozi panes, filtered to files matching "api"](docs/screenshot.webp)

## Requirements

- rozi 0.0.46 or newer
- Python 3.10 or newer, available as `python3`
- Linux or macOS
- Optional: `git`, to list a repository; [zoxide](https://github.com/ajeetdsouza/zoxide), for the
  Jump tab; `wl-copy`, `xclip`, `xsel`, or `pbcopy` for local copying on older rozi

### Remote sessions

With `--remote`, install Finder on the client. The same keys search the session host's files
and insert paths, change directories and open panes there. The scratchpad still uses the
client's files. If Finder cannot tell which pane you are in after switching sessions, close
the scratchpad panes and try again.

Both machines need `python3`. The host's rozi needs `remote-extension-runtime` and
`extension-state-dir` in `rozi api describe`. If the runtime is too old or Python is missing,
rozi reports the problem. Finder uses the settings from the client. Install Git, zoxide and
your editor where the files are. Finder skips repositories it cannot list with Git and
reports an error if you start inside one.

## Install

From rozi's **Extensions…** palette entry, open the **Discover** tab and install `finder`. Or use
the CLI:

```bash
rozi extensions install https://github.com/tui-lipan/rozi-finder.git
rozi run-action reload-extensions
```

Later releases can be applied with `rozi extensions update finder`.

## Use

Press `Ctrl+A`, then `x`, then `f`, or choose **Find files…** in the command palette. Type to
filter, and switch tabs with `Tab` and `Shift+Tab`. On rozi 0.0.47 or newer you can start typing
while the list loads. Files and Directories share one scan. Changed and Jump load when you
first visit them.

| Tab | Lists |
| --- | --- |
| **Files** | Every file in the Git repository the pane is in, most recently changed first, with how long ago it changed. Ignored files are left out; untracked ones are listed. |
| **Directories** | The repository's directories, ordered by the newest file anywhere under each. `.` is the repository itself. |
| **Changed** | What `git status` reports, grouped as Conflicts, Changed, Staged, and Untracked. |
| **Jump** | Directories elsewhere: where the session's other panes are, then zoxide's directories, most used first. |

Outside a Git repository, Files and Directories list the pane's directory, nearest entries first,
up to 50,000 of them, and Changed is empty. A repository inside that directory is listed the way
Git lists it, so what it ignores, such as a build directory, stays out.

| Key | Action |
| --- | --- |
| `Enter` | Type the path into the pane, quoted for a shell and followed by a space, without pressing `Enter`. On the Jump tab, go there instead. |
| `Ctrl+G` | Go there: `cd` to the directory, or to a file's directory. See [Going to a directory](#going-to-a-directory). |
| `Ctrl+O` | Open files together in one editor pane and each directory in a new shell pane. |
| `Ctrl+Y` | Copy absolute paths to the client's clipboard, one per line. |
| `Ctrl+T` | Mark or unmark a row and move down, when rozi supports marks. |
| `Alt+Up`, `Alt+Down` | Scroll the preview, when visible. The mouse wheel also scrolls it. |
| `Ctrl+F` | Search every entry. Shown only for a large tree on an older rozi; see [Searching](#searching). |
| `Esc` | Close the picker. |

A typed path is relative to the pane's directory when it is inside the pane's directory or
repository, and absolute otherwise.

### Marks and previews

Finder checks `rozi api describe` on the machine running the picker command. Each feature
works independently.

- With `pick-multi`, mark paths with `Ctrl+T`. Each tab keeps its own marks across searches.
  Insert, copy and open use the marked paths in the order you marked them, even if the current
  search finds nothing. With no marks they use the highlighted path. Going to a directory
  (including `Enter` on Jump) uses the highlighted path, or the first mark if none is highlighted.
- With `pick-preview`, a wide window shows the start of a text file or up to 200 directory
  entries next to the list. Changed shows the Git diff for tracked files, the staged diff for
  staged-only changes and file contents for untracked files. Text and diffs show up to 32 KiB.
  Binary files, files over 2 MiB, links, special files and unreadable paths get a short message.
- With `pick-copy`, rozi copies on the machine showing the window. Over SSH both machines need
  this feature. For local files Finder can also use a clipboard tool.

Each tab also has its own command, which opens the picker on that tab:

| Command | ID |
| --- | --- |
| **Find files…** | `finder.files` |
| **Find directories…** | `finder.dirs` |
| **Find changed files…** | `finder.changed` |
| **Jump to directory…** | `finder.jump` |

Bind any of them in `config.toml`; see rozi's
[keybindings](https://rozi.tui-lipan.dev/keybindings) for how keys are written:

```toml
[keys]
"finder.files" = "alt-p"
"finder.jump" = "alt-z"
```

### Going to a directory

Going there runs `cd` in the pane only when the pane's shell is waiting at its prompt: `sh`,
`bash`, `zsh`, `fish`, `dash`, `ksh`, `mksh`, or `ash`. The command is typed after anything already
on the prompt line, so start from an empty one.

When anything else runs in the pane, such as an editor, an agent, or a shell this extension cannot
quote for, nothing is typed into it. A new pane opens in that directory instead.

### Searching

On Files and Directories, the best match is first: a name that is exactly what you typed, then
names that start with it, names that contain it, paths that contain it, and paths that contain its
letters in order. Several words must all match. Entries that match equally keep the tab's order,
most recently changed first.

A rozi picker holds 512 rows, so in a tree with more entries each tab starts with the 512 most
recently changed, and typing brings in matches from the whole tree.

Both need rozi 0.0.47 or newer, whose `rozi api describe` lists `pick-query-events`. On 0.0.47
itself, rozi re-ranks the list a moment after each keystroke and the highlight can land partway
down it; later versions keep the order and highlight the first row. On an older rozi, rozi ranks
the matches, and typing filters only the 512 rows shown: to reach the rest, type what you are
looking for and press `Ctrl+F`, then `Enter`. Search with an empty field to get the recent entries
back.

## Settings

Set these under `[extensions.finder]` in `config.toml`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `root` | `"repository"` | `"repository"` lists the whole Git repository the pane is in. `"directory"` lists only the pane's directory. |
| `hidden` | `false` | Outside a Git repository, also list entries whose names start with a dot. Inside one, they are listed whenever Git lists them. |
| `editor` | `""` | Command `Ctrl+O` opens a file with, such as `"nvim"` or `"code -w"`. Empty uses `$VISUAL`, then `$EDITOR` on the machine running Finder. |

Over SSH, rozi reads the host's login environment when supported. If your editor is set only
in a running shell or the host runs an older rozi, set `editor` explicitly.

## Limits

- Without picker support for copying, remote files cannot be copied to the client's clipboard.
- Without `pick-multi`, actions work on one path at a time.
- A file that has been deleted but not committed appears on the Changed tab only.

## Development

```bash
python3 -m unittest discover tests -p 'test_*.py'
rozi extensions check .
rozi extensions install --link .
```

The gallery screenshot is captured from `docs/screenshot-scene.sh` with rozi's
`rozi-extension` screenshot script and `--config docs/screenshot-config.toml`.

## License

[MPL-2.0](LICENSE)
