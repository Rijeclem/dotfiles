#!/usr/bin/env python3
"""agy-usage: local token-usage tracker for Antigravity (agy) models.

Reads (read-only) the per-conversation SQLite stores in
~/.gemini/antigravity-cli/conversations/*.db, decodes the per-generation
protobuf metadata, and reports tokens per model / day / conversation.

Stdlib only. Never writes to Antigravity data.

Usage:
  agy_usage.py                       # summary by model (all time)
  agy_usage.py --days 7 --by day     # last 7 days, grouped by day
  agy_usage.py --by conv --top 15    # heaviest conversations
  agy_usage.py --by model,day        # combined grouping
  agy_usage.py --csv out.csv         # dump raw per-call rows
  agy_usage.py --html report.html    # self-contained dashboard
  agy_usage.py --watch 30            # live refresh every 30s
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

APP_DIR = Path(os.environ.get("AGY_APP_DIR", Path.home() / ".gemini/antigravity-cli"))
CONV_DIR = APP_DIR / "conversations"
SUMMARY_DB = APP_DIR / "conversation_summaries.db"
PRICES_FILE = Path(__file__).with_name("prices.json")


# --------------------------------------------------------------------------- #
# Minimal protobuf wire-format decoder
# --------------------------------------------------------------------------- #
def _varint(buf: bytes, i: int):
    r = s = 0
    while True:
        b = buf[i]
        i += 1
        r |= (b & 0x7F) << s
        if b < 0x80:
            return r, i
        s += 7


def pb_fields(buf: bytes) -> dict[int, list]:
    """Decode one message level -> {field_no: [values]} (bytes for LEN fields)."""
    out: dict[int, list] = defaultdict(list)
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        fno, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(buf, i)
        elif wt == 1:
            v = int.from_bytes(buf[i:i + 8], "little"); i += 8
        elif wt == 2:
            ln, i = _varint(buf, i)
            v = buf[i:i + ln]; i += ln
        elif wt == 5:
            v = int.from_bytes(buf[i:i + 4], "little"); i += 4
        else:
            raise ValueError(f"wire type {wt}")
        out[fno].append(v)
    return out


def _first(d, k, default=None):
    v = d.get(k)
    return v[0] if v else default


def _sub(d, k):
    v = _first(d, k)
    if isinstance(v, (bytes, bytearray)):
        try:
            return pb_fields(v)
        except Exception:
            return {}
    return {}


def _str(d, k, default=""):
    v = _first(d, k)
    if isinstance(v, (bytes, bytearray)):
        return v.decode("utf-8", "replace")
    return default


def _dur(d, k):
    s = _sub(d, k)
    return (_first(s, 1, 0) or 0) + (_first(s, 2, 0) or 0) / 1e9 if s else None


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #
def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)


def load_titles() -> dict[str, dict]:
    meta = {}
    if not SUMMARY_DB.exists():
        return meta
    try:
        con = _ro(SUMMARY_DB)
        for cid, title, ws, parent, agent in con.execute(
            "select conversation_id,title,workspace_uris,parent_conversation_id,agent_name "
            "from conversation_summaries"):
            meta[cid] = {"title": title or "", "workspace": ws or "",
                         "parent": parent or "", "agent": agent or ""}
        con.close()
    except Exception as e:  # noqa: BLE001
        print(f"warn: summaries db: {e}", file=sys.stderr)
    return meta


def step_times(con) -> dict[int, float]:
    t = {}
    for idx, blob in con.execute("select idx, metadata from steps where metadata is not null"):
        try:
            ts = _sub(pb_fields(blob), 1)
            if ts:
                t[idx] = _first(ts, 1, 0) + _first(ts, 2, 0) / 1e9
        except Exception:
            pass
    return t


def parse_conv(path: Path, titles: dict) -> list[dict]:
    cid = path.stem
    rows = []
    try:
        con = _ro(path)
        times = step_times(con)
        sorted_idx = sorted(times)
        fallback_ts = path.stat().st_mtime
        for gidx, blob in con.execute("select idx, data from gen_metadata order by idx"):
            try:
                top = pb_fields(blob)
                g = _sub(top, 1)
                if not g:
                    continue
                u = _sub(g, 4)
                kv = {}
                for e in g.get(20, []):
                    ef = pb_fields(e)
                    kv[_str(ef, 1)] = _str(ef, 2)
                step = int(kv.get("last_step_index", "-1") or -1)
                ts = times.get(step)
                if ts is None and sorted_idx:
                    prev = [i for i in sorted_idx if i <= step]
                    ts = times[prev[-1]] if prev else times[sorted_idx[0]]
                ts = ts or fallback_ts
                # usage proto (reverse-engineered): 1=system-prompt tokens (const),
                # 2=uncached input, 3=output (incl. thinking), 5=cached input,
                # 9=thinking, 10=visible response. Context window = g.9.10.{1,4}
                inp = _first(u, 2, 0) or 0
                cread = _first(u, 5, 0) or 0
                out = _first(u, 3, 0) or 0
                ctx = _sub(_sub(g, 9), 10)
                think = _first(u, 9, 0) or 0
                resp = _first(u, 10, 0) or max(out - think, 0)
                m = titles.get(cid, {})
                rows.append({
                    "ts": ts,
                    "date": dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d"),
                    "conversation": cid,
                    "root": kv.get("root_cascade_id", cid),
                    "title": m.get("title", ""),
                    "model": _str(g, 21) or _str(g, 19) or "unknown",
                    "model_id": _str(g, 19),
                    "input": inp,
                    "cache_read": cread,
                    "context": _first(ctx, 1, 0) or 0,
                    "context_max": _first(ctx, 4, 0) or 0,
                    "output": out,
                    "thinking": think,
                    "response": resp,
                    "total": inp + cread + out,
                    "ttft_s": _dur(g, 11),
                    "latency_s": _dur(g, 12),
                })
            except Exception as e:  # noqa: BLE001
                print(f"warn: {cid}#{gidx}: {e}", file=sys.stderr)
        con.close()
    except Exception as e:  # noqa: BLE001
        print(f"warn: {path.name}: {e}", file=sys.stderr)
    return rows


def collect() -> list[dict]:
    titles = load_titles()
    rows = []
    for p in sorted(CONV_DIR.glob("*.db")):
        rows.extend(parse_conv(p, titles))
    # Fill subagent titles from root conversation
    for r in rows:
        if not r["title"] and r["root"] in titles:
            r["title"] = "↳ " + titles[r["root"]]["title"]
    rows.sort(key=lambda r: r["ts"])
    return rows


# --------------------------------------------------------------------------- #
# Pricing (optional, user-supplied USD per 1M tokens)
# --------------------------------------------------------------------------- #
def load_prices() -> dict:
    if PRICES_FILE.exists():
        try:
            return json.loads(PRICES_FILE.read_text())
        except Exception as e:  # noqa: BLE001
            print(f"warn: prices.json: {e}", file=sys.stderr)
    return {}


def cost(r: dict, prices: dict) -> float | None:
    p = None
    for key in (r["model"], r["model_id"]):
        if key in prices:
            p = prices[key]; break
    if p is None:
        for pat, val in prices.items():
            if pat.endswith("*") and r["model"].startswith(pat[:-1]):
                p = val; break
    if p is None:
        return None
    return (r["input"] * p.get("input", 0) + r["cache_read"] * p.get("cache_read", 0)
            + r["output"] * p.get("output", 0)) / 1e6


# --------------------------------------------------------------------------- #
# Aggregation / rendering
# --------------------------------------------------------------------------- #


def aggregate(rows, keys, prices):
    agg = defaultdict(lambda: defaultdict(float))
    lat = defaultdict(list)
    for r in rows:
        k = tuple(_key(r, x) for x in keys)
        a = agg[k]
        a["calls"] += 1
        for m in ("input", "cache_read", "output", "thinking", "total"):
            a[m] += r[m]
        c = cost(r, prices)
        if c is not None:
            a["cost"] += c
        if r["latency_s"]:
            lat[k].append(r["latency_s"])
    for k, v in lat.items():
        agg[k]["avg_latency"] = sum(v) / len(v)
    return agg


def _key(r, x):
    if x == "model":
        return r["model"]
    if x == "day":
        return r["date"]
    if x == "week":
        d = dt.date.fromisoformat(r["date"]); y, w, _ = d.isocalendar()
        return f"{y}-W{w:02d}"
    if x == "month":
        return r["date"][:7]
    if x == "conv":
        return f"{r['root'][:8]} {(r['title'] or '(untitled)')[:40]}"
    if x == "family":
        return r["model"].split(" (")[0]
    raise SystemExit(f"bad --by key: {x}")


def human(n: float) -> str:
    n = float(n)
    for unit in ("", "K", "M", "B"):
        if abs(n) < 1000:
            return f"{n:.0f}{unit}" if unit == "" else f"{n:.1f}{unit}"
        n /= 1000
    return f"{n:.1f}T"


def print_table(agg, keys, sort, top, show_cost):
    cols = ["calls", "input", "cache_read", "output", "thinking", "total"]
    if show_cost:
        cols.append("cost")
    cols.append("avg_latency")
    items = list(agg.items())
    if sort in ("day", "week", "month") or (keys and keys[0] in ("day", "week", "month") and sort == "auto"):
        items.sort(key=lambda kv: kv[0])
    else:
        sk = "total" if sort == "auto" else sort
        items.sort(key=lambda kv: -kv[1].get(sk, 0))
    if top:
        items = items[:top]
    grand = defaultdict(float)
    for _, v in agg.items():
        for c in cols:
            if c != "avg_latency":
                grand[c] += v.get(c, 0)

    def fmt(c, v):
        if c == "cost":
            return f"${v:,.2f}"
        if c == "avg_latency":
            return f"{v:.1f}s" if v else "-"
        if c == "calls":
            return f"{int(v):,}"
        return human(v)

    hdr = [k.upper() for k in keys] + [c.replace("_", " ") for c in cols]
    body = [[*map(str, k), *(fmt(c, v.get(c, 0)) for c in cols)] for k, v in items]
    body.append(["TOTAL"] + [""] * (len(keys) - 1) + [fmt(c, grand.get(c, 0)) for c in cols])
    w = [max(len(str(x[i])) for x in [hdr] + body) for i in range(len(hdr))]
    nk = len(keys)
    line = lambda row: "  ".join(  # noqa: E731
        (str(c).ljust(w[i]) if i < nk else str(c).rjust(w[i])) for i, c in enumerate(row))
    print(line(hdr)); print("-" * (sum(w) + 2 * len(w)))
    for r in body[:-1]:
        print(line(r))
    print("-" * (sum(w) + 2 * len(w))); print(line(body[-1]))


def write_csv(rows, path, prices):
    fields = list(rows[0].keys()) + ["cost_usd"] if rows else []
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({**r, "cost_usd": cost(r, prices)})
    print(f"wrote {len(rows)} rows -> {path}")


def write_html(rows, path, prices):
    by_model = aggregate(rows, ["model"], prices)
    by_day = aggregate(rows, ["day", "model"], prices)
    by_conv = aggregate(rows, ["conv"], prices)
    models = sorted(by_model, key=lambda k: -by_model[k]["total"])
    models = [m[0] for m in models]
    days = sorted({k[0] for k in by_day})
    palette = ["#4f8cff", "#ff7a59", "#2ec4b6", "#f7b801", "#9b5de5", "#f15bb5",
               "#00bbf9", "#90be6d", "#e63946", "#adb5bd"]
    color = {m: palette[i % len(palette)] for i, m in enumerate(models)}
    max_day = max((sum(by_day.get((d, m), {}).get("total", 0) for m in models) for d in days), default=1) or 1
    show_cost = any(v.get("cost") for v in by_model.values())
    gt = sum(v["total"] for v in by_model.values())
    go = sum(v["output"] for v in by_model.values())
    gc = sum(v["calls"] for v in by_model.values())
    gcost = sum(v.get("cost", 0) for v in by_model.values())

    bars = []
    for d in days:
        segs = []
        tot = 0
        for m in models:
            v = by_day.get((d, m), {}).get("total", 0)
            tot += v
            if v:
                segs.append(f'<div class="seg" style="height:{100 * v / max_day:.2f}%;background:{color[m]}" '
                            f'title="{html.escape(m)}: {human(v)}"></div>')
        bars.append(f'<div class="bar" title="{d}: {human(tot)}"><div class="stack">{"".join(reversed(segs))}</div>'
                    f'<div class="lbl">{d[5:]}</div></div>')

    def trow(name, v, swatch=None):
        sw = f'<span class="sw" style="background:{swatch}"></span>' if swatch else ""
        cells = [v["calls"], v["input"], v["cache_read"], v["output"], v["thinking"], v["total"]]
        tds = "".join(f"<td>{int(c):,}</td>" if i == 0 else f"<td>{human(c)}</td>" for i, c in enumerate(cells))
        if show_cost:
            tds += f"<td>${v.get('cost', 0):,.2f}</td>"
        tds += f"<td>{v.get('avg_latency', 0):.1f}s</td>"
        share = 100 * v["total"] / gt if gt else 0
        tds += f'<td><div class="pct"><div style="width:{share:.1f}%"></div></div>{share:.1f}%</td>'
        return f"<tr><td>{sw}{html.escape(name)}</td>{tds}</tr>"

    head = ("<tr><th>Name</th><th>Calls</th><th>Input</th><th>Cached input</th>"
            "<th>Output</th><th>Thinking</th><th>Total</th>" + ("<th>Cost</th>" if show_cost else "")
            + "<th>Avg latency</th><th>Share</th></tr>")
    model_rows = "".join(trow(m, by_model[(m,)], color[m]) for m in models)
    conv_rows = "".join(trow(k[0], v) for k, v in sorted(by_conv.items(), key=lambda kv: -kv[1]["total"])[:25])
    legend = "".join(f'<span><span class="sw" style="background:{color[m]}"></span>{html.escape(m)}</span>' for m in models)
    gen = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    span = f"{rows[0]['date']} → {rows[-1]['date']}" if rows else "no data"
    cost_card = f'<div class="card"><b>${gcost:,.2f}</b><span>est. cost</span></div>' if show_cost else ""

    doc = f"""<!doctype html><html><head><meta charset="utf-8"><title>Antigravity usage</title>
<style>
body{{font:14px system-ui,sans-serif;background:#0f1117;color:#e6e6e6;margin:24px}}
h1{{margin:0 0 4px}} .muted{{color:#888}} h2{{margin-top:32px}}
.cards{{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}}
.card{{background:#1a1d27;border-radius:10px;padding:14px 18px;min-width:140px}}
.card b{{display:block;font-size:22px}} .card span{{color:#999}}
.chart{{display:flex;align-items:flex-end;gap:4px;height:240px;background:#1a1d27;padding:12px;border-radius:10px;overflow-x:auto}}
.bar{{flex:1;min-width:18px;height:100%;display:flex;flex-direction:column}}
.stack{{flex:1;display:flex;flex-direction:column;justify-content:flex-end}}
.seg{{width:100%}} .lbl{{font-size:10px;color:#888;text-align:center;margin-top:4px;white-space:nowrap}}
.legend{{display:flex;gap:14px;flex-wrap:wrap;margin:8px 0}}
.sw{{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px}}
table{{border-collapse:collapse;width:100%;background:#1a1d27;border-radius:10px;overflow:hidden}}
th,td{{padding:7px 10px;text-align:right;border-bottom:1px solid #262a36}} th:first-child,td:first-child{{text-align:left}}
th{{background:#222634;color:#aaa;font-weight:600}}
.pct{{display:inline-block;width:60px;height:6px;background:#262a36;border-radius:3px;margin-right:6px;vertical-align:middle}}
.pct div{{height:100%;background:#4f8cff;border-radius:3px}}
</style></head><body>
<h1>Antigravity model usage</h1><div class="muted">{span} · generated {gen}</div>
<div class="cards">
<div class="card"><b>{gc:,}</b><span>model calls</span></div>
<div class="card"><b>{human(gt)}</b><span>total tokens</span></div>
<div class="card"><b>{human(go)}</b><span>output tokens</span></div>
<div class="card"><b>{len(models)}</b><span>models used</span></div>
<div class="card"><b>{len(by_conv)}</b><span>conversations</span></div>{cost_card}
</div>
<h2>Daily tokens by model</h2><div class="legend">{legend}</div>
<div class="chart">{''.join(bars)}</div>
<h2>By model</h2><table>{head}{model_rows}</table>
<h2>Top conversations</h2><table>{head}{conv_rows}</table>
<p class="muted">Total = uncached input + cached input + output. Thinking is included in output.</p>
</body></html>"""
    Path(path).write_text(doc)
    print(f"wrote dashboard -> {path}")


# --------------------------------------------------------------------------- #
# Quota (same data as /usage, fetched via `agy -p /usage`)
# --------------------------------------------------------------------------- #
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "agy-usage"
QUOTA_CACHE = CACHE_DIR / "quota.json"
QUOTA_LOCK = CACHE_DIR / "refresh.lock"
QUOTA_MAX_AGE = 300  # seconds between real `agy /usage` calls
WAYBAR_SIGNAL = 9


def refresh_quota() -> list[dict]:
    """Run `agy -p /usage`, parse it, cache it. Returns rows."""
    import subprocess
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(QUOTA_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        if time.time() - QUOTA_LOCK.stat().st_mtime < 90:
            return []
        QUOTA_LOCK.unlink(missing_ok=True)
        return refresh_quota()
    try:
        res = subprocess.run(["agy", "-p", "/usage", "--print-timeout", "40s"], cwd=str(CACHE_DIR),
                             capture_output=True, text=True, timeout=60)
        rows = []
        for line in res.stdout.splitlines():
            parts = [x.strip() for x in line.split("\t")]
            if len(parts) >= 4 and parts[2].endswith("%"):
                rows.append({"group": parts[0], "limit": parts[1],
                             "remaining": float(parts[2].rstrip("%")), "reset": parts[3]})
        if rows:
            tmp = QUOTA_CACHE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"fetched": time.time(), "rows": rows}))
            tmp.replace(QUOTA_CACHE)
        return rows
    finally:
        QUOTA_LOCK.unlink(missing_ok=True)


def read_quota():
    try:
        d = json.loads(QUOTA_CACHE.read_text())
        return d.get("rows", []), d.get("fetched", 0)
    except Exception:
        return [], 0


def _left(reset_iso: str) -> tuple[str, float]:
    try:
        t = dt.datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
        sec = (t - dt.datetime.now(dt.timezone.utc)).total_seconds()
    except Exception:
        return "?", 0
    if sec <= 0:
        return "now", 0
    d, rem = divmod(int(sec), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    return (f"{d}d {h}h" if d else f"{h}h {m:02d}m" if h else f"{m}m"), sec


def _short(group: str) -> str:
    g = group.lower()
    return "G" if "gemini" in g else "C" if "claude" in g else group[:1].upper()


def waybar_output(prices):
    """Print one JSON line for waybar: quota % remaining + time to reset."""
    import subprocess
    try:
        rows, fetched = read_quota()
        if time.time() - fetched > QUOTA_MAX_AGE:
            # refresh in background; it signals waybar when done
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "--refresh-quota", "--signal"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        if not rows:
            print(json.dumps({"text": "…", "tooltip": "Fetching Antigravity quota…", "class": "idle"}), flush=True)
            return
        groups: dict[str, dict] = {}
        for r in rows:
            kind = "five" if "five" in r["limit"].lower() or "hour" in r["limit"].lower() else "week"
            groups.setdefault(r["group"], {})[kind] = r
        weights = {"gemini": 0.80, "other": 0.20}

        lines, combo, wsum = ["<b>Antigravity quota</b>"], 0.0, 0.0
        for g, kinds in groups.items():
            cur = kinds.get("week") or next(iter(kinds.values()))  # longest time window limit
            key = "gemini" if "gemini" in g.lower() else "other"
            wt = weights[key]
            combo += cur["remaining"] * wt
            wsum += wt
            lines.append(f"\n<b>{html.escape(g)}</b> · {int(wt * 100)}% weight")
            for k in ("five", "week"):
                if k in kinds:
                    r = kinds[k]
                    lft, _ = _left(r["reset"])
                    try:
                        loc = dt.datetime.fromisoformat(r["reset"].replace("Z", "+00:00")).astimezone()
                        at = loc.strftime("%a %H:%M")
                    except Exception:
                        at = r["reset"]
                    bar = "█" * round(r["remaining"] / 10) + "░" * (10 - round(r["remaining"] / 10))
                    lines.append(f"  {html.escape(r['limit']).replace(' Remaining', '')}: "
                                 f"<tt>{bar}</tt> {r['remaining']:.0f}%  · resets in {lft} ({at})")
        pct = int(round(combo / wsum)) if wsum else 0
        age = int(time.time() - fetched)
        lines.insert(1, f"Combined: <b>{pct}%</b> left (weekly · 80% Gemini · 20% Claude/GPT)")
        lines.append(f"\n<i>updated {age // 60}m {age % 60}s ago · right-click: refresh</i>")
        out = {"text": str(pct), "tooltip": "\n".join(lines),
               "class": "empty" if pct <= 0 else "ok", "percentage": pct}
    except Exception as e:  # noqa: BLE001
        out = {"text": "agy ?", "tooltip": f"agy-usage error: {html.escape(str(e))}", "class": "critical"}
    print(json.dumps(out), flush=True)


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="Antigravity model usage tracker")
    ap.add_argument("--by", default="model",
                    help="comma list of: model,family,day,week,month,conv (default: model)")
    ap.add_argument("--days", type=int, help="only last N days")
    ap.add_argument("--since", help="YYYY-MM-DD")
    ap.add_argument("--until", help="YYYY-MM-DD (inclusive)")
    ap.add_argument("--model", help="substring filter on model name")
    ap.add_argument("--sort", default="auto", help="metric to sort by (default total)")
    ap.add_argument("--top", type=int, default=0)
    ap.add_argument("--csv", help="write raw per-call rows to CSV")
    ap.add_argument("--json", action="store_true", help="print aggregated JSON")
    ap.add_argument("--html", help="write HTML dashboard")
    ap.add_argument("--watch", type=int, metavar="SEC", help="refresh table every SEC seconds")
    ap.add_argument("--waybar", action="store_true", help="print waybar JSON (quota %% + time left)")
    ap.add_argument("--refresh-quota", action="store_true", help="fetch quota via `agy -p /usage`")
    ap.add_argument("--signal", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--quota", action="store_true", help="print quota table")
    a = ap.parse_args()

    prices = load_prices()
    if a.waybar:
        waybar_output(prices); return
    if a.refresh_quota or a.quota:
        rows = refresh_quota() if a.refresh_quota or not read_quota()[0] else read_quota()[0]
        if a.signal:
            import subprocess
            subprocess.run(["pkill", f"-RTMIN+{WAYBAR_SIGNAL}", "-x", "waybar"], check=False)
        if a.quota or not a.signal:
            for r in rows or read_quota()[0]:
                print(f"{r['group']:<24} {r['limit']:<28} {r['remaining']:>5.0f}%  resets in {_left(r['reset'])[0]}")
        return

    if not CONV_DIR.exists():
        sys.exit(f"no conversations dir at {CONV_DIR}")

    keys = [k.strip() for k in a.by.split(",") if k.strip()]

    def run():
        rows = collect()
        if a.days:
            cut = (dt.date.today() - dt.timedelta(days=a.days - 1)).isoformat()
            rows = [r for r in rows if r["date"] >= cut]
        if a.since:
            rows = [r for r in rows if r["date"] >= a.since]
        if a.until:
            rows = [r for r in rows if r["date"] <= a.until]
        if a.model:
            rows = [r for r in rows if a.model.lower() in r["model"].lower()]
        return rows

    if a.watch:
        try:
            while True:
                rows = run()
                print("\033[2J\033[H", end="")
                print(f"Antigravity usage · {dt.datetime.now():%H:%M:%S} · refresh {a.watch}s (Ctrl-C to quit)\n")
                print_table(aggregate(rows, keys, prices), keys, a.sort, a.top, bool(prices))
                time.sleep(a.watch)
        except KeyboardInterrupt:
            return

    rows = run()
    if not rows:
        print("no usage records found"); return
    if a.csv:
        write_csv(rows, a.csv, prices)
    if a.html:
        write_html(rows, a.html, prices)
    agg = aggregate(rows, keys, prices)
    if a.json:
        print(json.dumps([{**dict(zip(keys, k)), **v} for k, v in agg.items()], indent=2))
    elif not (a.csv or a.html):
        print_table(agg, keys, a.sort, a.top, bool(prices))


if __name__ == "__main__":
    main()
