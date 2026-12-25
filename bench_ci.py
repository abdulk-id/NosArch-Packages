"""
Times the package update workflow on this machine, without running it on GitHub.

Usage: python3 bench_ci.py [--outdated all|none|NAME,...] [--mbps N] [--slowdown X] [--ref REV]

It runs the workflow's own setup and update steps, read from the workflow file, in the same container image,
limited to as many CPUs as a GitHub runner has. Nothing is committed, pushed or posted.

Source downloads are cached under ~/.cache/nosarch-bench and replayed at `--mbps` megabytes per second, so the
result depends on the assumed runner network instead of this machine's. Version lookups use the real network.

A GitHub runner also has faster CPUs and disks than an older machine. Measured step times are divided by
`--slowdown` to estimate the runner's. The defaults were fitted on an i7-3615QM against the medians of six runs each
on GitHub: the "Update packages" step took 48s with four busy packages outdated and 132s with all 23, against 157s
and 449s here. Single runs on GitHub vary by about 20s either way, so read estimates as rough.

To recalibrate, on other hardware or if estimates drift from real runs: run with `--slowdown 1`, then divide the
"Update packages" time printed here by the same step's duration on GitHub.

Exits 1 when the estimated job is over `--budget` seconds or a package fails.

Needs: docker, and GITHUB_TOKEN or a logged-in `gh`.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

ROOT: Path = Path(__file__).resolve().parent
WORKFLOW: str = ".github/workflows/update-packages.yml"
IMAGE: str = "archlinux/archlinux:latest"
CACHE: Path = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "nosarch-bench"
CONTAINER: str = f"nosarch-bench-{os.getpid()}"
STEPS: tuple[str, ...] = ("Install tooling", "Prepare builder user", "Update packages")
# Container start, checkout, commit, push, notification and cleanup, which are not run here. Measured on run
# 51733307081. Time queued on GitHub (about 10s) is left out: nothing in this repository changes it.
OVERHEAD_SECONDS: int = 17
DEFAULT_SLOWDOWN: float = 3.3

# Stands in for curl as makepkg's download agent.
FETCH: str = """#!/bin/bash
set -eu
url=$1 out=$2
cached=/cache/$(printf %s "$url" | sha256sum | cut -d' ' -f1)
if [ ! -f "$cached" ]; then
    curl -qgfsSL --retry 3 -o "$cached.$$" "$url"
    mv "$cached.$$" "$cached"
    touch "/tmp/misses/$$"
fi
start=$(date +%s.%N)
cp "$cached" "$out"
awk -v size="$(stat -c %s "$cached")" -v rate="$MBPS" -v start="$start" -v now="$(date +%s.%N)" \\
    'BEGIN { wait = size / (rate * 1000000) - (now - start); if (wait > 0) system("sleep " wait) }'
"""


def workflow_steps(text: str) -> dict[str, str]:
    """The shell script of each step in `STEPS`, so the benchmark cannot drift from the workflow."""
    scripts: dict[str, str] = {}

    for name in STEPS:
        match = re.search(
            rf"- name: {name}\n(?:(?!\s*- ).*\n)*?(?P<indent> +)run: \|\n(?P<body>(?:(?P=indent) .*\n| *\n)+)", text
        )

        if match is None:
            raise SystemExit(f"{WORKFLOW} has no step '{name}' with a 'run: |' block")

        scripts[name] = textwrap.dedent(match.group("body"))

    return scripts


def docker(*args: str, **kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], text=True, check=True, **kwargs)


def copy_repository(destination: Path, ref: str | None) -> None:
    """The repository as it is on disk, without ignored files. With `ref`, `packages/` comes from that revision."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout
    names = [name for name in listed.split(b"\0") if name and (ROOT / os.fsdecode(name)).exists()]

    if ref:
        names = [name for name in names if not name.startswith(b"packages/")]

    archives = [
        subprocess.run(
            ["tar", "--null", "-T", "-", "-cf", "-"], cwd=ROOT, input=b"\0".join(names), capture_output=True,
            check=True,
        ).stdout
    ]

    if ref:
        archives.append(
            subprocess.run(["git", "archive", ref, "packages"], cwd=ROOT, capture_output=True, check=True).stdout
        )

    for archive in archives:
        subprocess.run(["tar", "-xf", "-"], cwd=destination, input=archive, check=True)


def mark_outdated(repository: Path, outdated: str) -> None:
    """
    Sets `pkgver=0` so the update step has to download and build these packages.

    When packages are named, the others lose their upstream metadata in the copy, so a release that happens to be
    pending elsewhere does not end up in the measurement.
    """
    if outdated == "none":
        return

    packages = sorted(path.parent.name for path in (repository / "packages").glob("*/PKGBUILD"))
    chosen = packages if outdated == "all" else outdated.split(",")

    if unknown := set(chosen) - set(packages):
        raise SystemExit(f"no such package: {', '.join(sorted(unknown))}")

    for name in set(packages) - set(chosen):
        (repository / "packages" / name / "upstream.json").unlink(missing_ok=True)

    for name in chosen:
        pkgbuild = repository / "packages" / name / "PKGBUILD"
        pkgbuild.write_text(re.sub(r"^pkgver=.*$", "pkgver=0", pkgbuild.read_text(), flags=re.MULTILINE))


def run_once(args: argparse.Namespace, token: str) -> tuple[dict[str, float], dict, int]:
    """One benchmark run. Returns (seconds per step, update report, number of uncached downloads)."""
    with tempfile.TemporaryDirectory(prefix="nosarch-bench-", dir="/var/tmp") as tmp:
        repository = Path(tmp)
        repository.chmod(0o755)  # the builder user has to read it, as in a checkout
        copy_repository(repository, args.ref)
        scripts = workflow_steps((ROOT / WORKFLOW).read_text())
        mark_outdated(repository, args.outdated)

        subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True, check=False)
        docker(
            "run", "-d", "--name", CONTAINER, f"--cpuset-cpus=0-{args.cpus - 1}", "-v", f"{CACHE}:/cache",
            "-v", f"{CACHE}/pacman:/var/cache/pacman/pkg", IMAGE,
            "tail", "-f", "/dev/null", capture_output=True,
        )

        try:
            docker("cp", f"{repository}/.", f"{CONTAINER}:/work", capture_output=True)
            timings: dict[str, float] = {}

            for name in STEPS:
                print(f"running '{name}'...", file=sys.stderr, flush=True)
                started = time.monotonic()
                done = subprocess.run(
                    [
                        "docker", "exec", "-i", "-w", "/work", "-e", "GITHUB_TOKEN", "-e", "GITHUB_WORKSPACE=/work",
                        "-e", "GITHUB_OUTPUT=/tmp/output", "-e", "GITHUB_STEP_SUMMARY=/tmp/summary", "-e",
                        "GITHUB_ENV=/tmp/env",
                        CONTAINER, "bash", "--noprofile", "--norc", "-eo", "pipefail", "-s",
                    ],
                    input=scripts[name], text=True, capture_output=True, check=False,
                    env={**os.environ, "GITHUB_TOKEN": token},
                )
                timings[name] = time.monotonic() - started

                if done.returncode != 0:
                    raise SystemExit(f"step '{name}' failed:\n{done.stdout[-3000:]}{done.stderr[-3000:]}")

                if name == "Install tooling":
                    # Route makepkg's downloads through the cache. Not part of the timed steps.
                    docker(
                        "exec", "-i", CONTAINER, "bash", "-c",
                        "cat > /usr/local/bin/bench-fetch && chmod 755 /usr/local/bin/bench-fetch && "
                        "mkdir -p /tmp/misses /etc/makepkg.conf.d && chmod 777 /tmp/misses /cache && "
                        "echo \"DLAGENTS=('http::/usr/local/bin/bench-fetch %u %o'"
                        " 'https::/usr/local/bin/bench-fetch %u %o')\" > /etc/makepkg.conf.d/bench.conf",
                        # The sleep is divided by the slowdown with everything else, so scale it up first.
                        input=FETCH.replace("$MBPS", str(args.mbps / args.slowdown)),
                    )

            report = json.loads(docker("exec", CONTAINER, "cat", "/tmp/update.json", capture_output=True).stdout)
            misses = docker("exec", CONTAINER, "ls", "/tmp/misses", capture_output=True).stdout.split()
        finally:
            # pacman's download directories belong to a user that does not exist here, so only root can remove them.
            subprocess.run(
                ["docker", "exec", CONTAINER, "sh", "-c", "rm -rf /var/cache/pacman/pkg/download-*"],
                capture_output=True, check=False,
            )
            subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True, check=False)

    return timings, report, len(misses)


def main() -> int:
    parser = argparse.ArgumentParser(description="Times the package update workflow locally.")
    parser.add_argument("--outdated", default="all", help="'all' (default, the worst case), 'none', or package names")
    parser.add_argument("--mbps", type=float, default=200, help="assumed download speed, MB/s per file (default: 200)")
    parser.add_argument("--cpus", type=int, default=4, help="CPUs given to the container (default: 4)")
    parser.add_argument(
        "--slowdown", type=float, default=DEFAULT_SLOWDOWN,
        help=f"how much slower this machine is than a runner (default: {DEFAULT_SLOWDOWN})",
    )
    parser.add_argument("--budget", type=float, default=60, help="seconds the job may take (default: 60)")
    parser.add_argument("--ref", help="benchmark the packages as of this git revision")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN") or subprocess.run(
        ["gh", "auth", "token"], capture_output=True, text=True, check=True
    ).stdout.strip()
    (CACHE / "pacman").mkdir(parents=True, exist_ok=True)

    timings, report, misses = run_once(args, token)

    if misses:
        print(f"{misses} file(s) were not cached yet, which skews the timing. Running again...", file=sys.stderr)
        timings, report, _ = run_once(args, token)

    if "error" in report:
        raise SystemExit(f"update failed: {report['error']}")

    packages = report["packages"]
    worked = {name: p for name, p in packages.items() if p.get("seconds")}

    if worked:
        print(f"\nEstimated on a runner:\n{'package':<30}{'checksums':>10}{'build':>8}")

        for name, p in sorted(worked.items(), key=lambda item: -sum(item[1]["seconds"].values())):
            seconds = {phase: value / args.slowdown for phase, value in p["seconds"].items()}
            print(f"{name:<30}{seconds.get('checksums', 0):>9.1f}s{seconds.get('build', 0):>7.1f}s")

    print(f"\n{'step':<30}{'here':>8}{'runner':>9}")

    for name, seconds in timings.items():
        print(f"{name:<30}{seconds:>7.1f}s{seconds / args.slowdown:>8.1f}s")

    total = sum(timings.values()) / args.slowdown + OVERHEAD_SECONDS
    failed = sorted(name for name, p in packages.items() if p["problems"])
    updated = sum(1 for p in packages.values() if p.get("outcome") == "updated" and not p["problems"])
    print(f"{'Rest of the run (assumed)':<38}{OVERHEAD_SECONDS:>8.1f}s")
    print(f"{'Total':<38}{total:>8.1f}s  (budget {args.budget:.0f}s, {updated} package(s) updated)")

    for name in failed:
        print(f"\nFAILED {name}: {packages[name]['problems'][0]}")

    return 1 if failed or total > args.budget else 0


if __name__ == "__main__":
    sys.exit(main())
