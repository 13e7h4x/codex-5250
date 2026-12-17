# OSC 52 clipboard research

This report preserves the original test bindings. Current paste uses Ctrl+Shift+V or right-click outside selection. F16 now selects a Bash screen. See [clipboard controls](COMPACT-CODEX.md).

Investigated December 16, 2026 using the installed tmux 3.5a and Codex
0.178.0 source. Tests used isolated tmux servers, synthetic text, and a
pseudo-terminal with our `5250enhanced` profile. Live clipboard settings,
existing buffers, firmware, and terminfo capabilities were not changed.

## What the protocol supplies

[Xterm's control-sequence reference](https://invisible-island.net/xterm/ctlseqs/ctlseqs.html)
defines OSC 52 to set selection data using Base64, or query it using `?`.
The clipboard selector is `c`. A typical write is:

```text
ESC ] 52 ; c ; <Base64 text> BEL
```

OSC strings can terminate with BEL or ST (`ESC` followed by backslash).
OSC 52 is clipboard exchange, not a paste key or mouse-event protocol.
User-initiated paste still needs an input action; bracketed paste lets a
receiving application distinguish pasted text from individually typed keys.

## Finding: tmux can be our clipboard endpoint

With `set-clipboard on`, tmux accepted an application's OSC 52 write into
its shared paste buffer even though the outer VT52-based terminal had no
`Ms` clipboard capability. No OSC 52 sequence reached the outer client.
This supports a standard application-copy operation without teaching the
physical terminal OSC 52 or changing Teensy firmware.

The [tmux clipboard guide](https://github.com/tmux/tmux/wiki/Clipboard)
distinguishes `on` (applications can set buffers) from `external` (tmux can
export copies, but applications cannot set buffers through OSC 52).
`external` therefore does not enable arbitrary application OSC 52 copy into
our shared buffer.

There is a significant read-policy boundary in this installed version:
[tmux 3.5a's OSC 52 handler](https://github.com/tmux/tmux/blob/3.5a/input.c)
also replies to OSC 52 queries when `set-clipboard on` is enabled. An
isolated test confirmed that a second application could retrieve the
synthetic buffer. We must not describe this setting as write-only. In
particular, output from a remote application passing through a terminal
client could issue a query and receive a response as terminal input.

## Codex already has a tmux-compatible route

The installed version's [clipboard copy implementation](https://github.com/openai/codex/blob/rust-v0.178.0/codex-rs/tui/src/clipboard_copy.rs)
supports `/copy` and a tmux client-buffer path, with OSC 52 fallback. This
offers a route to a shared Codex/Bash clipboard while keeping general OSC
52 application queries disabled. The source also limits these copies to
100,000 raw bytes. Actual `/copy` behaviour on the physical terminal has
not been accepted end to end yet.

Recommended initial ownership:

```text
Codex copy / tmux keyboard selection
                 |
                 v
        shared tmux RAM buffer
                 |
                 v
       F16 -> receiving application
```

OSC 52 can be an additional application-copy interface to this buffer, with
an explicit read/write policy. It should not introduce a second unsynchronized
clipboard or require switching the reported terminal type to xterm.

## Isolated test results

| Check | Result |
|---|---|
| Application OSC 52 write with `set-clipboard on` | Shared buffer received exact synthetic UTF-8 text |
| Copy in one window, F16 paste in another | Passed with bracketed-paste-aware receiver |
| Current F16 `paste-buffer -p` | Bracketed; line feeds became carriage returns |
| Trial `paste-buffer -pr` | Bracketed; UTF-8 and original line feeds preserved |
| Application OSC 52 query | Returned synthetic shared buffer |
| Clipboard sequence forwarded to outer terminal | None, with its `Ms` capability absent |
| Bracketed-paste mode sent to outer terminal | None in this isolated test |

The F16 comparison matters: [tmux's paste implementation](https://github.com/tmux/tmux/blob/3.5a/cmd-paste-buffer.c)
uses carriage return as its default newline replacement; `-r` preserves line
feeds, and `-p` adds brackets only when requested by the receiving app.
These tests establish the software path, not physical mouse selection or
all applications' handling of pasted text.

## Existing bridge limitation

The live bridge does not parse OSC strings. A dry run with screen writes
stubbed out confirmed that direct OSC 52 would render its Base64 text and
ring the bell for its BEL terminator. Keep the outer `Ms` capability absent.
Do not turn on OSC passthrough to this parser.

If we later support OSC 52 at the bridge layer, it needs a bounded streaming
OSC parser, both terminators, strict payload validation, explicit clipboard
read policy, and a single shared clipboard owner. Payloads and clipboard
contents must remain out of logs and project Git. Blocking reads only in
the bridge would not block tmux's own query replies when tmux handles them.

## Recommendation

Use the shared tmux buffer as the first clipboard backend, verify Codex's
built-in copy operation with F16, then validate newline-preserving bracketed
paste in Bash and Codex. Keep the current live `set-clipboard off` policy
during this research. General OSC 52 support is feasible, but activating
tmux's `on` mode requires accepting its read access or choosing a different
implementation that enforces the desired policy.

Mouse movement/selection reporting, the terminal's native local clipboard,
and synchronization to another computer remain separate capabilities.
