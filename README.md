# rm-design-mcp

An MCP server that lets a coding agent and a reMarkable tablet work on the same system diagram.

1. **Repo to tablet:** a Mermaid flowchart becomes native pen strokes you can Lasso, erase and redraw.
2. **Tablet to repo:** the agent gets the page as an image plus a list of what you moved, erased or circled, and updates `docs/system.md`.
3. **Critique:** the agent writes gray dashed notes on a separate `AI_Layer`. Your own layers are copied through byte for byte.

![A system diagram is drawn on the tablet, marked up by hand, and answered by the agent](docs/remarkable-loop.gif)

*An animation of real pages, redrawn from their pen strokes.*

## Status

An early version, tried on one tablet: a reMarkable Paper Pure on firmware 3.29, over USB. Drawing diagrams, reading handwriting back, AI notes and adding pages all worked there. Detecting a box moved with the Lasso is covered by tests but has not been tried on a tablet yet. Other models are untested.

It writes to the tablet's own files in a format reMarkable does not document. Sync or back up your notebooks first. This project is not affiliated with reMarkable.

## Setup

You need [uv](https://docs.astral.sh/uv/), Graphviz and Cairo:

```bash
brew install uv graphviz cairo          # Debian/Ubuntu: apt install graphviz libcairo2
```

Then clone this repo, and in its folder run:

```bash
uv sync
```

### Connect the tablet

Plug it in over USB, wake it and unlock it. The Paper Pro, Paper Pro Move and Paper Pure need [developer mode](https://developer.remarkable.com/documentation/developer-mode) for SSH, and **turning that on factory-resets the tablet**, so sync first.

The SSH password is on the tablet under Settings > Help > Copyrights and licenses. To use a key instead:

```bash
ssh-keygen -t rsa -b 4096 -f ~/.ssh/remarkable_rsa
```

```bash
ssh-copy-id -i ~/.ssh/remarkable_rsa.pub root@10.11.99.1
```

### Register with an agent

**Claude Code** (quote the path if it contains spaces):

```bash
claude mcp add rm-design -e RM_SSH_KEY_PATH=~/.ssh/remarkable_rsa -- uv --directory "/path/to/this/folder" run rm-design-mcp
```

**Codex**, in `~/.codex/config.toml`:

```toml
[mcp_servers.rm-design]
command = "uv"
args = ["--directory", "/path/to/this/folder", "run", "rm-design-mcp"]
env = { RM_SSH_KEY_PATH = "~/.ssh/remarkable_rsa" }
```

**Antigravity**, in its MCP server config:

```json
{
  "mcpServers": {
    "rm-design": {
      "command": "uv",
      "args": ["--directory", "/path/to/this/folder", "run", "rm-design-mcp"],
      "env": { "RM_SSH_KEY_PATH": "~/.ssh/remarkable_rsa" }
    }
  }
}
```

## Tools

| Tool | What it does |
| --- | --- |
| `list_notebooks` | Finds notebooks and their UUIDs |
| `render_mermaid_to_rm` | Draws a flowchart on a page, replacing the page |
| `pull_design_canvas` | Returns the page image, the diff, and free areas |
| `annotate_layer2` | Writes callouts and dashed boxes on `AI_Layer` |

Things to know:

- **Seeing changes:** swipe to another page and back, or pass `restart_ui=true`. Keep a different page open while pushing, because the tablet may save an open page over the new one.
- **New pages:** `new_page=true` adds a page at the end of the notebook. This restarts the tablet's interface; newer firmware goes into emergency mode after repeated failed starts, so avoid doing it many times in a row.
- **Overwriting:** `render_mermaid_to_rm` refuses to replace a page that has handwriting or edits unless `overwrite=true`. The old page is always saved in `.rm-sync/backups/`.
- **Mermaid support:** flowcharts with `[box]`, `(rounded)`, `([stadium])`, `[(database)]`, `{decision}`, `subgraph` frames, and solid, dotted, two-way or labelled edges. Styling is skipped, with a warning.
- **Text:** labels use a single-stroke ASCII font. Accents are dropped and other characters become `?`.

### State in your repo

`.rm-sync/` in the target repo holds `config.json` (which notebook), `layout_<page>.json` (what was last pushed), previews and backups. Commit it or ignore it as you prefer.

## Configuration

| Variable | Default | |
| --- | --- | --- |
| `RM_SSH_HOST` | `10.11.99.1` | |
| `RM_SSH_PORT` | `22` | |
| `RM_SSH_USER` | `root` | |
| `RM_SSH_KEY_PATH` | | Private key |
| `RM_SSH_PASSWORD` | | Used if there is no key |
| `RM_MOCK_DIR` | | Use this folder instead of a tablet; it must mirror `xochitl/` |

## Development

```bash
uv run pytest
```

The tests need no tablet: they use a mock folder and a local SFTP server.

| Module | Does |
| --- | --- |
| `mermaid_layout.py` | Parses Mermaid and lays it out with Graphviz |
| `strokes.py` | Text, boxes, arrows and dashes as pen strokes |
| `rm_writer.py` | Builds `.rm` pages and the AI layer |
| `rm_reader.py` | Renders pages, finds edits and free space |
| `ssh_sync.py` | Reads and writes the tablet's files |
| `server.py` | The MCP tools |

## License

[Apache License 2.0](LICENSE)
