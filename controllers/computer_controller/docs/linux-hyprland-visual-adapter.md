# Linux Hyprland / Wayland visual adapter (Omarchy)

Native Computer controller path for **Wayland + Hyprland** without X11, scrot, or xdotool.

## When it is selected

`create_linux_visual_native()` chooses `linux-hyprland` when:

- `XDG_SESSION_TYPE=wayland` (or `WAYLAND_DISPLAY` is set)
- `grim`, `hyprctl`, and `ydotool` are on `PATH`
- `hyprctl version` succeeds under the current Wayland socket

Otherwise the existing `linux-x11` adapter is used (XWayland / GNOME / lab VMs).

## Toolchain

| Concern | Tool |
|--------|------|
| Screenshots | `grim -g '<geo>'` |
| Monitors / windows / cursor | `hyprctl monitors -j`, `clients -j`, `cursorpos` |
| Pointer | `ydotool mousemove --absolute` + click bitmasks |
| Keyboard | `ydotool key <evdev-code>:<0|1>` (hold-capable; `:1` down, `:0` up) |
| Text | `wtype -- <char>` per UTF-16 unit (literal UTF-8; wtype cannot hold keys) |
| OCC preflight | hyprctl client stacking + bounds (same surface ids as enumerate) |

## Input backend

`ydotool_wtype` is preferred over `xlib_xtest` on Linux when it probes successfully.
Omarchy ships `ydotool`, `wtype`, and `grim` in the base image.

## Semantic layer

AT-SPI (`linux_atspi`) is unchanged; Browser (:8001) and Terminal (:8002) ports are
unaffected. Only the Computer controller (:8000) visual/input path differs.

## XWayland fallback

Apps on XWayland still appear in `hyprctl clients`; window captures use grim geometry
on the Wayland surface. Pure X11-only workflows remain on the `linux-x11` provider.

## Upstream status (NVIDIA/NOCA)

`NVIDIA/NOCA` `CONTRIBUTING.md` currently states: *"This project is currently not
accepting contributions. Please do not open pull requests."* Do **not** open an
external PR until upstream changes that policy; open a feature-request GitHub Issue
if desired and pin the fork branch `joshuaswarren/NOCA` →
`w7b/linux-hyprland-computer-controller` in downstream packaging.

## Omarchy / omacom packaging

Planned split (not yet committed in either repo as of 2026-12-18):

1. **omarchy-pkgs** — `pkgbuilds/omarchy-noca`: metapackage depending on `grim`,
   `ydotool`, `wtype`, `python-google-re2`, shipping user `ydotoold.service` and
   `omarchy-noca-computer.service` with `WAYLAND_DISPLAY` +
   `HYPRLAND_INSTANCE_SIGNATURE` from the logged-in Hyprland session.
2. **omarchy-local-ai** — runtime/catalog TOML entry documenting `linux-hyprland`
   and TLS token paths under `~/.local/share/omarchy/noca/`.

Pin fork commit until upstream accepts PRs and cuts a release tag.

## jwm1 verification (2026-12-18)

Logged-in Hyprland on **jwm1-linux** (Omarchy):

- `grim` `1.5.0-2`, `ydotool` `1.0.4-3`, `wtype` `0.4-2`, and `hyprctl` installed.
- Smoke receipt (`~/scratch/w7B-noca-sync/jwm1-hyprland-smoke.json`): provider
  `linux-hyprland`, `capture_ready: true`, virtual desktop 3200×1600, grim PNG
  4 667 258 bytes, SHA-256
  `d5b1fd42e2205c08c0565ffc6dabe48bb260b34f577f4ed64d09283e0c30fbe2`.
- Caveat: `ydotoold.service` is not present on `jwm1` and
  `/run/user/1000/.ydotool_socket` does not exist; the smoke receipt reported
  `xtest_ready: true` only because `_probe_ydotool` checked `which("ydotool")`
  instead of the socket. `jwm1-skydrift-bench.json` failed to connect to
  `/run/user/1000/.ydotool_socket`.

## Skydive / Skydrift real-time loop (#14227, workbook #82)

Paired module: `platforms/linux/cua_skydrift_loop.py` + `scripts/bench_skydrift_hyprland.py`.

| Primitive | Implementation on `linux-hyprland` |
|-----------|-----------------------------------|
| Diff-only frame push + warm session | `HyprlandWarmSession` reuses one `HyprlandVisualNative`; `push_frame_if_changed` SHA-256-skips static grim PNGs |
| Capture-timestamp stale discard | NDJSON actions carry `ground_capture_monotonic_ns` / `ground_frame_seq`; `discard_if_stale` drops before ydotool/wtype |
| Line-streamed primitives | `run_streamed_primitive` parses one NDJSON line per dispatch (`move` / `click` today) |
| 5-stage wall clock | `StageLatency`: capture → transport (0 in-proc) → vision prefill → decode → dispatch; `wait_to_inject_ms` + `stale_discards` |
| Monotonic safety | `deterministic_gate` first; `merge_safety` lets neural probes only raise severity (Skydrift `safety/gate.py` invariant) |

NOCA reconciler `state_id` / `provider_generation` guards remain the HTTP-service truth; this loop layer is the **Skydive-style fast path** for local agents (Darkhorse / omacom / CUA driver) sitting on the same grim/hyprctl/ydotool stack.

Bench: `PYTHONPATH=controllers/computer_controller python scripts/bench_skydrift_hyprland.py` on a logged-in Hyprland session (jwm1).
