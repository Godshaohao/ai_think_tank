#!/usr/bin/env python3
"""Offline Linux acceptance test for tt build. Keeps a new private evidence tree."""
import argparse
import concurrent.futures
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

TOOLS = Path(__file__).resolve().parent
LOCK = re.compile(r"waiting for file lock on (?:the )?(?:build|target|artifact) directory", re.I)
TEST = ["cargo", "test", "--locked"]


class Blocked(Exception):
    pass


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def command(cwd, env, *cmd):
    p = subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True, timeout=180)
    if p.returncode:
        raise ValueError(f"{cmd[:4]} exit {p.returncode}: {(p.stderr or p.stdout)[-800:]}")
    return p.stdout.strip()


def tt(cwd, env, *args):
    return command(cwd, env, sys.executable, "-B", str(TOOLS / "tt"), "build", *args)


def inputs(out, env):
    root = out / "base"
    shutil.copytree(TOOLS / "build_probe", root, ignore=shutil.ignore_patterns("target", ".git"))
    command(root, env, "git", "init", "-q")
    commit(root, env, "base")
    roots = [root]
    for index in range(1, 4):
        path = out / f"tree{index}"
        command(root, env, "git", "worktree", "add", "-q", "-b", f"worker{index}", str(path))
        roots.append(path)
    return roots


def commit(root, env, name):
    command(root, env, "git", "add", ".")
    command(root, env, "git", "-c", "user.name=probe", "-c", "user.email=probe@localhost",
            "commit", "-qm", name)


def inspect_record(row, root, extra=False):
    """Validate Cargo's actual executable and build script output, not a status string."""
    log = Path(row["log"])
    raw = log.read_text(errors="replace")
    row["log_sha256"] = digest(log)
    require(row["status"] == "PASS", f"build failed: {log}")
    require("test candidate_matches_disk ... ok" in raw, f"no passing candidate test: {log}")
    require(("test extra_enabled ... ok" in raw) == extra, f"wrong feature: {log}")
    events = []
    for line in raw.splitlines():
        if line.startswith("{"):
            obj = json.loads(line)
            if isinstance(obj, dict) and "reason" in obj:
                events.append(obj)
    require(any(e.get("reason") == "build-finished" and e.get("success") for e in events),
            f"missing successful Cargo build event: {log}")
    artifacts = [e for e in events if e["reason"] == "compiler-artifact"]
    fresh = sum(bool(e["fresh"]) for e in artifacts)
    row.update(fresh=fresh, rebuilt=len(artifacts) - fresh, build_lock=bool(LOCK.search(raw)))
    allowed = [Path(row[key]).resolve() for key in ("target_dir", "build_dir") if row.get(key)]
    for item in artifacts:
        for filename in item["filenames"]:
            require(any(Path(filename).resolve().is_relative_to(base) for base in allowed),
                    f"artifact outside slot: {log}")
    exe = next(Path(e["executable"]) for e in artifacts if e.get("executable") and e["profile"]["test"])
    scripts = [Path(e["out_dir"]) for e in events if e["reason"] == "build-script-executed"]
    require(len(scripts) == 1 and any(scripts[0].resolve().is_relative_to(p) for p in allowed),
            f"OUT_DIR outside slot: {log}")
    start, end = map(int, (scripts[0] / "interval").read_text().split())
    require(start < end, "invalid build script interval")
    row.update(executable=str(exe), executable_sha256=digest(exe),
               out_dir=str(scripts[0]), interval_ns=[start, end],
               candidate=(root / "candidate").read_text().strip())
    return row


def managed(root, env, task, extra=False):
    features = ["--features", "extra"] if extra else []
    start = time.time_ns()
    reply = tt(root, env, "run", "--task", task, "--jobs", "1",
               "--timeout", "120", "--", *TEST, *features)
    row = json.loads(reply)
    row.update(invoked_ns=start, returned_ns=time.time_ns())
    inspect_record(row, root, extra)
    require(row.get("schema_version") == 2, "expected receipt schema_version=2")
    require(row.get("evidence_status") == "VERIFIED", "expected VERIFIED evidence")
    require(row.get("acceptance_eligible") is True, "expected acceptance_eligible=true")
    require(not row["build_lock"] and "build_lock" not in row["reasons"], "isolated output lock")
    require(row["commit"] == command(root, env, "git", "rev-parse", "HEAD"), "candidate mismatch")
    return row


def shared(root, env, path, task, hot):
    """Control with one target. wait4 gives per-process CPU/RSS under concurrency."""
    target = path / "target"
    log = path / f"{task}-{'hot' if hot else 'cold'}.log"
    cmd = [*TEST, "--offline", "-j", "1", "--message-format=json"]
    start, wall = time.monotonic(), time.time_ns()
    observed = None
    with log.open("xb") as stream:
        proc = subprocess.Popen(cmd, cwd=root, stdout=stream, stderr=subprocess.STDOUT,
                                env=dict(env, CARGO_TARGET_DIR=str(target), RUST_TEST_THREADS="1"),
                                start_new_session=True)
        while True:
            pid, status, usage = os.wait4(proc.pid, os.WNOHANG)
            if pid:
                proc.returncode = os.waitstatus_to_exitcode(status)
                break
            if observed is None and LOCK.search(log.read_text(errors="replace")):
                observed = time.monotonic()
            if time.monotonic() - start > 150:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                raise ValueError(f"shared control timed out: {log}")
            time.sleep(.025)
    end = time.monotonic()
    row = dict(status="PASS" if proc.returncode == 0 else "FAIL", exit_code=proc.returncode,
               invoked_ns=wall, returned_ns=time.time_ns(), elapsed_s=end - start, argv=cmd,
               log=str(log), target_dir=str(target), lock_notice_to_exit_s=(
                   None if observed is None else end - observed), queue_s=0,
               cpu_s=usage.ru_utime + usage.ru_stime, max_rss_kib=usage.ru_maxrss,
               commit=command(root, env, "git", "rev-parse", "HEAD"))
    return inspect_record(row, root)


def batch(report, roots, env, mode, jobs, repeat, out):
    group = f"{mode}-{jobs}-{repeat}"
    path = out / group
    path.mkdir()
    tasks = [f"{group}-{i}" for i in range(jobs)]
    trees = roots[:jobs] if mode == "worktree" else [roots[0]] * jobs
    if mode != "shared":
        for task, root in zip(tasks, trees):
            tt(root, env, "register", "--project", "demo", "--task", task, "--root", str(root))
    for hot in (False, True):
        barrier = threading.Barrier(jobs, timeout=10)

        def worker(i):
            barrier.wait()
            if mode == "shared":
                return shared(trees[i], env, path, tasks[i], hot)
            return managed(trees[i], env, tasks[i])

        begin = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            rows = list(pool.map(worker, range(jobs)))
        wall = time.monotonic() - begin
        if mode == "shared":
            disk = sum(p.lstat().st_blocks * 512 for p in (path / "target").rglob("*") if p.is_file())
        else:
            disk = sum(row["disk_bytes"] for row in rows)
        sample = dict(mode=mode, workers=jobs, repeat=repeat, cache="hot" if hot else "cold",
                      wall_s=wall, final_disk_bytes=disk, rows=rows)
        report["samples"].append(sample)
        expect = 1 if mode == "shared" else jobs
        for key in ("out_dir", "executable", "target_dir"):
            require(len({row[key] for row in rows}) == expect, f"{group} wrong {key} count")
        if hot:
            for old, new in zip(cold, rows):
                require(new["fresh"] > 0 and new["rebuilt"] == 0, f"{group} hot rebuild")
                require(new["executable_sha256"] == old["executable_sha256"], "unexpected artifact")
                require(new["interval_ns"] == old["interval_ns"], "reran fresh build script")
        else:
            cold = rows
            if mode == "shared":
                require(any(row["build_lock"] for row in rows), "no shared control contention")
            else:
                overlap = (min(r["interval_ns"][1] for r in rows)
                           - max(r["interval_ns"][0] for r in rows))
                sample["common_build_script_s"] = overlap / 1e9
                require(overlap > 0, f"{group} no simultaneous build scripts")
                require(all(row["rebuilt"] > 0 for row in rows), "unexpected warm slot")


def mutations(report, roots, env):
    """Only touch disposable branches, after matching-source benchmarking."""
    before, after, variant = [], [], []
    for index, root in enumerate(roots[:2]):
        task = f"branch{index}"
        tt(root, env, "register", "--project", "demo", "--task", task, "--root", str(root))
        before.append(managed(root, env, task))
        (root / "candidate").write_text(f"changed-{index}\n")
        if index == 0:
            commit(root, env, "changed")
        after.append(managed(root, env, task))
        variant.append(managed(root, env, task, True))
        key = "dirty" if index else "commit"
        require(before[index][key] != after[index][key], f"unchanged {key} after mutation")
        require(after[index]["rebuilt"] > 0 and variant[index]["rebuilt"] > 0, "stale artifact")
        require(after[index]["executable_sha256"] != before[index]["executable_sha256"],
                "source change retained old code")
    require(after[0]["executable_sha256"] != after[1]["executable_sha256"], "mixed branches")
    report["changes"] = dict(original=before, changed=after, feature=variant)


def summary(samples):
    groups = {}
    for s in samples:
        key = f"{s['mode']}-{s['workers']}-{s['cache']}"
        groups.setdefault(key, []).append(s["wall_s"])
    return {k: {"n": len(v), "p50_s": sorted(v)[math.ceil(.5 * len(v)) - 1],
                "p95_s": sorted(v)[math.ceil(.95 * len(v)) - 1]} for k, v in groups.items()}


def exercise(report, out, args):
    for parent in out.parents:
        for name in (".git", ".cargo/config", ".cargo/config.toml", "rust-toolchain", "rust-toolchain.toml"):
            if (parent / name).exists():
                raise Blocked("use a clean output location outside projects and Cargo overrides")
    env = {k: os.environ[k] for k in ("HOME", "PATH", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN")
           if k in os.environ}
    env.update(CARGO_HOME=str(out / "cargo-home"), CARGO_NET_OFFLINE="true", RUSTUP_AUTO_INSTALL="0",
               TT_BUILD_HOME=str(out / "manager"), GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", LC_ALL="C", CARGO_TERM_COLOR="never")
    Path(env["CARGO_HOME"]).mkdir()
    missing = [name for name in ("rustc", "cargo", "git") if not shutil.which(name)]
    if missing:
        raise Blocked("missing tools: " + ", ".join(missing))
    for tool in ("rustc", "cargo", "git"):
        try:
            report[tool] = command(out, env, tool, "--version")
        except ValueError as e:
            raise Blocked(str(e)) from e
    sccache = shutil.which("sccache")
    if sccache:
        try:
            report["sccache_version"] = command(out, env, sccache, "--version")
        except ValueError:
            report["sccache_version"] = "UNKNOWN"
    else:
        report["sccache_version"] = "NOT_INSTALLED"
    jobs_list = [int(x) for x in args.jobs_matrix.split(",") if x.strip()]
    max_workers = max(jobs_list)
    cpu_affinity = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    cpu_max_path = Path("/sys/fs/cgroup/cpu.max")
    cgroup_cpu_max = cpu_max_path.read_text().strip() if cpu_max_path.exists() else None
    report["host"] = dict(
        platform=sys.platform,
        cpu_count=os.cpu_count(),
        cpu_affinity=cpu_affinity,
        cgroup_cpu_max=cgroup_cpu_max,
        disk_free_bytes=shutil.disk_usage(out).free,
        jobs_matrix=jobs_list,
    )
    if not sys.platform.startswith("linux") or cpu_affinity < max_workers + args.reserve:
        raise Blocked(f"need Linux with {max_workers} available CPUs in addition to the reserve (have {cpu_affinity})")
    if shutil.disk_usage(out).free < 3 * 1024**3:
        raise Blocked("need at least 3 GiB free for retained evidence")
    roots = inputs(out, env)
    report["fixture"] = {str(p.relative_to(roots[0])): digest(p) for p in roots[0].rglob("*")
                         if p.is_file() and ".git" not in p.parts}
    tt(out, env, "init", "--cpu", str(max_workers + args.reserve), "--reserve", str(args.reserve),
       "--disk-mib", "64")
    report["checks"] = []
    for action in ("fmt", "check", "clippy", "test"):
        argv = ["cargo", action]
        if action == "fmt":
            argv += ["--all", "--", "--check"]
        else:
            argv += ["--workspace", "--locked", "--offline", "-j", "1"]
        if action == "clippy":
            argv += ["--all-targets", "--", "-D", "warnings"]
        log = out / f"{action}.log"
        with log.open("xb") as stream:
            p = subprocess.run(argv, cwd=roots[0], env=dict(env, CARGO_TARGET_DIR=str(out / "checks")),
                               stdout=stream, stderr=subprocess.STDOUT, timeout=180)
        missing_tool = re.search(r"no such command|not installed|not available|unknown command",
                                 log.read_text(errors="replace"), re.I)
        status = "PASS" if not p.returncode else "BLOCKED" if missing_tool else "FAIL"
        report["checks"].append(dict(command=argv, log=str(log), sha256=digest(log), status=status))
        require(status != "FAIL", f"offline Rust check failed: {log}")
    for repeat in range(args.repeats):
        for jobs in jobs_list:
            for mode in ("shared", "isolated", "worktree"):
                batch(report, roots, env, mode, jobs, repeat, out)
    mutations(report, roots, env)
    report["concurrency"] = "PASS" if 4 in jobs_list else "SMOKE_PASS_NOT_4WAY"
    if any(c["status"] == "BLOCKED" for c in report["checks"]):
        raise Blocked("concurrency passed but one or more Rust checks lack components")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="new local directory")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--reserve", type=int, default=1)
    parser.add_argument("--jobs-matrix", default="2,4",
                        help="comma-separated worker counts (default: 2,4; use 2 for smoke only)")
    args = parser.parse_args()
    if args.repeats < 3 or args.reserve < 1:
        parser.error("require --repeats >= 3 and --reserve >= 1")
    jobs_list = [int(x) for x in args.jobs_matrix.split(",") if x.strip()]
    if not jobs_list or any(j not in (2, 4) for j in jobs_list):
        parser.error("--jobs-matrix must contain 2 and/or 4")
    os.umask(0o077)
    out = args.output.parent.resolve() / args.output.name
    try:
        out.mkdir(mode=0o700)
    except OSError as exc:
        parser.error(str(exc))
    report = dict(samples=[], concurrency="NOT_TESTED", sccache="NOT_TESTED",
                  cpu_reserve=args.reserve, jobs_per_worker=1,
                  limitations=["nearest-rank wall p50/p95", "cold = empty target, OS cache retained",
                               "fresh/rebuilt = Cargo artifacts, not sccache",
                               "disk = final allocated bytes incl. hard links, RSS = diagnostic per child wait4 KiB (not enforced)",
                               "lock_notice_to_exit_s = first poll with lock message to exit; "
                               "exact time inside Cargo lock unknown",
                               "interval_ns records build.rs (intentional 1600ms sleep for concurrency observation), reused on hot runs, host wall clock"])
    try:
        exercise(report, out, args)
        report["status"] = "PASS"
    except Blocked as exc:
        report.update(status="BLOCKED", reason=str(exc))
    except Exception as exc:
        report.update(status="FAIL", reason=f"{type(exc).__name__}: {exc}")
    report["wall"] = summary(report["samples"])
    dst = out / "report.json"
    dst.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(dict(status=report["status"], reason=report.get("reason"),
                          report=str(dst), sha256=digest(dst))))
    return {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[report["status"]]


if __name__ == "__main__":
    sys.exit(main())
