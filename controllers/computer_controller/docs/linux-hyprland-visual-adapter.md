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
| Keyboard / text | `wtype` (`-P`/`-p` modifiers, literal UTF-8 for type) |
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
