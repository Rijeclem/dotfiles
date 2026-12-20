#!/usr/bin/env python3
"""Reliable, monitor-agnostic display, workspace, static (awww), and live (mpvpaper) manager for Hyprland."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import random
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HOME = Path.home()
PLANET_DIR = Path(os.environ.get("PLANET_WALLS_DIR", HOME / "STUFF/Wallpapers/planets"))
LIVE_DIR = Path(os.environ.get("LIVE_WALLS_DIR", HOME / "STUFF/Wallpapers/LIVE/NATUREMIXER"))
SNAPSHOT_FILE = HOME / ".cache/hypr-display-snapshot.json"
LOG_FILE = Path("/tmp/hypr-display.log")
LOCK_FILE = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "hypr-display.lock"

# Optional fallback pins if those monitors exist (workspaces from snapshot always take priority)
FALLBACK_WORKSPACE_PINS: dict[str, tuple[int, ...]] = {
    "DP-1": (11, 12, 13, 14),
}

_log_lines: list[str] = []


def log(msg: str) -> None:
    _log_lines.append(f"[{time.strftime('%H:%M:%S')}] {msg}")


def flush_log() -> None:
    try:
        LOG_FILE.write_text("\n".join(_log_lines) + "\n", encoding="utf-8")
    except OSError:
        pass


def run(cmd: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def hypr_json(subcmd: list[str]) -> Any:
    res = run(["hyprctl", *subcmd, "-j"])
    if res.returncode != 0 or not res.stdout.strip():
        return []
    return json.loads(res.stdout)


def hypr_eval(lua_code: str) -> tuple[bool, str]:
    res = run(["hyprctl", "eval", lua_code])
    out = (res.stdout + res.stderr).strip()
    ok = res.returncode == 0 and "error:" not in out.lower()
    if not ok:
        log(f"hyprctl eval failed ({res.returncode}): {out}")
    return ok, out


def notify(title: str, body: str) -> None:
    try:
        subprocess.Popen(
            ["notify-send", title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        pass


# --- Monitor & Workspace Queries ---

def get_monitors(include_all: bool = False) -> list[dict[str, Any]]:
    cmd = ["monitors", "all"] if include_all else ["monitors"]
    data = hypr_json(cmd)
    return data if isinstance(data, list) else []


def get_active_monitors() -> list[dict[str, Any]]:
    return [
        m for m in get_monitors(include_all=False)
        if not m.get("disabled", False)
        and (m.get("mirrorOf") or "none") in ("", "none")
    ]


def get_active_monitor_names() -> list[str]:
    return [m["name"] for m in get_active_monitors()]


def get_mirrored_monitors() -> list[dict[str, Any]]:
    return [
        m for m in get_monitors(include_all=True)
        if not m.get("disabled", False)
        and (m.get("mirrorOf") or "none") not in ("", "none")
    ]


def is_mirrored() -> bool:
    if get_mirrored_monitors():
        return True
    # Fallback: snapshot expects secondary outputs that are enabled in `monitors all`
    # but currently absent from independent active monitors.
    snap = load_snapshot()
    secondaries = set(snap.get("secondaries", []))
    if secondaries:
        enabled_all = {m["name"] for m in get_monitors(include_all=True) if not m.get("disabled", False)}
        active = set(get_active_monitor_names())
        if any(s in enabled_all and s not in active for s in secondaries):
            return True
    return False


def get_workspaces() -> list[dict[str, Any]]:
    data = hypr_json(["workspaces"])
    return data if isinstance(data, list) else []


def choose_primary_monitor(monitors: list[dict[str, Any]]) -> dict[str, Any]:
    """Pick the primary source monitor to mirror from:
    1. Internal laptop panel (eDP/LVDS) if present
    2. Monitor positioned at (0, 0)
    3. Highest refresh rate, then focused
    """
    def rank(m: dict[str, Any]) -> tuple[int, int, float, int]:
        name = m.get("name", "")
        is_internal = 1 if re.match(r"^(eDP|LVDS)-", name) else 0
        at_origin = 1 if (m.get("x") == 0 and m.get("y") == 0) else 0
        hz = float(m.get("refreshRate") or 0.0)
        focused = 1 if m.get("focused") else 0
        return (is_internal, at_origin, hz, focused)

    return max(monitors, key=rank)


def lua_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def format_monitor_lua(name: str, cfg: dict[str, Any], mirror: str = "") -> str:
    w = cfg.get("width")
    h = cfg.get("height")
    hz = cfg.get("refreshRate")
    mode = f"{int(w)}x{int(h)}@{float(hz):.2f}Hz" if (w and h and hz) else "preferred"
    if mirror:
        pos = "auto"
    elif "x" in cfg and "y" in cfg:
        pos = f"{int(cfg['x'])}x{int(cfg['y'])}"
    else:
        pos = "auto"
    scale = cfg.get("scale", 1)
    scale_str = str(int(scale)) if float(scale).is_integer() else f"{float(scale):.4g}"
    lines = [
        "hl.monitor({",
        f'    output = "{lua_escape(name)}",',
        f'    mode = "{mode}",',
        f'    position = "{pos}",',
        f'    scale = "{scale_str}",',
        f'    mirror = "{lua_escape(mirror)}",',
    ]
    transform = cfg.get("transform", 0)
    if transform:
        lines.append(f"    transform = {int(transform)},")
    lines.append("})")
    return "\n".join(lines)


# --- Process Helpers (mpvpaper & awww-daemon) ---

def find_mpvpaper_procs() -> dict[str, list[tuple[int, str]]]:
    """Return {monitor_name: [(pid, video_path), ...]} from /proc."""
    result: dict[str, list[tuple[int, str]]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        args = [a.decode("utf-8", "replace") for a in raw.split(b"\x00") if a]
        if not args or Path(args[0]).name != "mpvpaper":
            continue
        pos: list[str] = []
        i = 1
        while i < len(args):
            a = args[i]
            if a in ("-o", "--mpv-options", "-l", "--layer", "-n", "--slideshow"):
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            pos.append(a)
            i += 1
        if len(pos) >= 2:
            result.setdefault(pos[0], []).append((int(entry.name), pos[1]))
    return result


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def kill_pids(pids: list[int], timeout: float = 2.0) -> None:
    if not pids:
        return
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any(pid_alive(p) for p in pids):
            return
        time.sleep(0.05)
    for pid in pids:
        if pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    time.sleep(0.05)


def stop_mpvpaper(monitors: list[str] | None = None) -> None:
    procs = find_mpvpaper_procs()
    target_set = set(monitors) if monitors is not None else None
    pids: list[int] = []
    for mon, items in procs.items():
        if target_set is None or mon in target_set:
            pids.extend(pid for pid, _ in items)
    if pids:
        log(f"Stopping mpvpaper (monitors={monitors or 'ALL'}): pids={pids}")
        kill_pids(pids)


def spawn_mpvpaper(monitor: str, video_path: str) -> int | None:
    if not Path(video_path).is_file():
        log(f"Video missing for {monitor}: {video_path}")
        return None
    proc = subprocess.Popen(
        ["mpvpaper", "-o", "no-audio loop", monitor, video_path],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    log(f"Spawned mpvpaper pid={proc.pid} on {monitor}: {Path(video_path).name}")
    return proc.pid


def find_awww_pids() -> list[int]:
    res = run(["pgrep", "-x", "awww-daemon"])
    if res.returncode != 0:
        return []
    return [int(x) for x in res.stdout.split() if x.isdigit()]


def query_awww() -> dict[str, str]:
    """Return {monitor: image_path_or_empty} for outputs known to awww-daemon."""
    res = run(["awww", "query"])
    if res.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for line in res.stdout.splitlines():
        m = re.match(r"^:\s*([^:]+):\s*.*currently displaying:\s*(.*)$", line.strip())
        if not m:
            continue
        mon, desc = m.group(1).strip(), m.group(2).strip()
        out[mon] = desc[len("image:"):].strip() if desc.startswith("image:") else ""
    return out


def ensure_awww(expected_monitors: list[str], timeout: float = 3.0) -> bool:
    """Ensure awww-daemon is running and sees all expected_monitors.

    Returns True if awww-daemon had to be started/restarted (layer z-order changed).
    """
    restarted = False
    if not find_awww_pids():
        log("Starting awww-daemon")
        subprocess.Popen(
            ["awww-daemon", "--no-cache", "-q", "-l", "background"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        restarted = True

    def wait_outputs(wait_s: float) -> bool:
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            seen = query_awww()
            if seen and all(m in seen for m in expected_monitors):
                return True
            time.sleep(0.1)
        return False

    if not wait_outputs(timeout):
        log(f"awww-daemon missing expected outputs {expected_monitors}; restarting")
        kill_pids(find_awww_pids())
        subprocess.Popen(
            ["awww-daemon", "--no-cache", "-q", "-l", "background"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        restarted = True
        wait_outputs(3.0)

    return restarted


def pick_random_files(directory: Path, ext: str, count: int) -> list[str]:
    if not directory.is_dir():
        return []
    files = sorted(
        str(p) for p in directory.iterdir()
        if p.is_file() and p.suffix.lower() == ext.lower()
    )
    if not files:
        files = sorted(str(p) for p in directory.rglob(f"*{ext}") if p.is_file())
    if not files:
        return []
    if len(files) >= count:
        return random.sample(files, count)
    return [random.choice(files) for _ in range(count)]


def apply_static_wallpapers(
    monitors: list[str],
    preferred: dict[str, str] | None = None,
) -> bool:
    """Apply static wallpapers via awww. Returns True if awww-daemon was restarted."""
    restarted = ensure_awww(monitors)
    preferred = preferred or {}
    used = {p for p in preferred.values() if p and Path(p).is_file()}

    need_random = [m for m in monitors if not (preferred.get(m) and Path(preferred[m]).is_file())]
    pool = [p for p in pick_random_files(PLANET_DIR, ".jpg", len(monitors) + 4) if p not in used]
    if len(pool) < len(need_random):
        pool = pick_random_files(PLANET_DIR, ".jpg", len(need_random))

    for mon in monitors:
        img = preferred.get(mon, "")
        if not img or not Path(img).is_file():
            img = pool.pop(0) if pool else ""
        if not img:
            log(f"No static wallpaper available for {mon}")
            continue
        res = run(["awww", "img", "-o", mon, img, "--transition-type", "none"])
        if res.returncode == 0:
            log(f"awww set {mon} -> {Path(img).name}")
        else:
            log(f"awww img failed on {mon}: {res.stderr.strip()}")
    return restarted


def apply_live_wallpapers(
    monitors: list[str],
    preferred: dict[str, str] | None = None,
    only_missing: bool = False,
) -> None:
    preferred = preferred or {}
    running = find_mpvpaper_procs()

    targets = [m for m in monitors if (not only_missing or m not in running)]
    if not targets:
        log("All target monitors already have live mpvpaper running")
        return

    if not only_missing:
        stop_mpvpaper(targets)

    used = {v for v in preferred.values() if v and Path(v).is_file()}
    need_random = [m for m in targets if not (preferred.get(m) and Path(preferred[m]).is_file())]
    pool = [p for p in pick_random_files(LIVE_DIR, ".mp4", len(targets) + 4) if p not in used]
    if len(pool) < len(need_random):
        pool = pick_random_files(LIVE_DIR, ".mp4", len(need_random))

    spawned: list[tuple[str, int]] = []
    for mon in targets:
        vid = preferred.get(mon, "")
        if not vid or not Path(vid).is_file():
            vid = pool.pop(0) if pool else ""
        if not vid:
            log(f"No live video available for {mon}")
            continue
        pid = spawn_mpvpaper(mon, vid)
        if pid:
            spawned.append((mon, pid))

    if spawned:
        time.sleep(0.3)
        for mon, pid in spawned:
            if not pid_alive(pid):
                log(f"WARNING: mpvpaper pid={pid} on {mon} exited early")


# --- Subcommands ---

def cmd_startup(with_live: bool) -> int:
    monitors: list[str] = []
    for _ in range(30):
        monitors = get_active_monitor_names()
        if monitors:
            break
        time.sleep(0.1)
    if not monitors:
        log("No active monitors detected at startup")
        return 1

    log(f"Startup on monitors={monitors}, live={with_live}")
    apply_static_wallpapers(monitors)
    if with_live:
        apply_live_wallpapers(monitors, only_missing=False)
    return 0


def cmd_static() -> int:
    monitors = get_active_monitor_names()
    if not monitors:
        return 1
    running_live = {m: items[0][1] for m, items in find_mpvpaper_procs().items() if items}
    restarted = apply_static_wallpapers(monitors)
    if restarted and running_live:
        active_live = [m for m in monitors if m in running_live]
        if active_live:
            apply_live_wallpapers(active_live, preferred=running_live, only_missing=False)
    return 0


def cmd_live() -> int:
    monitors = get_active_monitor_names()
    if not monitors:
        return 1
    seen_awww = query_awww()
    missing_static = [m for m in monitors if not seen_awww.get(m)]
    if not find_awww_pids() or missing_static:
        apply_static_wallpapers(monitors, preferred=seen_awww)
    stop_mpvpaper(None)
    apply_live_wallpapers(monitors, only_missing=False)
    return 0


def cmd_stop_live() -> int:
    stop_mpvpaper(None)
    return 0


def save_snapshot(primary: str, secondaries: list[str], monitors: list[dict[str, Any]]) -> dict[str, Any]:
    workspaces = get_workspaces()
    awww_imgs = query_awww()
    mpv_procs = find_mpvpaper_procs()

    focused_mon = next((m["name"] for m in monitors if m.get("focused")), primary)
    mon_cfgs = {
        m["name"]: {
            "width": m.get("width"),
            "height": m.get("height"),
            "refreshRate": m.get("refreshRate"),
            "x": m.get("x", 0),
            "y": m.get("y", 0),
            "scale": m.get("scale", 1),
            "transform": m.get("transform", 0),
        }
        for m in monitors
    }
    snap = {
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "primary": primary,
        "secondaries": secondaries,
        "monitors": mon_cfgs,
        "workspaces": {
            str(w["id"]): w["monitor"]
            for w in workspaces
            if isinstance(w.get("id"), int) and w["id"] > 0 and w.get("monitor")
        },
        "active_workspaces": {
            m["name"]: m["activeWorkspace"]["id"]
            for m in monitors
            if m.get("activeWorkspace", {}).get("id", 0) > 0
        },
        "focused_monitor": focused_mon,
        "static_images": {k: v for k, v in awww_imgs.items() if v},
        "mpvpaper": {m: items[0][1] for m, items in mpv_procs.items() if items},
    }
    SNAPSHOT_FILE.parent.mkdir(parents=True, exist_ok=True)
    SNAPSHOT_FILE.write_text(json.dumps(snap, indent=2), encoding="utf-8")
    log(f"Saved snapshot: {json.dumps(snap)}")
    return snap


def load_snapshot() -> dict[str, Any]:
    if not SNAPSHOT_FILE.is_file():
        return {}
    try:
        return json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def wait_for_monitors(expected: list[str], timeout: float = 6.0) -> list[str]:
    deadline = time.monotonic() + timeout
    expected_set = set(expected)
    while time.monotonic() < deadline:
        active = get_active_monitor_names()
        if expected_set.issubset(active):
            return active
        time.sleep(0.1)
    return get_active_monitor_names()


def restore_workspaces(
    snap: dict[str, Any],
    active_monitors: list[str],
    primary: str,
    cur_primary_ws: int | None,
) -> None:
    active_set = set(active_monitors)
    target_map: dict[int, str] = {}
    for ws_str, mon in snap.get("workspaces", {}).items():
        if ws_str.isdigit() and mon in active_set:
            target_map[int(ws_str)] = mon
    for mon, ws_ids in FALLBACK_WORKSPACE_PINS.items():
        if mon in active_set:
            for ws_id in ws_ids:
                target_map.setdefault(ws_id, mon)

    for attempt in range(1, 7):
        current = {
            w["id"]: w["monitor"]
            for w in get_workspaces()
            if isinstance(w.get("id"), int) and w["id"] > 0
        }
        moves: list[str] = []
        for ws_id, want_mon in target_map.items():
            if ws_id in current and current[ws_id] != want_mon:
                moves.append(
                    f'if hl.get_workspace({ws_id}) then '
                    f'hl.dispatch(hl.dsp.workspace.move({{ workspace = {ws_id}, monitor = "{lua_escape(want_mon)}" }})) end'
                )
        if not moves:
            log(f"Workspaces verified on attempt {attempt}: {current}")
            break
        log(f"Workspace restore attempt {attempt}: moving {len(moves)} workspace(s)")
        hypr_eval("\n".join(moves))
        time.sleep(0.15)
    else:
        final = {w["id"]: w["monitor"] for w in get_workspaces() if w.get("id", 0) > 0}
        log(f"Workspace state after max retries: {final}")

    # Keep the user's current workspace on primary unless it belongs on another monitor.
    saved_active = snap.get("active_workspaces", {})
    cur_ws_owner = target_map.get(cur_primary_ws) if cur_primary_ws else None
    cur_ws_displaced = (
        cur_primary_ws is not None
        and cur_ws_owner is not None
        and cur_ws_owner != primary
    )

    desired_active: dict[str, int] = {}
    for mon in active_monitors:
        if mon == primary:
            if cur_primary_ws and not cur_ws_displaced:
                desired_active[mon] = cur_primary_ws
            elif isinstance(saved_active.get(mon), int) and saved_active[mon] > 0:
                desired_active[mon] = saved_active[mon]
        else:
            if cur_ws_displaced and cur_ws_owner == mon and cur_primary_ws:
                desired_active[mon] = cur_primary_ws
            elif isinstance(saved_active.get(mon), int) and saved_active[mon] > 0:
                desired_active[mon] = saved_active[mon]

    # End focus on whichever monitor now holds cur_primary_ws (or primary if none).
    final_focus_mon = cur_ws_owner if cur_ws_displaced and cur_ws_owner in active_set else primary
    order = [m for m in active_monitors if m != final_focus_mon]
    if final_focus_mon in active_set:
        order.append(final_focus_mon)

    focus_cmds: list[str] = []
    for mon in order:
        ws_id = desired_active.get(mon)
        if not isinstance(ws_id, int) or ws_id <= 0:
            continue
        if ws_id == cur_primary_ws:
            # Focus unconditionally so an empty current workspace isn't lost
            focus_cmds.append(f"hl.dispatch(hl.dsp.focus({{ workspace = {ws_id} }}))")
        else:
            focus_cmds.append(
                f"if hl.get_workspace({ws_id}) then hl.dispatch(hl.dsp.focus({{ workspace = {ws_id} }})) end"
            )
    log(f"Focus plan: cur_primary_ws={cur_primary_ws}, displaced={cur_ws_displaced}, desired={desired_active}, final={final_focus_mon}")
    if focus_cmds:
        hypr_eval("\n".join(focus_cmds))


def cmd_mirror() -> int:
    if is_mirrored():
        log("Already in MIRROR mode")
        return 0

    monitors = get_active_monitors()
    if len(monitors) < 2:
        log(f"Cannot mirror: only {len(monitors)} active monitor(s)")
        notify("Hyprland Display", "Need at least 2 monitors to mirror")
        return 0

    primary_mon = choose_primary_monitor(monitors)
    primary = primary_mon["name"]
    secondaries = [m["name"] for m in monitors if m["name"] != primary]
    log(f"Entering MIRROR mode: {secondaries} -> {primary}")

    snap = save_snapshot(primary, secondaries, monitors)
    stop_mpvpaper(secondaries)

    mon_cfgs = snap["monitors"]
    lua_blocks = [format_monitor_lua(primary, mon_cfgs[primary], mirror="")]
    for sec in secondaries:
        lua_blocks.append(format_monitor_lua(sec, mon_cfgs[sec], mirror=primary))

    ok, _ = hypr_eval("\n".join(lua_blocks))
    if not ok:
        SNAPSHOT_FILE.unlink(missing_ok=True)
        return 1

    notify("Hyprland Display", f"MIRROR mode ({', '.join(secondaries)} -> {primary})")
    return 0


def cmd_unmirror() -> int:
    log("Restoring NORMAL extended mode")
    snap = load_snapshot()

    # Capture what workspace the user is currently sitting on BEFORE unmirroring
    pre_monitors = get_active_monitors()
    primary = snap.get("primary") or (pre_monitors[0]["name"] if pre_monitors else "")
    cur_primary_ws: int | None = None
    for m in pre_monitors:
        if m.get("name") == primary or m.get("focused"):
            ws_id = m.get("activeWorkspace", {}).get("id", 0)
            if isinstance(ws_id, int) and ws_id > 0:
                cur_primary_ws = ws_id
                if m.get("name") == primary:
                    break

    enabled_all = [m for m in get_monitors(include_all=True) if not m.get("disabled", False)]
    enabled_names = [m["name"] for m in enabled_all]
    saved_cfgs = snap.get("monitors", {})

    if saved_cfgs:
        # Only restore monitors that are still physically connected
        to_restore = [name for name in saved_cfgs if name in enabled_names]
        # Also clear mirror on any extra connected mirrored monitor not in snapshot
        for m in enabled_all:
            if m["name"] not in to_restore and (m.get("mirrorOf") or "none") not in ("", "none"):
                to_restore.append(m["name"])
        lua_blocks = [
            format_monitor_lua(name, saved_cfgs.get(name, {}), mirror="")
            for name in to_restore
        ]
        ok, _ = hypr_eval("\n".join(lua_blocks))
        if not ok:
            return 1
        expected = to_restore
    else:
        # No snapshot: clear mirror on every mirrored monitor and reload Hyprland layout
        mirrored = get_mirrored_monitors()
        if mirrored:
            lua_blocks = [format_monitor_lua(m["name"], {}, mirror="") for m in mirrored]
            hypr_eval("\n".join(lua_blocks))
        run(["hyprctl", "reload"])
        expected = enabled_names

    active_monitors = wait_for_monitors(expected, timeout=6.0)
    if not active_monitors:
        log("No active monitors after unmirror")
        return 1
    time.sleep(0.2)

    # 1. Restore workspaces + focus with verification retries
    if primary not in active_monitors:
        primary = active_monitors[0]
    restore_workspaces(snap, active_monitors, primary, cur_primary_ws)

    # 2. Restore static planet wallpapers via awww (strictly before mpvpaper)
    static_pref = snap.get("static_images", {})
    awww_restarted = apply_static_wallpapers(active_monitors, preferred=static_pref)

    # 3. Restore mpvpaper ONLY on monitors that had it running before mirroring
    mpv_pref = snap.get("mpvpaper", {})
    if mpv_pref:
        want_mons = [m for m in active_monitors if m in mpv_pref]
        if want_mons:
            apply_live_wallpapers(want_mons, preferred=mpv_pref, only_missing=not awww_restarted)

    SNAPSHOT_FILE.unlink(missing_ok=True)
    notify("Hyprland Display", "Switched to NORMAL mode")
    return 0


def cmd_toggle_mirror() -> int:
    if is_mirrored():
        return cmd_unmirror()
    return cmd_mirror()


def main() -> int:
    parser = argparse.ArgumentParser(description="Reliable Hyprland display & wallpaper manager")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_start = sub.add_parser("startup")
    p_start.add_argument("--live", action="store_true")
    sub.add_parser("static")
    sub.add_parser("live")
    sub.add_parser("stop-live")
    sub.add_parser("mirror")
    sub.add_parser("unmirror")
    sub.add_parser("toggle-mirror")
    args = parser.parse_args()

    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0

    try:
        if args.cmd == "startup":
            return cmd_startup(with_live=args.live)
        if args.cmd == "static":
            return cmd_static()
        if args.cmd == "live":
            return cmd_live()
        if args.cmd == "stop-live":
            return cmd_stop_live()
        if args.cmd == "mirror":
            return cmd_mirror()
        if args.cmd == "unmirror":
            return cmd_unmirror()
        if args.cmd == "toggle-mirror":
            return cmd_toggle_mirror()
        return 2
    finally:
        flush_log()
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            lock_fd.close()


if __name__ == "__main__":
    sys.exit(main())
