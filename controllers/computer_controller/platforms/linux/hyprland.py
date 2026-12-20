"""Hyprland / Wayland visual backend (grim + hyprctl)."""
from __future__ import annotations
import json, os, platform, shutil, struct, subprocess, tempfile, threading, time
from dataclasses import dataclass
from typing import Any, Mapping
from computer_controller.contracts.scalars import RootKind
from computer_controller.platforms.linux.x11 import (
    NativeCapture, NativeDisplay, NativePointHit, NativeRect, NativeRoot,
    NativeScreenGeometry, NativeWindowPreflight, X11CapabilitySnapshot,
    X11CoordinateTransform, X11Unavailable, _session_type, _timestamp,
)
class HyprlandUnavailable(X11Unavailable):
    pass
def _png_pixel_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])
def _address_to_surface_id(address: str) -> int:
    value = int(str(address).replace('0x',''), 16)
    return value & 0x7FFFFFFF or 1
@dataclass(frozen=True)
class _HyprClient:
    address: str; surface_id: int; title: str|None; app_name: str|None; pid: int|None
    bounds: NativeRect; mapped: bool; hidden: bool; floating: bool; active: bool; focus: bool
class HyprlandVisualNative:
    provider = 'linux-hyprland'
    capture_backend = 'grim-png'
    def __init__(self, *, env: Mapping[str,str]|None=None, clock=time.monotonic_ns, runner=None):
        self._env=dict(os.environ if env is None else env); self._clock=clock
        self._runner=subprocess.run if runner is None else runner
        self._lock=threading.RLock(); self._closed=False; self._provider_generation=0
        self._snapshot=self._initialize()
    def _initialize(self)->X11CapabilitySnapshot:
        session_type=_session_type(self._env)
        details: dict[str, object] = {
            'session_type': session_type,
            'wayland_display': self._env.get('WAYLAND_DISPLAY', ''),
            'hyprland_signature': self._env.get('HYPRLAND_INSTANCE_SIGNATURE', ''),
            'capture_backend': self.capture_backend,
        }
        if platform.system()!='Linux': return self._unavailable('non_linux_platform',details)
        if session_type!='wayland': return self._unavailable('wayland_session_required',details)
        if not self._env.get('WAYLAND_DISPLAY','').strip(): return self._unavailable('wayland_display_unavailable',details)
        for tool in ('grim','hyprctl','ydotool'):
            if shutil.which(tool, path=self._env.get('PATH', os.defpath)) is None:
                details['missing_tool']=tool; return self._unavailable('hyprland_toolchain_unavailable',details)
        try: self._hyprctl(['version'], timeout=3.0)
        except Exception as exc:
            details['probe_error']=type(exc).__name__; return self._unavailable('hyprland_unavailable',details)
        self._provider_generation=1; details['provider_generation']=self._provider_generation
        ydotool_ok=self._probe_ydotool()
        return X11CapabilitySnapshot(session_type='wayland', capture_ready=True, geometry_ready=True, roots_ready=True,
            preflight_ready=True, xtest_ready=ydotool_ok, reason=None if ydotool_ok else 'ydotool_unavailable', platform_details=details)
    @staticmethod
    def _unavailable(reason:str, details:dict[str,object])->X11CapabilitySnapshot:
        values=dict(details); values['unavailable_reason']=reason
        return X11CapabilitySnapshot(session_type=str(values.get('session_type','wayland')), capture_ready=False,
            geometry_ready=False, roots_ready=False, preflight_ready=False, xtest_ready=False, reason=reason, platform_details=values)
    def _probe_ydotool(self)->bool:
        socket=self._env.get('YDOTOOL_SOCKET','').strip()
        return os.path.exists(socket) if socket else shutil.which('ydotool', path=self._env.get('PATH', os.defpath)) is not None
    def _subprocess_env(self)->dict[str,str]:
        keys=('WAYLAND_DISPLAY','XDG_RUNTIME_DIR','HYPRLAND_INSTANCE_SIGNATURE','PATH','HOME','USER','YDOTOOL_SOCKET')
        return {k:self._env[k] for k in keys if k in self._env}
    def _hyprctl(self, args:list[str], *, timeout:float=5.0)->str:
        return self._runner(['hyprctl',*args], check=True, capture_output=True, text=True, env=self._subprocess_env(), timeout=timeout).stdout
    def capabilities(self)->X11CapabilitySnapshot:
        with self._lock: return self._snapshot
    def provider_generation(self)->int:
        with self._lock:
            if self._provider_generation<1: raise HyprlandUnavailable('hyprland_unavailable')
            return self._provider_generation
    def close(self)->None:
        with self._lock:
            self._closed=True; details=dict(self._snapshot.platform_details)
            self._snapshot=self._unavailable('hyprland_closed', details)
    def _checkpoint(self, absolute_deadline_monotonic_ns:int)->None:
        if self._clock()>=absolute_deadline_monotonic_ns: raise HyprlandUnavailable('native_deadline_exceeded')
    def _require(self, capability:str)->None:
        snap=self.capabilities()
        if snap.reason: raise HyprlandUnavailable(snap.reason)
        if not bool(getattr(snap, capability)): raise HyprlandUnavailable(snap.reason or capability)
    def _monitors(self)->list[dict[str,Any]]:
        data=json.loads(self._hyprctl(['monitors','-j']))
        return data if isinstance(data,list) else []
    def _clients(self)->list[_HyprClient]:
        data=json.loads(self._hyprctl(['clients','-j']))
        if not isinstance(data,list): return []
        out=[]
        for item in data:
            address=str(item.get('address',''))
            if not address: continue
            at=item.get('at',[0,0]); sz=item.get('size',[0,0])
            out.append(_HyprClient(address=address, surface_id=_address_to_surface_id(address),
                title=item.get('title') or None, app_name=item.get('class') or item.get('initialClass'),
                pid=int(item['pid']) if item.get('pid') else None,
                bounds=NativeRect(x=int(at[0]),y=int(at[1]),width=int(sz[0]),height=int(sz[1])),
                mapped=bool(item.get('mapped',True)), hidden=bool(item.get('hidden',False)),
                floating=bool(item.get('floating',False)), active=bool(item.get('active',False)), focus=bool(item.get('focused',False))))
        return out
    def screen_geometry(self, absolute_deadline_monotonic_ns:int, *, expected_provider_generation:int|None=None)->NativeScreenGeometry:
        self._require('geometry_ready'); self._checkpoint(absolute_deadline_monotonic_ns)
        monitors=self._monitors()
        if not monitors: raise HyprlandUnavailable('display_geometry_unavailable')
        displays=[]
        for idx,m in enumerate(monitors):
            scale=float(m.get('scale',1.0) or 1.0)
            transform=int(m.get('transform',0) or 0)
            width=int(m.get('width',0)); height=int(m.get('height',0))
            logical_w=round(width/scale); logical_h=round(height/scale)
            if transform % 2: logical_w,logical_h=logical_h,logical_w
            displays.append(NativeDisplay(display_id=str(m.get('name',f'MONITOR-{idx}')),
                bounds=NativeRect(x=int(m.get('x',0)),y=int(m.get('y',0)),width=logical_w,height=logical_h),
                scale=scale, primary=bool(m.get('focused', idx==0))))
        primary=next((d for d in displays if d.primary), displays[0])
        transform=X11CoordinateTransform(root_origin_desktop_x=-primary.bounds.x, root_origin_desktop_y=-primary.bounds.y,
            root_width=primary.bounds.width, root_height=primary.bounds.height)
        left=min(d.bounds.x for d in displays); top=min(d.bounds.y for d in displays)
        right=max(d.bounds.x+d.bounds.width for d in displays); bottom=max(d.bounds.y+d.bounds.height for d in displays)
        return NativeScreenGeometry(virtual_bounds=NativeRect(x=left,y=top,width=right-left,height=bottom-top),
            displays=tuple(displays), transform=transform)
    def coordinate_transform(self, absolute_deadline_monotonic_ns:int)->X11CoordinateTransform:
        return self.screen_geometry(absolute_deadline_monotonic_ns).transform
    def cursor_position(self, absolute_deadline_monotonic_ns:int)->tuple[int,int]:
        self._require('geometry_ready'); self._checkpoint(absolute_deadline_monotonic_ns)
        x_s,y_s=self._hyprctl(['cursorpos']).strip().split(',')
        return int(x_s), int(y_s)
    def capture(self, *, absolute_deadline_monotonic_ns:int, media_type:str, display_id:str|None=None, surface_id:int|None=None,
        expected_provider_generation:int|None=None, expected_pid:int|None=None, expected_process_generation:int|None=None)->NativeCapture:
        self._require('capture_ready'); self._checkpoint(absolute_deadline_monotonic_ns)
        geometry=self.screen_geometry(absolute_deadline_monotonic_ns, expected_provider_generation=expected_provider_generation)
        bounds=geometry.virtual_bounds; resolved_display=None
        if display_id is not None:
            resolved_display=next((d for d in geometry.displays if d.display_id==display_id), None)
            if resolved_display is None: raise HyprlandUnavailable('display_not_found')
            bounds=resolved_display.bounds
        elif surface_id is not None:
            root=self._client_root(surface_id, geometry.transform)
            if root is None: raise HyprlandUnavailable('root_not_found')
            bounds=root.bounds
        elif self._env.get('NOCA_GRIM_FOCUS', '').strip().lower() in {'1', 'true', 'yes'}:
            active = json.loads(self._hyprctl(['activewindow', '-j']))
            if active.get('address'):
                at = active.get('at', [0, 0])
                sz = active.get('size', [0, 0])
                bounds = NativeRect(
                    x=int(at[0]),
                    y=int(at[1]),
                    width=int(sz[0]),
                    height=int(sz[1]),
                )
        if resolved_display is not None:
            capture_scale = resolved_display.scale
        elif bounds == geometry.virtual_bounds:
            capture_scale = max((d.scale for d in geometry.displays), default=1.0)
        else:
            capture_scale = self._scale_for_bounds(geometry, bounds)
        geo=f"{bounds.x},{bounds.y} {bounds.width}x{bounds.height}"
        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as tmp: path=tmp.name
        try:
            grim_timeout = float(self._env.get('NOCA_GRIM_TIMEOUT_SEC', '10') or 10)
            self._runner(
                ['grim', '-g', geo, '-s', format(capture_scale, 'g'), path],
                check=True,
                env=self._subprocess_env(),
                timeout=grim_timeout,
            )
            with open(path, 'rb') as imgf:
                image_bytes = imgf.read()
        finally:
            try: os.unlink(path)
            except OSError: pass
        pixel_size = _png_pixel_size(image_bytes)
        if pixel_size is not None:
            expected = (
                round(bounds.width * capture_scale),
                round(bounds.height * capture_scale),
            )
            if abs(pixel_size[0] - expected[0]) > 1 or abs(pixel_size[1] - expected[1]) > 1:
                raise HyprlandUnavailable('capture_geometry_mismatch')
        cursor=self.cursor_position(absolute_deadline_monotonic_ns)
        return NativeCapture(image_bytes=image_bytes, media_type='image/png', bounds=bounds,
            scale=capture_scale,
            display_id=None if resolved_display is None else resolved_display.display_id,
            cursor_position=cursor, captured_at=_timestamp(), focused_window=self._focused_root(geometry.transform))
    def enumerate_roots_with_generation(self, *, absolute_deadline_monotonic_ns:int, include_transient:bool, pid:int|None)->tuple[int,tuple[NativeRoot,...]]:
        self._require('roots_ready'); geometry=self.screen_geometry(absolute_deadline_monotonic_ns)
        roots=[]
        for c in self._clients():
            if pid is not None and c.pid!=pid: continue
            if c.hidden or not c.mapped: continue
            if c.floating and not include_transient: continue
            roots.append(self._to_native_root(c, geometry.transform))
        return self._provider_generation, tuple(roots)
    def enumerate_roots(self, *, absolute_deadline_monotonic_ns:int, include_transient:bool, pid:int|None)->tuple[NativeRoot,...]:
        _, roots=self.enumerate_roots_with_generation(absolute_deadline_monotonic_ns=absolute_deadline_monotonic_ns,
            include_transient=include_transient, pid=pid)
        return roots
    def preflight_window(self, *, absolute_deadline_monotonic_ns:int, surface_id:int, points:tuple[tuple[int,int],...],
        expected_provider_generation:int|None=None, expected_pid:int|None=None, expected_process_generation:int|None=None)->NativeWindowPreflight:
        self._require('preflight_ready'); geometry=self.screen_geometry(absolute_deadline_monotonic_ns, expected_provider_generation=expected_provider_generation)
        root=self._client_root(surface_id, geometry.transform)
        clients=[c for c in self._clients() if c.mapped and not c.hidden]
        active=next((c.surface_id for c in clients if c.active), None); focus=next((c.surface_id for c in clients if c.focus), None)
        hits=[]; ordered=list(reversed(clients))
        for x,y in points:
            hit=next((c for c in ordered if c.bounds.contains(x,y)), None)
            hit_id=None if hit is None else hit.surface_id
            occluded=hit_id is not None and hit_id!=surface_id
            hits.append(NativePointHit(x=x,y=y,hit_surface_id=hit_id,occluded=occluded,occluder_class=hit.app_name if occluded and hit else None))
        return NativeWindowPreflight(root=root, active_surface_id=active, focus_surface_id=focus, points=tuple(hits))
    @staticmethod
    def _scale_for_bounds(geometry:NativeScreenGeometry, bounds:NativeRect)->float:
        cx=bounds.x+bounds.width//2; cy=bounds.y+bounds.height//2
        for d in geometry.displays:
            b=d.bounds
            if b.x<=cx<b.x+b.width and b.y<=cy<b.y+b.height: return d.scale
        return max((d.scale for d in geometry.displays), default=1.0)
    def _focused_root(self, transform:X11CoordinateTransform)->NativeRoot|None:
        client=next((c for c in self._clients() if c.focus), None)
        return None if client is None else self._to_native_root(client, transform)
    def _client_root(self, surface_id:int, transform:X11CoordinateTransform)->NativeRoot|None:
        client=next((c for c in self._clients() if c.surface_id==surface_id), None)
        return None if client is None else self._to_native_root(client, transform)
    def _to_native_root(self, client:_HyprClient, transform:X11CoordinateTransform)->NativeRoot:
        return NativeRoot(provider_identity=f'hypr:{client.address}', surface_identity=f'hypr:window:{client.surface_id}',
            surface_id=client.surface_id, kind=RootKind.WINDOW, title=client.title, app_name=client.app_name, pid=client.pid,
            process_generation=None, bounds=client.bounds, active=client.active, focused=client.focus,
            visible=client.mapped and not client.hidden, minimized=False, transient=client.floating)
    @staticmethod
    def window_surface_id(surface_identity:str)->int|None:
        prefix='hypr:window:'
        if not surface_identity.startswith(prefix): return None
        try: value=int(surface_identity[len(prefix):],10)
        except ValueError: return None
        return value if value>0 else None

def create_linux_visual_native(*, env: Mapping[str,str]|None=None):
    from computer_controller.platforms.linux.x11 import X11VisualNative
    if _session_type(os.environ if env is None else env)=='wayland':
        native=HyprlandVisualNative(env=env)
        if native.capabilities().capture_ready: return native
    return X11VisualNative(env=env)
