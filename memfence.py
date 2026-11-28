# <pecofence.type>streamable</pecofence.type>
# -*- coding: utf-8 -*-
"""PecoFence 脚本围栏：实时内存 + 关窗残留进程，勾选后清。

只读探测 + 用户勾选后才结束进程；不做自动清理。
需要 psutil（本机已装）。
"""

import ctypes
import ctypes.wintypes as wt
import datetime
import json
import os
import queue
import sys
import threading
import time

import psutil

sys.stdout.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(line_buffering=True)
try:
    sys.stdin.reconfigure(encoding="utf-8")
except Exception:
    pass

GB = 1024.0 ** 3
MB = 1024.0 ** 2

REFRESH = 3.0          # 刷新间隔（秒）
GRACE = 30.0           # 窗口消失多久后才算候选（秒）
BIG_MB = 300.0         # 「大内存」阈值
MAX_ROWS = 12          # 候选最多显示几行

UPDATE_NAME_HINTS = ("update", "updater", "bootstrapper", "setup", "installer", "patch")
UPDATE_SUBDIRS = ("autoupdate", "update", "updater", "package")
TEMP_EXTS = (".downloading", ".part", ".partial", ".crdownload")
UPDATE_WINDOW = 600.0  # 更新目录近 10 分钟有写入，算正在更新

DATA = os.environ.get("PECOFENCE_DATA") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "_data")
os.makedirs(DATA, exist_ok=True)
STATE_PATH = os.path.join(DATA, "selected.json")
NET_PATH = os.path.join(DATA, "net.json")

# 永远不结束的进程（系统关键 / 安全软件 / PecoFence 自身 / 终端）
BLACKLIST = {
    "system", "system idle process", "registry", "memory compression",
    "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe", "services.exe",
    "lsass.exe", "svchost.exe", "dwm.exe", "explorer.exe", "fontdrvhost.exe",
    "ctfmon.exe", "taskhostw.exe", "sihost.exe", "runtimebroker.exe",
    "searchapp.exe", "startmenuexperiencehost.exe", "shellexperiencehost.exe",
    "msmpeng.exe", "nissrv.exe", "securityhealthservice.exe",
    "hipsdaemon.exe", "hipstray.exe", "usysdiag.exe",
    "pecofence.exe", "pecofence-watchdog.exe", "pecofence-cli.exe",
    "taskmgr.exe", "cmd.exe", "conhost.exe", "windowsterminal.exe",
    "powershell.exe", "pwsh.exe",
}

user32 = ctypes.WinDLL("user32", use_last_error=True)
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


def visible_window_pids():
    pids = set()

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return True
        if user32.GetWindowTextLengthW(hwnd) == 0:
            return True
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value:
            pids.add(pid.value)
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return pids


def snapshot():
    procs = {}
    attrs = ["pid", "name", "ppid", "memory_info", "create_time", "exe"]
    for p in psutil.process_iter(attrs):
        try:
            info = p.info
            mi = info["memory_info"]
            procs[info["pid"]] = {
                "pid": info["pid"],
                "name": info["name"] or "?",
                "ppid": info["ppid"] or 0,
                "mem": mi.rss if mi else 0,
                "ctime": info["create_time"] or 0.0,
                "exe": info["exe"] or "",
            }
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return procs


def is_orphan(d, procs):
    ppid = d["ppid"]
    if ppid <= 0:
        return False
    parent = procs.get(ppid)
    if parent is None:
        return True
    if parent["ctime"] and d["ctime"] and parent["ctime"] > d["ctime"]:
        return True
    return False


def is_system_path(exe):
    # 只信 Windows 目录；Program Files 下同样装着 Steam/Edge/驱动面板等用户程序，不能一刀切
    if not exe:
        return False
    win = (os.environ.get("SystemRoot") or r"C:\Windows").lower()
    return exe.lower().startswith(win + "\\")


def has_visible_ancestor(pid, procs, wins):
    """祖先链上有「真正在用的应用窗口」→ 它是活跃应用的子进程，不算残留。
    跳过 shell/系统进程（explorer、svchost 等），否则所有程序的祖先都能追到 explorer。"""
    seen = set()
    cur = procs.get(pid)
    while cur:
        ppid = cur["ppid"]
        if ppid <= 0 or ppid in seen:
            return False
        seen.add(ppid)
        parent = procs.get(ppid)
        if parent is None:
            return False
        if (parent["name"] or "").lower() in BLACKLIST:
            cur = parent
            continue
        if ppid in wins:
            return True
        cur = parent
    return False


def fmt_mb(nbytes):
    mb = nbytes / MB
    if mb >= 1024:
        return "%.2f GB" % (mb / 1024.0)
    return "%.0f MB" % mb


def clean(text, limit=None):
    text = (text or "").replace("|", "¦").replace("\r", " ").replace("\n", " ")
    return text[:limit] if limit else text


def load_selected():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return {int(k): v for k, v in json.load(f).items()}
    except Exception:
        return {}


def save_selected():
    try:
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump({str(k): v for k, v in selected.items()}, f)
    except Exception:
        pass


def load_net():
    try:
        with open(NET_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_net(st):
    try:
        with open(NET_PATH, "w", encoding="utf-8") as f:
            json.dump(st, f)
    except Exception:
        pass


def net_step(now):
    # 网卡计数器在重启/驱动重载后不清零，绝对值不可信，只做差分并按天记账
    st = load_net() or {}
    c = psutil.net_io_counters()
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    daily = st.get("daily")
    if not isinstance(daily, dict):
        daily = {}
        if st.get("day"):
            daily[st["day"]] = [st.get("day_rx", 0), st.get("day_tx", 0)]
        st = {"since": st.get("day") or day, "daily": daily,
              "last_rx": c.bytes_recv, "last_tx": c.bytes_sent, "last_ts": now}
        save_net(st)
        return st
    if "last_rx" not in st:
        st.update(last_rx=c.bytes_recv, last_tx=c.bytes_sent, last_ts=now)
        save_net(st)
        return st
    dt = now - st.get("last_ts", now)
    drx = c.bytes_recv - st["last_rx"]
    dtx = c.bytes_sent - st["last_tx"]
    if drx < 0 or dtx < 0 or dt < 0.5:
        drx = dtx = 0
    e = daily.setdefault(day, [0, 0])
    e[0] += drx
    e[1] += dtx
    st["last_rx"] = c.bytes_recv
    st["last_tx"] = c.bytes_sent
    st["last_ts"] = now
    if len(daily) > 200:
        for k in sorted(daily)[:-200]:
            daily.pop(k, None)
    save_net(st)
    return st


def fmt_bytes(n):
    if n >= GB:
        return "%.1f GB" % (n / GB)
    if n >= MB:
        return "%.0f MB" % (n / MB)
    return "%.0f KB" % (n / 1024.0)


def period_of(day_key, kind):
    if kind == "month":
        return day_key[:7]
    if kind == "week":
        try:
            d = datetime.date.fromisoformat(day_key)
        except ValueError:
            return ""
        return "%d-W%02d" % tuple(d.isocalendar()[:2])
    return day_key


def period_keys(kind):
    today = datetime.date.today()
    keys = []
    if kind == "month":
        y, m = today.year, today.month
        for _ in range(6):
            keys.append("%04d-%02d" % (y, m))
            m -= 1
            if m == 0:
                y, m = y - 1, 12
    elif kind == "week":
        monday = today - datetime.timedelta(days=today.isoweekday() - 1)
        for _ in range(8):
            keys.append("%d-W%02d" % tuple(monday.isocalendar()[:2]))
            monday -= datetime.timedelta(weeks=1)
    else:
        keys = [(today - datetime.timedelta(days=i)).isoformat() for i in range(7)]
    keys.reverse()
    return keys


def agg_daily(daily, kind):
    out = {}
    for k, v in (daily or {}).items():
        b = period_of(k, kind)
        if not b:
            continue
        e = out.setdefault(b, [0, 0])
        e[0] += v[0]
        e[1] += v[1]
    return out


def short_key(k):
    if "-W" in k:
        return "W" + k.split("-W", 1)[1]
    if len(k) == 7:
        return "%d月" % int(k[5:])
    return k[5:]


def bar(v, mx, w=10):
    if v <= 0 or mx <= 0:
        return ""
    return "█" * max(1, min(w, int(round(v / mx * w))))


def export_list(st, kind):
    daily = st.get("daily") or {}
    today = datetime.date.today()
    key = period_keys(kind)[-1]
    if kind == "month":
        d = datetime.date(int(key[:4]), int(key[5:]), 1)
        rows = []
        while d <= today:
            rows.append(d)
            d += datetime.timedelta(days=1)
    elif kind == "week":
        d = today - datetime.timedelta(days=today.isoweekday() - 1)
        rows = []
        while d <= today:
            rows.append(d)
            d += datetime.timedelta(days=1)
    else:
        rows = [(today - datetime.timedelta(days=i)) for i in range(6, -1, -1)]
    vals = []
    for d in rows:
        rx, tx = daily.get(d.isoformat(), [0, 0])
        vals.append((d, rx, tx))
    tot = [sum(v[1] for v in vals), sum(v[2] for v in vals)]
    mx = max([v[1] + v[2] for v in vals] or [0]) or 1
    title = {"month": "%s 流量清单" % key, "week": "%s 周流量清单" % key,
             "day": "近 7 天流量清单"}[kind]
    lines = ["# " + title, "",
             "- 合计：↓%s · ↑%s · 共 %s" % (
                 fmt_bytes(tot[0]), fmt_bytes(tot[1]), fmt_bytes(tot[0] + tot[1])),
             "- 口径：网卡计数器差分，自 %s 起记录" % st.get("since", "?"),
             "", "| 日期 | 下载 | 上传 | 合计 | |", "|---|---|---|---|---|"]
    for d, rx, tx in vals:
        s = rx + tx
        lines.append("| %s | %s | %s | %s | %s |" % (
            d.isoformat(), fmt_bytes(rx) if s else "—", fmt_bytes(tx) if s else "—",
            fmt_bytes(s) if s else "—", bar(s, mx)))
    out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "流量清单")
    os.makedirs(out_dir, exist_ok=True)
    name = "流量-近7天.md" if kind == "day" else "流量-%s.md" % key
    with open(os.path.join(out_dir, name), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return "流量清单/" + name


def net_conns():
    counts = {}
    try:
        for c in psutil.net_connections(kind="inet"):
            if c.pid and c.status in ("ESTABLISHED", "NONE"):
                counts[c.pid] = counts.get(c.pid, 0) + 1
    except Exception:
        pass
    return counts


selected = load_selected()

actions_q = queue.Queue()
wake = threading.Event()


def _reader():
    for line in sys.stdin:
        actions_q.put(line.strip())
        wake.set()


threading.Thread(target=_reader, daemon=True).start()

seen_win = {}
last_win = {}
last_result = []
last_result_at = 0.0


def handle(action):
    global last_result, last_result_at
    if not action:
        return
    if action.startswith("view:"):
        st = load_net() or {}
        st["view"] = "net" if action.split(":", 1)[1] == "net" else "mem"
        save_net(st)
    elif action == "range:next":
        st = load_net() or {}
        order = ("month", "week", "day")
        cur = st.get("range") or "month"
        st["range"] = order[(order.index(cur) + 1) % 3]
        save_net(st)
    elif action == "export":
        st = load_net() or {}
        try:
            last_result = ["已导出 " + export_list(st, st.get("range") or "month")]
        except Exception as e:
            last_result = ["导出失败 " + clean(str(e), 30)]
        last_result_at = time.time()
    elif action.startswith("toggle:"):
        try:
            pid = int(action.split(":", 1)[1])
        except ValueError:
            return
        if pid in selected:
            del selected[pid]
        else:
            try:
                selected[pid] = psutil.Process(pid).name()
            except Exception:
                return
        save_selected()
    elif action == "clear":
        selected.clear()
        save_selected()
    elif action == "selectall":
        now2 = time.time()
        procs = snapshot()
        wins = visible_window_pids()
        for d, _reasons, locked in collect(procs, wins, now2):
            if locked:
                continue
            if d["pid"] not in selected:
                selected[d["pid"]] = d["name"]
        save_selected()
    elif action == "purge":
        last_result = do_purge()
        last_result_at = time.time()


def do_purge():
    procs = snapshot()
    wins = visible_window_pids()
    locked = {d["pid"] for d, _reasons, l in collect(procs, wins, time.time()) if l}
    results = []
    for pid, name in list(selected.items()):
        label = "%s(%d)" % (clean(name, 18), pid)
        if pid in locked:
            results.append("保护 " + label + " 更新中")
            continue
        if (name or "").lower() in BLACKLIST:
            results.append("拒绝 " + label + " 系统进程")
            continue
        try:
            p = psutil.Process(pid)
            if p.name() != name:
                results.append("跳过 " + label + " pid已变")
                continue
            p.terminate()
            try:
                p.wait(timeout=2)
            except psutil.TimeoutExpired:
                p.kill()
            results.append("已结束 " + label)
        except psutil.NoSuchProcess:
            results.append(label + " 已退出")
        except psutil.AccessDenied:
            results.append("拒绝访问 " + label)
        except Exception as e:
            results.append("失败 " + label + " " + clean(str(e), 20))
    selected.clear()
    save_selected()
    return results[:6]


def update_locked(procs, d, now):
    ddir = os.path.dirname((d["exe"] or "")).lower()
    if not ddir:
        return False
    for p in procs.values():
        if not any(h in (p["name"] or "").lower() for h in UPDATE_NAME_HINTS):
            continue
        u = os.path.dirname((p["exe"] or "").lower())
        if u and (u == ddir or u.startswith(ddir + "\\")):
            return True
    for sub in UPDATE_SUBDIRS:
        root = os.path.join(ddir, sub)
        if not os.path.isdir(root):
            continue
        base = root.rstrip("\\").count("\\")
        for cur, dirs, files in os.walk(root):
            if cur.count("\\") - base >= 2:
                dirs[:] = []
            for f in files:
                if f.lower().endswith(TEMP_EXTS):
                    return True
                try:
                    if now - os.stat(os.path.join(cur, f)).st_mtime < UPDATE_WINDOW:
                        return True
                except OSError:
                    continue
    return False


def collect(procs, wins, now):
    cands = []
    for pid, d in procs.items():
        if pid in wins:
            continue
        low = (d["name"] or "").lower()
        if low in BLACKLIST or pid in (os.getpid(), os.getppid()):
            continue
        if d["mem"] < 20 * MB:
            continue
        if has_visible_ancestor(pid, procs, wins):
            continue
        # 父进程还活着（且不是 explorer 这类壳）说明它是某个运行中程序的部件，如 Steam 的 CEF 渲染进程
        parent = procs.get(d["ppid"])
        if parent is not None and (parent["name"] or "").lower() not in BLACKLIST:
            continue
        key = (pid, int(d["ctime"]))
        system = is_system_path(d["exe"])
        reasons = []
        if key in seen_win and now - last_win.get(key, seen_win[key]) >= GRACE:
            mins = int((now - last_win[key]) // 60)
            reasons.append(("关窗%d分" % mins if mins >= 1 else "刚关窗", 0))
        if not system and d["exe"] and is_orphan(d, procs):
            reasons.append(("孤儿", 1))
        if not system and d["exe"] and d["mem"] >= BIG_MB * MB:
            reasons.append(("大内存", 2))
        if reasons:
            reasons.sort(key=lambda r: r[1])
            cands.append((d, reasons, update_locked(procs, d, now)))
    cands.sort(key=lambda c: (c[1][0][1], -c[0]["mem"]))
    return cands


def render():
    global last_result, last_result_at
    now = time.time()
    vm = psutil.virtual_memory()
    procs = snapshot()
    wins = visible_window_pids()
    st = net_step(now)
    counts = net_conns()
    view = st.get("view") or "mem"

    for pid, d in procs.items():
        if pid in wins:
            key = (pid, int(d["ctime"]))
            seen_win.setdefault(key, now)
            last_win[key] = now
    alive = {(pid, int(d["ctime"])) for pid, d in procs.items()}
    for key in list(seen_win):
        if key not in alive:
            seen_win.pop(key, None)
            last_win.pop(key, None)

    out = ["~~~"]
    if view == "net":
        kind = st.get("range") or "month"
        buckets = agg_daily(st.get("daily"), kind)
        keys = period_keys(kind)
        vals = [buckets.get(k, [0, 0]) for k in keys]
        cur = vals[-1]
        label = {"month": "本月", "week": "本周", "day": "今日"}[kind]
        mx = max([v[0] + v[1] for v in vals] or [0]) or 1
        active = sum(1 for v in vals if v[0] + v[1] > 0)
        peak_k, peak_v = max(zip(keys, vals), key=lambda kv: kv[1][0] + kv[1][1])
        out.append("□ 内存　■ 流量 | action=view:mem color=blue")
        out.append("%s ↓%s ↑%s | color=blue" % (
            label, fmt_bytes(cur[0]), fmt_bytes(cur[1])))
        out.append("日均 %s · 峰值 %s %s | color=gray" % (
            fmt_bytes((cur[0] + cur[1]) / active) if active else "—",
            short_key(peak_k), fmt_bytes(peak_v[0] + peak_v[1])))
        out.append("---")
        out.append("周期：%s › | action=range:next color=blue" % {
            "month": "月", "week": "周", "day": "日"}[kind])
        out.append("---")
        for k, v in list(zip(keys, vals))[::-1]:
            s = v[0] + v[1]
            out.append("%s  %6s  %s | color=gray" % (
                short_key(k), fmt_bytes(s) if s else "—", bar(s, mx) or "—"))
        out.append("---")
        out.append("导出本期清单 | action=export color=blue")
        if last_result and now - last_result_at < 12:
            for line in last_result:
                out.append(clean(line, 60) + " | color=blue")
        sys.stdout.write("\n".join(out) + "\n")
        sys.stdout.flush()
        return

    used = vm.total - vm.available
    pct = used / vm.total * 100.0
    mem_color = "green" if pct < 70 else ("orange" if pct < 88 else "red")
    cands = collect(procs, wins, now)
    unlocked = [c for c in cands if not c[2]]
    locked = [c for c in cands if c[2]]

    for pid in list(selected):
        if pid not in procs:
            selected.pop(pid, None)
    locked_pids = {c[0]["pid"] for c in locked}
    if any(pid in locked_pids for pid in selected):
        for pid in list(selected):
            if pid in locked_pids:
                selected.pop(pid, None)
        save_selected()

    out.append("■ 内存　□ 流量 | action=view:net color=blue")
    out.append("可用 %.1f / %.1f GB · 占用 %.0f%% | color=%s" % (
        vm.available / GB, vm.total / GB, pct, mem_color))

    if unlocked:
        out.append("后台候选 %d 个 · 合计 %s | color=orange" % (
            len(unlocked), fmt_mb(sum(c[0]["mem"] for c in unlocked))))
        out.append("---")
        for d, reasons, _l in unlocked[:MAX_ROWS]:
            mark = "[x]" if d["pid"] in selected else "[ ]"
            label = ",".join(r[0] for r in reasons)
            primary = reasons[0][1]
            color = "orange" if primary == 0 else ("blue" if primary == 1 else "gray")
            nc = counts.get(d["pid"], 0)
            out.append("%s %s · %s · %s%s | action=toggle:%d color=%s" % (
                mark, clean(d["name"], 14), fmt_mb(d["mem"]), label,
                (" · %d连" % nc) if nc else "", d["pid"], color))
        if len(unlocked) > MAX_ROWS:
            out.append("… 另有 %d 个未显示 | color=gray" % (len(unlocked) - MAX_ROWS))
        if not all(d["pid"] in selected for d, _r, _l in unlocked):
            out.append("全选 %d 项 | action=selectall color=blue" % len(unlocked))
    if locked:
        if unlocked:
            out.append("---")
        out.append("更新中受保护 %d 个 · 暂不可清理 | color=gray" % len(locked))
        for d, _r, _l in locked[:4]:
            out.append("🔒 %s · %s · 更新中 | color=gray" % (
                clean(d["name"], 14), fmt_mb(d["mem"])))
    if not unlocked and not locked:
        out.append("没有发现关窗残留 | color=green")
        out.append("正在观察后台变化… | color=gray")

    if selected:
        sel_mb = sum(procs[p]["mem"] for p in selected if p in procs) / MB
        out.append("---")
        out.append("清理 %d 项 · %s | action=purge color=red icon=🧹" % (
            len(selected), "%.0f MB" % sel_mb))
        out.append("取消全部选择 | action=clear color=gray")

    if last_result and now - last_result_at < 12:
        out.append("---")
        for line in last_result:
            out.append(clean(line, 60) + " | color=blue")

    sys.stdout.write("\n".join(out) + "\n")
    sys.stdout.flush()


while True:
    wake.clear()
    while True:
        try:
            handle(actions_q.get_nowait())
        except queue.Empty:
            break
    render()
    wake.wait(REFRESH)