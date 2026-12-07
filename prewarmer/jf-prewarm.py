#!/usr/bin/env python3
"""
Jellyfin VPS Movie Cache Pre-Warmer (Docker / Environment-Driven).
- Resolves INCLUDE_LIBRARIES names dynamically via /Library/VirtualFolders.
- Probes exact target-minute byte offset via ffprobe over an ephemeral loopback forwarder
  (zero credentials in ps args).
- Caches probe offsets in SQLite (/var/lib/jellyfin-cache/prewarm.db) keyed by (item_id, ms_id, etag).
- Skips slices already present on disk in CACHE_HDD_DIR (unclamped NGINX slice keys).
- Fetches missing slices through CACHE_PROXY_URL (http://nginx:80) with rate limiting,
  capacity/time/budget guardrails, and live-playback yield.
"""
import argparse
import datetime
import fcntl
import hashlib
import http.client
import http.server
import json
import math
import os
import re
import shutil
import signal
import socketserver
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse

STATE_DIR = os.environ.get("PREWARM_STATE_DIR", "/var/lib/jellyfin-cache")
DB_PATH = os.path.join(STATE_DIR, "prewarm.db")
LOCK_PATH = os.path.join(STATE_DIR, "prewarm.lock")

ORIGIN_URL = os.environ.get("JELLYFIN_ORIGIN_URL", "http://host.docker.internal:8096").rstrip("/")
CACHE_PROXY_URL = os.environ.get("CACHE_PROXY_URL", "http://nginx:80").rstrip("/")
CACHE_DIR = os.environ.get("CACHE_HDD_DIR", "/cache/hdd/jellyfin-media")
HDD_MOUNT = os.environ.get("CACHE_HDD_MOUNT", "/cache/hdd")

SAFE_VER_RE = re.compile(r"[^0-9A-Za-z._-]")
STOP_REQUESTED = False


def handle_signal(signum, frame):
    global STOP_REQUESTED
    STOP_REQUESTED = True
    log(f"[SIGNAL] Received signal {signum}; stopping gracefully after current operation.")


def log(msg: str):
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{ts} {msg}", flush=True)


def norm_uuid(val: str) -> str:
    return (val or "").replace("-", "").strip().lower()


def sanitize_ver(raw_ver: str) -> str:
    return SAFE_VER_RE.sub("", str(raw_ver or ""))[:64] or "0"


def parse_size_bytes(val: str, default: int = 2 * 1024 * 1024) -> int:
    if not val:
        return default
    s = val.strip().lower()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([kmgt]?)(i?b)?$", s)
    if not m:
        return default
    num = float(m.group(1))
    unit = m.group(2)
    mult = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}[unit]
    return int(num * mult)


def env_float(name: str, default: float) -> float:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    return float(val)


def load_api_key() -> str:
    key = os.environ.get("JELLYFIN_API_KEY", "").strip()
    if not key or key == "CHANGE_ME_JELLYFIN_API_KEY":
        raise RuntimeError("JELLYFIN_API_KEY is not set or still placeholder in environment.")
    return key


def open_conn(base_url: str, timeout: float = 20.0):
    parsed = urllib.parse.urlparse(base_url)
    host = parsed.hostname
    if parsed.scheme == "https":
        port = parsed.port or 443
        ctx = ssl._create_unverified_context()
        return http.client.HTTPSConnection(host, port, context=ctx, timeout=timeout), parsed.path.rstrip("/")
    port = parsed.port or 80
    return http.client.HTTPConnection(host, port, timeout=timeout), parsed.path.rstrip("/")


# ---------------------------------------------------------------------------
# Ephemeral Loopback Forwarder for ffprobe (zero credentials in CLI / ps)
# ---------------------------------------------------------------------------
class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_probe_proxy(origin_url: str, auth_hdr: dict):
    class AuthInjectHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _forward(self, method: str):
            fwd_hdrs = dict(auth_hdr)
            for h in ("Range", "If-Range", "User-Agent"):
                v = self.headers.get(h)
                if v:
                    fwd_hdrs[h] = v
            conn, prefix = open_conn(origin_url, timeout=25.0)
            try:
                conn.request(method, prefix + self.path, headers=fwd_hdrs)
                resp = conn.getresponse()
                self.send_response(resp.status)
                for k, v in resp.getheaders():
                    if k.lower() in ("transfer-encoding", "connection"):
                        continue
                    self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                if method != "HEAD":
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            break
                resp.close()
            finally:
                conn.close()

        def do_GET(self):
            self._forward("GET")

        def do_HEAD(self):
            self._forward("HEAD")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), AuthInjectHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


# ---------------------------------------------------------------------------
# SQLite State Management
# ---------------------------------------------------------------------------
def init_db() -> sqlite3.Connection:
    os.makedirs(STATE_DIR, mode=0o750, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS probe_cache (
            item_id TEXT NOT NULL,
            ms_id TEXT NOT NULL,
            etag TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            duration_sec REAL NOT NULL,
            pos_20m INTEGER NOT NULL,
            probe_method TEXT NOT NULL,
            probed_at TEXT NOT NULL,
            PRIMARY KEY (item_id, ms_id, etag)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS run_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            mode TEXT NOT NULL,
            movies_checked INTEGER NOT NULL,
            slices_skipped_disk INTEGER NOT NULL,
            slices_fetched INTEGER NOT NULL,
            bytes_fetched INTEGER NOT NULL,
            paused_for_playback_sec REAL NOT NULL,
            stopped_reason TEXT NOT NULL,
            errors INTEGER NOT NULL
        )
    """)
    conn.commit()
    return conn


def get_cached_probe(db: sqlite3.Connection, item_id: str, ms_id: str, etag: str):
    cur = db.execute(
        "SELECT file_size, duration_sec, pos_20m, probe_method FROM probe_cache WHERE item_id=? AND ms_id=? AND etag=?",
        (item_id, ms_id, etag),
    )
    return cur.fetchone()


def save_probe(db: sqlite3.Connection, item_id: str, ms_id: str, etag: str,
               file_size: int, duration_sec: float, pos_20m: int, probe_method: str):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    db.execute(
        """
        INSERT OR REPLACE INTO probe_cache
        (item_id, ms_id, etag, file_size, duration_sec, pos_20m, probe_method, probed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (item_id, ms_id, etag, file_size, duration_sec, pos_20m, probe_method, now),
    )
    db.commit()


def record_run(db: sqlite3.Connection, mode: str, movies_checked: int, slices_skipped_disk: int,
               slices_fetched: int, bytes_fetched: int, paused_sec: float, stopped_reason: str, errors: int):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    db.execute(
        """
        INSERT INTO run_history
        (timestamp, mode, movies_checked, slices_skipped_disk, slices_fetched, bytes_fetched,
         paused_for_playback_sec, stopped_reason, errors)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (now, mode, movies_checked, slices_skipped_disk, slices_fetched, bytes_fetched,
         round(paused_sec, 1), stopped_reason, errors),
    )
    db.commit()


# ---------------------------------------------------------------------------
# Jellyfin API & Cache Helpers
# ---------------------------------------------------------------------------
def jf_get_json(path: str, auth_hdr: dict, timeout: float = 20.0):
    conn, prefix = open_conn(ORIGIN_URL, timeout=timeout)
    try:
        conn.request("GET", prefix + path, headers=auth_hdr)
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise RuntimeError(f"Jellyfin GET {path} -> HTTP {resp.status}")
        return json.loads(body)
    finally:
        conn.close()


def has_active_playback(auth_hdr: dict) -> bool:
    try:
        sessions = jf_get_json("/Sessions", auth_hdr, timeout=10.0)
        for s in sessions:
            if s.get("NowPlayingItem"):
                ps = s.get("PlayState") or {}
                if ps.get("IsPaused") is not True:
                    return True
    except Exception as e:
        log(f"[WARN] /Sessions check failed ({e}); assuming no active playback.")
    return False


def resolve_included_libraries(auth_hdr: dict, wanted_names: list):
    vfolders = jf_get_json("/Library/VirtualFolders", auth_hdr)
    wanted_lower = {w.strip().lower() for w in wanted_names if w.strip()}
    matched = []
    available = []
    for vf in vfolders:
        name = vf.get("Name", "")
        lid = vf.get("ItemId", "")
        ctype = vf.get("CollectionType", "")
        available.append(f"{name} ({ctype or 'unknown'})")
        if name.strip().lower() in wanted_lower and lid:
            matched.append((name, lid))
    if not matched:
        raise RuntimeError(
            f"None of INCLUDE_LIBRARIES={wanted_names} matched Jellyfin libraries. "
            f"Available libraries: {', '.join(available) or 'none'}"
        )
    return matched


def discover_movies(auth_hdr: dict, libraries: list):
    movies_by_id = {}
    for lib_name, lib_id in libraries:
        start = 0
        limit = 100
        while True:
            data = jf_get_json(
                f"/Items?ParentId={lib_id}&Recursive=true&IncludeItemTypes=Movie"
                f"&Fields=MediaSources,Etag,RunTimeTicks&StartIndex={start}&Limit={limit}",
                auth_hdr,
            )
            items = data.get("Items") or []
            for it in items:
                iid = norm_uuid(it.get("Id", ""))
                if iid and iid not in movies_by_id:
                    it["_lib_name"] = lib_name
                    movies_by_id[iid] = it
            start += len(items)
            if not items or start >= data.get("TotalRecordCount", 0):
                break
    return list(movies_by_id.values())


def probe_target_offset(db: sqlite3.Connection, proxy_port: int,
                        item_id: str, ms_id: str, cache_ver: str,
                        file_size: int, duration_sec: float, bitrate: int,
                        target_seconds: float):
    if duration_sec > 0 and duration_sec <= target_seconds:
        save_probe(db, item_id, ms_id, cache_ver, file_size, duration_sec, file_size, "full_short")
        return file_size, "full_short"

    cached = get_cached_probe(db, item_id, ms_id, cache_ver)
    if cached and cached[0] == file_size:
        return int(cached[2]), f"cached:{cached[3]}"

    probe_url = f"http://127.0.0.1:{proxy_port}/Videos/{item_id}/stream?static=true"
    cmd = [
        "ffprobe",
        "-v", "error",
        "-read_intervals", f"{int(target_seconds)}%+#5",
        "-show_entries", "packet=pts_time,pos,codec_type",
        "-of", "json",
        probe_url,
    ]
    pos_val = None
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if res.returncode == 0:
            pdata = json.loads(res.stdout or "{}")
            pkts = pdata.get("packets") or []
            vid_pkts = [p for p in pkts if p.get("codec_type") == "video" and p.get("pos") not in (None, "N/A")]
            any_pkts = [p for p in pkts if p.get("pos") not in (None, "N/A")]
            chosen = vid_pkts[0] if vid_pkts else (any_pkts[0] if any_pkts else None)
            if chosen:
                pos_val = int(chosen["pos"])
    except subprocess.TimeoutExpired:
        log(f"[WARN] ffprobe timed out (>30s) for item {item_id}; using VBR fallback.")
    except Exception as e:
        log(f"[WARN] ffprobe error for item {item_id}: {e}; using VBR fallback.")

    if pos_val is not None and 0 < pos_val <= file_size:
        save_probe(db, item_id, ms_id, cache_ver, file_size, duration_sec, pos_val, "ffprobe")
        return pos_val, "ffprobe"

    if bitrate > 0:
        fb = min(file_size, int((bitrate / 8.0) * target_seconds * 1.35))
    elif duration_sec > 0:
        fb = min(file_size, int(file_size * (target_seconds / duration_sec) * 1.35))
    else:
        fb = file_size
    save_probe(db, item_id, ms_id, cache_ver, file_size, duration_sec, fb, "fallback_vbr")
    return fb, "fallback_vbr"


def compute_target_slices(file_size: int, pos_target: int, slice_size: int):
    if file_size <= 0:
        return []
    last_slice = (file_size - 1) // slice_size
    end_target_slice = min(last_slice, math.ceil(pos_target / slice_size) + 1)
    slices = set(range(0, end_target_slice + 1))
    slices.add(max(0, last_slice - 1))
    slices.add(last_slice)
    return sorted(slices)


def slice_exists_on_disk(item_id: str, ms_id: str, cache_ver: str, sidx: int, slice_size: int) -> bool:
    s_start = sidx * slice_size
    s_end_unclamped = s_start + slice_size - 1
    key = f"dp|{item_id}|{ms_id}|{cache_ver}|bytes={s_start}-{s_end_unclamped}"
    md5 = hashlib.md5(key.encode("utf-8")).hexdigest()
    path = os.path.join(CACHE_DIR, md5[-1], md5[-3:-1], md5)
    try:
        return os.path.exists(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def free_gib() -> float:
    return shutil.disk_usage(HDD_MOUNT).free / (1024**3)


def fetch_slice_proxy(item_id: str, ms_id: str, sidx: int, file_size: int, slice_size: int,
                      auth_hdr: dict, rate_bps: float):
    s_start = sidx * slice_size
    s_end = min(s_start + slice_size - 1, file_size - 1)
    path = f"/Videos/{item_id}/stream?static=true&mediaSourceId={ms_id}"
    hdrs = {
        "Range": f"bytes={s_start}-{s_end}",
        **auth_hdr,
    }
    t0 = time.monotonic()
    conn, prefix = open_conn(CACHE_PROXY_URL, timeout=45.0)
    try:
        conn.request("GET", prefix + path, headers=hdrs)
        resp = conn.getresponse()
        st = resp.status
        xc = resp.getheader("X-Cache-Status") or "None"
        nbytes = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            nbytes += len(chunk)
            if rate_bps > 0:
                expected = nbytes / rate_bps
                elapsed = time.monotonic() - t0
                if expected > elapsed:
                    time.sleep(expected - elapsed)
        resp.close()
        return st, xc, nbytes
    finally:
        conn.close()


def main():
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    slice_size = parse_size_bytes(os.environ.get("SLICE_SIZE", "2m"))
    default_libs = os.environ.get("INCLUDE_LIBRARIES", "Movies,4K Movies")

    p = argparse.ArgumentParser(description="Jellyfin VPS Movie Cache Pre-Warmer")
    p.add_argument("--dry-run", action="store_true", help="Discover, probe, and check disk coverage without fetching slices")
    p.add_argument("--only-items", default=None, help="Comma-separated Jellyfin item IDs to restrict run")
    p.add_argument("--libraries", default=default_libs, help="Comma-separated Jellyfin library names")
    p.add_argument("--prewarm-minutes", type=float, default=env_float("PREWARM_MINUTES", 20.0), help="Minutes from movie start to warm (default 20)")
    p.add_argument("--rate-mbps", type=float, default=env_float("RATE_MBPS", 16.0), help="Max fetch rate in Mbps (default 16.0)")
    p.add_argument("--max-gib", type=float, default=env_float("MAX_GIB", 25.0), help="Max GiB fetched per run (default 25.0)")
    p.add_argument("--max-minutes", type=float, default=env_float("MAX_MINUTES", 210.0), help="Max runtime in minutes (default 210)")
    p.add_argument("--min-free-gib", type=float, default=env_float("MIN_FREE_GIB", 80.0), help="Stop if cache free GiB drops below this (default 80.0)")
    p.add_argument("--no-yield", action="store_true", help="Disable live-playback yield (testing only)")
    args = p.parse_args()

    os.makedirs(STATE_DIR, mode=0o750, exist_ok=True)
    lock_fd = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("[LOCK] Another jf-prewarm.py instance is already running; exiting cleanly.")
        return 0

    api_key = load_api_key()
    auth_hdr = {"Authorization": f'MediaBrowser Token="{api_key}"'}
    db = init_db()
    srv, proxy_port = make_probe_proxy(ORIGIN_URL, auth_hdr)

    run_start = time.monotonic()
    target_seconds = args.prewarm_minutes * 60.0
    max_bytes = int(args.max_gib * (1024**3))
    max_sec = args.max_minutes * 60.0
    rate_bps = (args.rate_mbps * 1_000_000.0) / 8.0

    mode = "dry-run" if args.dry_run else "live"
    movies_checked = 0
    slices_skipped_disk = 0
    slices_fetched = 0
    bytes_fetched = 0
    paused_sec = 0.0
    errors = 0
    stopped_reason = "completed"

    only_set = None
    if args.only_items:
        only_set = {norm_uuid(x) for x in args.only_items.split(",") if x.strip()}

    wanted_libs = [x.strip() for x in args.libraries.split(",") if x.strip()]
    log(
        f"[START] mode={mode} target_min={args.prewarm_minutes:g} rate={args.rate_mbps}Mbps "
        f"max_gib={args.max_gib} max_min={args.max_minutes} min_free_gib={args.min_free_gib} yield={not args.no_yield}"
    )

    try:
        libraries = resolve_included_libraries(auth_hdr, wanted_libs)
        log(f"[LIBRARIES] Resolved: {', '.join(n for n, _ in libraries)}")
        movies = discover_movies(auth_hdr, libraries)

        parsed = []
        for it in movies:
            iid = norm_uuid(it.get("Id", ""))
            if only_set and iid not in only_set:
                continue
            srcs = it.get("MediaSources") or []
            if not srcs:
                continue
            ms = srcs[0]
            ms_id = norm_uuid(ms.get("Id") or iid)
            raw_ver = ms.get("ETag") or it.get("Etag") or str(ms.get("Size", "0"))
            cache_ver = sanitize_ver(raw_ver)
            size = int(ms.get("Size") or 0)
            ticks = ms.get("RunTimeTicks") or it.get("RunTimeTicks") or 0
            dur_s = ticks / 1e7 if ticks else 0.0
            bitrate = int(ms.get("Bitrate") or 0)
            parsed.append({
                "name": it.get("Name", iid),
                "item_id": iid,
                "ms_id": ms_id,
                "cache_ver": cache_ver,
                "size": size,
                "dur_s": dur_s,
                "bitrate": bitrate,
                "container": (ms.get("Container") or "?").lower(),
            })

        parsed.sort(key=lambda x: x["size"])
        log(f"[DISCOVER] {len(parsed)} eligible movie(s) queued (sorted smallest-first).")

        last_session_check = 0.0
        for m in parsed:
            if STOP_REQUESTED:
                stopped_reason = "signal"
                break
            if (time.monotonic() - run_start) >= max_sec:
                stopped_reason = "max_minutes"
                break

            movies_checked += 1
            pos_target, method = probe_target_offset(
                db, proxy_port, m["item_id"], m["ms_id"], m["cache_ver"],
                m["size"], m["dur_s"], m["bitrate"], target_seconds
            )
            target_slices = compute_target_slices(m["size"], pos_target, slice_size)
            missing = []
            m_skipped = 0
            for sidx in target_slices:
                if slice_exists_on_disk(m["item_id"], m["ms_id"], m["cache_ver"], sidx, slice_size):
                    m_skipped += 1
                else:
                    missing.append(sidx)
            slices_skipped_disk += m_skipped

            est_missing_mib = (len(missing) * slice_size) / (1024**2)
            log(
                f"[MOVIE] {m['name']} ({m['container']}, {m['size']/1024**3:.2f} GiB) | "
                f"pos={pos_target/1024**2:.1f} MiB ({method}) | "
                f"target={len(target_slices)} slices | on_disk={m_skipped} | missing={len(missing)} (~{est_missing_mib:.1f} MiB)"
            )

            if args.dry_run or not missing:
                continue

            m_fetched = 0
            m_bytes = 0
            for sidx in missing:
                if STOP_REQUESTED:
                    stopped_reason = "signal"
                    break
                now_mono = time.monotonic()
                if (now_mono - run_start) >= max_sec:
                    stopped_reason = "max_minutes"
                    break
                if bytes_fetched >= max_bytes:
                    stopped_reason = "max_gib"
                    break
                fg = free_gib()
                if fg < args.min_free_gib:
                    log(f"[GUARD] Free space on {HDD_MOUNT} is {fg:.1f} GiB < {args.min_free_gib:.1f} GiB; stopping.")
                    stopped_reason = "min_free_gib"
                    break

                if not args.no_yield and (now_mono - last_session_check) >= 15.0:
                    last_session_check = now_mono
                    if has_active_playback(auth_hdr):
                        log("[YIELD] Active playback detected on Jellyfin; pausing pre-warm.")
                        pause_t0 = time.monotonic()
                        while not STOP_REQUESTED and (time.monotonic() - run_start) < max_sec:
                            time.sleep(30.0)
                            if not has_active_playback(auth_hdr):
                                log("[YIELD] Playback ended/paused; resuming pre-warm.")
                                break
                        paused_sec += (time.monotonic() - pause_t0)
                        last_session_check = time.monotonic()
                        if STOP_REQUESTED:
                            stopped_reason = "signal"
                            break
                        if (time.monotonic() - run_start) >= max_sec:
                            stopped_reason = "max_minutes"
                            break

                try:
                    st, xc, nbytes = fetch_slice_proxy(
                        m["item_id"], m["ms_id"], sidx, m["size"], slice_size, auth_hdr, rate_bps
                    )
                    if st in (200, 206):
                        m_fetched += 1
                        m_bytes += nbytes
                        slices_fetched += 1
                        bytes_fetched += nbytes
                    else:
                        errors += 1
                        log(f"[ERROR] {m['name']} slice {sidx} -> HTTP {st} (X-Cache={xc})")
                        if errors >= 10:
                            stopped_reason = "too_many_errors"
                            break
                except Exception as e:
                    errors += 1
                    log(f"[ERROR] {m['name']} slice {sidx} exception: {e}")
                    if errors >= 10:
                        stopped_reason = "too_many_errors"
                        break

            log(f"[DONE-MOVIE] {m['name']}: fetched={m_fetched} slices ({m_bytes/1024**2:.1f} MiB), skipped_disk={m_skipped}")
            if stopped_reason != "completed":
                break

    except Exception as e:
        errors += 1
        stopped_reason = "error"
        log(f"[FATAL] {e}")
    finally:
        srv.shutdown()
        record_run(
            db, mode, movies_checked, slices_skipped_disk, slices_fetched,
            bytes_fetched, paused_sec, stopped_reason, errors
        )
        db.close()
        elapsed = time.monotonic() - run_start
        log(
            f"[SUMMARY] mode={mode} reason={stopped_reason} elapsed={elapsed:.1f}s "
            f"movies={movies_checked} skipped_disk={slices_skipped_disk} "
            f"fetched_slices={slices_fetched} fetched_mib={bytes_fetched/1024**2:.2f} "
            f"paused_sec={paused_sec:.1f} errors={errors} free_gib={free_gib():.1f}"
        )
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
