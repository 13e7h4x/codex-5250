# Compact Codex for the 3486

The compact client uses the official installed Codex 0.178.0 backend through
its [app-server protocol](https://developers.openai.com/codex/app-server).
It is a Python standard-library client, not a fork of the model engine and
not a scraper of the native TUI. Existing sign-in, sandbox and approval
configuration remain backend-owned.

## Fixed screen

At 80x24, rows 1-22 contain output, row 23 is input and row 24 is status.
The OIA is separate. Long input scrolls horizontally. Pasted line breaks
appear as `|` in that row but are preserved as real newlines when sent.
Model, project, activity and `? help` share one status row. Type `?` or
`/help` and press Enter for controls.

PageUp/PageDown, or F5/F6, scroll only the output area. They leave the input,
cursor and status in place. Approvals and questions use that same output
area and retain the unfinished prompt separately. Ctrl+L or Clear clears
the displayed transcript while retaining the backend conversation and draft.

Rendering is coalesced at ten frames per second. Only changed rows are
offered to curses, which computes terminal cell changes. The bridge remains
the existing VT52-to-Twinax translator; this does not claim a new bridge-wide
differential renderer. Display text uses ASCII approximations, while original
Unicode input and backend conversation text remain in RAM.

## Display prompt

[The versioned display instructions](../config/compact-codex-instructions.md)
are formatted with the actual screen dimensions at client startup and sent
as `developerInstructions` when opening each ephemeral backend thread.
They specify the usable 22x80 output area, favor short plain-text answers,
and ask Codex to put user-facing shell commands at the end of its final
answer, after all explanations. This guides generation; it does not reorder
answers or hide necessary information. A real synthetic backend test returned
a five-row answer with its shell command last and no following explanation.
The terminal is VT52 through the bridge, rather than VT25.

## Keyboard and clipboard

F13 through F24 select Bash screens. With the optional shell wrapper installed, sign in and type `codex` to open
the customized interface in any of them. Keypad Tab toggles selection,
and Ctrl+Shift+V pastes. F1 through F12 remain application keys.

| Shortcut | Compact input / terminal action | Automated coverage |
|---|---|---|
| Ctrl+Shift+C | Copy selected input, or selected tmux output | Real tmux/curses copy and scan codes |
| Ctrl+Shift+V | Paste shared clipboard | Real tmux paste; multiline retained |
| Shift+Insert | Paste separate primary selection | Distinct buffer tested |
| Ctrl+Shift+A | Select all draft; with empty draft select tmux output | Input and output selection tested |
| Ctrl+Shift+X | Cut editable selection; read-only output remains unchanged | Both contexts tested |
| Shift+Left/Right/Home/End | Select input; update primary selection | Editor and scan modifier tests |
| Ctrl+L / Clear | Clear view, retain draft and conversation | Real compact/Bash clear and scan mapping |
| Ctrl+W | Kill selection, or previous word | Compact editor and real Bash Readline |
| Ctrl+K | Kill cursor to end | Compact editor and real Bash Readline |
| Ctrl+U | Kill cursor to start | Compact editor and real Bash Readline |
| Ctrl+Y | Yank last kill, separate from clipboard | Compact editor and real Bash Readline |
| Ctrl+_ | Undo last edit | Compact editor and real Bash Readline |
| Ctrl+A / Ctrl+E | Move to start / end | Compact editor and real Bash Readline |
| PageUp / PageDown | Scroll main area only | Real terminal and distinct-row model checks |

Tmux buffers `5250-clipboard` and `5250-primary` are shared in RAM between
windows. Press keypad Tab, select with Space and arrows or two mouse clicks,
then press keypad Tab again to copy and exit. Escape exits without copying.
Ctrl+Shift+C or right-click copies while keeping selection active and the
OIA ^ visible. Copying output updates both buffers. Selecting editable input updates
primary without replacing the explicit clipboard. Cut cannot delete terminal
output or another application's files. Bash uses Readline's own kill/yank
buffer; Ctrl+W there normally kills the previous word, not graphical selected
text. Clipboard shortcuts do not synchronize to the Windows desktop.

Tmux's `assume-paste-time` is disabled. A rapid Shift+arrow followed by Copy
otherwise bypassed shortcut bindings and delivered Ctrl+C to the application.
An end-to-end regression now checks this exact sequence. Bracketed paste
remains explicitly framed and is tested with this timing heuristic disabled.

The PC preset emits distinguishable CSI-u sequences for Ctrl+Shift+C/V/A/X.
Dedicated Insert and page keys are mapped, along with Clear at the physical
Pause/Break position (scan 62). Navigation and modified arrows are complete
CSI sequences, matching the outer terminfo for unmodified keys. The original
upstream keyboard preset is preserved. Physical key acceptance, particularly
Clear, still requires checking on the actual keyboard; automated scan tests
do not prove what a locally handled terminal key transmits.

Paste uses `paste-buffer -pr`: tmux brackets it for requesting applications
and preserves line feeds. Bash now enables bracketed paste when running with
`TERM=tmux-256color`, while direct VT52 Readline retains the earlier workaround.
The test pastes two synthetic lines into a real interactive Bash and verifies
they remain pending, rather than executing. Existing shells need to reload
Readline or be replaced to pick up this preference.

## Backend interactions and limits

Command and file approvals require explicit `/approve` or `/deny`; no session
or persistent grants are made. Questions support option numbers, free text,
multiple questions and masked secret answers. Unknown request types return an
unsupported error rather than an approval, and are reported visibly. Rich
attachments, MCP elicitations, extra-permission dialogs, and most native slash
commands are not implemented. Use native Codex for those workflows.

## Menus and questions

Type `/`, `/model` or `/effort` and press Enter. Select a numbered row
with Up/Down, a number or a left click. The > marker shows the current
selection. Enter or a click on [ OK ] applies it. Escape cancels.
PageUp/PageDown move between pages. Prompt history resumes after closing.
Direct entry works with `/model ID` and `/effort VALUE`. Changing models
resets the effort override because valid levels vary by model.

The compact profile enables the experimental default_mode_request_user_input
feature in Codex CLI 0.178.0. Native questions show CODEX QUESTION. Use the
arrows, a number or a left click to select an option, then press Enter or
click [ Send ]. An empty Enter leaves the question open. You can also type
a free-form answer. Clear an existing answer before pointing at another
option. Secret prompts and command/file approvals have no mouse buttons.

When the model asks in text, the client recognizes short questions followed
by two to six dash-prefixed options. If the draft is empty and the view is
at the bottom, REPLY TO CODEX appears at turn completion or when the model
starts a sleep after asking. Press Esc to dismiss it. Confirming sends a
normal follow-up after completion. During sleep the reply goes to the
active turn with its ID checked by the server. Neither path grants approval.
Other prose stays in the transcript. Restart the compact client to pick up
profile and instruction changes.

`/new [directory]` opens an ephemeral
thread. Ctrl+C interrupts a turn or clears idle input. `/quit` exits when idle.
A successful completed turn rings once; failures and interruptions do not.
Host control of OIA Play/Pause remains unverified.

No protocol traffic, clipboard text or terminal captures are logged. Input
history, undo, conversation display and pending questions live only in process
memory. The launcher retains its private RAM `CODEX_HOME` and persists only the
ignored credentials file. Closing the client loses its ephemeral conversation.

Set `CONSOLE_CODEX_UI=native` when launching `scripts/run-codex` to use the
official native TUI. The console shell function uses the compact client when invoked without arguments.

## Verification

The Pi tests cover the console and compact interface. They include real tmux clients, curses,
compiled terminfo, the physical scan-code translation path, Bash Readline,
multiline paste, clipboard/primary separation, read-only cut behavior,
cross-window copy/paste, paging isolation, approval decisions, secret masking,
completion-bell deduplication, and existing boot/Vim/keyboard regressions.
Two synthetic prompts also completed against the installed real Codex backend,
without running tools or retaining their response contents in files.

Live deployment returned an attached 80x24 client with input on row 23,
status on row 24, and the real backend idle. F13 uses a fresh Bash with the
tested Readline profile.
