#!/usr/bin/env python3
"""Generate live, mixed load against ALL of AKOA's demo services at once. No dataset, no CSV.

Each service gets its own load shape (steady, ramp, spike, ...) so the UI shows different
statuses at the same time. Standard library only (plus `kubectl` on PATH for auto-discovery).

  python loadgen.py                                  # discover services, run the default mix for 10 min
  python loadgen.py --duration 1800 --peak 60        # longer / heavier
  python loadgen.py --profile order=spike --profile cdn=idle     # override a service's shape
  python loadgen.py --all-profile pressure           # every service under sustained high load
  python loadgen.py --only frontend,backend,order    # just these
  python loadgen.py --dry-run                        # show the plan, send nothing
  python loadgen.py --target frontend=http://127.0.0.1:50321 --target backend=http://127.0.0.1:18001
                                                     # no kubectl: give URLs yourself

How services are reached: by default the script runs `kubectl port-forward` for every Service
labelled monitoring=akoa (it reads their real ports) and stops them when it exits. Run it in the
same terminal where kubectl works. Note: port-forward talks to ONE pod per service, so with
several replicas the load lands on a single pod (total service load is still correct).

Profiles (rate over the run, `peak` = --peak requests/s):
  idle      no traffic                       steady    constant 40% of peak
  ramp      0 -> peak, linear                pressure  constant peak
  spike     10% of peak, burst to peak at 40-55% of the run
  diurnal   smooth low -> peak -> low (one full cycle)
  bursty    30 s at peak, 30 s near zero, repeating
  noisy     around 40% of peak, random +/-60% each second
"""
import argparse
import json
import math
import random
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

PROFILES = ("idle", "steady", "ramp", "pressure", "spike", "diurnal", "bursty", "noisy")

# Default mix for the demo fleet. Services not listed here cycle through the rest.
DEFAULT_MIX = {
    "frontend": "diurnal",
    "backend": "noisy",
    "db-service": "idle",      # intentionally idle: exercises the idle / scale-to-zero path
    "caching": "steady",
    "cdn": "diurnal",
    "delivery": "bursty",
    "inventory": "pressure",   # sustained high load: exercises scale-up
    "logistics": "noisy",
    "notification": "spike",
    "order": "ramp",
    "payment": "steady",
}
CYCLE = ("steady", "ramp", "spike", "diurnal", "bursty", "noisy")
# Where each service takes requests. frontend calls backend, so it exercises both.
DEFAULT_PATH = {"frontend": "/backend"}
FALLBACK_PATH = "/work"


def rate(profile: str, t: float, total: float, peak: float, rng: random.Random) -> float:
    x = t / total if total else 0.0
    if profile == "idle":
        return 0.0
    if profile == "steady":
        return peak * 0.4
    if profile == "pressure":
        return peak
    if profile == "ramp":
        return peak * x
    if profile == "spike":
        return peak if 0.40 <= x < 0.55 else peak * 0.10
    if profile == "diurnal":
        return peak * (0.05 + 0.90 * (0.5 - 0.5 * math.cos(2 * math.pi * x)))
    if profile == "bursty":
        return peak if int(t // 30) % 2 == 0 else peak * 0.05
    if profile == "noisy":
        return max(0.0, peak * 0.4 * (1 + rng.uniform(-0.6, 0.6)))
    raise ValueError(profile)


# ------------------------------------------------------------------ stats
lock = threading.Lock()
stats: dict[str, dict] = {}


def hit(name: str, url: str, timeout: float) -> None:
    t0 = time.time()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            r.read()
            good = 200 <= r.status < 400
    except Exception:
        good = False
    dt = time.time() - t0
    with lock:
        s = stats[name]
        s["ok" if good else "err"] += 1
        s["lat"] += dt


def drive(name: str, url: str, profile: str, total: float, peak: float, timeout: float,
          pool: ThreadPoolExecutor, stop: threading.Event, seed: int) -> None:
    rng = random.Random(seed)
    t_start = time.time()
    while not stop.is_set():
        t = time.time() - t_start
        if t >= total:
            return
        tick = time.time()
        r = rate(profile, t, total, peak, rng)
        n = int(r) + (1 if rng.random() < r - int(r) else 0)
        with lock:
            stats[name]["target"] = r
        for _ in range(n):
            if stop.is_set():
                return
            pool.submit(hit, name, url, timeout)
            time.sleep(0.9 / n)  # spread requests across the second
        stop.wait(max(0.0, 1.0 - (time.time() - tick)))


# ------------------------------------------------------------------ reaching services
def discover(namespace: str) -> dict[str, int]:
    """{service: port} for every Service labelled monitoring=akoa."""
    out = subprocess.run(
        ["kubectl", "get", "svc", "-n", namespace, "-l", "monitoring=akoa", "-o", "json"],
        capture_output=True, text=True, timeout=30,
    )
    if out.returncode != 0:
        sys.exit(f"kubectl failed: {out.stderr.strip() or out.stdout.strip()}\n"
                 "Run this where kubectl works (same terminal as minikube), or pass --target NAME=URL.")
    items = json.loads(out.stdout).get("items", [])
    return {i["metadata"]["name"]: i["spec"]["ports"][0]["port"] for i in items}


def wait_port(port: int, seconds: float = 15.0) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def start_forwards(ports: dict[str, int], namespace: str, base: int):
    procs, urls = [], {}
    for i, (name, port) in enumerate(sorted(ports.items())):
        local = base + i
        p = subprocess.Popen(
            ["kubectl", "port-forward", "-n", namespace, f"svc/{name}", f"{local}:{port}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        procs.append(p)
        if wait_port(local):
            urls[name] = f"http://127.0.0.1:{local}"
        else:
            print(f"  ! could not reach {name} (svc port {port}); skipping it")
    return procs, urls


def preflight(urls: dict[str, str], paths: dict[str, str]) -> None:
    print("Checking each target:")
    for name, base in sorted(urls.items()):
        try:
            with urllib.request.urlopen(base + paths[name], timeout=5) as r:
                note = f"{r.status}"
        except Exception as e:  # noqa: BLE001
            note = f"FAILED ({e}); those requests will count as errors. Try --path {name}=/ or /health"
        print(f"  {name:<14} {paths[name]:<10} -> {note}")
    print()


# ------------------------------------------------------------------ main
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--duration", type=int, default=600, help="seconds for the whole run (default 600)")
    ap.add_argument("--peak", type=float, default=40.0, help="peak requests/s per service (default 40)")
    ap.add_argument("--profile", action="append", default=[], metavar="NAME=PROFILE", help="override one service")
    ap.add_argument("--all-profile", choices=PROFILES, help="use one profile for every service")
    ap.add_argument("--path", action="append", default=[], metavar="NAME=/PATH", help="request path for a service")
    ap.add_argument("--only", help="comma-separated services to load")
    ap.add_argument("--exclude", help="comma-separated services to skip")
    ap.add_argument("--target", action="append", default=[], metavar="NAME=URL", help="skip kubectl; use this base URL")
    ap.add_argument("--namespace", default="default")
    ap.add_argument("--base-port", type=int, default=18000, help="first local port for port-forwards")
    ap.add_argument("--workers", type=int, default=300, help="max concurrent requests overall")
    ap.add_argument("--timeout", type=float, default=5.0)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    # 1. which services, and how to reach them
    manual = dict(t.split("=", 1) for t in a.target)
    procs: list[subprocess.Popen] = []
    if manual:
        urls = {k: v.rstrip("/") for k, v in manual.items()}
        names = sorted(urls)
    else:
        ports = discover(a.namespace)
        if not ports:
            sys.exit("No Services labelled monitoring=akoa found. Is the chart installed? (kubectl get svc)")
        names = sorted(ports)
        urls = {}
    if a.only:
        keep = {x.strip() for x in a.only.split(",")}
        names = [n for n in names if n in keep]
    if a.exclude:
        drop = {x.strip() for x in a.exclude.split(",")}
        names = [n for n in names if n not in drop]
    if not names:
        sys.exit("No services selected.")

    # 2. profile and path per service
    overrides = dict(p.split("=", 1) for p in a.profile)
    for n, p in overrides.items():
        if p not in PROFILES:
            sys.exit(f"Unknown profile '{p}' for {n}. Choose from: {', '.join(PROFILES)}")
    paths = {n: DEFAULT_PATH.get(n, FALLBACK_PATH) for n in names}
    paths.update(dict(p.split("=", 1) for p in a.path))
    unlisted = [n for n in names if n not in DEFAULT_MIX]
    assigned: dict[str, str] = {}
    for n in names:
        if a.all_profile:
            assigned[n] = a.all_profile
        elif n in overrides:
            assigned[n] = overrides[n]
        elif n in DEFAULT_MIX:
            assigned[n] = DEFAULT_MIX[n]
        else:
            assigned[n] = CYCLE[unlisted.index(n) % len(CYCLE)]

    print(f"\nPlan: {a.duration}s, peak {a.peak:g} req/s per service")
    for n in names:
        print(f"  {n:<14} {assigned[n]:<9} {paths[n]}")
    if a.dry_run:
        return

    stop = threading.Event()
    try:
        if not manual:
            print("\nStarting port-forwards...")
            procs, urls = start_forwards({n: ports[n] for n in names}, a.namespace, a.base_port)
            names = [n for n in names if n in urls]
            if not names:
                sys.exit("Could not reach any service.")
        print()
        preflight({n: urls[n] for n in names}, paths)

        for n in names:
            stats[n] = {"ok": 0, "err": 0, "lat": 0.0, "target": 0.0}
        pool = ThreadPoolExecutor(max_workers=a.workers)
        threads = [
            threading.Thread(
                target=drive,
                args=(n, urls[n] + paths[n], assigned[n], a.duration, a.peak, a.timeout, pool, stop, a.seed + i),
                daemon=True,
            )
            for i, n in enumerate(names)
        ]
        t0 = time.time()
        for th in threads:
            th.start()
        print("Running. Ctrl+C to stop.\n")
        while any(th.is_alive() for th in threads):
            time.sleep(10)
            with lock:
                print(f"[{int(time.time() - t0):>5}s]  {'service':<14}{'profile':<10}{'now rps':>8}{'ok':>7}{'err':>6}{'mean ms':>9}")
                for n in names:
                    s = stats[n]
                    done = s["ok"] + s["err"]
                    mean = s["lat"] / done * 1000 if done else 0
                    print(f"         {n:<14}{assigned[n]:<10}{s['target']:>8.1f}{s['ok']:>7}{s['err']:>6}{mean:>9.0f}")
                    s.update(ok=0, err=0, lat=0.0)
        print("Done.")
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        stop.set()
        for p in procs:
            p.terminate()


if __name__ == "__main__":
    main()