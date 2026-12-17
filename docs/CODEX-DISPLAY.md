# Codex display updates and completion signalling

The [compact client](COMPACT-CODEX.md) now provides a fixed 22/1/1 layout
using the official Codex app-server. The older native-TUI and bridge-wide
renderer research below remains relevant to the native fallback and other
applications; it is not the compact client's layout implementation.

## Monochrome rendering

Use the enhanced 5250 converter profile with attribute support. Input,
prompt history and Markdown headings use high intensity. Command lines
beginning with `$ ` are underlined. Selected choices and error messages
use bright reverse video. The reverse status line brightens during a turn.
The client keeps the 22/1/1 layout and redraws rows when text or style changes.

**IBM 3486 contrast tip.** Set the screen contrast below maximum. At maximum
contrast, normal and high-intensity green can look identical. Lower the
contrast until you can see the difference. Leave Extended Display set to OFF.

The 5250 bridge needs a blank cell for each field boundary. Styling can fall
back to plain text at a screen edge or on a crowded line. The selection marker
`>` still identifies the active choice. The status line reserves a space at
each end on the 3486.

## Streaming and typing

The client processes each backend event and coalesces intermediate screen
updates. During a continuous response it normally draws at most once every
260 ms. A short quiet period lets the latest text through sooner. Keyboard
input, requests for a decision, errors and turn completion take priority.
Input wakes the client immediately, with a minimum interval of 12 ms between
urgent draws. Physical display latency also depends on queued writes.

Inside the managed console, the client checks the bridge's local performance
counters during streaming. It waits if the display is busy or more than four
command entries are pending. It stops deferring a draw after 1.45 seconds.
The check reads no screen text or keyboard data. Standalone sessions and
sessions without a responsive control socket use local timing.

Install the matching converter scroll-region patch to let tmux move lines
in the 22-row output area while keeping the draft and status in place.

## Completion bell

The console profile now selects `tui.notifications = ["agent-turn-complete"]`,
`tui.notification_method = "bel"`, and `tui.notification_condition = "always"`.
These fields and values were checked against the installed Codex 0.178.0
[configuration schema](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/core/config.schema.json).
Its [BEL notification backend](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/tui/src/notifications/bel.rs)
emits byte 0x07. The bridge already translates that byte into the physical
terminal's bell.

tmux now uses `bell-action any` and `visual-bell off`, including for a bell
from a background window. The user confirmed an audible bell from a
synthetic background-window test on December 16. This is a transport test,
not proof that an actual Codex completion notification has fired yet.

The project profile is saved for subsequent launches. The existing Codex
instance's RAM configuration was updated while preserving its other settings
and live conversation. Whether it reloads these settings without restarting
remains to be verified. Do not terminate a conversation merely to apply this
setting; this console deliberately keeps conversation state in RAM.

## OIA Play/Pause

Requested meanings are Play while processing and Pause while idle or waiting
for user input. Completion should select the idle state and ring once;
interruptions and approval waits should not be mistaken for completed work.

The 3486's documented Record/Play/Pause functions concern its local keyboard
macro facility. Host control of the Play/Pause icons has not been verified,
and the available indicator-command descriptions do not establish a mapping
for these icons. No guessed indicator bits or macro playback commands were
sent. These icons must not be reported as integrated until an actual host
command is identified and physically verified.

Codex provides [lifecycle hooks](https://learn.chatgpt.com/docs/hooks) for
prompt submission, stop, interruption, and permission requests. These offer
possible signals for an eventual verified OIA backend. Non-managed hook
definitions require Codex's normal review/trust flow. The current bell uses
the built-in notification mechanism and introduces no lifecycle hooks.

## Incremental screen updates

Codex's [chat widget](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/tui/src/chatwidget.rs)
already distinguishes transcript content and a bottom pane for input/status.
Rewriting Codex into separate processes or tmux panes is not required to
reduce writes to the physical screen.

The proposed bridge architecture is:

1. Interpret application terminal operations into a complete desired screen
   in RAM, including cursor, attributes, wrapping, and scrolling.
2. Compare desired cells with the last screen queued for the terminal.
3. Send changed character runs and cursor/attribute operations only, retaining
   existing Twinax queue limits and command ordering.
4. Coalesce repeated intermediate frames over a bounded interval so the
   terminal does not render obsolete animation or streaming frames.
5. Invalidate the known screen after a reset, reconnect, or failed transfer
   and perform a resynchronizing repaint. Never trust a stale screen cache.

Response output would normally update the response region; typing would
change the input region and cursor; a status change would update only the
changed status cells. Region sizes must remain dynamic because wrapping,
overlays, and prompt height alter the layout. Scrolling should use the
terminal's move/clear operations where safe instead of rewriting every row.

This is a design, not a deployed differential renderer. The existing bridge
still translates terminal operations directly. The clear, write, cursor,
attribute, and scroll semantics need regression tests before a screen cache
can become the active rendering path.

## Measuring the cause first

`scripts/profile-tui-output.py` can temporarily observe a tmux pane's output
and retain integer counts only: bytes, printable bytes, full-display clears,
other erase operations, cursor operations, scrolling, styles, modes, and
bells. It does not retain printable text, escape payloads, terminal titles,
working directories, prompt content, or conversation identifiers. Its state
machine tracks split sequences without saving their strings.

The observer stops after a bounded duration and writes only aggregate JSON
to ignored private storage. It must not replace an existing pane observer.
An application-output count identifies emitted operations, not the final
number of Twinax commands or proof of full-screen redraw: an app can rewrite
many cells without issuing a clear, and an erase can target only part of a
screen. Compare these counts with bridge queue/traffic measurements and
physical behaviour before selecting the optimization.

Twelve Linux tests pass, including split-sequence operation counting and
checks that synthetic private payloads are not retained. Actual application
sampling and final physical acceptance remain separate checks.
