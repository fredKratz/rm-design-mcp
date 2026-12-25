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

### 1. Install

You need [uv](https://docs.astral.sh/uv/), Graphviz and Cairo. On a Mac:

```bash
brew install uv graphviz cairo
```

On Debian or Ubuntu, install uv from its site, then:

```bash
sudo apt install graphviz libcairo2
```

Get the code:

```bash
git clone https://github.com/fredKratz/rm-design-mcp.git
```

```bash
cd rm-design-mcp && uv sync
```

### 2. Allow SSH on the tablet

| Tablet | What to do |
| --- | --- |
| reMarkable 1 and 2 | Nothing; SSH is already on |
| Paper Pro, Paper Pro Move, Paper Pure | Turn on [developer mode](https://developer.remarkable.com/documentation/developer-mode) |

> [!WARNING]
> Turning on developer mode **factory-resets the tablet**. Sync everything to your account first.

On the Paper Pro, developer mode is under Settings > General > Paper Tablet > Software > Advanced. Menus vary by model and firmware.

### 3. Connect with a key

Plug the tablet in over USB, wake it and unlock it. Its address over the cable is always `10.11.99.1`.

Create a key with no passphrase, so the server can use it unattended:

```bash
ssh-keygen -t rsa -b 4096 -N "" -f ~/.ssh/remarkable_rsa
```

Copy it to the tablet. The password it asks for is on the tablet under Settings > Help > Copyrights and licenses:

```bash
ssh-copy-id -i ~/.ssh/remarkable_rsa.pub root@10.11.99.1
```

Anyone with that key file who can reach the tablet has full access to it, so keep it private.

### 4. Register with your agent

**Claude Code.** Use the full path to your clone, and keep the quotes if it contains spaces:

```bash
claude mcp add rm-design --scope user -e RM_SSH_KEY_PATH=~/.ssh/remarkable_rsa -- uv --directory "/path/to/rm-design-mcp" run rm-design-mcp
```

**Codex**, in `~/.codex/config.toml`:

```toml
[mcp_servers.rm-design]
command = "uv"
args = ["--directory", "/path/to/rm-design-mcp", "run", "rm-design-mcp"]
env = { RM_SSH_KEY_PATH = "~/.ssh/remarkable_rsa" }
```

**Antigravity**, in its MCP server config:

```json
{
  "mcpServers": {
    "rm-design": {
      "command": "uv",
      "args": ["--directory", "/path/to/rm-design-mcp", "run", "rm-design-mcp"],
      "env": { "RM_SSH_KEY_PATH": "~/.ssh/remarkable_rsa" }
    }
  }
}
```

### 5. Check it works

Start a new agent session and ask:

> List the notebooks on my reMarkable.

If you see your notebooks, you are ready.

## Using it

You talk to your agent in plain words, and it calls the tools. Start the agent in the repo whose design you want to work on.

**1. Make a notebook.** On the tablet, create a blank notebook, for example "My System", then go back to the home screen.

**2. Send a diagram.** It needs a Mermaid flowchart, in a file or written by the agent:

> Draw the architecture diagram from docs/system.md on page 1 of my "My System" notebook.

No diagram yet? Ask for one:

> Read this repo, sketch its architecture as a Mermaid flowchart in docs/system.md, and put it on my reMarkable.

**3. Mark it up.** Open the notebook and use the pen as usual:

- Circle a box and write a question next to it.
- Lasso a box, with its text, and drag it somewhere else. Its arrows stay put, because they are separate strokes.
- Erase what should go, and draw what is missing.

Go back to the home screen when you are done, so the tablet saves the page.

**4. Have it read your edits.**

> I've marked up page 1. What did I change?

Check that it understood you, then:

> Update docs/system.md to match.

**5. Ask for a critique.** Notes go in gray on their own layer, which you can hide or delete on the tablet:

> Review this design and write your concerns on the page, next to the parts they are about.

**6. Keep going on a new page**, so your handwriting stays where it is:

> Draw the updated diagram on a new page.

### Tips

- **Prefer `flowchart TD`.** Pages are portrait, so left-to-right diagrams shrink a lot.
- **Keep it to about 15 boxes a page.** Beyond that the text gets small, and the tool warns you.
- **Keep the page closed while the agent writes to it.** The tablet may save its open copy over the new one.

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

## Troubleshooting

| What you see | What to do |
| --- | --- |
| `Connection reset by peer` | SSH is off. Turn on developer mode (see step 2 for the reset warning) |
| `Could not reach the tablet` | Check the cable, then wake and unlock the tablet |
| `refused the login` | Repeat step 3, or check `RM_SSH_KEY_PATH` |
| `host key ... changed` | Normal after a reset or some updates. Run `ssh-keygen -R 10.11.99.1` |
| The page still looks old | Go to the home screen and reopen the notebook |
| `has handwriting or edits` | The tool is protecting your ink. Use a new page, or tell the agent to overwrite; the old page is backed up in `.rm-sync/backups/` |
| `Graphviz 'dot' was not found` | Install Graphviz (step 1) |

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
