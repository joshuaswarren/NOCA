# Linux visual adapter

## Supported environment

The Linux visual adapter advertises the `linux-x11` provider only when all of the following
are true:

- the process is running on Linux in a declared or detected X11 session;
- the existing `DISPLAY` identifies a reachable X server;
- Pillow was built with XCB support for its X11 capture path;
- RandR, XFixes, and XTest are available;
- the window manager exposes the EWMH supporting-window, client-stacking, and
  active-window properties; and
- the shared scheduler is available to resolve the original physical-input
  session.

The adapter copies environment values for capability diagnostics. It never
sets `DISPLAY`, changes `XAUTHORITY`, invents an X server, or mutates process
environment. A declared Wayland session fails closed on `linux-x11` even when
XWayland also sets `DISPLAY`; on Hyprland it is instead served by the
`linux-hyprland` provider described below.

Readiness requires capture, geometry, cursor, enumeration, visual preflight,
pointer input, keyboard input, and held-input release together. A missing
requirement yields a bounded `platform_details.unavailable_reason` such as
`display_unavailable`, `wayland_backend_unavailable`, `randr_unavailable`,
`cursor_composition_unavailable`, `pillow_xcb_unavailable`,
`ewmh_unavailable`, or `xtest_unavailable`.

Capability reads perform an X11 synchronization round trip. A lost connection
invalidates the cached method set; a later successful reconnect recomputes it.
The provider generation is the connection epoch: it remains stable across
enumerations and advances only when a replacement X11 connection is accepted.

## Geometry and capture

```text
raw RandR/root coordinates (root origin = 0,0)
        |
        | subtract primary output's raw root origin
        v
primary-relative desktop coordinates
        +--> negative display/window/cursor coordinates retained
        +--> virtual desktop and per-output geometry

Pillow full-root capture (no bbox)
        |
        | image origin expressed in desktop coordinates
        | crop = requested desktop bounds - image desktop origin
        v
desktop/display/window RGBA crop
        +--> XFixes cursor converted through the same transform
        +--> clipped alpha composition
        +--> requested PNG or JPEG bytes
                              |
                              v
VisualGeometry: capture px --identity+origin--> desktop px
```

Coordinates and capture dimensions are physical server pixels. Adapter-facing
desktop coordinates place `(0, 0)` at the primary display's top-left, so an
output left of or above the primary has a negative origin. Raw X11 root
coordinates remain internal. The declared display scale is `1.0`; the adapter
does not infer toolkit-level fractional scaling. The common rounding rule
remains `nearest_half_away_from_zero`, although the native transform is an
integer translation.

Pillow's X11 path captures the root at image origin `(0, 0)` and applies `bbox`
as a later image crop. The adapter therefore captures the full root, validates
its dimensions, and crops only after converting requested desktop bounds into
root-image coordinates. It reads the actual XFixes cursor pixels, hotspot, and
raw root position, converts that position into desktop coordinates, and
composites the cursor into the crop. Cursor pixels outside a display or window
crop are clipped while the desktop cursor position is still reported.

## Roots and preflight

Enumeration returns one desktop root, one root per connected RandR output, and
EWMH client windows in stacking order. Window identities use
`x11:window:<decimal-xid>` and display identities use
`x11:display:<output-name>`. When `/proc/<pid>/stat` supplies a start time, PID
and process generation are returned together; neither is returned when the
pair cannot be proven.

Window preflight re-reads client bounds and mapped/minimized state, resolves
the topmost visible EWMH client at each point, reports rectangular occlusion,
and compares both `_NET_ACTIVE_WINDOW` and the X input-focus owner. The adapter
does not activate, raise, move, resize, or otherwise make a target reachable.
Desktop and display focus preflight validates root existence from current
RandR geometry but never claims that those non-window scopes own focus.
Unmanaged windows, shaped-window regions, and desktop environments without the
required EWMH properties are not advertised as safe substitutes.

## Input units and ownership

```text
normalized input command
        |
        v
LinuxVisualAdapter -- token + lease --> physical-input session
        |
        v
input_controller (only native-input module)
        |
        +--> one required xlib_xtest backend instance
        +--> explicit event sequence + XSync after every event
        +--> pointer query after motion for final-coordinate evidence
        |
        v
PhysicalInputSession held ledger --> same-instance paired cleanup
```

Normalized pointer coordinates are primary-relative desktop pixels. Immediately
before XTest dispatch, the adapter converts them back to raw X11 root pixels;
native pointer readback is converted through the inverse transform before it is
reported. Each integer vertical wheel unit emits one button-4 (positive) or
button-5 (negative) press/release pair; horizontal units use button 7
(positive/right) or button 6 (negative/left). Every press and release has its
own deadline checkpoint and evidence record. The controller rejects a combined
XTest scroll expansion above 4,999 wheel units before moving the pointer so the
native sequence fits the 10,000-event adapter evidence bound.
Non-zero-duration pointer moves use bounded 60-Hz interpolation and preserve
deadline checkpoints between motion events.
Typing supports ASCII characters, control characters, and keysyms available in
the current X11 keymap. Unsupported text is refused during backend selection,
before any event is emitted.

Explicit mouse down records the owning backend in the shared held-input ledger.
Explicit mouse up and cleanup resolve that exact instance without probing,
fallback, replay, or ownership reconstruction. Keys and modifiers use the same
ledger and established mouse, non-modifier, then reverse-modifier release
order. The adapter validates the caller's cleanup inventory against one atomic
owner-ledger snapshot, reports disagreement, and still releases every item in
the authoritative ledger. Text content, tokens, leases, XIDs, and captured
pixels are absent from input traces and health messages.

## Deadlines and limitations

Observation calls check the caller's absolute monotonic deadline before and
after each bounded X11 step. A synchronous Xlib request already in progress
cannot be canceled safely; Linux VM qualification must include server-loss and
stalled-call behavior. Input calls preserve the shared uncertainty rule: once a
native submission begins, an exception is never replayed through another
backend, and uncertain held state blocks new ownership until cleanup resolves.

This adapter intentionally does not provide AT-SPI semantic methods, clipboard
paste plans, window management, non-Hyprland Wayland capture/input, or
automatic focus repair.

## Hyprland / Wayland provider

`create_linux_visual_native()` selects `linux-hyprland` when all of the
following are true:

- the process runs on Linux in a declared Wayland session
  (`XDG_SESSION_TYPE=wayland`) with `WAYLAND_DISPLAY` set;
- `grim`, `hyprctl`, and `ydotool` are on `PATH`; and
- `hyprctl version` succeeds against the current
  `HYPRLAND_INSTANCE_SIGNATURE` socket.

Otherwise the `linux-x11` adapter is used. The provider advertises
`grim-png` capture, `hyprctl monitors/clients -j` geometry and enumeration,
`hyprctl cursorpos` cursor readback, and the `ydotool_wtype` input backend
(ydotool evdev key codes for hold-capable keys, `wtype` for literal text).
Monitor geometry is reported in Hyprland logical coordinates with the
declared per-output scale retained. The OCC window preflight re-reads
`hyprctl` client stacking and bounds rather than EWMH. No display power,
window management, clipboard, or AT-SPI semantic behavior is advertised on
this provider either; each missing requirement yields a bounded
`platform_details.unavailable_reason` such as
`wayland_session_required`, `wayland_display_unavailable`,
`hyprland_toolchain_unavailable`, or `ydotool_unavailable`.

## Verification

The deterministic shared and platform suites run with:

```bash
venv/bin/python -m unittest \
  computer_controller.tests.test_linux_visual_adapter \
  computer_controller.tests.test_hyprland_visual_native \
  computer_controller.tests.test_physical_input_authority \
  computer_controller.tests.test_service_isolation -v
```

For native validation, run in supported X11 environments and check single and negative-origin multi-display capture, real
cursor composition, moved/resized/occluded windows, focus changes, all input
families, pointer readback, paired cleanup, display loss, and native faults.
