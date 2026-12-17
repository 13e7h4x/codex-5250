# Codex 5250

An independent text interface for the official Codex app-server. Designed
for the 80 by 24 IBM 3486. It reserves 22 rows for the response, one for
the input and one for the status. Only changed rows are redrawn. Page keys
scroll output independently. The client supports choice menus, explicit
approvals, questions and a completion bell.

Huge thanks to [@Inmbolmie](https://github.com/inmbolmie) for their effort keeping these terminals usable in the present era.

**IBM 3486 contrast tip.** Set the screen contrast below maximum. At maximum
contrast, normal and high-intensity green can look identical. Lower the
contrast until you can see the difference. Leave Extended Display set to OFF.
See [monochrome rendering](docs/CODEX-DISPLAY.md#monochrome-rendering) for the display conventions.

While output streams, the client combines screen updates and prioritizes
typing. For hardware scrolling, use [converter patch 9](https://github.com/13e7h4x/5250-console-improvements).
See [streaming and typing](docs/CODEX-DISPLAY.md#streaming-and-typing).

## Run on Linux

Install Python 3.10 or later with curses and the official Codex CLI
(tested with 0.178.0). Set `CONSOLE_CODEX_BIN` to the absolute CLI path
if it is outside `~/.local/bin/codex`. Run `scripts/run-codex` from your
chosen project directory using its absolute path. The launcher starts
device sign-in on first use. It retains account credentials under the
ignored `.local/codex` directory in this checkout. Conversations are
ephemeral. Quit with `/quit` when idle.

For an optional `codex` shell shortcut, clone this repository into
`~/codex-5250` and add this function to your interactive Bash configuration.

```bash
codex() {
    if (( $# )); then
        "${CONSOLE_CODEX_BIN:-$HOME/.local/bin/codex}" "$@"
    else
        "$HOME/codex-5250/scripts/run-codex"
    fi
}
```

The core client needs no converter checkout. The optional 3486 mouse,
shared clipboard and screen switching features use the enhanced converter
branch's managed tmux session and local pointer socket. Its shell can use
the same function in its ignored `.local/shell.bashrc` file. Use `/model` and `/effort` to
choose settings. See [controls](docs/COMPACT-CODEX.md) and [privacy](docs/PRIVACY.md).

Run `python3 -m unittest discover -s tests` from the repository root.
For the additional tmux integration test install tmux and ncurses tools,
and set `CONVERTER_ROOT` to the enhanced converter checkout or place it
in the sibling directory `5250_usb_converter`.

## License

Copyright (C) 2026 13e7h4x. The client is licensed under the
[GNU General Public License, version 3 only](LICENSE) (GPL-3.0-only).
It comes without warranty. The official Codex CLI and models are supplied
separately under their own terms. This independent project has no
affiliation with OpenAI or IBM.
