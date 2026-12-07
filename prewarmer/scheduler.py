#!/usr/bin/env python3
"""
Non-persistent daily UTC scheduler for jf-prewarm.py inside Docker.
- Reads PREWARM_SCHEDULE_UTC (HH:MM, 24-hour UTC, default 08:00).
- Always schedules the next strictly future occurrence (never fires late on container start).
- Handles SIGTERM/SIGINT gracefully.
"""
import datetime
import os
import signal
import subprocess
import sys
import time

STOP = False


def _on_signal(signum, frame):
    global STOP
    STOP = True
    log(f"[SCHEDULER] Received signal {signum}; shutting down.")


def log(msg: str):
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{ts} {msg}", flush=True)


def parse_schedule(val: str):
    parts = val.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid PREWARM_SCHEDULE_UTC={val!r}; expected HH:MM")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid PREWARM_SCHEDULE_UTC={val!r}; hour 0-23, minute 0-59")
    return hour, minute


def next_run_utc(hour: int, minute: int, now: datetime.datetime) -> datetime.datetime:
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += datetime.timedelta(days=1)
    return candidate


def main():
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    sched = os.environ.get("PREWARM_SCHEDULE_UTC", "08:00")
    hour, minute = parse_schedule(sched)
    log(f"[SCHEDULER] Armed for daily {hour:02d}:{minute:02d}:00 UTC (non-persistent).")

    while not STOP:
        now = datetime.datetime.now(datetime.timezone.utc)
        target = next_run_utc(hour, minute, now)
        wait_sec = (target - now).total_seconds()
        log(f"[SCHEDULER] Next prewarm at {target.strftime('%Y-%m-%d %H:%M:%S UTC')} (in {wait_sec/3600:.2f}h).")

        while not STOP:
            remaining = (target - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
            if remaining <= 0:
                break
            time.sleep(min(15.0, remaining))

        if STOP:
            break

        log("[SCHEDULER] Launching jf-prewarm.py...")
        try:
            proc = subprocess.Popen(["python3", "/usr/local/bin/jf-prewarm.py"])
            while proc.poll() is None:
                if STOP:
                    proc.terminate()
                    try:
                        proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    break
                time.sleep(2.0)
            log(f"[SCHEDULER] jf-prewarm.py exited with code {proc.returncode}.")
        except Exception as e:
            log(f"[SCHEDULER] Error running jf-prewarm.py: {e}")

        # Brief sleep to ensure next_run_utc advances to tomorrow
        time.sleep(2.0)

    return 0


if __name__ == "__main__":
    sys.exit(main())
