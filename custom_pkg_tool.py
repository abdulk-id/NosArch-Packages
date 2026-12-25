"""
Manages the custom package PKGBUILDs.

Usage: python3 custom_pkg_tool.py <COMMAND> [OPTIONS]

Commands:
    validate   Check PKGBUILDs for correctness: they parse correctly, pass structural checks, and pass `namcap` audit.
    refresh    Check which packages are outdated against their upstream metadata.
    update     Update outdated packages to their upstream version. Restores the PKGBUILD if update failed.

Options (all commands):
    -p, --package    Only this package. (can be repeated)
    -q, --quiet      Only print packages that have something to report.
    --json           Print a single JSON report instead of human-readable text.
    -h, --help       Show this message.

Options (validate):
    -b, --build      Build each package so namcap can audit `depends`.

Options (update):
    -n, --dry-run    Only print what would change, without making any changes.
    --isolate        Revert any package that ends in errors, so one broken
                     package never holds back the rest.

Environment:
    NOSARCH_VALIDATE_AFTER_UPDATE   When set to true, run `validate --build` on each package that was updated.
                                    Otherwise, if stdin is a TTY, prompt to validate updated packages after a successful
                                    update. Quiet mode and non-interactive runs do not prompt.
    NOSARCH_ISOLATE                 When set to true, behaves like `update --isolate`.
    NOSARCH_PARALLEL                Maximum concurrent package checks (default: CPU count, at least 8).
    NOSARCH_BUILD_PARALLEL          Maximum concurrent full builds (default: 2).
    GITHUB_TOKEN                    Optional token for api.github.com upstream lookups. With it, every `github`
                                    upstream is resolved in one GraphQL request. Without it, each is looked up
                                    separately, under the low unauthenticated rate limit.

Exit codes:
    0   Everything is valid and at the latest version.
    1   Error: a PKGBUILD does not parse, fails validation, trips namcap, has broken upstream metadata, or an
        update could not be applied.
    2   Warning: a package is outdated, has no upstream to check, or could not be looked up. Builds still succeed.

A run with both errors and warnings exits 1.
"""

# TODO: Check if an AppImage custom package's AppRun checks for DESKTOPINTEGRATION, and if the desktop entry sets it.

import argparse
import contextlib
import dataclasses
import http.client
import io
import json
import os
import pwd
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, unquote, urljoin, urlparse
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

PACKAGES_DIR: Path = Path(__file__).resolve().parent / "packages"

EXIT_OK: int = 0
EXIT_ERROR: int = 1
EXIT_WARNING: int = 2

# Lines of `namcap --list` look like "elfpaths  : Check about ELF files ...".
NAMCAP_RULE_PATTERN: re.Pattern[str] = re.compile(r"^(\S+)\s+: ", re.MULTILINE)
# Upstream metadata lives next to the PKGBUILD, one file per package.
UPSTREAM_FILE: str = "upstream.json"
UPSTREAM_KINDS: tuple[str, ...] = ("github", "json", "text", "regex")
GITHUB_GRAPHQL_URL: str = "https://api.github.com/graphql"

_NAMCAP_ALL_RULES: set[str] | None = None
_NAMCAP_ACTIVE_RULES: list[str] | None = None

# Set once in main() before any worker threads start, so `--json` keeps stdout clean.
_JSON_MODE: bool = False

T = TypeVar("T")

HTTP_TIMEOUT: int = 30
HTTP_MAX_REDIRECTS: int = 10
USER_AGENT: str = "nosarch-packages-tool"

# Failures a pooled keep-alive connection produces once the server has closed it while it sat
# idle: the next request on it dies immediately (broken pipe, connection closed without a
# response). Worth one retry on a fresh connection; timeouts and TLS errors are left alone.
STALE_CONNECTION_ERRORS: tuple[type[BaseException], ...] = (
    ConnectionResetError,  # includes http.client.RemoteDisconnected
    ConnectionAbortedError,
    BrokenPipeError,
    http.client.IncompleteRead,
)

# What `fetch()` raises when the network (or the server) fails. None of it means the upstream
# metadata is broken, so callers report it as a lookup failure, not an error.
NETWORK_ERRORS: tuple[type[BaseException], ...] = (
    urllib.error.URLError,
    OSError,
    http.client.HTTPException,
)

# Remote sources must be pinned. A local file shipped next to the PKGBUILD
# cannot change under us, so 'SKIP' is legitimate there.
REMOTE_SOURCE_PREFIXES: tuple[str, ...] = ("http://", "https://", "ftp://", "git+", "svn+", "hg+")

# Fields every custom package in this repo is expected to set.
REQUIRED_FIELDS: tuple[str, ...] = ("pkgdesc", "url", "license", "arch")

# namcap rules that cannot be satisfied by a repackaged vendor binary: every one of them reports a property of an
# upstream ELF we do not compile and cannot change. Rule names come from `namcap --list`.
# Big vendored payloads (Electron debs unpack to 1.5 GiB+, and srcdir, pkgdir and the compressed package coexist at
# peak) exhaust both the tmpfs on /tmp and this repo's filesystem quota mid-extraction, so the build scratch lives on
# the roomy, disk-backed /var/tmp instead of in a default tempdir.
SCRATCH_DIR = "/var/tmp"

NAMCAP_EXCLUDED_RULES: tuple[str, ...] = (
    "elfpaths",  # the payload lives under /opt by design
    "elfunstripped",
    "elfexecstack",
    "elfgnurelro",
    "elfnopie",
    "elfnoshstk",
    "elftextrel",
    "rpath",
    "runpath",
    "pydepends",  # a package that ships its own Python environment resolves every module it imports from it
    "javafiles",  # a vendored gem can ship a JRuby-only jar next to the Ruby it actually runs on
)


@dataclasses.dataclass(frozen=True, slots=True)
class Upstream:
    """Where to look up the current upstream version of a package."""

    kind: str
    url: str
    selector: str | None = None
    repo: str | None = None


@dataclasses.dataclass(slots=True)
class Result:
    """Outcome of checking a single package directory."""

    name: str
    outcome: str | None = None
    current_version: str | None = None
    upstream_version: str | None = None
    problems: list[str] = dataclasses.field(default_factory=list)
    warnings: list[str] = dataclasses.field(default_factory=list)
    # How long `update` spent on each phase ("checksums", "build"), for finding what makes a run slow.
    seconds: dict[str, float] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable view of this result."""
        data: dict[str, Any] = {
            "name": self.name,
            "problems": list(self.problems),
            "warnings": list(self.warnings),
        }
        if self.outcome is not None:
            data["outcome"] = self.outcome
        if self.current_version is not None:
            data["current_version"] = self.current_version
        if self.upstream_version is not None:
            data["upstream_version"] = self.upstream_version
        if self.seconds:
            data["seconds"] = dict(self.seconds)
        return data

    @property
    def outdated(self) -> bool:
        if self.current_version is None or self.upstream_version is None:
            return False
        return vercmp(self.current_version, self.upstream_version) < 0

    @property
    def has_errors(self) -> bool:
        """Whether this package would fail to build."""
        return bool(self.problems)

    @property
    def has_warnings(self) -> bool:
        """Whether this package still builds but has warnings."""
        return bool(self.warnings) or self.outdated


def vercmp(left: str, right: str) -> int:
    """Compares two versions the way pacman does. Negative if `left` is older."""
    try:
        completed: subprocess.CompletedProcess[str] = subprocess.run(
            ["vercmp", left, right], capture_output=True, text=True, check=True
        )
        return int(completed.stdout.strip())
    except (OSError, subprocess.CalledProcessError, ValueError):
        # Without vercmp the best available answer is "equal unless textually different".
        return 0 if left == right else -1


def _running_as_root() -> bool:
    return os.geteuid() == 0


def _drop_to_nobody() -> None:
    """
    `preexec_fn` that switches a subprocess from root to the `nobody` user.

    `makepkg` completely refuses to run as root, so an accidental `sudo` would otherwise fail on every package. The
    tool is meant to be run as a normal user, and `update` refuses root outright, but the reads and builds are better
    off degrading than hard-failing.
    """
    nobody = pwd.getpwnam("nobody")
    os.setgid(nobody.pw_gid)
    os.setuid(nobody.pw_uid)


@contextlib.contextmanager
def _buildable_copy(package_dir: Path) -> Iterator[Path]:
    """
    A directory `nobody` can read and write, containing this package's files.

    Only makes a copy when running as root. `nobody` cannot be trusted to read an arbitrary path in the repo
    (permissions, ACLs), but a non-root invocation already owns `package_dir` and can use it directly.
    """
    if not _running_as_root():
        yield package_dir
        return

    with tempfile.TemporaryDirectory(prefix="nosarch-pkg-tool-src-", dir=SCRATCH_DIR) as tmpdir:
        shutil.copytree(package_dir, tmpdir, dirs_exist_ok=True)

        mode = 0o777
        for root, dirs, files in os.walk(tmpdir):
            for name in dirs + files:
                os.chmod(os.path.join(root, name), mode)
        os.chmod(tmpdir, mode)

        yield Path(tmpdir)


def sweep_scratch(min_age_s: float = 60 * 60 * 24) -> list[str]:
    """Removes this tool's leftover scratch directories under SCRATCH_DIR, self-healing after a killed run.

    Normal runs delete their scratch through context managers even when a build fails, so anything left behind
    means the process was killed mid-build (`/var/tmp` is not auto-cleaned at reboot). Only directories that
    have been untouched for a day are removed, so a concurrent run can never lose its live scratch.
    """
    if not os.path.isdir(SCRATCH_DIR):
        return []

    removed: list[str] = []
    now: float = time.time()

    for entry in Path(SCRATCH_DIR).glob("nosarch-pkg-tool-*"):
        try:
            stale: bool = now - entry.lstat().st_mtime >= min_age_s
        except FileNotFoundError:
            continue  # a concurrent invocation swept it first

        if stale and entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(str(entry))

    return removed


def package_dirs(only: list[str]) -> list[Path]:
    """Every directory under `packages/` holding a PKGBUILD."""
    if not PACKAGES_DIR.is_dir():
        return []

    found: list[Path] = sorted(entry for entry in PACKAGES_DIR.iterdir() if (entry / "PKGBUILD").is_file())

    if only:
        found = [entry for entry in found if entry.name in only]

    return found


def read_srcinfo(package_dir: Path) -> dict[str, list[str]]:
    """
    Parses a PKGBUILD's metadata via `makepkg --printsrcinfo`.

    Values are collected per key, since keys such as `depends` and `sha256sums` can repeat.
    """
    with _buildable_copy(package_dir) as build_dir:
        completed: subprocess.CompletedProcess[str] = subprocess.run(
            ["makepkg", "--printsrcinfo"],
            cwd=build_dir,
            capture_output=True,
            text=True,
            check=True,
            preexec_fn=_drop_to_nobody if _running_as_root() else None,
        )

    fields: dict[str, list[str]] = {}

    for line in completed.stdout.splitlines():
        if "=" not in line:
            continue

        key, _, value = line.partition("=")
        fields.setdefault(key.strip(), []).append(value.strip())

    return fields


def read_upstream(package_dir: Path) -> Upstream | None:
    """
    Reads a package's `upstream.json`, if present.

    Raises `ValueError` when the file is not valid metadata.
    """
    path: Path = package_dir / UPSTREAM_FILE

    if not path.is_file():
        return None

    try:
        data: Any = json.loads(path.read_text())
    except json.JSONDecodeError as error:
        raise ValueError(f"{UPSTREAM_FILE} is not valid JSON: {error}") from error

    if not isinstance(data, dict):
        raise ValueError(f"{UPSTREAM_FILE} must contain a JSON object")

    data = {key: value for key, value in data.items() if key != "$schema"}

    kind: Any = data.get("kind")

    if kind not in UPSTREAM_KINDS:
        raise ValueError(f"unknown 'kind' {kind!r} (expected one of: {', '.join(UPSTREAM_KINDS)})")

    if kind == "github":
        repo: Any = data.get("repo")
        parts: list[str] = repo.split("/") if isinstance(repo, str) else []

        if len(parts) != 2 or not all(parts):
            raise ValueError("'github' needs a 'repo' of the form '<owner>/<name>'")

        return Upstream(kind=kind, url=f"https://api.github.com/repos/{repo}/releases/latest", repo=repo)

    url: Any = data.get("url")

    if not isinstance(url, str) or not url:
        raise ValueError(f"'{kind}' needs a 'url'")

    if kind == "text":
        return Upstream(kind=kind, url=url)

    key: str = "selector" if kind == "json" else "pattern"
    selector: Any = data.get(key)

    if not isinstance(selector, str) or not selector:
        raise ValueError(f"'{kind}' needs a '{key}'")

    return Upstream(kind=kind, url=url, selector=selector)


class _HttpSession:
    """
    Reuses keep-alive connections per (scheme, host, port).

    One session per thread so parallel package checks do not share a connection.
    """

    def __init__(self) -> None:
        self._connections: dict[tuple[str, str, int], http.client.HTTPConnection] = {}

    def _drop(self, key: tuple[str, str, int]) -> None:
        conn = self._connections.pop(key, None)

        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    def _connection(self, scheme: str, host: str, port: int) -> http.client.HTTPConnection:
        key = (scheme, host, port)
        conn = self._connections.get(key)

        if conn is not None:
            return conn

        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=HTTP_TIMEOUT)
        elif scheme == "http":
            conn = http.client.HTTPConnection(host, port, timeout=HTTP_TIMEOUT)
        else:
            raise ValueError(f"unsupported URL scheme '{scheme}'")

        self._connections[key] = conn
        return conn

    def _get_once(
        self, key: tuple[str, str, int], path: str, headers: dict[str, str]
    ) -> tuple[http.client.HTTPResponse, bytes]:
        """
        One GET, retrying once when the pooled connection turns out to be dead.

        The server may close a keep-alive connection while it sits idle in the pool; its next
        use then fails right away. Dropping it and retrying on a fresh connection turns that
        into an ordinary response instead of a failed package lookup.
        """
        for attempt in (0, 1):
            try:
                scheme, host, port = key
                conn = self._connection(scheme, host, port)
                conn.request("GET", path, headers=headers)
                response: http.client.HTTPResponse = conn.getresponse()
                return response, response.read()
            except STALE_CONNECTION_ERRORS as error:
                self._drop(key)

                if attempt == 0:
                    continue

                raise error from None
            except (http.client.HTTPException, OSError, TimeoutError, ssl.SSLError):
                self._drop(key)
                raise

        raise RuntimeError("unreachable: the retry loop always returns or raises")

    def get(self, url: str) -> str:
        current: str = url

        for _ in range(HTTP_MAX_REDIRECTS):
            parsed = urlparse(current)

            if parsed.scheme not in ("http", "https"):
                raise ValueError(f"unsupported URL scheme '{parsed.scheme}'")

            host: str | None = parsed.hostname

            if host is None:
                raise ValueError(f"URL has no host: {url}")

            port: int = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
            path: str = parsed.path or "/"

            if parsed.query:
                path = f"{path}?{parsed.query}"

            key: tuple[str, str, int] = (parsed.scheme, host, port)
            headers: dict[str, str] = {"User-Agent": USER_AGENT, "Connection": "keep-alive"}

            token: str = os.environ.get("GITHUB_TOKEN", "").strip()
            if token and host == "api.github.com":
                headers["Authorization"] = f"Bearer {token}"

            response, body = self._get_once(key, path, headers)

            if 300 <= response.status < 400:
                location: str | None = response.getheader("Location")

                if not location:
                    raise urllib.error.HTTPError(
                        current, response.status, response.reason, response.headers, None
                    )

                current = urljoin(current, location)
                continue

            if response.status >= 400:
                self._drop(key)
                raise urllib.error.HTTPError(
                    current, response.status, response.reason, response.headers, io.BytesIO(body)
                )

            charset: str = response.headers.get_content_charset(failobj="utf-8")
            return body.decode(charset)

        raise ValueError(f"too many redirects for {url}")


_thread_http_sessions: threading.local = threading.local()


def _http_session() -> _HttpSession:
    session: _HttpSession | None = getattr(_thread_http_sessions, "session", None)

    if session is None:
        session = _HttpSession()
        _thread_http_sessions.session = session

    return session


def fetch(url: str) -> str:
    """GETs a URL and returns the body as text."""
    return _http_session().get(url)


def fetch_github_tags(directories: list[Path]) -> dict[str, str]:
    """
    The latest release tag of every `github` upstream among `directories`, in one GraphQL request.

    This is only a shortcut. A repository missing from the result (no token, request failed, no release) is looked
    up on its own through the REST API, which also produces the error message for it.
    """
    token: str = os.environ.get("GITHUB_TOKEN", "").strip()

    if not token:
        return {}

    repos: list[str] = []

    for directory in directories:
        try:
            upstream: Upstream | None = read_upstream(directory)
        except ValueError:
            continue  # reported by the package's own check

        if upstream is not None and upstream.repo is not None:
            repos.append(upstream.repo)

    if not repos:
        return {}

    declarations: list[str] = []
    selections: list[str] = []
    variables: dict[str, str] = {}

    for index, repo in enumerate(repos):
        variables[f"owner{index}"], variables[f"name{index}"] = repo.split("/")
        declarations.append(f"$owner{index}: String!, $name{index}: String!")
        selections.append(
            f"repo{index}: repository(owner: $owner{index}, name: $name{index}) {{ latestRelease {{ tagName }} }}"
        )

    query: str = f"query({', '.join(declarations)}) {{ {' '.join(selections)} }}"
    request = urllib.request.Request(
        GITHUB_GRAPHQL_URL,
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
    )

    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            data: Any = json.load(response).get("data") or {}
    except NETWORK_ERRORS + (ValueError,):
        return {}

    tags: dict[str, str] = {}

    for index, repo in enumerate(repos):
        release: Any = (data.get(f"repo{index}") or {}).get("latestRelease")

        if release:
            tags[repo] = release["tagName"]

    return tags


def upstream_version(upstream: Upstream, body: str | None = None) -> str:
    """Resolves the current upstream version. Raises `ValueError` if it cannot."""
    if body is None:
        body = fetch(upstream.url)

    return upstream_version_from_body(upstream, body)


def upstream_version_from_body(upstream: Upstream, body: str) -> str:
    """Parses an upstream version from a response body already fetched."""
    if upstream.kind == "github":
        tag: Any = json.loads(body).get("tag_name")

        if not isinstance(tag, str):
            raise ValueError("release JSON has no 'tag_name'")

        return tag.lstrip("v")

    if upstream.kind == "json":
        assert upstream.selector is not None
        value: Any = json.loads(body)

        for key in upstream.selector.split("."):
            if not isinstance(value, dict) or key not in value:
                raise ValueError(f"JSON has no key '{upstream.selector}'")
            value = value[key]

        if not isinstance(value, (str, int, float)):
            raise ValueError(f"'{upstream.selector}' is not a scalar")

        return str(value)

    if upstream.kind == "text":
        # The body is a bare version string. Take the first line (strip surrounding whitespace).
        lines: list[str] = body.strip().splitlines()

        if not lines:
            raise ValueError("body is empty")

        return lines[0].strip()

    if upstream.kind == "regex":
        assert upstream.selector is not None
        match: re.Match[str] | None = re.search(upstream.selector, body)

        if match is None or not match.groups():
            raise ValueError(f"pattern '{upstream.selector}' matched nothing")

        return match.group(1)

    raise ValueError(f"unknown upstream kind '{upstream.kind}'")


def check_fields(package_dir: Path, fields: dict[str, list[str]]) -> tuple[list[str], list[str]]:
    """
    Structural checks that need neither the network nor a build.

    Returns (problems, warnings).
    """
    problems: list[str] = []
    warnings: list[str] = []

    names: list[str] = fields.get("pkgname", [])

    if package_dir.name not in names:
        problems.append(f"directory is named '{package_dir.name}' but PKGBUILD builds {names or ['nothing']}")

    for field in REQUIRED_FIELDS:
        if not fields.get(field):
            problems.append(f"missing '{field}'")

    sources: list[str] = fields.get("source", [])
    checksums: list[str] = []

    # Any of the supported digests is fine, but exactly one kind should be used.
    digests: list[str] = [key for key in fields if key.endswith("sums")]

    for key in digests:
        checksums.extend(fields[key])

    if sources and not digests:
        problems.append("sources are declared without any checksums")

    if len(digests) > 1:
        warnings.append(f"multiple checksum types declared: {', '.join(sorted(digests))}")

    if sources and checksums and len(sources) != len(checksums):
        problems.append(f"{len(sources)} source(s) but {len(checksums)} checksum(s)")

    for source, checksum in zip(sources, checksums):
        url: str = source.partition("::")[2] or source

        if checksum.upper() == "SKIP" and url.startswith(REMOTE_SOURCE_PREFIXES):
            problems.append(f"remote source is unpinned (checksum is SKIP): {url}")

        if url.startswith("http://"):
            warnings.append(f"source is fetched over plain HTTP: {url}")

    if "any" not in fields.get("arch", []) and not fields.get("pkgver"):
        problems.append("missing 'pkgver'")

    return problems, warnings


def namcap_rules() -> set[str]:
    """Every rule name namcap knows about, from `namcap --list` (cached for the process)."""
    global _NAMCAP_ALL_RULES

    if _NAMCAP_ALL_RULES is not None:
        return _NAMCAP_ALL_RULES

    completed: subprocess.CompletedProcess[str] = subprocess.run(
        ["namcap", "--list"], capture_output=True, text=True, check=False
    )

    _NAMCAP_ALL_RULES = {match.group(1) for match in NAMCAP_RULE_PATTERN.finditer(completed.stdout)}
    return _NAMCAP_ALL_RULES


def active_namcap_rules() -> list[str]:
    """namcap rules to run, excluding noise we cannot fix on repackaged binaries."""
    global _NAMCAP_ACTIVE_RULES

    if _NAMCAP_ACTIVE_RULES is not None:
        return _NAMCAP_ACTIVE_RULES

    rules: set[str] = namcap_rules() - set(NAMCAP_EXCLUDED_RULES)
    _NAMCAP_ACTIVE_RULES = sorted(rules)
    return _NAMCAP_ACTIVE_RULES


def run_namcap(target: Path) -> list[str]:
    """Runs namcap against a PKGBUILD or a built package, minus the expected noise."""
    # namcap's own `--exclude` drops only the *last* rule in the list: it calls
    # `active_modules.update(modules)` inside the per-rule loop, re-adding
    # everything it just removed (see /usr/lib/python3*/site-packages/namcap.py).
    # `--rules` has no such bug, so select the complement instead.
    rules: list[str] = active_namcap_rules()

    if not rules:
        return ["could not determine namcap's rule list"]

    completed: subprocess.CompletedProcess[str] = subprocess.run(
        ["namcap", f"--rules={','.join(rules)}", str(target)], capture_output=True, text=True, check=False
    )

    findings: list[str] = []

    for line in completed.stdout.splitlines():
        stripped: str = line.strip()

        # namcap reports at three levels; only E is actionable here.
        if not stripped or " E: " not in stripped:
            continue

        # Every line is prefixed with the file namcap was given and the package
        # name, both of which the report header already shows.
        findings.append(f"namcap: {stripped.partition(' E: ')[2]}")

    return findings


def build_and_audit(package_dir: Path, quiet: bool = False, srcdest: Path | None = None) -> list[str]:
    """
    Builds the package into a scratch directory and runs namcap on the result.

    This is the only way to get namcap's `depends` analysis, which is what
    catches a PKGBUILD that under- or over-declares its dependencies.

    `srcdest` holds sources that are already downloaded, so they are not fetched a second time.
    """
    if not quiet:
        print("[VALIDATE] building (this can take a while)...", flush=True)

    with (
        _buildable_copy(package_dir) as build_dir,
        tempfile.TemporaryDirectory(prefix="nosarch-pkg-tool-out-", dir=SCRATCH_DIR) as scratch,
    ):
        # `nobody` needs write access to wherever the build writes output, same as the source copy above.
        if _running_as_root():
            os.chmod(scratch, 0o777)

        completed: subprocess.CompletedProcess[str] = subprocess.run(
            ["makepkg", "--force", "--clean", "--nodeps"],
            cwd=build_dir,
            capture_output=True,
            text=True,
            check=False,
            env={
                # Point temp-creating tools at /var/tmp as well, so heavy temps never land on the tmpfs.
                "PKGDEST": scratch,
                "SRCDEST": str(srcdest) if srcdest else scratch,
                # The package is only audited and then thrown away, so compressing it is wasted time.
                "PKGEXT": ".pkg.tar",
                "BUILDDIR": scratch,
                "TMPDIR": "/var/tmp",
                "PATH": "/usr/bin",
                "HOME": scratch,
            },
            preexec_fn=_drop_to_nobody if _running_as_root() else None,
        )

        if completed.returncode != 0:
            tail: str = "\n".join(completed.stderr.strip().splitlines()[-5:])
            return [f"build failed:\n{tail}"]

        built: list[Path] = sorted(Path(scratch).glob("*.pkg.tar*"))

        if not built:
            return ["build produced no package file"]

        findings: list[str] = []

        for package_file in built:
            findings.extend(run_namcap(package_file))

        return findings


def validate_package(
    package_dir: Path, build: bool, have_namcap: bool, quiet: bool = False, srcdest: Path | None = None
) -> Result:
    """Runs every enabled correctness check against one package directory."""
    result: Result = Result(name=package_dir.name)

    if not quiet:
        print("[VALIDATE] parsing PKGBUILD...", flush=True)

    try:
        fields: dict[str, list[str]] = read_srcinfo(package_dir)
    except subprocess.CalledProcessError as error:
        tail: str = "\n".join(error.stderr.strip().splitlines()[-5:])
        result.problems.append(f"PKGBUILD does not parse:\n{tail}")
        return result
    except OSError:
        result.problems.append("could not run 'makepkg' (is pacman's base-devel installed?)")
        return result

    versions: list[str] = fields.get("pkgver", [])
    result.current_version = versions[0] if versions else None

    problems, warnings = check_fields(package_dir, fields)
    result.problems.extend(problems)
    result.warnings.extend(warnings)

    if have_namcap:
        if not quiet:
            print("[VALIDATE] running namcap...", flush=True)
        result.problems.extend(run_namcap(package_dir / "PKGBUILD"))

        if build:
            result.problems.extend(build_and_audit(package_dir, quiet=quiet, srcdest=srcdest))

    return result


def refresh_package(package_dir: Path, quiet: bool = False, github_tags: dict[str, str] | None = None) -> Result:
    """Compares one package's `pkgver` against its declared upstream."""
    result: Result = Result(name=package_dir.name)

    if not quiet:
        print("[REFRESH] parsing PKGBUILD...", flush=True)

    try:
        fields: dict[str, list[str]] = read_srcinfo(package_dir)
    except subprocess.CalledProcessError as error:
        tail: str = "\n".join(error.stderr.strip().splitlines()[-5:])
        result.problems.append(f"PKGBUILD does not parse:\n{tail}")
        return result
    except OSError:
        result.problems.append("could not run 'makepkg' (is pacman's base-devel installed?)")
        return result

    versions: list[str] = fields.get("pkgver", [])
    result.current_version = versions[0] if versions else None

    try:
        upstream: Upstream | None = read_upstream(package_dir)
    except ValueError as error:
        result.problems.append(f"upstream metadata is broken: {error}")
        return result

    if upstream is None:
        result.warnings.append(f"no {UPSTREAM_FILE}, cannot check freshness")
        return result

    if not quiet:
        print("[REFRESH] checking upstream version...", flush=True)

    tag: str | None = (github_tags or {}).get(upstream.repo or "")

    try:
        result.upstream_version = tag.lstrip("v") if tag else upstream_version(upstream)
    except NETWORK_ERRORS as error:
        result.warnings.append(f"upstream lookup failed: {error}")
    except (ValueError, json.JSONDecodeError) as error:
        result.problems.append(f"upstream version could not be read: {error}")

    return result


# ---------------------------------------------------------------------------
# update helpers
# ---------------------------------------------------------------------------


def _pkgver(text: str) -> str | None:
    match: re.Match[str] | None = re.search(r"^pkgver=(\S+)$", text, flags=re.MULTILINE)
    return match.group(1) if match else None


def _set_field(text: str, key: str, value: str) -> str:
    updated, count = re.subn(rf"^{key}=\S+$", f"{key}={value}", text, count=1, flags=re.MULTILINE)
    return updated if count else text


def _tokenize(url: str) -> list[str]:
    return [token for token in re.split(r"[^0-9A-Za-z]+", url) if token]


def _download_filename(url: str) -> str | None:
    """
    The file this URL fetches, or None when the URL is a directory prefix.

    A `file=` query value wins over the last path segment. That is how Muse Code
    names `muse-x86-linux` and `manifest.json` on the same download endpoint.
    """
    parsed = urlparse(url)
    query_file: str = parse_qs(parsed.query).get("file", [""])[0]

    if query_file:
        return query_file

    if parsed.path.endswith("/"):
        return None

    name: str = unquote(parsed.path.rsplit("/", 1)[-1])
    return name or None


def _same_download_name(old: str, new: str, variables: dict[str, str]) -> bool:
    """
    True when two URLs name the same file.

    A `_commit` (or similar) embedded in the name may differ. A different token
    count is a different file: `muse-x86-linux` is not `manifest.json`.
    """
    if old == new:
        return True

    old_tokens: list[str] = _tokenize(old)
    new_tokens: list[str] = _tokenize(new)

    if len(old_tokens) != len(new_tokens):
        return False

    values: set[str] = set(variables.values())

    return all(left == right or left in values for left, right in zip(old_tokens, new_tokens))


def _flatten_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _flatten_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _flatten_strings(item)


def _pkgbuild_variables(text: str) -> dict[str, str]:
    """Simple top-level `_name=value` assignments, e.g. `_commit=abc123`."""
    variables: dict[str, str] = {}

    for match in re.finditer(r"^(?P<name>_\w+)=['\"]?(?P<value>[^'\"\s]+)['\"]?$", text, flags=re.MULTILINE):
        variables[match.group("name")] = match.group("value")

    return variables


def _sync_json_variables(
    text: str, fields: dict[str, list[str]], upstream: Upstream, body: str | None = None
) -> tuple[str, list[str], list[str]]:
    """
    Best-effort sync of extra variables (like `_commit`) a `json` endpoint embeds
    in its download URLs. Returns (new_text, synced, manual_notes).

    Each source URL the PKGBUILD evaluates to is matched against the URL fields of
    the endpoint response. A segment that changed between them is either a variable
    we can rewrite (`_name`'s old value was that segment) or something to do by hand.

    A URL that names a different file is not a candidate. Muse Code's channel JSON
    only carries `manifest.json`, beside the `muse-x86-linux` binary the PKGBUILD
    fetches; pairing those two reports a filename change that did not happen.
    """
    try:
        if body is None:
            body = fetch(upstream.url)
        data: Any = json.loads(body)
    except NETWORK_ERRORS + (ValueError,) as error:
        return text, [], [f"could not re-fetch endpoint to sync extra variables: {error}"]

    new_urls: list[str] = [value for value in _flatten_strings(data) if value.startswith(("http://", "https://"))]

    if not new_urls:
        return text, [], []

    synced: list[str] = []
    manual: list[str] = []
    variables: dict[str, str] = _pkgbuild_variables(text)

    for source in fields.get("source", []):
        old_url: str = source.partition("::")[2] or source

        if not old_url.startswith(("http://", "https://")):
            continue

        old_tokens: list[str] = _tokenize(old_url)
        old_name: str | None = _download_filename(old_url)

        best: str | None = None
        best_score: int = 0

        for candidate in new_urls:
            new_name: str | None = _download_filename(candidate)

            # A directory prefix has no filename; keep it so a `_commit` in the path still syncs.
            if (
                old_name is not None
                and new_name is not None
                and not _same_download_name(old_name, new_name, variables)
            ):
                continue

            score: int = sum(1 for old, new in zip(old_tokens, _tokenize(candidate)) if old == new)

            if score > best_score:
                best, best_score = candidate, score

        # Pair on host + at least a couple of path segments matching, else this is not
        # the same fetch. A pure prefix match (endpoint trims the file name off) needs no sync.
        if best is None or best_score < 4:
            continue

        # A variable whose value contains a separator (Devin's two-part `_commit`)
        # tokenizes into several segments and shifts the positional comparison below.
        # Such a value is one whole path segment, so sync it using the segment before
        # it as an anchor instead of by token position.
        synced_segment: bool = False

        for name, value in variables.items():
            if "-" not in value or value not in old_url:
                continue

            anchor: str = old_url[: old_url.index(value)].rstrip("/").rsplit("/", 1)[-1] + "/"

            if not anchor.strip("/"):
                continue

            start: int = best.find(anchor)

            if start < 0:
                continue

            start += len(anchor)
            end: int = best.find("/", start)

            if end < 0:
                end = len(best)

            new_value: str = best[start:end]

            if not new_value or new_value == value:
                continue

            text = re.sub(rf"^{name}=.*$", f"{name}={new_value}", text, count=1, flags=re.MULTILINE)
            variables[name] = new_value
            synced.append(f"{name}={new_value}")
            synced_segment = True

        if synced_segment:
            continue

        for old, new in zip(old_tokens, _tokenize(best)):
            if old == new:
                continue

            name: str | None = next((n for n, value in variables.items() if value == old), None)

            if name is not None:
                text = re.sub(rf"^{name}=.*$", f"{name}={new}", text, count=1, flags=re.MULTILINE)
                variables[name] = new
                synced.append(f"{name}={new}")
            else:
                manual.append(f"URL segment '{old}' is now '{new}' but no variable holds the old value")

    return text, synced, manual


def _merge_checksums(before: str, after: str) -> str:
    """
    Keep `before`'s text but swap in the checksum values `updpkgsums` computed in
    `after`. updpkgsums rewrites every sums array in its own style; the repo pins each
    package's formatting instead.

    Arch-specific arrays (`sha256sums_x86_64`, `sha256sums_aarch64`) are separate
    assignments. Each one has to be updated, or a version bump keeps the previous
    tarball's digest and `makepkg` rejects the new source.
    """
    block: re.Pattern[str] = re.compile(
        r"^(?P<name>[A-Za-z0-9]+sums(?:_[A-Za-z0-9_]+)?)=\((?P<body>.*?)\)",
        re.DOTALL | re.MULTILINE,
    )
    new_blocks: dict[str, re.Match[str]] = {match.group("name"): match for match in block.finditer(after)}

    if not new_blocks:
        return after

    before_names: set[str] = {match.group("name") for match in block.finditer(before)}

    # updpkgsums added a sums array the PKGBUILD did not have. Splicing it in would
    # drop the formatting of every other array, so take the rewritten file.
    if not set(new_blocks) <= before_names:
        return after

    def swap(match: re.Match[str]) -> str:
        updated: re.Match[str] | None = new_blocks.get(match.group("name"))

        if updated is None:
            return match.group(0)

        old_entries: list[str] = re.findall(r"['\"]([^'\"]+)['\"]", match.group("body"))
        new_entries: list[str] = re.findall(r"['\"]([^'\"]+)['\"]", updated.group("body"))

        if len(old_entries) != len(new_entries) or not old_entries:
            return updated.group(0)

        fresh: Iterator[str] = iter(new_entries)
        new_body: str = re.sub(
            r"(['\"])[^'\"]+\1", lambda entry: entry.group(1) + next(fresh) + entry.group(1), match.group("body")
        )
        return f"{match.group('name')}=({new_body})"

    return block.sub(swap, before)


def remove_leftovers(directory: Path, known_entries: set[str]) -> None:
    """Deletes files that appeared in a package directory during an update."""
    for entry in set(os.listdir(directory)) - known_entries - {"PKGBUILD"}:
        leftover: Path = directory / entry
        if leftover.is_file():
            leftover.unlink()


def revert_package(directory: Path, original: str, known_entries: set[str]) -> None:
    """Restores a package directory to its pre-update state, without git."""
    (directory / "PKGBUILD").write_text(original)
    remove_leftovers(directory, known_entries)


def update_package(
    directory: Path, dry_run: bool, quiet: bool, srcdest: Path, github_tags: dict[str, str]
) -> Result:
    """
    Outcome: "current" | "updated" | "skipped" | "needs-manual" | "failed".
    Prints its own progress and notes. The caller prints the end summary.
    """
    name: str = directory.name

    def say(message: str, *, always: bool = False) -> None:
        if _JSON_MODE:
            return
        if always or not quiet:
            print(f"[UPDATE] {name}: {message}", flush=True)

    pkgbuild: Path = directory / "PKGBUILD"
    original: str = pkgbuild.read_text()
    known_entries: set[str] = set(os.listdir(directory))

    seconds: dict[str, float] = {}

    def finish(outcome: str, problems: list[str] | None = None, warnings: list[str] | None = None) -> Result:
        return Result(name=name, outcome=outcome, problems=problems or [], warnings=warnings or [], seconds=seconds)

    try:
        upstream: Upstream | None = read_upstream(directory)
    except ValueError as error:
        message = f"upstream metadata is broken: {error}"
        say(message, always=True)
        return finish("failed", problems=[message])

    if upstream is None:
        say(f"no {UPSTREAM_FILE}, skipping")
        return finish("skipped")

    upstream_body: str | None = None
    tag: str | None = github_tags.get(upstream.repo or "")

    try:
        if tag:
            upstream_ver: str = tag.lstrip("v")
        else:
            upstream_body = fetch(upstream.url)
            upstream_ver = upstream_version_from_body(upstream, upstream_body)
    except NETWORK_ERRORS as error:
        message = f"upstream lookup failed: {error}"
        say(message, always=True)
        return finish("needs-manual", problems=[message])
    except (ValueError, json.JSONDecodeError) as error:
        message = f"upstream version could not be read: {error}"
        say(message, always=True)
        return finish("failed", problems=[message])

    current: str | None = _pkgver(original)

    if current is None:
        message = "no 'pkgver=' line found"
        say(message, always=True)
        return finish("failed", problems=[message])

    if vercmp(current, upstream_ver) >= 0:
        say(f"current at {current}")
        return finish("current")

    say(f"{current} -> {upstream_ver}")

    if dry_run:
        say(f"would set pkgver={upstream_ver}, reset pkgrel, refresh checksums")
        return finish("updated")


    # An endpoint may hand back a version with dashes (`2026.10.01-e373342`) while
    # pkgver carries dots (`2026.10.01.e373342`). Try the raw form first (it may be what
    # the URL templates expect), then the dotted form.
    candidates: list[str] = [upstream_ver]

    if "-" in upstream_ver:
        candidates.append(upstream_ver.replace("-", "."))

    last_error: str = "no candidate applied"

    for candidate in candidates:
        text: str = _set_field(original, "pkgver", candidate)
        text = _set_field(text, "pkgrel", "1")
        pkgbuild.write_text(text)

        try:
            fields: dict[str, list[str]] = read_srcinfo(directory)
        except (subprocess.CalledProcessError, OSError) as error:
            last_error = f"PKGBUILD does not parse with pkgver={candidate}: {error}"
            continue

        manual_notes: list[str] = []

        if upstream.kind == "json":
            text, synced, manual = _sync_json_variables(text, fields, upstream, body=upstream_body)

            for note in manual:
                say(note, always=True)
                manual_notes.append(note)

            if synced:
                say(f"synced extra variables: {', '.join(synced)}")
                pkgbuild.write_text(text)

                try:
                    fields = read_srcinfo(directory)
                except (subprocess.CalledProcessError, OSError) as error:
                    last_error = f"PKGBUILD does not parse after syncing variables: {error}"
                    continue

        # Sources land outside the package directory, where the validation build picks them up again. Start empty,
        # so a failed candidate cannot leave a same-named file behind for the next one.
        shutil.rmtree(srcdest, ignore_errors=True)
        srcdest.mkdir(parents=True)
        started: float = time.monotonic()

        sums: subprocess.CompletedProcess[str] = subprocess.run(
            ["updpkgsums"],
            cwd=directory,
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "SRCDEST": str(srcdest)},
        )

        remove_leftovers(directory, known_entries)
        seconds["checksums"] = round(time.monotonic() - started, 1)

        if sums.returncode != 0:
            tail: str = "\n".join(sums.stderr.strip().splitlines()[-5:])
            last_error = f"updpkgsums failed (the URL shape probably changed):\n{tail}"
            continue

        pkgbuild.write_text(_merge_checksums(text, pkgbuild.read_text()))

        return finish("updated", warnings=manual_notes)

    revert_package(directory, original, known_entries)
    say("restored the original PKGBUILD", always=True)
    say(last_error, always=True)
    return finish("failed", problems=[last_error])



# ---------------------------------------------------------------------------
# reports
# ---------------------------------------------------------------------------


def _print_result_block(step: str, result: Result, status: str, quiet: bool) -> None:
    if quiet and not (result.has_errors or result.has_warnings):
        return

    print(f"[{step}] {result.name:<28} {status}")

    for problem in result.problems:
        for line in problem.splitlines():
            print(f"[{step}]     ERROR: {line}")

    for warning in result.warnings:
        print(f"[{step}]     warning: {warning}")


def report_validate(results: list[Result], quiet: bool) -> None:
    for result in results:
        status: str = "INVALID" if result.problems else f"ok        {result.current_version}"
        _print_result_block("VALIDATE", result, status, quiet)


def report_refresh(results: list[Result], quiet: bool) -> None:
    for result in results:
        if result.outdated:
            status: str = f"OUTDATED  {result.current_version} -> {result.upstream_version}"
        elif result.problems:
            status = "INVALID"
        elif result.upstream_version is not None:
            status = f"ok        {result.current_version} (current)"
        else:
            status = f"ok        {result.current_version}"

        _print_result_block("REFRESH", result, status, quiet)


def _env_truthy(name: str) -> bool:
    value: str = os.environ.get(name, "").strip().lower()
    return value in ("1", "true", "yes", "on")


def _parallel_workers(count: int, heavy: bool = False) -> int:
    if count <= 1:
        return 1

    env: str = "NOSARCH_BUILD_PARALLEL" if heavy else "NOSARCH_PARALLEL"
    # Light work mostly waits on the network, so it can outnumber the cores.
    default: int = 2 if heavy else max(8, os.cpu_count() or 1)

    try:
        limit: int = int(os.environ.get(env, str(default)))
    except ValueError:
        limit = default

    limit = max(1, limit)

    return min(count, limit)


def map_package_dirs(
    directories: list[Path],
    worker: Callable[[Path], T],
    label: str,
    quiet: bool,
    heavy: bool = False,
) -> list[T]:
    """
    Runs `worker` on each package directory.

    Independent packages are checked concurrently so `makepkg` and network I/O can overlap.
    """
    if len(directories) <= 1:
        results: list[T] = []

        for index, directory in enumerate(directories, start=1):
            if not quiet:
                print(f"[{label}] Checking {directory.name} ({index}/{len(directories)})...", flush=True)
            results.append(worker(directory))

        return results

    workers: int = _parallel_workers(len(directories), heavy=heavy)

    if not quiet:
        print(f"[{label}] Checking {len(directories)} package(s) ({workers} at a time)...", flush=True)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(worker, directories))


def _should_validate_after_update(updated: list[Path], dry_run: bool, quiet: bool) -> bool:
    if dry_run or not updated:
        return False

    if _env_truthy("NOSARCH_VALIDATE_AFTER_UPDATE"):
        return True

    if quiet or not sys.stdin.isatty():
        return False

    names: str = ", ".join(directory.name for directory in updated)

    try:
        answer: str = input(
            f"[UPDATE] Validate {len(updated)} updated package(s) with a full build? [{names}] [y/N] "
        )
    except EOFError:
        return False

    return answer.strip().lower() in ("y", "yes")


def validate_directories(directories: list[Path], build: bool, quiet: bool) -> int:
    """Runs validate on the given package directories. Returns an exit status."""
    if not directories:
        return EXIT_OK

    have_namcap: bool = shutil.which("namcap") is not None

    if not quiet:
        if not have_namcap:
            print("[VALIDATE] WARNING: namcap is not installed, skipping PKGBUILD linting.")
            print("[VALIDATE]       Install it with: pacman -S namcap")
        elif not build:
            print("[VALIDATE] NOTE: pass --build to let namcap audit 'depends'.")

    inner_quiet: bool = quiet or len(directories) > 1
    worker = partial(validate_package, build=build, have_namcap=have_namcap, quiet=inner_quiet)
    results: list[Result] = map_package_dirs(directories, worker, "VALIDATE", quiet, heavy=build)

    report_validate(results, quiet)

    errored: list[Result] = [result for result in results if result.has_errors]
    warned: list[Result] = [result for result in results if result.has_warnings]

    if errored:
        print(f"[VALIDATE] ERROR: {len(errored)} of {len(results)} custom package(s) will not build.")
    elif warned:
        print(f"[VALIDATE] WARNING: {len(warned)} of {len(results)} custom package(s) need attention.")
    elif not quiet:
        print("[VALIDATE] SUCCESS: All custom packages are valid.")

    return _exit_status(results)


def _combine_exit_status(left: int, right: int) -> int:
    if left == EXIT_ERROR or right == EXIT_ERROR:
        return EXIT_ERROR
    if left == EXIT_WARNING or right == EXIT_WARNING:
        return EXIT_WARNING
    return EXIT_OK


def _exit_status(results: list[Result]) -> int:
    errored: list[Result] = [result for result in results if result.has_errors]
    warned: list[Result] = [result for result in results if result.has_warnings]

    # Errors outrank warnings: a package that cannot build matters more than a package that is only behind upstream.
    if errored:
        return EXIT_ERROR

    if warned:
        return EXIT_WARNING

    return EXIT_OK


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def print_json_report(command: str, results: list[Result], exit_code: int) -> None:
    """Emits one JSON object on stdout containing every package's outcome and messages."""
    report: dict[str, Any] = {
        "command": command,
        "exit_code": exit_code,
        "packages": {result.name: result.to_dict() for result in results},
    }
    print(json.dumps(report, indent=2))


def cmd_validate(args: argparse.Namespace) -> int:
    directories: list[Path] = package_dirs(args.package)

    if not directories:
        if not args.quiet and not args.json:
            print("[VALIDATE] No custom packages found.")
        if args.json:
            print_json_report("validate", [], EXIT_OK)
        return EXIT_OK

    if args.json:
        have_namcap: bool = shutil.which("namcap") is not None
        worker = partial(validate_package, build=args.build, have_namcap=have_namcap, quiet=True)
        results: list[Result] = map_package_dirs(directories, worker, "VALIDATE", True, heavy=args.build)
        status: int = _exit_status(results)
        print_json_report("validate", results, status)
        return status

    return validate_directories(directories, args.build, args.quiet)


def cmd_refresh(args: argparse.Namespace) -> int:
    directories: list[Path] = package_dirs(args.package)

    if not directories:
        if not args.quiet and not args.json:
            print("[REFRESH] No custom packages found.")
        if args.json:
            print_json_report("refresh", [], EXIT_OK)
        return EXIT_OK

    inner_quiet: bool = args.quiet or len(directories) > 1
    worker = partial(refresh_package, quiet=inner_quiet or args.json, github_tags=fetch_github_tags(directories))
    results: list[Result] = map_package_dirs(directories, worker, "REFRESH", args.quiet or args.json)

    if args.json:
        status = _exit_status(results)
        print_json_report("refresh", results, status)
        return status

    report_refresh(results, args.quiet)

    outdated: list[Result] = [result for result in results if result.outdated]
    warned: list[Result] = [result for result in results if result.has_warnings]
    errored: list[Result] = [result for result in results if result.has_errors]

    if errored:
        print(f"[REFRESH] ERROR: {len(errored)} of {len(results)} package(s) could not be validated.")
    elif outdated:
        print(f"[REFRESH] WARNING: {len(outdated)} of {len(results)} package(s) are outdated.")
    elif warned:
        print(f"[REFRESH] WARNING: {len(warned)} of {len(results)} package(s) need attention.")
    elif not args.quiet:
        print("[REFRESH] SUCCESS: All custom packages are current.")

    return _exit_status(results)


def _print_update_summary(grouped: dict[str, list[str]], total: int, dry_run: bool, quiet: bool) -> None:
    """
    One summary of an update run.

    Counts every outcome. Packages that changed, were skipped, need a manual edit, or failed are named
    on their own line so a count is not the only record of which package it was.
    """
    labels: dict[str, str] = {
        "updated": "would update" if dry_run else "updated",
        "current": "current",
        "skipped": "skipped",
        "needs-manual": "needs-manual",
        "failed": "failed",
    }
    order: tuple[str, ...] = ("updated", "current", "skipped", "needs-manual", "failed")

    if not quiet:
        parts: list[str] = [f"{len(grouped[key])} {labels[key]}" for key in order if grouped[key]]
        print(f"[UPDATE] Done: {', '.join(parts)} out of {total} package(s).")

    for key in ("updated", "skipped", "needs-manual", "failed"):
        names: list[str] = grouped[key]

        if names:
            print(f"[UPDATE] {labels[key]}: {', '.join(names)}")


def cmd_update(args: argparse.Namespace) -> int:
    quiet: bool = args.quiet or args.json
    isolate: bool = args.isolate or _env_truthy("NOSARCH_ISOLATE")

    def fail(message: str) -> int:
        if args.json:
            print(json.dumps({"command": "update", "exit_code": EXIT_ERROR, "error": message}, indent=2))
        else:
            print(f"[UPDATE] ERROR: {message}")
        return EXIT_ERROR

    if os.geteuid() == 0:
        return fail("run this as a normal user, not root. makepkg/updpkgsums refuse root, "
                    "and a root edit would change PKGBUILD ownership under your repo.")

    for tool in ("makepkg", "updpkgsums"):
        if shutil.which(tool) is None:
            return fail(f"'{tool}' not found. Install base-devel and pacman-contrib.")

    directories: list[Path] = package_dirs(args.package)

    if not directories:
        if not quiet:
            print("[UPDATE] No custom packages found.")
        if args.json:
            print_json_report("update", [], EXIT_OK)
        return EXIT_OK

    grouped: dict[str, list[str]] = {
        "current": [],
        "updated": [],
        "skipped": [],
        "needs-manual": [],
        "failed": [],
    }
    results: dict[str, Result] = {}
    originals: dict[str, tuple[str, set[str]]] = {
        directory.name: ((directory / "PKGBUILD").read_text(), set(os.listdir(directory)))
        for directory in directories
    }

    github_tags: dict[str, str] = fetch_github_tags(directories)
    have_namcap: bool = shutil.which("namcap") is not None
    # When validation is already asked for, each build starts as soon as its package is updated, instead of after
    # the slowest download. The interactive prompt has to wait for the whole list.
    validate_as_updated: bool = not args.dry_run and _env_truthy("NOSARCH_VALIDATE_AFTER_UPDATE")
    builds: dict[str, Future[Result]] = {}

    with (
        tempfile.TemporaryDirectory(prefix="nosarch-pkg-tool-dl-", dir=SCRATCH_DIR) as downloads,
        ThreadPoolExecutor(max_workers=_parallel_workers(len(directories), heavy=True)) as builders,
    ):

        def validate_updated(directory: Path) -> Result:
            started: float = time.monotonic()
            result = validate_package(
                directory, build=True, have_namcap=have_namcap, quiet=True, srcdest=Path(downloads, directory.name)
            )
            result.seconds["build"] = round(time.monotonic() - started, 1)
            # Free the disk for the builds still to come.
            shutil.rmtree(Path(downloads, directory.name), ignore_errors=True)
            return result

        def run_update(directory: Path) -> tuple[Path, Result]:
            inner_quiet: bool = quiet or len(directories) > 1
            result = update_package(
                directory, args.dry_run, inner_quiet, Path(downloads, directory.name), github_tags
            )

            if isolate and not args.dry_run and result.has_errors:
                original, entries = originals[directory.name]
                revert_package(directory, original, entries)
            elif validate_as_updated and result.outcome == "updated":
                builds[directory.name] = builders.submit(validate_updated, directory)

            return directory, result

        update_results: list[tuple[Path, Result]] = []

        if len(directories) <= 1:
            for index, directory in enumerate(directories, start=1):
                if not quiet:
                    print(f"[UPDATE] Checking {directory.name} ({index}/{len(directories)})...", flush=True)
                update_results.append(run_update(directory))
        else:
            if not quiet:
                print(
                    f"[UPDATE] Checking {len(directories)} package(s) "
                    f"({_parallel_workers(len(directories))} at a time)...",
                    flush=True,
                )
            with ThreadPoolExecutor(max_workers=_parallel_workers(len(directories))) as pool:
                update_results = list(pool.map(run_update, directories))

        for directory, result in update_results:
            assert result.outcome is not None
            grouped[result.outcome].append(directory.name)
            results[directory.name] = result

        if not args.json:
            _print_update_summary(grouped, len(directories), args.dry_run, quiet)

        # Ask (if asked interactively) and build while the downloads still exist.
        updated: list[Path] = [directory for directory, result in update_results if result.outcome == "updated"]

        if not validate_as_updated and _should_validate_after_update(updated, args.dry_run, quiet):
            builds = {directory.name: builders.submit(validate_updated, directory) for directory in updated}

        if builds and not quiet:
            print(f"\n[VALIDATE] Waiting for {len(builds)} build(s)...", flush=True)

        validation: list[Result] = [builds[path.name].result() for path in updated if path.name in builds]

    update_exit: int = EXIT_OK

    if grouped["failed"]:
        update_exit = EXIT_ERROR
    elif grouped["needs-manual"]:
        update_exit = EXIT_WARNING

    if validation:
        if not quiet:
            report_validate(validation, quiet)

        for result in validation:
            package: Result = results[result.name]
            package.problems.extend(result.problems)
            package.warnings.extend(result.warnings)
            package.seconds.update(result.seconds)

            if result.has_errors:
                grouped["updated"].remove(result.name)
                grouped["failed"].append(result.name)
                update_exit = EXIT_ERROR
                if isolate and not args.dry_run:
                    directory = next(d for d in updated if d.name == result.name)
                    original, entries = originals[directory.name]
                    revert_package(directory, original, entries)
                    package.problems.append("reverted after validation failed")

    if args.json:
        print_json_report("update", list(results.values()), update_exit)

    return update_exit


def main() -> int:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(
        prog="custom_pkg_tool.py",
        description="Validates, refreshes (checks for outdated), and updates the PKGBUILDs under packages/.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_shared(sub: argparse.ArgumentParser) -> None:
        _ = sub.add_argument("-p", "--package", action="append", default=[], help="only this package")
        _ = sub.add_argument(
            "-q", "--quiet", action="store_true", help="only print packages that have something to report"
        )
        _ = sub.add_argument("--json", action="store_true", help="print a single JSON report to stdout")

    validate_parser = subparsers.add_parser("validate", help="check PKGBUILDs for correctness")
    add_shared(validate_parser)
    _ = validate_parser.add_argument(
        "-b", "--build", action="store_true", help="build each package so namcap can audit depends"
    )

    refresh_parser = subparsers.add_parser("refresh", help="check which packages are outdated")
    add_shared(refresh_parser)

    update_parser = subparsers.add_parser("update", help="update outdated packages")
    add_shared(update_parser)
    _ = update_parser.add_argument(
        "-n", "--dry-run", action="store_true", help="print what would change, change nothing"
    )
    _ = update_parser.add_argument(
        "--isolate", action="store_true", help="revert any package that ends in errors"
    )

    args: argparse.Namespace = parser.parse_args()
    global _JSON_MODE
    _JSON_MODE = args.json

    swept: list[str] = sweep_scratch()

    if swept and not args.quiet and not args.json:
        print(f"[SCRATCH] Removed {len(swept)} leftover scratch directory(ies) under {SCRATCH_DIR}.")

    if args.command == "validate":
        return cmd_validate(args)

    if args.command == "refresh":
        return cmd_refresh(args)

    return cmd_update(args)


if __name__ == "__main__":
    sys.exit(main())
