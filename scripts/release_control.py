#!/usr/bin/env python3
# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Publish candidates and promote checked RCs inside the guarded Actions workflow."""

# Keep the audited engine self-contained when vendored into application repos.
# Lazy versioning imports call back into this engine only after it is initialized.
# pylint: disable=too-many-lines,cyclic-import

from __future__ import annotations

import argparse
import base64
from contextlib import suppress
import contextvars
import hashlib
import importlib.util
import io
import json
import os
import queue
import random
import re
import shutil
import signal
import stat

# Subprocess calls below use argument vectors with shell=False.
import subprocess  # nosec B404
import sys
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, NamedTuple, NoReturn, TypedDict, cast
from urllib.parse import parse_qs, quote, unquote, urlsplit

if __package__:
    from .async_process import (
        CLEANUP_TIMEOUT_SECONDS, ProcessCleanupError, ProcessOutputLimit, ProcessResult, ProcessTimeout,
        _decode_supervisor_status, _kill_owned_process, _launch_supervised_process,
        _process_has_exited, _require_nonreaping_wait_support,
        resolve_executable, run_process,
    )
else:
    try:
        from async_process import (
            CLEANUP_TIMEOUT_SECONDS, ProcessCleanupError, ProcessOutputLimit, ProcessResult, ProcessTimeout,
            _decode_supervisor_status, _kill_owned_process, _launch_supervised_process,
            _process_has_exited, _require_nonreaping_wait_support,
            resolve_executable, run_process,
        )
    except ImportError:
        # A consumer backport test loads this file by path, so scripts/ is not on sys.path.
        _async_spec = importlib.util.spec_from_file_location(
            "async_process", Path(__file__).resolve().with_name("async_process.py"),
        )
        _async_module = importlib.util.module_from_spec(_async_spec)
        sys.modules.setdefault("async_process", _async_module)
        try:
            _async_spec.loader.exec_module(_async_module)
        except Exception:
            sys.modules.pop("async_process", None)
            raise
        CLEANUP_TIMEOUT_SECONDS = _async_module.CLEANUP_TIMEOUT_SECONDS
        ProcessCleanupError = _async_module.ProcessCleanupError
        ProcessOutputLimit = _async_module.ProcessOutputLimit
        ProcessResult = _async_module.ProcessResult
        ProcessTimeout = _async_module.ProcessTimeout
        _decode_supervisor_status = _async_module._decode_supervisor_status
        _kill_owned_process = _async_module._kill_owned_process
        _launch_supervised_process = _async_module._launch_supervised_process
        _process_has_exited = _async_module._process_has_exited
        _require_nonreaping_wait_support = _async_module._require_nonreaping_wait_support
        resolve_executable = _async_module.resolve_executable
        run_process = _async_module.run_process

WORKFLOW = ".github/workflows/release-pipeline.yml"
GITHUB_HOSTNAME = "github.com"
POSITIVE_INTEGER_PATTERN = r"[1-9]\d*"
MANIFEST = "release-manifest.json"
POLICY = ".release-policy.json"
EVIDENCE = Path(".release-evidence") / MANIFEST
INVALID_EXECUTION_CHECK_RUN_URL = "Invalid execution check-run URL"
CREATE_READBACK_RESPONSE_LIMIT_ERROR = "Create readback response limit exceeded"
_API_READ_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "release_api_read_deadline", default=None,
)


class AssetRestriction(TypedDict):
    suffixes: Sequence[str]
    reason: str


class AssetIdentity(TypedDict):
    size: int
    sha256: str


JSONObject = dict[str, object]
ReleaseSnapshot = tuple[JSONObject, JSONObject, list[JSONObject]]
ASSET_RESTRICTIONS: tuple[AssetRestriction, ...]
ASSET_RESTRICTIONS = ()
RELEASE_SIGNATURES_REQUIRED = False


def verify_required_signatures(directory: Path, repo: str, sha: str) -> None:
    """Fail closed before publication when this reviewed consumer requires signing."""
    if not RELEASE_SIGNATURES_REQUIRED:
        return
    # Only signed consumers vendor this optional verifier, from the same checkout.
    if __package__:
        from .release_signing import read_json, verify  # pylint: disable=import-outside-toplevel
    else:
        from release_signing import read_json, verify  # pylint: disable=import-outside-toplevel

    policy = read_json(Path(POLICY))
    if policy.get("repository") != repo or policy.get("sign_releases") is not True:
        raise ReleaseError("Trusted release-signing policy does not match this repository")
    verify(directory, policy, sha)
VERSION_PATTERN = r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
VERSION_RE = re.compile(VERSION_PATTERN, re.ASCII)
# A cycle opened by the estate's post-release bump pass carries this marker under
# `### Upgrade` and `### Security` until the release owner writes them. Those two are
# judgements - "no migration required" is true or it is not - and a pass that has
# never run the software may not write them, so it names the person who may. A stable
# publish refuses the marker; prerelease channels may ship it, because they publish
# daily and must not stop on a note a human has not written yet.
RELEASE_OWNER_MARKER = "TODO(release-owner)"
# The bump pass writes the placeholder as a line of its own under `### Upgrade` and
# `### Security`. A changelog that names it in a sentence describes the guard rather
# than leaving a note unwritten, and a substring test refused `v0.1.20-rc.4` for
# exactly that sentence.
RELEASE_OWNER_LINE = re.compile(
    r"^[ \t]*" + re.escape(RELEASE_OWNER_MARKER) + r"[ \t]*$", re.MULTILINE)
STABLE_TAG_RE = re.compile("v" + VERSION_PATTERN, re.ASCII)
TAG_RE = re.compile(
    STABLE_TAG_RE.pattern
    + r"(?:-(?:beta|rc)\.[1-9]\d*|-nightly\.\d{14}\.[1-9]\d*\.[1-9]\d*)?",
    re.ASCII,
)
API_PATHS = {
    "GET": (
        r"(?:|tags|releases|environments/release)",
        r"releases/(?:[1-9]\d*(?:/assets)?|assets/[1-9]\d*)",
        "releases/tags/" + TAG_RE.pattern,
        "git/ref/tags/" + TAG_RE.pattern,
        r"actions/runs/[1-9]\d*(?:/artifacts|/attempts/[1-9]\d*/jobs)?",
        r"actions/runs/[1-9]\d*/attempts/[1-9]\d*",
        r"actions/artifacts/[1-9]\d*/zip",
        r"actions/jobs/[1-9]\d*",
        r"contents/\.release-policy\.json\?ref=[0-9a-f]{40}",
        r"contents/CHANGELOG\.md\?ref=[0-9a-f]{40}",
        r"contents/\.github\?ref=[0-9a-f]{40}",
        r"contents/release-version-state\.json\?ref=release-version-state",
        r"git/ref/heads/release-version-state",
        r"git/ref/heads/(?:[A-Za-z0-9_.~-]|%[0-9A-F]{2})+",
        r"actions/workflows/release-pipeline\.yml/runs\?branch=(?:[A-Za-z0-9_.~-]|%[0-9A-F]{2})+&event=push&head_sha=[0-9a-f]{40}&per_page=100",
        r"compare/(?:[0-9a-f]{40}|" + STABLE_TAG_RE.pattern + r")\.\.\.(?:[A-Za-z0-9_.~-]|%[0-9A-F]{2})+",
    ),
    "POST": (r"(?:git/refs|releases)",),
    "PATCH": (r"releases/[1-9]\d*",),
    "PUT": (r"contents/release-version-state\.json",),
    # Removal is limited to the two objects one failed attempt created and
    # published nothing with: the version tag this attempt wrote and the
    # attachment holding its unverified bytes.
    "DELETE": (
        "git/refs/tags/" + TAG_RE.pattern,
        r"releases/assets/[1-9]\d*",
    ),
}
API_MODES = {
    "json": [],
    # Canonical JSON framing prevents a malformed page body from spoofing the
    # next --include HTTP header when a later request fails.
    "pages": ["--paginate", "--jq", "tojson"],
    "asset": ["-H", "Accept: application/octet-stream"],
}
SHA256_PATTERN = r"[0-9a-f]{64}"
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,199}\Z")
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
ASSET_CHUNK_SIZE = 1024 * 1024
ASSET_HTTP_HEADER_LIMIT = 64 * 1024
ASSET_DOWNLOAD_TIMEOUT = 900
ASSET_UPLOAD_TIMEOUT = 900
API_READ_TIMEOUT = 30
API_BINARY_READ_TIMEOUT = 120
API_READ_ATTEMPTS = 3
FINAL_PUBLICATION_READ_TIMEOUT = 12
EXECUTING_RUN_WAIT_SECONDS = 300
SETUP_STEP_EARLY_START_SECONDS = 60
HTTP_HEADER_SEPARATOR = rb"\r?\n\r?\n"
HTTP_HEADERS_MISSING = "GitHub response headers are missing or truncated"
ASSET_DIGEST_PREFIX = "sha256:"
STAGED_ASSET_CHANGED_DURING_RECONCILIATION = "Staged asset changed during upload reconciliation"
COMPACT_SIGNING_UNSUPPORTED = "Compact distribution does not support full-inventory release signing"
RELEASE_ID_LABEL = "release ID"
RUN_ID_LABEL = "run ID"
JOB_START_LABEL = "job start"
CHECKOUT_OR_TEMP_SCOPE = "the checkout or the runner temp directory"


class ReleaseError(RuntimeError):
    """A release precondition failed. No retry should overwrite existing data."""


class GitHubError(ReleaseError):
    """Report a GitHub failure while distinguishing a genuine missing resource."""

    def __init__(self, message: str, not_found: bool = False):
        super().__init__(message)
        self.not_found = not_found


class AmbiguousCreate(GitHubError):
    """Only the original versioned create call may reconcile this outcome."""


class CreateReadback:
    """One bounded, read-only observation after an ambiguous create response.

    No GET retry resets the clock, and no URL supplied by a response is executed.
    Bounds limit accepted response bytes; subprocess capture itself is in memory.
    """

    def __init__(self, repository: str):
        require(bool(REPO_RE.fullmatch(repository)), "Invalid readback repository")
        self.repo = repository
        self.deadline = time.monotonic() + 180
        self.remaining = 64 * 1024 * 1024
        self.calls = 0
        self.repository_id: int | None = None

    def check(self) -> float:
        remaining = self.deadline - time.monotonic()
        require(remaining > 0, "Create readback deadline exceeded")
        return remaining

    def get(self, path: str) -> tuple[object, bytes]:
        """Read an allowed route once, including explicit bounded list pages."""
        ordinary = any(re.fullmatch(p, path, re.ASCII) for p in API_PATHS["GET"])
        page = re.fullmatch(r"releases(?:/[1-9]\d*/assets)?\?per_page=100&page=[1-9]\d*", path)
        require(ordinary or page, "Invalid create readback path")
        require(not any(p in {".", ".."} for p in unquote(path).split("/")),
                "Invalid create readback path")
        require(self.remaining > 0, CREATE_READBACK_RESPONSE_LIMIT_ERROR)
        self.calls += 1
        require(self.calls <= 100, "Create readback request limit exceeded")
        endpoint = f"repos/{self.repo}" + (f"/{path}" if path else "")
        try:
            result = run_process(
                [resolve_executable("gh"), "api", "--hostname", GITHUB_HOSTNAME, "--include",
                 "--method", "GET", "--", endpoint],
                check=False, timeout=min(API_READ_TIMEOUT, self.check()),
                max_output_bytes=self.remaining,
            )
        except (ProcessTimeout, subprocess.TimeoutExpired) as error:
            raise GitHubError("Create readback GET timed out") from error
        except ProcessOutputLimit as error:
            raise GitHubError(CREATE_READBACK_RESPONSE_LIMIT_ERROR) from error
        self.check()
        self.remaining -= len(result.stdout or b"") + len(result.stderr or b"")
        require(self.remaining >= 0, CREATE_READBACK_RESPONSE_LIMIT_ERROR)
        status, body = github_http_response(result.stdout or b"")
        if status == 404 and result.returncode == 0:
            raise GitHubError("Create readback GET reports a missing resource", True)
        require(result.returncode == 0 and status == 200, "Create readback GET failed")
        header = (result.stdout or b"")[:len(result.stdout or b"") - len(body)]
        return parse_json(body, "create readback"), header

    def json(self, path: str) -> object:
        """Use the same deadline for identity and ledger reads."""
        return self.get(path)[0]

    def _require_page_target(self, target, path: str, page: int) -> None:
        """Require the next page to address this repository and this path."""
        require(target.scheme == "https" and target.netloc == "api.github.com"
                and not target.fragment
                and parse_qs(target.query, strict_parsing=True, keep_blank_values=True)
                == {"per_page": ["100"], "page": [str(page + 1)]},
                "Unexpected create pagination target")
        named = re.fullmatch(r"/repos/([^/]+/[^/]+)/" + re.escape(path), target.path)
        named_matches = (named is not None and REPO_RE.fullmatch(named[1])
                         and named[1].casefold() == self.repo.casefold())
        if named_matches:
            return
        numeric = re.fullmatch(
            r"/repositories/([1-9][0-9]*)/" + re.escape(path), target.path
        )
        require(numeric is not None, "Unexpected create pagination path")
        if self.repository_id is None:
            info = self.json("")
            require(isinstance(info, dict), "Invalid readback repository metadata")
            info = cast(JSONObject, info)
            name, identity = info.get("full_name"), info.get("id")
            require(isinstance(name, str) and bool(REPO_RE.fullmatch(name))
                    and name.casefold() == self.repo.casefold()
                    and type(identity) is int and identity > 0,
                    "Create readback repository identity changed")
            self.repository_id = cast(int, identity)
        require(numeric is not None and int(numeric[1]) == self.repository_id,
                "Create pagination repository ID changed")

    def _header_declares_next(self, header: bytes, path: str, page: int) -> bool:
        """Return whether the Link header declares exactly this repository's next page."""
        links = [line.split(b":", 1)[1].strip() for line in header.splitlines()
                 if line.lower().startswith(b"link:")]
        require(len(links) <= 1, "Duplicate pagination header")
        next_pages = 0
        for link in links[0].decode("ascii").split(",") if links else ():
            match = re.fullmatch(r'\s*<([^<>]+)>;\s*rel="(next|prev|first|last)"\s*', link)
            require(match is not None, "Invalid create pagination link")
            if match and match[2] == "next":
                self._require_page_target(urlsplit(match[1]), path, page)
                next_pages += 1
        require(next_pages <= 1, "Duplicate next-page link")
        return bool(next_pages)

    def _page_records(self, values, seen: set[int]) -> list[JSONObject]:
        """Validate one inventory page and return its unique records."""
        require(isinstance(values, list) and len(values) <= 100, "Invalid create inventory page")
        records: list[JSONObject] = []
        for value in values:
            require(isinstance(value, dict), "Invalid create inventory record")
            value = cast(JSONObject, value)
            identity = positive(value.get("id"), "inventory ID")
            require(identity not in seen, "Duplicate create inventory ID")
            seen.add(identity)
            records.append(value)
        return records

    def pages(self, path: str) -> list[JSONObject]:
        """Follow only a validated next-page number; reject duplicate IDs."""
        records: list[JSONObject] = []
        seen: set[int] = set()
        page = 1
        while True:
            values, header = self.get(f"{path}?per_page=100&page={page}")
            records.extend(self._page_records(values, seen))
            has_next = self._header_declares_next(header, path, page)
            if not has_next and len(cast(list[object], values)) < 100:
                return records
            # A full page without Link is not proof of EOF. Probe the next
            # explicit page within the same request/time/byte limits.
            require(bool(values), "Empty create inventory page has a successor")
            page += 1


def require(condition: object, message: str) -> None:
    """Abort before the next operation when a release precondition fails."""
    if not condition:
        raise ReleaseError(message)


def version(value: str) -> str:
    """Validate and return a canonical numeric X.Y.Z base version."""
    require(
        bool(VERSION_RE.fullmatch(value)),
        "Version must be strict X.Y.Z without leading zeros",
    )
    return value


def positive(value: object, name: str) -> int:
    """Parse a positive integer identifier without accepting booleans."""
    require(
        isinstance(value, (str, int)) and not isinstance(value, bool), f"Invalid {name}"
    )
    require(bool(re.fullmatch(POSITIVE_INTEGER_PATTERN, str(value), re.ASCII)), f"Invalid {name}")
    return int(cast(str | int, value))


def digest(data: bytes) -> str:
    """Return the SHA-256 hex digest of the exact supplied bytes."""
    return hashlib.sha256(data).hexdigest()


def atomic_write_bytes(destination: Path, data: bytes) -> None:
    """Replace a plain output file without writing through existing hard links."""
    destination = Path(destination)

    def plain_mode() -> int | None:
        try:
            mode = destination.lstat().st_mode
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(mode):
            raise ValueError(f"Output must be a plain file: {destination}")
        return stat.S_IMODE(mode)

    mode = plain_mode()
    fd, name = tempfile.mkstemp(prefix=".release-output-", dir=destination.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        plain_mode()
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def stream_identity(
    source: BinaryIO, destination: BinaryIO | None = None
) -> AssetIdentity:
    """Hash exact bytes in bounded chunks, optionally copying to private staging."""
    checksum = hashlib.sha256()
    size = 0
    while chunk := source.read(ASSET_CHUNK_SIZE):
        if destination is not None:
            destination.write(chunk)
        size += len(chunk)
        checksum.update(chunk)
    return {"size": size, "sha256": checksum.hexdigest()}


class DownloadBudget:
    """Count cumulative transfer bytes separately from the live free-space floor.

    Reuse one budget across a sequential release inventory, even when each verified file is
    deleted before the next. Hashing or reading a completed file does not debit
    it again. ``reserve_bytes`` is an operator-selected filesystem floor; it is
    not a new release-size policy or a reservation against other processes.
    """

    def __init__(self, max_bytes: int, *, reserve_bytes: int = 0):
        require(type(max_bytes) is int and max_bytes >= 0, "Invalid download byte budget")
        require(type(reserve_bytes) is int and reserve_bytes >= 0, "Invalid download disk reserve")
        self.max_bytes = max_bytes
        self.reserve_bytes = reserve_bytes
        self.written = 0

    def check(self, directory: Path, size: int) -> None:
        """Refuse a transfer/write before it consumes either remaining bound."""
        require(type(size) is int and size >= 0, "Invalid download write size")
        require(size <= self.max_bytes - self.written, "Release download byte budget exceeded")
        require(shutil.disk_usage(directory).free >= self.reserve_bytes + size,
                "Release download disk reserve would be exceeded")


# Retain the original descriptor identity as well as the transfer accounting.
# pylint: disable-next=too-many-instance-attributes
class _AssetWriter:
    """A write-only sink: the subprocess never receives the destination fd."""

    def __init__(self, output: BinaryIO, destination: Path, expected: AssetIdentity,
                 budget: DownloadBudget):
        self.output = output
        self.name = str(destination)
        self.directory = destination.parent
        self._owned = os.fstat(output.fileno())
        self.expected = expected
        self.budget = budget
        self.size = 0
        self.checksum = hashlib.sha256()

    def check(self, size: int = 0) -> None:
        require(size <= self.expected["size"] - self.size, "Release asset exceeds expected size")
        self.budget.check(self.directory, size)

    def write(self, chunk: bytes) -> int:
        """Check before writing; hash and debit only bytes actually written."""
        self.check(len(chunk))
        written = self.output.write(chunk)
        require(isinstance(written, int) and 0 <= written <= len(chunk), "Invalid asset write result")
        self.size += written
        self.budget.written += written
        self.checksum.update(chunk[:written])
        require(written == len(chunk), "Incomplete asset write")
        return written

    def identity(self) -> AssetIdentity:
        """Exact EOF and digest are both required before accepting the file."""
        actual: AssetIdentity = {"size": self.size, "sha256": self.checksum.hexdigest()}
        require(actual == self.expected, "Release asset size or checksum mismatch")
        return actual

    def reset_for_retry(self) -> None:
        """Discard only our staged bytes; failed transfers still debit the budget."""
        current = Path(self.name).lstat()
        opened = os.fstat(self.output.fileno())
        identity = (self._owned.st_dev, self._owned.st_ino)
        require(stat.S_ISREG(current.st_mode)
                and (current.st_dev, current.st_ino) == identity
                and (opened.st_dev, opened.st_ino) == identity,
                "Asset destination changed during transfer")
        self.output.seek(0)
        self.output.truncate(0)
        # The verified owned partial is now discardable. Keep cumulative bytes
        # charged, but measure space for a complete retry after reclaiming it.
        self.budget.check(self.directory, self.expected["size"])
        self.size = 0
        self.checksum = hashlib.sha256()


def download_asset(gh: GitHub, asset_id: object, destination: Path, *,
                   expected: AssetIdentity, budget: DownloadBudget) -> AssetIdentity:
    """Stage one bounded asset exclusively; remove only its own failed output."""
    path = f"releases/assets/{positive(asset_id, 'asset ID')}"
    require(isinstance(expected, dict) and set(expected) == {"size", "sha256"}
            and type(expected.get("size")) is int and expected["size"] >= 0
            and isinstance(expected.get("sha256"), str)
            and re.fullmatch(SHA256_PATTERN, expected["sha256"]), "Invalid expected asset identity")
    require(isinstance(budget, DownloadBudget), "A release download budget is required")
    budget.check(destination.parent, expected["size"])
    output = destination.open("xb", buffering=0)
    owned = os.fstat(output.fileno())
    try:
        with output:
            writer = _AssetWriter(output, destination, cast(AssetIdentity, dict(expected)), budget)
            gh.download_asset(path, writer)
            writer.check()
            current = destination.lstat()
            require((current.st_dev, current.st_ino) == (owned.st_dev, owned.st_ino),
                    "Asset destination changed during transfer")
            return writer.identity()
    except BaseException:
        try:
            current = destination.lstat()
            if (current.st_dev, current.st_ino) == (owned.st_dev, owned.st_ino):
                destination.unlink()
        except FileNotFoundError:
            # The failed transfer's owned staging path is already absent.
            # Preserve the transfer error; never remove a replacement path.
            pass
        raise


AssetStreamEvent = tuple[str, bytes | BaseException | None]


def _send_asset_stream_event(
    events: queue.Queue[AssetStreamEvent], stopped: threading.Event,
    kind: str, value: bytes | BaseException | None,
) -> None:
    """Deliver one bounded child-pipe event until the parent stops the reader."""
    while not stopped.is_set():
        try:
            events.put((kind, value), timeout=0.1)
            return
        except queue.Full:
            continue


def _close_asset_supervisor_control(launch) -> None:
    if launch.control_fd >= 0:
        with suppress(OSError):
            os.close(launch.control_fd)
        launch.control_fd = -1


def _read_asset_pipe(
    pipe: BinaryIO, kind: str, events: queue.Queue[AssetStreamEvent],
    stopped: threading.Event,
) -> None:
    """Read one child pipe in bounded chunks and report its terminal event."""
    try:
        while not stopped.is_set():
            chunk = os.read(pipe.fileno(), ASSET_CHUNK_SIZE)
            if not chunk:
                _send_asset_stream_event(events, stopped, kind, None)
                return
            _send_asset_stream_event(events, stopped, kind, chunk)
    except (OSError, ValueError) as error:
        _send_asset_stream_event(events, stopped, kind, error)


def _accept_asset_status(
    chunk: bytes,
    status_buffer: bytearray,
    target_returncode: int | None,
    launch,
) -> int | None:
    if target_returncode is not None:
        raise GitHubError("Asset supervisor sent duplicate status")
    status_buffer.extend(chunk)
    if len(status_buffer) > 9:
        raise GitHubError("Asset supervisor sent an oversized status frame")
    if len(status_buffer) < 9:
        return None
    status, status_value = _decode_supervisor_status(bytes(status_buffer))
    status_buffer.clear()
    if status == "error":
        raise OSError(status_value, "Asset helper could not be started")
    launch.group_signal_attempted = True
    group_error = _kill_owned_process(launch.process)
    if group_error is not None:
        launch.group_signal_error = group_error
        _close_asset_supervisor_control(launch)
        raise ProcessCleanupError(
            "Asset supervisor process-group termination failed"
        ) from group_error
    launch.group_signaled = True
    _close_asset_supervisor_control(launch)
    return status_value


def _handle_asset_stream_event(
    kind: str,
    value: bytes | BaseException | None,
    ended: set[str],
    output: _AssetWriter,
    stderr: bytearray,
    status_buffer: bytearray,
    target_returncode: int | None,
    launch,
) -> int | None:
    if value is None:
        if kind == "status" and (target_returncode is None or status_buffer):
            raise GitHubError("Asset supervisor exited without a complete status frame")
        ended.add(kind)
    elif isinstance(value, BaseException):
        raise value
    elif kind == "status":
        return _accept_asset_status(value, status_buffer, target_returncode, launch)
    elif kind == "stdout":
        output.write(value)
    else:
        stderr.extend(value[:max(0, 65536 - len(stderr))])
    return target_returncode


def _drain_asset_stream(
    events: queue.Queue[AssetStreamEvent], output: _AssetWriter,
    command: list[str], deadline: float, launch,
) -> tuple[bytes, int]:
    """Drain target status and inherited pipes, then kill the live supervisor."""
    ended: set[str] = set()
    stderr = bytearray()
    target_returncode: int | None = None
    status_buffer = bytearray()
    cleanup_deadline: float | None = None
    while len(ended) != 3:
        output.check()
        active_deadline = deadline
        if cleanup_deadline is not None:
            active_deadline = min(active_deadline, cleanup_deadline)
        remaining = active_deadline - time.monotonic()
        if remaining <= 0:
            if cleanup_deadline is not None and cleanup_deadline <= deadline:
                raise ProcessCleanupError(
                    "Asset supervisor inherited pipes did not reach EOF before cleanup deadline"
                )
            raise subprocess.TimeoutExpired(command, ASSET_DOWNLOAD_TIMEOUT)
        try:
            kind, value = events.get(timeout=min(0.2, remaining))
        except queue.Empty:
            continue
        previous_returncode = target_returncode
        target_returncode = _handle_asset_stream_event(
            kind, value, ended, output, stderr, status_buffer,
            target_returncode, launch,
        )
        if previous_returncode is None and target_returncode is not None:
            cleanup_deadline = time.monotonic() + CLEANUP_TIMEOUT_SECONDS
    if target_returncode is None:
        raise GitHubError("Asset supervisor did not confirm target completion")
    return bytes(stderr), target_returncode


def _wait_for_asset_process(
    process: subprocess.Popen[bytes], output: _AssetWriter,
    command: list[str], deadline: float,
) -> int:
    """Observe the drained child without reaping until its deadline decision is made."""
    while True:
        output.check()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, ASSET_DOWNLOAD_TIMEOUT)
        if _process_has_exited(process):
            # Decide whether this completion met the shared deadline before
            # wait() releases the PID that is also the isolated process-group ID.
            output.check()
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(command, ASSET_DOWNLOAD_TIMEOUT)
            try:
                return process.wait(timeout=CLEANUP_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired as error:
                raise GitHubError(
                    "Asset transfer process could not be reaped within five seconds"
                ) from error
        time.sleep(min(0.05, remaining))


def _terminate_asset_process_group(
    process: subprocess.Popen[bytes],
) -> OSError | None:
    """Kill the owned group, falling back only to a still-live unreaped leader."""
    leader_exited = _process_has_exited(process)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        # WNOWAIT retained the leader; an absent group needs no fallback signal.
        return None
    except OSError as error:
        # A leader-only fallback cannot guarantee that descendants have stopped.
        # Keep the original failure and bounded reap even when WNOWAIT says the
        # leader exited; its PID must not be reused for a direct signal.
        if not leader_exited and not _process_has_exited(process):
            try:
                process.kill()
            except ProcessLookupError:
                # The owned leader exited after the non-reaping observation.
                pass
            except OSError:
                # Reap below, then report that group termination failed.
                pass
        return error
    return None


def _raise_asset_group_failure(error: OSError, message: str) -> NoReturn:
    """Raise after bounded reap when group signaling was not confirmed."""
    raise GitHubError(message) from error


def _asset_group_signal_error(launch, complete: bool) -> OSError | None:
    """Attempt group cleanup once, retaining any failure from status handling."""
    if complete:
        return None
    if getattr(launch, "group_signal_attempted", False):
        return getattr(launch, "group_signal_error", None)
    launch.group_signal_attempted = True
    return _terminate_asset_process_group(launch.process)


def _reap_asset_supervisor(
    process: subprocess.Popen[bytes], complete: bool, group_error: OSError | None,
) -> None:
    """Boundedly reap the wrapper and preserve any unconfirmed group signal."""
    try:
        process_status = process.wait(timeout=CLEANUP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as error:
        if group_error is not None:
            _raise_asset_group_failure(
                group_error,
                "Asset supervisor termination failed and leader could not be reaped",
            )
        raise GitHubError("Asset transfer process could not be reaped within five seconds") from error
    if complete and process_status != -signal.SIGKILL:
        raise GitHubError("Asset supervisor did not exit from confirmed process-group cleanup")
    if group_error is not None:
        _raise_asset_group_failure(
            group_error,
            "Asset supervisor process-group termination failed; descendants may still be running",
        )


def _close_asset_streams(launch, threads: list[threading.Thread]) -> None:
    """Close control and capture descriptors after bounded wrapper cleanup."""
    _close_asset_supervisor_control(launch)
    for thread in threads:
        if thread.ident is not None:
            thread.join(timeout=1)
    launch.process.stdout.close()
    launch.process.stderr.close()
    launch.status_stream.close()


def _finish_asset_stream(launch, threads: list[threading.Thread], complete: bool) -> None:
    """Signal once, reap within the cleanup bound, and always close owned pipes."""
    try:
        group_error = _asset_group_signal_error(launch, complete)
        _reap_asset_supervisor(launch.process, complete, group_error)
    finally:
        _close_asset_streams(launch, threads)


def _start_asset_stream_readers(launch, events, stopped) -> list[threading.Thread]:
    """Create one bounded reader per captured target and supervisor stream."""
    process = launch.process
    return [threading.Thread(target=_read_asset_pipe,
                             args=(pipe, kind, events, stopped), daemon=True)
            for pipe, kind in [
                (process.stdout, "stdout"), (process.stderr, "stderr"),
                (launch.status_stream, "status"),
            ]]


class _AssetHTTPStream:
    """Frame gh --include output without charging headers or error bodies to the asset."""

    def __init__(self, output: _AssetWriter):
        self.output = output
        self.header = bytearray()
        self.status: int | None = None

    def check(self, size: int = 0) -> None:
        """Keep the underlying disk and exact-size guards active during framing."""
        self.output.check(size)

    def write(self, chunk: bytes) -> int:
        """Parse one bounded header block, then forward only a successful response body."""
        if self.status is not None:
            if 200 <= self.status < 300:
                self.output.write(chunk)
            return len(chunk)
        self.header.extend(chunk)
        separator = re.search(HTTP_HEADER_SEPARATOR, self.header)
        if separator is None:
            if len(self.header) > ASSET_HTTP_HEADER_LIMIT:
                raise GitHubError("GitHub asset response headers exceed the bounded limit")
            return len(chunk)
        if separator.start() > ASSET_HTTP_HEADER_LIMIT:
            raise GitHubError("GitHub asset response headers exceed the bounded limit")
        status, body = _github_http_head(bytes(self.header))
        self.status = status
        self.header.clear()
        if 200 <= status < 300 and body:
            self.output.write(body)
        return len(chunk)

    def result_headers(self) -> bytes:
        """Return a bounded status-only HTTP frame for normal response handling."""
        if self.status is None:
            return b""
        return f"HTTP/2 {self.status}\r\n\r\n".encode("ascii")


def _stream_asset(command: list[str], output: _AssetWriter, *,
                  deadline: float | None = None,
                  frame_http: bool = False) -> subprocess.CompletedProcess[bytes]:
    """Pump bounded chunks portably, including silent/stderr-heavy transfers."""
    if deadline is None:
        deadline = time.monotonic() + ASSET_DOWNLOAD_TIMEOUT
    output.check()
    if time.monotonic() >= deadline:
        raise subprocess.TimeoutExpired(command, ASSET_DOWNLOAD_TIMEOUT)
    _require_nonreaping_wait_support()
    launch = _launch_supervised_process(tuple(command), env=None, cwd=None, input_enabled=False)
    process = launch.process
    require(process.stdout is not None and process.stderr is not None,
            "Missing supervised transfer pipes")
    events: queue.Queue[AssetStreamEvent] = queue.Queue(maxsize=2)
    stopped = threading.Event()
    threads = _start_asset_stream_readers(launch, events, stopped)
    framed_output = _AssetHTTPStream(output) if frame_http else None
    sink = framed_output if framed_output is not None else output
    complete = False
    try:
        for thread in threads:
            thread.start()
        stderr, returncode = _drain_asset_stream(
            events, sink, command, deadline, launch,
        )
        complete = True
        if framed_output is not None and returncode == 0 and framed_output.status is None:
            raise GitHubError(HTTP_HEADERS_MISSING)
        stdout = framed_output.result_headers() if framed_output is not None else b""
        return subprocess.CompletedProcess(command, returncode, stdout, stderr)
    finally:
        stopped.set()
        _finish_asset_stream(launch, threads, complete)

def json_bytes(value: object) -> bytes:
    """Encode deterministic UTF-8 JSON for manifests and request bodies."""
    return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()


def parse_json(data: bytes, label: str) -> object:
    """Decode JSON while rejecting duplicate fields and invalid encoding."""

    def no_duplicates(pairs: list[tuple[str, object]]) -> JSONObject:
        result: JSONObject = {}
        for key, value in pairs:
            require(key not in result, f"Duplicate JSON field in {label}: {key}")
            result[key] = value
        return result

    try:
        return json.loads(data, object_pairs_hook=no_duplicates)
    except ValueError as exc:
        raise ReleaseError(f"Invalid JSON in {label}") from exc


def _github_http_head(data: bytes) -> tuple[int, bytes]:
    """Validate one HTTP header block and preserve the following body bytes."""
    separator = re.search(HTTP_HEADER_SEPARATOR, data)
    if separator is None:
        raise GitHubError(HTTP_HEADERS_MISSING)
    lines = data[:separator.start()].splitlines()
    status = re.fullmatch(
        rb"HTTP/(?:1\.[01]|2(?:\.0)?) ([1-5]\d{2})(?: [^\r\n]*)?", lines[0]
    ) if lines else None
    if status is None or any(
        not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+:[^\r\n]*", line)
        for line in lines[1:]
    ):
        raise GitHubError("GitHub response headers are invalid")
    return int(status.group(1)), data[separator.end():]


def _github_page_has_next(header: bytes) -> bool:
    """Read GitHub's Link relation so truncated --paginate output cannot prove absence."""
    lines = header.splitlines()
    links = [line.partition(b":")[2].strip() for line in lines[1:]
             if line.partition(b":")[0].lower() == b"link"]
    if len(links) > 1:
        raise GitHubError("GitHub response has duplicate pagination headers")
    if not links:
        return False
    try:
        value = links[0].decode("ascii")
    except UnicodeDecodeError as error:
        raise GitHubError("GitHub pagination header is not ASCII") from error
    has_next = False
    for item in value.split(","):
        match = re.fullmatch(
            r'\s*<([^<>]+)>\s*;\s*rel\s*=\s*(?:"(next|prev|first|last)"|(next|prev|first|last))\s*',
            item,
        )
        if match is None:
            raise GitHubError("GitHub pagination link is malformed")
        has_next = has_next or cast(str, match[2] or match[3]) == "next"
    return has_next


def _consume_paginated_json_page(
    text: str, position: int, decoder: json.JSONDecoder,
) -> tuple[object, int]:
    """Decode one JSON page and return the next non-whitespace character offset."""
    while position < len(text) and text[position] in " \t\r\n":
        position += 1
    try:
        _, end = decoder.raw_decode(text, position)
        page_bytes = text[position:end].encode("utf-8", errors="surrogateescape")
        page = parse_json(page_bytes, "GitHub response page")
    except (ValueError, ReleaseError) as error:
        raise GitHubError("GitHub response page is invalid or truncated") from error
    while end < len(text) and text[end] in " \t\r\n":
        end += 1
    return page, end


def _next_paginated_response(
    text: str, position: int, expected_next: bool,
) -> tuple[int, int, bool]:
    """Validate one framed continuation page and return its status and cursor."""
    separator = re.compile(HTTP_HEADER_SEPARATOR.decode("ascii")).search(text, position)
    if separator is None:
        raise GitHubError(HTTP_HEADERS_MISSING)
    if not expected_next:
        raise GitHubError("GitHub pagination included an unadvertised response page")
    header_start = text.rfind("\n", 0, position) + 1
    header = text[header_start:separator.end()].encode("utf-8", errors="surrogateescape")
    response_header = text[position:separator.end()].encode("utf-8", errors="surrogateescape")
    status, _ = _github_http_head(response_header)
    # Link metadata is meaningful only for a successful page. In particular,
    # malformed pagination metadata on a 5xx must not hide the retryable status.
    has_next = _github_page_has_next(header) if 200 <= status < 300 else False
    return status, separator.end(), has_next


def _decode_paginated_response(
    status: int, first_header: bytes, body: bytes,
) -> tuple[int, bytes]:
    """Decode every complete page; a missing or extra page invalidates absence proof."""
    expected_next = _github_page_has_next(first_header) if 200 <= status < 300 else False
    pages: list[object] = []
    text = body.decode("utf-8", errors="surrogateescape")
    position = 0
    decoder = json.JSONDecoder()
    while 200 <= status < 300:
        page, position = _consume_paginated_json_page(text, position, decoder)
        pages.append(page)
        if position == len(text):
            if expected_next:
                raise GitHubError("GitHub pagination ended before the advertised terminal page")
            return status, json_bytes(pages)
        status, position, expected_next = _next_paginated_response(text, position, expected_next)
    # A failed page invalidates every preceding page from the same attempt.
    return status, b""


def github_http_response(stdout: bytes, paginated: bool = False) -> tuple[int, bytes]:
    """Decode protocol headers emitted by gh --include, never its error prose.

    Paginated API metadata uses --jq tojson to frame each successful JSON page.
    gh normalizes those server-generated objects (including duplicate keys);
    nonpaginated bodies retain their exact bytes and strict JSON validation.
    """
    first_separator = re.search(HTTP_HEADER_SEPARATOR, stdout)
    if first_separator is None:
        raise GitHubError(HTTP_HEADERS_MISSING)
    first_header = stdout[:first_separator.start()]
    status, body = _github_http_head(stdout)
    if not paginated:
        return status, body
    return _decode_paginated_response(status, first_header, body)


class GitHub:
    """Access one repository through argument-safe gh subprocess calls."""

    def __init__(self, repository: str):
        require(bool(REPO_RE.fullmatch(repository)), "Repository must be OWNER/REPO")
        self.repo = repository
        self.base = f"repos/{repository}"
        self.workflow_scope_verified = False
        if os.environ.get("RELEASE_REQUIRE_WORKFLOW_SCOPE"):
            self.verify_publication_permissions()

    def _post_release(self, body: JSONObject):
        """Send the single create POST and map transport loss to typed errors."""
        command = ["gh", "api", "--hostname", GITHUB_HOSTNAME, "--include",
                   "--method", "POST", "--input", "-", "--", f"{self.base}/releases"]
        try:
            return run_process(
                [resolve_executable(command[0]), *command[1:]], input=json_bytes(body),
                check=False, timeout=120, max_output_bytes=64 * 1024 * 1024,
            )
        except (ProcessTimeout, subprocess.TimeoutExpired) as error:
            if (self._denied_partial_read(error.stdout or b"", error.stderr or b"")
                    or re.match(rb"HTTP/(?:1\.[01]|2(?:\.0)?) 4\d\d(?:\s|$)", error.stdout or b"")):
                raise GitHubError("Release create timed out with a denial") from error
            raise AmbiguousCreate("Release create response timed out") from error
        except ProcessOutputLimit as error:
            # A POST may have committed before its response exceeded the
            # capture bound. The caller's one-shot readback must reconcile it;
            # the POST itself must never be replayed.
            raise AmbiguousCreate("Release create response exceeded its capture limit") from error

    def _release_response(self, result, transport: bool, denied: bool):
        """Decode create response framing without granting replay permission."""
        try:
            return github_http_response(result.stdout or b"")
        except GitHubError as error:
            if transport and not denied:
                raise AmbiguousCreate("Release create response framing was lost") from error
            raise GitHubError("Release create response framing failed") from error

    def _parsed_created_release(self, raw: bytes) -> JSONObject:
        """Parse a created-release body, keeping only genuine response loss ambiguous."""
        try:
            release = parse_json(raw, "release create")
        except ReleaseError as error:
            # Duplicate keys/semantic failures are not response-loss permission.
            if isinstance(error.__cause__, (json.JSONDecodeError, UnicodeDecodeError)):
                raise AmbiguousCreate("Release create response JSON was lost") from error
            raise
        require(isinstance(release, dict), "Invalid release create response")
        return cast(JSONObject, release)

    def create_release_once(self, body: JSONObject) -> JSONObject:
        """Versioned create only: retain typed ambiguity, never replay the POST."""
        result = self._post_release(body)
        denied = (self._denied_partial_read(result.stdout or b"", result.stderr or b"")
                  or bool(re.match(rb"HTTP/(?:1\.[01]|2(?:\.0)?) 4\d\d(?:\s|$)", result.stdout or b"")))
        decode_failure = result.returncode == 1 and bool(re.search(
            rb"(?:^|:\s*)unexpected end of JSON input\s*$", result.stderr or b""))
        transport = self._transient_read_failure(result) or decode_failure
        status, raw = self._release_response(result, transport, denied)
        if denied or 400 <= status < 500:
            raise GitHubError("Release create was rejected")
        if (status in {500, 502, 503, 504} and result.returncode in {0, 1}) or (
                200 <= status < 300 and transport):
            raise AmbiguousCreate(f"Release create outcome is ambiguous (HTTP {status})")
        require(result.returncode == 0 and status == 201, "Unexpected release create outcome")
        return self._parsed_created_release(raw)

    def verify_publication_permissions(self) -> None:
        """Fail before writes unless a classic token can publish historical workflows.

        Only permission headers and repository access are inspected. Never print
        the token, response body or authentication diagnostics from this probe.
        Fine-grained tokens do not expose verifiable OAuth scopes and fail closed.
        """
        self.workflow_scope_verified = False
        require(
            os.environ.get("RELEASE_REQUIRE_WORKFLOW_SCOPE") == "true"
            and bool(os.environ.get("GH_TOKEN")),
            "Publication token is missing or its permission probe is not enabled",
        )
        # Developer/CI toolchain selected by the invoking operator via PATH.
        result = run_process(
            [
                resolve_executable("gh"),
                "api",
                "--hostname",
                GITHUB_HOSTNAME,
                "--method",
                "GET",
                "--include",
                "--",
                self.base,
            ],
            check=False,
            timeout=API_READ_TIMEOUT,
            max_output_bytes=64 * 1024 * 1024,
        )
        require(result.returncode == 0, "Publication token permission probe failed")
        headers, separator, body = result.stdout.replace(b"\r\n", b"\n").partition(
            b"\n\n"
        )
        require(bool(separator), "Publication token permission headers are missing")
        scopes: set[str] = set()
        for line in headers.decode("utf-8", errors="replace").splitlines():
            key, colon, value = line.partition(":")
            if colon and key.lower() == "x-oauth-scopes":
                scopes.update(item.strip() for item in value.split(","))
        repository = parse_json(body, "publication repository permission probe")
        require(
            isinstance(repository, dict)
            and isinstance(repository.get("full_name"), str)
            and repository["full_name"].lower() == self.repo.lower()
            and isinstance(repository.get("private"), bool)
            and isinstance(repository.get("permissions"), dict)
            and repository["permissions"].get("push") is True,
            "Publication token cannot write the expected repository",
        )
        repository = cast(JSONObject, repository)
        require(
            "workflow" in scopes
            and (
                "repo" in scopes
                or (repository["private"] is False and "public_repo" in scopes)
            ),
            "Publication token requires verified workflow and repo/public_repo OAuth scopes",
        )
        self.workflow_scope_verified = True

    @staticmethod
    def response(
        result: ProcessResult, operation: str = "",
        http: tuple[int, bytes] | None = None,
    ) -> bytes:
        """Translate a completed fixed-form command without retrying failed writes."""
        status, body = http if http is not None else (None, result.stdout or b"")
        context = f"{operation}: " if operation else ""
        if status is not None and (result.returncode == 0) != (200 <= status < 300):
            raise GitHubError(context + "GitHub HTTP status and CLI result disagree")
        if result.returncode:
            stderr = result.stderr or b""
            message = stderr.decode(errors="replace").strip()
            raise GitHubError(context + message, status == 404)
        return body

    @classmethod
    def _check_request(cls, path: str, method: str, body: JSONObject | None, mode: str) -> None:
        """Reject endpoints, bodies and modes outside the reviewed API surface."""
        require(method in API_PATHS, "Unsupported API method")
        require(
            any(re.fullmatch(pattern, path, re.ASCII) for pattern in API_PATHS[method]),
            "Unsupported API endpoint",
        )
        require(
            all(part not in {".", ".."} for part in unquote(path).split("/")),
            "API endpoint cannot traverse repository paths",
        )
        require(
            (method in {"GET", "DELETE"} and body is None)
            or (method in {"POST", "PATCH", "PUT"} and isinstance(body, dict)),
            "API body does not match its method",
        )
        if method == "PUT":
            body = cast(JSONObject, body)
            require(
                body.get("branch") == "release-version-state"
                and set(body) <= {"branch", "content", "message", "sha"},
                "Ledger writes must target the dedicated state branch",
            )
        require(
            mode in API_MODES and (mode == "json" or method == "GET"), "Invalid API mode"
        )

    @staticmethod
    def _request_endpoint(base: str, path: str, mode: str) -> str:
        """Build the one positional endpoint, adding a bounded page size."""
        endpoint = f"{base}/{path}".rstrip("/")
        if mode == "pages":
            # Large job pages can fail for partially rerun reusable workflows.
            # Keep --paginate so smaller responses retain the full inventory.
            page_size = 20 if path.endswith("/jobs") else 100
            endpoint += ("&" if "?" in endpoint else "?") + f"per_page={page_size}"
        return endpoint

    @staticmethod
    def _request_command(method: str, mode: str, body: JSONObject | None,
                         endpoint: str) -> list[str]:
        """Build the fixed gh argv for one validated request."""
        method_args = {
            "GET": ["--method", "GET"],
            "POST": ["--method", "POST"],
            "PATCH": ["--method", "PATCH"],
            "PUT": ["--method", "PUT"],
            "DELETE": ["--method", "DELETE"],
        }[method]
        return [
            "gh", "api", "--hostname", GITHUB_HOSTNAME, "--include",
            *method_args, *API_MODES[mode],
            *(["--input", "-"] if body is not None else []),
            "--", endpoint,
        ]

    def request(
        self,
        path: str,
        method: str = "GET",
        body: JSONObject | None = None,
        mode: str = "json",
    ) -> bytes:
        """Call only allowed REST routes with fixed flags and one positional endpoint."""
        self._check_request(path, method, body, mode)
        endpoint = self._request_endpoint(self.base, path, mode)
        command = self._request_command(method, mode, body, endpoint)
        # Retry whole GET responses only. Streamed payloads retain their separate
        # cumulative byte/disk budget; publication writes are never replayed.
        if method == "GET":
            if mode == "asset" or path.endswith("/zip"):
                return self._read_get(command, endpoint, timeout=API_BINARY_READ_TIMEOUT)
            return self._metadata_read(command, endpoint, mode == "pages")
        # Developer/CI toolchain selected by the invoking operator via PATH.
        result = run_process(
            [resolve_executable(command[0]), *command[1:]],
            input=json_bytes(body) if body is not None else None,
            check=False, timeout=API_READ_TIMEOUT,
            max_output_bytes=64 * 1024 * 1024,
        )
        return self.response(result, f"{method} {endpoint}", github_http_response(result.stdout))

    @staticmethod
    def _denied_read_diagnostic(stderr: bytes, *, include_status: bool = True) -> bool:
        """Diagnostics may veto recovery, never establish missing resources."""
        pattern = rb"authentication|authenticate|authorization|unauthori[sz]ed|credentials|forbidden|permission denied|access denied|rate limit|not found|x509|certificate"
        if include_status:
            pattern += rb"|http[ /:]*(?:401|403|404|429)(?:\D|$)"
        return bool(re.search(pattern, stderr.lower()))

    @classmethod
    def _transient_read_failure(cls, result: ProcessResult) -> bool:
        """Recognize transport loss only for a failed GET process."""
        stderr = result.stderr or b""
        return result.returncode == 1 and not cls._denied_read_diagnostic(stderr) and bool(
            re.search(rb"\b(?:unexpected )?eof(?:\s|$)|connection reset by peer|i/o timeout|"
                      rb"tls handshake timeout|context deadline exceeded|client\.timeout exceeded|"
                      rb"server closed idle connection|use of closed network connection", stderr.lower())
        )

    @classmethod
    def _transient_asset_failure(cls, result: ProcessResult,
                                 http_status: int | None = None) -> bool:
        """Allow only complete, non-denial diagnostics from a failed asset GET."""
        stderr = result.stderr or b""
        # At the capture limit, a later denial may have been discarded.
        # Asset timeouts are terminal, including ones reported by gh itself.
        if (result.returncode != 1 or len(stderr) >= 65536
                or cls._denied_read_diagnostic(stderr)
                or re.search(rb"i/o timeout|tls handshake timeout|context deadline exceeded|"
                             rb"client\.timeout exceeded", stderr.lower())
                or re.search(rb"\bhttp(?:/[0-9.]+)?[ /:]+4\d\d(?:\D|$)", stderr.lower())):
            return False
        if http_status in {500, 502, 503, 504}:
            return True
        return cls._transient_read_failure(result) or bool(re.fullmatch(
            rb"(?:gh: )?unexpected end of JSON input", stderr.strip()
        ))

    @classmethod
    def _denied_partial_read(cls, stdout: bytes, stderr: bytes,
                             paginated: bool = False) -> bool:
        """A partial denial blocks retries without proving an optional absence."""
        if not paginated:
            # Binary and ordinary metadata bodies may contain status-shaped lines.
            # Paginated --jq tojson bodies escape newlines; later page headers count.
            separator = re.search(rb"\r?\n\r?\n", stdout)
            if separator is not None:
                header = stdout[:separator.end()]
                try:
                    _github_http_head(header)
                except GitHubError:
                    pass  # Unknown framing retains the conservative veto.
                else:
                    stdout = header
        return cls._denied_read_diagnostic(stderr) or bool(re.search(
            rb"(?:^|\n)HTTP/(?:1\.[01]|2(?:\.0)?) (?:401|403|404|429)(?:\s|$)", stdout))

    def _metadata_read(self, command: list[str], endpoint: str, paginated: bool = False) -> bytes:
        """Preserve the metadata adapter and its thirty-second attempt limit."""
        return self._read_get(command, endpoint, paginated, timeout=API_READ_TIMEOUT)

    def _completed_read(self, result: ProcessResult, endpoint: str,
                        paginated: bool, final_attempt: bool) -> bytes | None:
        """Return complete bytes, or None only when another attempt is allowed."""
        transport = self._transient_read_failure(result)
        try:
            http = github_http_response(result.stdout or b"", paginated)
        except GitHubError:
            if (not transport or self._denied_partial_read(result.stdout or b"", result.stderr or b"", paginated)
                    or final_attempt):
                raise
            return None
        transient = result.returncode == 1 and (
            (http[0] in {500, 502, 503, 504}
             and not self._denied_read_diagnostic(result.stderr or b"", include_status=False))
            or (200 <= http[0] < 300 and transport)
        )
        if transient and not final_attempt:
            return None
        return self.response(result, f"GET {endpoint}", http)

    @staticmethod
    def _read_attempt_timeout(deadline: float | None, timeout: int) -> float:
        """Bound one process attempt by the shared publication deadline."""
        if deadline is None:
            return timeout
        remaining = deadline - time.monotonic()
        require(remaining > 0, "Publication metadata deadline exceeded")
        return min(timeout, remaining)

    def _run_read_attempt(
        self, command: list[str], endpoint: str, paginated: bool,
        final_attempt: bool, attempt: int, deadline: float | None, timeout: int,
    ) -> bytes | None:
        """Run and classify one complete metadata request, or allow a retry."""
        attempt_timeout = self._read_attempt_timeout(deadline, timeout)
        try:
            result = run_process(
                [resolve_executable(command[0]), *command[1:]],
                check=False, timeout=attempt_timeout, max_output_bytes=64 * 1024 * 1024,
            )
        except ProcessOutputLimit:
            # The process runner already stopped and reaped the overflowing
            # reader; do not retry or expose any captured response fragment.
            raise GitHubError(f"GET {endpoint}: response exceeded output limit") from None
        except (ProcessTimeout, subprocess.TimeoutExpired) as error:
            if deadline is not None and time.monotonic() >= deadline:
                raise GitHubError(
                    f"GET {endpoint}: publication metadata deadline exceeded"
                ) from error
            denied = self._denied_partial_read(
                error.stdout or b"", error.stderr or b"", paginated
            )
            if denied or final_attempt:
                raise GitHubError(
                    f"GET {endpoint}: read timed out after {attempt + 1} attempts"
                ) from error
            return None

        if deadline is not None and time.monotonic() >= deadline:
            raise GitHubError(f"GET {endpoint}: publication metadata deadline exceeded")
        return self._completed_read(result, endpoint, paginated, final_attempt)

    @staticmethod
    def _wait_for_read_retry(deadline: float | None, attempt: int) -> None:
        """Wait for bounded retry jitter without overshooting the shared deadline."""
        remaining = float("inf")
        if deadline is not None:
            remaining = deadline - time.monotonic()
            require(remaining > 0, "Publication metadata deadline exceeded")
        # The complete previous stdout is discarded, including paginated
        # prefixes and binary fragments. Jitter adds at most six seconds.
        delay = random.uniform(1, 2 ** (attempt + 1))  # nosec B311
        time.sleep(min(delay, remaining))

    def _read_get(self, command: list[str], endpoint: str, paginated: bool = False,
                  *, timeout: int) -> bytes:
        """Retry at most three whole reads; discard every failed response."""
        require(command[:2] == ["gh", "api"] and command.count("--method") == 1
                and command[command.index("--method") + 1] == "GET"
                and "--input" not in command, "Retries require a read-only GET")
        deadline = _API_READ_DEADLINE.get()
        for attempt in range(API_READ_ATTEMPTS):
            final_attempt = attempt == API_READ_ATTEMPTS - 1
            content = self._run_read_attempt(
                command, endpoint, paginated, final_attempt, attempt, deadline, timeout,
            )
            if content is not None:
                return content
            self._wait_for_read_retry(deadline, attempt)
        raise AssertionError("GET retry loop must return or raise")

    def api(
        self, path: str, method: str = "GET", body: JSONObject | None = None
    ) -> object:
        """Read or mutate a permitted repository endpoint with optional JSON input."""
        raw = self.request(path, method, body)
        return parse_json(raw, path) if raw.strip() else None

    def optional(self, path: str) -> object:
        """Return None only when GitHub explicitly reports a missing resource."""
        try:
            return self.api(path)
        except GitHubError as exc:
            if exc.not_found:
                return None
            raise

    def pages(self, path: str, field: str | None = None) -> list[JSONObject]:
        """Fetch and flatten every page so later jobs or artifacts are not skipped."""
        raw = self.request(path, mode="pages")
        pages = parse_json(raw, path)
        require(isinstance(pages, list), f"Invalid pagination response: {path}")
        records: list[JSONObject] = []
        for page in cast(list[object], pages):
            values = page.get(field) if field and isinstance(page, dict) else page
            require(isinstance(values, list), f"Invalid paginated records: {path}")
            records.extend(cast(list[JSONObject], values))
        return records

    def binary(self, path: str) -> bytes:
        """Download release bytes or an Actions ZIP using its required media type."""
        # The Actions redirect rejects octet-stream with HTTP 415; gh follows it.
        if re.fullmatch(r"actions/artifacts/[1-9]\d*/zip", path, re.ASCII):
            return self.request(path)
        require(
            re.fullmatch(r"releases/assets/[1-9]\d*", path, re.ASCII),
            "Unsupported binary download endpoint",
        )
        return self.request(path, mode="asset")

    def _download_attempt(self, command, endpoint: str, output: _AssetWriter,
                          deadline: float, attempt: int) -> bool:
        """Run one bounded asset GET; return True only when a retry may proceed."""
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(command, ASSET_DOWNLOAD_TIMEOUT)
        result = _stream_asset(command, output, deadline=deadline, frame_http=True)
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(command, ASSET_DOWNLOAD_TIMEOUT)
        http = github_http_response(result.stdout) if result.stdout else None
        status = http[0] if http is not None else None
        if (attempt == API_READ_ATTEMPTS - 1
                or not self._transient_asset_failure(result, status)):
            self.response(result, f"GET {endpoint}", http)
            return False
        delay = random.uniform(1, 2 ** (attempt + 1))  # nosec B311
        if delay >= deadline - time.monotonic():
            raise subprocess.TimeoutExpired(command, ASSET_DOWNLOAD_TIMEOUT)
        time.sleep(delay)
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(command, ASSET_DOWNLOAD_TIMEOUT)
        # The previous child has been reaped before touching its staging.
        output.reset_for_retry()
        return True

    def download_asset(self, path: str, output: _AssetWriter) -> None:
        """Retry whole asset GETs within one deadline and cumulative byte budget."""
        require(
            re.fullmatch(r"releases/assets/[1-9]\d*", path, re.ASCII),
            "Unsupported binary download endpoint",
        )
        require(isinstance(output, _AssetWriter), "Asset downloads require a bounded sink")
        endpoint = f"{self.base}/{path}"
        # Developer/CI toolchain selected by the invoking operator via PATH.
        command = [
            resolve_executable("gh"), "api", "--hostname", GITHUB_HOSTNAME, "--include",
            "--method", "GET",
            # gh buffers a non-JSON body whose first bytes do not look binary
            # before it writes anything; verbatim output streams it instead, so
            # this sink keeps the only size decision as the bytes arrive.
            "--allow-escape-sequences",
            "-H", "Accept: application/octet-stream", "--", endpoint,
        ]
        deadline = time.monotonic() + ASSET_DOWNLOAD_TIMEOUT
        try:
            for attempt in range(API_READ_ATTEMPTS):
                if not self._download_attempt(command, endpoint, output, deadline, attempt):
                    return
        except subprocess.TimeoutExpired as error:
            raise GitHubError(
                f"GET {endpoint}: asset download exceeded {ASSET_DOWNLOAD_TIMEOUT} seconds"
            ) from error
        raise AssertionError("Asset GET retry loop must return or raise")

    @staticmethod
    def _upload_asset_identity(path: Path) -> AssetIdentity:
        """Hash one staged asset without loading it into memory."""
        with path.open("rb") as stream:
            return stream_identity(stream)

    @staticmethod
    def _matching_upload_assets(assets: list[JSONObject], target_name: str) -> list[JSONObject]:
        """Validate the complete release inventory and find the exact upload name."""
        ids: set[int] = set()
        folded_names: set[str] = set()
        matches: list[JSONObject] = []
        for asset in assets:
            require(isinstance(asset, dict), "Invalid release asset inventory entry")
            identity = positive(asset.get("id"), "release asset ID")
            name = asset.get("name")
            require(isinstance(name, str) and bool(NAME_RE.fullmatch(name)),
                    "Invalid release asset name")
            require(asset.get("state") in {"uploaded", "starter"},
                    "Invalid release asset inventory state")
            size = asset.get("size")
            require(type(size) is int and size >= 0,
                    "Invalid release asset inventory size")
            digest = asset.get("digest")
            require(digest is None or isinstance(digest, str)
                    and re.fullmatch(re.escape(ASSET_DIGEST_PREFIX) + SHA256_PATTERN,
                                     digest, re.ASCII),
                    "Invalid release asset inventory digest")
            folded = name.casefold()
            require(identity not in ids and folded not in folded_names,
                    "Release asset inventory contains duplicate identities")
            ids.add(identity)
            folded_names.add(folded)
            if name == target_name:
                matches.append(asset)
            elif folded == target_name.casefold():
                raise GitHubError("Release asset inventory contains a case-insensitive name conflict")
        require(len(matches) <= 1, "Release asset inventory contains duplicate names")
        return matches

    def _confirm_existing_upload(
        self, asset: JSONObject, path: Path, expected: AssetIdentity,
    ) -> None:
        """Accept an existing asset only after exact identity or bounded byte readback."""
        require(asset.get("state") == "uploaded"
                and type(asset.get("size")) is int
                and asset["size"] == expected["size"],
                "Existing asset size or state conflicts")
        digest = asset.get("digest")
        if digest is not None:
            require(isinstance(digest, str)
                    and re.fullmatch(re.escape(ASSET_DIGEST_PREFIX) + SHA256_PATTERN,
                                     digest, re.ASCII)
                    and digest.removeprefix(ASSET_DIGEST_PREFIX) == expected["sha256"],
                    "Existing asset digest conflicts")
            return
        # Older API responses may omit the digest. Re-download this exact
        # asset ID through the existing bounded verifier before accepting it.
        require(self._upload_asset_identity(path) == expected,
                STAGED_ASSET_CHANGED_DURING_RECONCILIATION)
        budget = DownloadBudget(expected["size"] * API_READ_ATTEMPTS)
        try:
            verify_uploaded_asset(self, asset, path, budget=budget, expected=expected)
        except (GitHubError, ValueError, KeyError, TypeError) as error:
            raise GitHubError("Existing asset bytes could not be confirmed") from error

    def _post_upload_once(
        self, command: list[str], path: Path, expected: AssetIdentity, context: str,
    ) -> tuple[bool, bool, str]:
        """Attempt one POST and return only safe status/retry metadata."""
        require(self._upload_asset_identity(path) == expected,
                f"{context}: staged asset changed before upload")
        try:
            result = run_process(
                [resolve_executable(command[0]), *command[1:]],
                check=False, timeout=ASSET_UPLOAD_TIMEOUT,
            )
        except (ProcessTimeout, subprocess.TimeoutExpired):
            return False, False, "timeout"
        except ProcessOutputLimit:
            # The write may have committed; only an exact inventory readback can resolve it.
            return False, False, "response-limit"
        try:
            status, response = github_http_response(result.stdout or b"")
        except GitHubError:
            return False, False, "invalid-http-response"
        if status != 201:
            return False, status in {500, 502, 503, 504}, f"http-{status}"
        if result.returncode != 0:
            return False, False, "http-201-cli-error"
        try:
            asset = parse_json(response, context)
            require(isinstance(asset, dict), f"{context}: invalid asset response")
            self._validate_upload_response(cast(JSONObject, asset), path, expected)
        except (ReleaseError, ValueError, KeyError, TypeError):
            return False, False, "http-201-invalid-response"
        return True, False, "http-201-confirmed"

    def _validate_upload_response(
        self, asset: JSONObject, path: Path, expected: AssetIdentity,
    ) -> None:
        """Validate the 201 payload and staged file before accepting POST success."""
        positive(asset.get("id"), "uploaded asset ID")
        require(asset.get("name") == path.name
                and asset.get("state") == "uploaded"
                and type(asset.get("size")) is int
                and asset["size"] == expected["size"],
                "Upload response did not confirm the staged asset")
        response_digest = asset.get("digest")
        require(response_digest is None
                or isinstance(response_digest, str)
                and re.fullmatch(re.escape(ASSET_DIGEST_PREFIX) + SHA256_PATTERN,
                                 response_digest, re.ASCII)
                and response_digest.removeprefix(ASSET_DIGEST_PREFIX) == expected["sha256"],
                "Upload response digest conflicts with staged asset")
        require(self._upload_asset_identity(path) == expected,
                "Staged asset changed during upload")

    def _readback_uploaded_asset(
        self, tag: str, path: Path, release_id: int, expected: AssetIdentity,
    ) -> bool:
        """Reconcile one upload against the exact draft asset inventory."""
        try:
            assets = self.pages(f"releases/{release_id}/assets")
        except (GitHubError, ValueError, KeyError, TypeError) as error:
            raise GitHubError(
                f"upload {tag} {path.name}: asset reconciliation read failed"
            ) from error
        matches = self._matching_upload_assets(assets, path.name)
        if not matches:
            require(self._upload_asset_identity(path) == expected,
                    STAGED_ASSET_CHANGED_DURING_RECONCILIATION)
            return False
        self._confirm_existing_upload(matches[0], path, expected)
        require(self._upload_asset_identity(path) == expected,
                STAGED_ASSET_CHANGED_DURING_RECONCILIATION)
        return True

    def upload(self, tag: str, path: Path, *, release_id: int) -> None:
        """Upload once, reconciling ambiguous outcomes before one safe retry."""
        require(TAG_RE.fullmatch(tag), "Unsupported release upload tag")
        release_id = positive(release_id, RELEASE_ID_LABEL)
        require(
            path.is_absolute() and NAME_RE.fullmatch(path.name), "Unsafe upload path"
        )
        require(
            path.is_file() and not path.is_symlink(), "Upload must be a regular file"
        )
        parent = path.parent.resolve(strict=True)
        require(
            parent.parent == Path(tempfile.gettempdir()).resolve()
            and parent.name.startswith(
                ("release-candidate-", "release-promote-", "release-versioned-")
            )
            and "#" not in str(path),
            "Upload must come from the private release staging directory",
        )
        # A draft is not returned by the published-release-by-tag endpoint.
        # Reusing its creation ID avoids a separate GraphQL draft lookup for
        # every file. Never accept an arbitrary upload host from response data.
        endpoint = (
            f"https://uploads.github.com/{self.base}/releases/{release_id}/assets"
            f"?name={quote(path.name, safe='')}"
        )
        context = f"upload {tag} {path.name}"
        expected = self._upload_asset_identity(path)
        command = [
            "gh", "api", "--hostname", GITHUB_HOSTNAME, "--include",
            "--method", "POST", "-H", "Content-Type: application/octet-stream",
            "--input", str(parent / path.name), "--", endpoint,
        ]

        for attempt in range(2):
            confirmed, retryable, outcome = self._post_upload_once(
                command, path, expected, context,
            )
            if confirmed:
                return
            try:
                if self._readback_uploaded_asset(tag, path, release_id, expected):
                    return
            except (ReleaseError, OSError) as error:
                # Never echo API bodies, headers, asset URLs, or subprocess output.
                raise GitHubError(
                    f"{context}: attempt {attempt + 1} outcome={outcome}; "
                    "reconciliation=failed; draft remains unpublished"
                ) from error
            if not retryable or attempt != 0:
                raise GitHubError(
                    f"{context}: attempt {attempt + 1} outcome={outcome}; "
                    "reconciliation=absent; draft remains unpublished"
                )
            # The completed inventory GET proved that the exact asset was absent.
            # Permit a single bounded retry; the next outcome can only reconcile.
        raise AssertionError("Upload reconciliation loop must return or raise")


def repository_info(gh: GitHub) -> JSONObject:
    """Read the repository identity and authoritative default branch."""
    info = cast(JSONObject, gh.api(""))
    require(isinstance(info, dict), "Invalid repository response")
    require(
        cast(str, info.get("full_name", "")).lower() == gh.repo.lower(),
        "Repository identity mismatch",
    )
    require(bool(info.get("default_branch")), "Repository has no default branch")
    return info


def require_fuzzing_policy(policy: JSONObject) -> None:
    """Validate an adopted fuzz policy without importing it for legacy policies."""
    if "fuzzing" not in policy:
        return
    if __package__:
        from .release_fuzz import configuration
    else:
        from release_fuzz import configuration

    try:
        configuration(policy)
    except ValueError as error:
        raise ReleaseError(str(error)) from error


def compact_stable_distribution(policy: JSONObject) -> bool:
    """Enable only the reviewed unsigned promote-bytes distribution mode."""
    if "stable_distribution" not in policy:
        return False
    require(policy["stable_distribution"] == "rc-payloads-v1",
            "Unsupported stable_distribution; expected rc-payloads-v1")
    require(not RELEASE_SIGNATURES_REQUIRED and not policy.get("sign_releases"),
            COMPACT_SIGNING_UNSUPPORTED)
    require(isinstance(policy.get("versioning"), dict)
            and cast(JSONObject, policy["versioning"]).get("promotion") == "promote-bytes",
            "Compact distribution requires promote-bytes versioning")
    return True


def require_release_policy(policy: object, repo: str, qualified: bool) -> None:
    """Check policy identity, release mode, and required eligibility blockers."""
    require(isinstance(policy, dict), "Source release policy must be an object")
    policy = cast(JSONObject, policy)
    require(
        isinstance(policy.get("repository"), str)
        and cast(str, policy["repository"]).lower() == repo.lower(),
        "Source policy repository mismatch",
    )
    require(policy.get("mode") == "release", "Source policy mode must be release")
    compact_stable_distribution(policy)
    require_fuzzing_policy(policy)
    if "channel_validation_workflows" in policy:
        if __package__:
            from .release_validation import channel_workflows
        else:
            from release_validation import channel_workflows

        try:
            channel_workflows(policy)
        except ValueError as error:
            raise ReleaseError(str(error)) from error
    for field in ("release_blockers", "stable_blockers"):
        blockers = policy.get(field, [])
        require(
            isinstance(blockers, list)
            and all(isinstance(item, str) and item.strip() for item in blockers),
            f"Source policy {field} must be a list of nonempty strings",
        )
        if qualified:
            require(
                not blockers,
                f"Source policy has unresolved {field}; create a new RC after resolving them",
            )


def validation_profile(policy: JSONObject, channel: str) -> JSONObject | None:
    """Keep legacy policies self-contained and require explicit new profiles."""
    if "channel_validation_workflows" not in policy:
        return None
    if __package__:
        from .release_validation import profile
    else:
        from release_validation import profile

    try:
        return profile(policy, channel)
    except ValueError as error:
        raise ReleaseError(str(error)) from error


def validate_fuzz_manifest(manifest: JSONObject, policy: JSONObject) -> None:
    """Bind the optional fuzz profile and RC receipt to the immutable inventory."""
    if "fuzzing" not in policy:
        return
    if __package__:
        from .release_fuzz import profile
    else:
        from release_fuzz import profile

    require(
        json_bytes(manifest.get("fuzzing_profile")) == json_bytes(profile(policy, cast(str, manifest["channel"]))),
        "Manifest fuzzing profile differs from its source policy/channel",
    )
    if manifest["channel"] == "rc":
        assets = {item["name"]: item for item in cast(list[JSONObject], manifest["assets"])}
        receipt = assets.get("release-inputs-fuzz.json", {})
        require(
            "fuzz-report.json" in assets and bool(receipt)
            and manifest.get("validation_receipts") == [{"name": "release-inputs-fuzz.json", "sha256": receipt.get("sha256")}],
            "RC fuzz validation evidence is absent from the immutable asset inventory",
        )


def validate_validation_manifest(manifest: JSONObject) -> None:
    """A candidate's profile must match the policy frozen at its source SHA."""
    policy = cast(JSONObject, cast(JSONObject, manifest["source_policy"])["data"])
    expected = validation_profile(policy, cast(str, manifest["channel"]))
    require(
        json_bytes(manifest.get("validation_profile")) == json_bytes(expected),
        "Manifest validation profile differs from its source policy/channel",
    )
    validate_fuzz_manifest(manifest, policy)


def require_current_fuzzing(gh: GitHub, candidate_policy: JSONObject, current_sha: str) -> None:
    """An adopted project cannot qualify an older RC that predates fuzzing."""
    current = cast(JSONObject, source_policy_snapshot(gh, current_sha)["data"])
    if "fuzzing" in current:
        if __package__:
            from .release_fuzz import configuration
        else:
            from release_fuzz import configuration

        require(configuration(candidate_policy) is not None,
                "Current release policy requires fuzzing; create a new RC after adoption")


def validate_validation_run(
    gh: GitHub, run: JSONObject, policy: JSONObject, channel: str, *, direct: bool = False
) -> None:
    """Require the selected profile and CI gate in the exact run attempt."""
    require(not direct or channel == "stable", "Direct validation applies only to stable")
    has_profile = validation_profile(policy, channel) is not None
    if not has_profile and "fuzzing" not in policy and not direct:
        return
    if __package__:
        from .release_validation import check_run_jobs
    else:
        from release_validation import check_run_jobs

    jobs = gh.pages(
        f"actions/runs/{positive(run.get('id'), 'run ID')}/attempts/{positive(run.get('run_attempt'), 'run attempt')}/jobs",
        "jobs",
    )
    try:
        if direct:
            checks = [
                job for job in jobs
                if job.get("name") == "checks"
                or str(job.get("name", "")).startswith("checks / ")
            ]
            if any(job.get("conclusion") != "skipped" for job in checks):
                raise ValueError("Direct stable must skip validation checks")
        elif has_profile:
            check_run_jobs(jobs, channel, cast(str, run["head_sha"]))
        if "fuzzing" in policy:
            if __package__:
                from .release_fuzz import check_run_jobs as check_fuzz_jobs
            else:
                from release_fuzz import check_run_jobs as check_fuzz_jobs

            check_fuzz_jobs(jobs, channel, cast(str, run["head_sha"]))
    except ValueError as error:
        raise ReleaseError(str(error)) from error


def source_policy_snapshot(gh: GitHub, sha: str) -> JSONObject:
    """Bind eligibility to the policy at the exact candidate source commit."""
    require(SHA_RE.fullmatch(sha), "Invalid source policy commit SHA")
    response = cast(JSONObject, gh.api(f"contents/{POLICY}?ref={sha}"))
    require(
        isinstance(response, dict)
        and response.get("type") == "file"
        and response.get("path") == POLICY
        and response.get("encoding") == "base64",
        "Source commit must contain a regular release policy file",
    )
    encoded = response.get("content")
    require(
        isinstance(encoded, str) and len(encoded) <= 400_000,
        "Invalid or oversized source policy content",
    )
    try:
        raw = base64.b64decode("".join(cast(str, encoded).split()), validate=True)
    except ValueError as exc:
        raise ReleaseError("Invalid source policy base64 content") from exc
    require(
        len(raw) <= 250_000 and response.get("size") == len(raw),
        "Source policy size mismatch",
    )
    # Git's object identifier is SHA-1; payload security uses SHA-256 separately.
    blob_sha = hashlib.sha1(
        b"blob " + str(len(raw)).encode() + b"\0" + raw, usedforsecurity=False
    ).hexdigest()
    require(response.get("sha") == blob_sha, "Source policy Git blob identity mismatch")
    data = parse_json(raw, "source release policy")
    require_release_policy(data, gh.repo, qualified=False)
    return {
        "schema": 1,
        "path": POLICY,
        "git_blob_sha": blob_sha,
        "sha256": digest(raw),
        "data": data,
    }


def validate_policy_snapshot(snapshot: object, repo: str) -> None:
    """Check the recorded policy schema, hashes, and stable eligibility."""
    require(
        isinstance(snapshot, dict)
        # JSON booleans must not qualify as integer schema versions.
        and type(snapshot.get("schema")) is int  # pylint: disable=unidiomatic-typecheck
        and snapshot["schema"] == 1
        and snapshot.get("path") == POLICY,
        "Manifest requires a versioned source policy snapshot",
    )
    snapshot = cast(JSONObject, snapshot)
    require(
        isinstance(snapshot.get("git_blob_sha"), str)
        and SHA_RE.fullmatch(cast(str, snapshot["git_blob_sha"]))
        and isinstance(snapshot.get("sha256"), str)
        and re.fullmatch(SHA256_PATTERN, cast(str, snapshot["sha256"])),
        "Invalid source policy snapshot hashes",
    )
    require_release_policy(snapshot.get("data"), repo, qualified=True)


def check_ancestry(gh: GitHub, sha: str, default_branch: str) -> None:
    """Require the source commit to remain on the current default branch."""
    comparison = cast(
        JSONObject, gh.api(f"compare/{sha}...{quote(default_branch, safe='')}")
    )
    require(
        comparison.get("status") in ("ahead", "identical"),
        "Source commit is not an ancestor of the current default branch",
    )
    require(
        cast(JSONObject, comparison.get("merge_base_commit", {})).get("sha") == sha,
        "Source/default branch ancestry could not be verified",
    )


def checked_out_sha() -> str:
    """Return the exact local commit used by the publication process."""
    # Developer/CI toolchain selected by the invoking operator via PATH. Release
    # builds also run on Windows, where the supervised POSIX runner refuses to
    # start, so read the commit with the interpreter's own portable subprocess.
    result = subprocess.run(  # nosec B603, B607
        [resolve_executable("git"), "rev-parse", "HEAD"],
        capture_output=True, text=True, timeout=15, check=False,
    )
    require(result.returncode == 0, "Must run from the checked-out release repository")
    return result.stdout.strip()


def workflow_tree(gh: GitHub, sha: str) -> str:
    """Read the immutable workflow tree without a truncated recursive Git diff."""
    entries = cast(list[JSONObject], gh.api(f"contents/.github?ref={sha}"))
    require(
        isinstance(entries, list)
        and len(entries) < 1000
        and all(isinstance(entry, dict) for entry in entries),
        "Cannot verify the complete source .github directory",
    )
    matches = [
        entry
        for entry in entries
        if entry.get("name") == "workflows" or entry.get("path") == ".github/workflows"
    ]
    require(
        len(matches) == 1
        and matches[0].get("name") == "workflows"
        and matches[0].get("path") == ".github/workflows"
        and matches[0].get("type") == "dir"
        and isinstance(matches[0].get("sha"), str)
        and SHA_RE.fullmatch(cast(str, matches[0]["sha"])),
        "Cannot verify a regular source .github/workflows directory",
    )
    return cast(str, matches[0]["sha"])


def check_workflow_publication(gh: GitHub, sha: str) -> None:
    """Reject known workflow-token failures before consuming a version or tag.

    GitHub cannot atomically bind this read-only preflight to release creation.
    A later default-branch change can still fail closed after partial writes.
    """
    require(
        isinstance(sha, str) and SHA_RE.fullmatch(sha), "Invalid release source SHA"
    )
    if getattr(gh, "workflow_scope_verified", False) is True:
        return
    info = repository_info(gh)
    branch = cast(str, info["default_branch"])
    path = f"git/ref/heads/{quote(branch, safe='')}"
    ref = cast(JSONObject, gh.api(path))
    require(
        isinstance(ref, dict)
        and ref.get("ref") == f"refs/heads/{branch}"
        and isinstance(ref.get("object"), dict)
        and cast(JSONObject, ref["object"]).get("type") == "commit"
        and isinstance(cast(JSONObject, ref["object"]).get("sha"), str)
        and SHA_RE.fullmatch(cast(str, cast(JSONObject, ref["object"])["sha"])),
        "Cannot verify default HEAD before release publication",
    )
    head = cast(str, cast(JSONObject, ref["object"])["sha"])
    if sha == head:
        return
    require(
        workflow_tree(gh, sha) == workflow_tree(gh, head),
        "Release source workflows differ from current default HEAD; "
        "create and accept a new candidate before publication",
    )
    require(
        repository_info(gh)["default_branch"] == branch
        and cast(JSONObject, gh.api(path)) == ref,
        "Default branch changed during publication preflight; retry at current HEAD",
    )


# Verify each independently supplied identity before recording supersession.
# pylint: disable-next=too-many-locals
def superseded_candidate(
    gh: GitHub, info: JSONObject, run: JSONObject, channel: str
) -> JSONObject | None:
    """Skip only automatic candidates with a proven newer default-branch run.

    This is not a publication claim about the successor: its checks may still
    fail. API errors and an unproven replacement remain failures. Call again
    immediately before publication writes; GitHub provides no atomic head/tag CAS.
    """
    if (run["event"], channel) not in {("push", "beta"), ("schedule", "nightly")}:
        return None
    branch = cast(str, info["default_branch"])
    require(
        repository_info(gh)["default_branch"] == branch,
        "Default branch changed during this run; dispatch a fresh release",
    )
    path = f"git/ref/heads/{quote(branch, safe='')}"
    ref = cast(JSONObject, gh.api(path))
    require(
        isinstance(ref, dict)
        and ref.get("ref") == f"refs/heads/{branch}"
        and isinstance(ref.get("object"), dict)
        and cast(JSONObject, ref["object"]).get("type") == "commit"
        and isinstance(cast(JSONObject, ref["object"]).get("sha"), str)
        and SHA_RE.fullmatch(cast(str, cast(JSONObject, ref["object"])["sha"])),
        "Cannot verify current default branch for automatic publication",
    )
    head = cast(str, cast(JSONObject, ref["object"])["sha"])
    if head == run["head_sha"]:
        return None
    comparison = cast(JSONObject, gh.api(f"compare/{run['head_sha']}...{head}"))
    require(
        isinstance(comparison, dict)
        and comparison.get("status") == "ahead"
        and cast(JSONObject, comparison.get("merge_base_commit", {})).get("sha")
        == run["head_sha"],
        "Automatic release source is not a verified ancestor of current default HEAD",
    )
    replacement = cast(
        JSONObject,
        gh.api(
            "actions/workflows/release-pipeline.yml/runs"
            f"?branch={quote(branch, safe='')}&event=push&head_sha={head}&per_page=100"
        ),
    )
    # A boolean is not an authoritative API count.
    # pylint: disable-next=unidiomatic-typecheck
    require(
        isinstance(replacement, dict)
        and type(replacement.get("total_count")) is int
        and replacement["total_count"] == 1
        and isinstance(replacement.get("workflow_runs"), list)
        and len(cast(list[object], replacement["workflow_runs"])) == 1,
        "Default branch advanced without one proven replacement release run; "
        "inspect its release workflow and dispatch a fresh run at current HEAD",
    )
    successor = cast(list[JSONObject], replacement["workflow_runs"])[0]
    require(isinstance(successor, dict), "Invalid replacement release run")
    validate_run_provenance(
        gh, successor, info, head, positive(successor.get("run_attempt"), "run attempt")
    )
    require(
        successor.get("event") == "push"
        and positive(successor.get("id"), "successor run ID")
        > positive(run.get("id"), "source run ID")
        and positive(successor.get("run_number"), "successor run number")
        > positive(run.get("run_number"), "source run number")
        and successor.get("status")
        in {"queued", "requested", "pending", "waiting", "in_progress", "completed"},
        "Replacement must be a newer automatic run of the default-branch release workflow",
    )
    require(
        cast(JSONObject, gh.api(path)) == ref,
        "Default branch changed while verifying replacement; retry at current HEAD",
    )
    return {
        "status": "superseded",
        "source_sha": run["head_sha"],
        "superseded_by": head,
        "successor_run_id": str(successor["id"]),
        "successor_run_url": f"https://github.com/{gh.repo}/actions/runs/{successor['id']}",
    }


def check_execution(
    gh: GitHub, run_id: int, channel: str, info: JSONObject, run: JSONObject
) -> None:
    """Bind publication to the expected Actions repository, ref, run and event."""
    require(
        os.environ.get("GITHUB_ACTIONS") == "true",
        "Publication must run inside GitHub Actions; dispatch the release workflow locally",
    )
    require(
        os.environ.get("GITHUB_REPOSITORY", "").lower() == gh.repo.lower(),
        "Execution repository mismatch",
    )
    require(os.environ.get("GITHUB_RUN_ID") == str(run_id), "Execution run ID mismatch")
    require(
        os.environ.get("GITHUB_RUN_ATTEMPT") == str(run.get("run_attempt")),
        "Execution run attempt mismatch",
    )
    require(
        os.environ.get("GITHUB_REF") == f"refs/heads/{info['default_branch']}",
        "Dispatch must target the default branch",
    )
    require(
        os.environ.get("GITHUB_WORKFLOW_REF")
        == f"{info['full_name']}/{WORKFLOW}@refs/heads/{info['default_branch']}",
        "Execution workflow mismatch",
    )
    require(
        checked_out_sha() == run.get("head_sha"),
        "Checkout does not match the source run SHA",
    )
    event = os.environ.get("GITHUB_EVENT_NAME")
    require(event == run.get("event"), "Execution event mismatch")
    allowed = {
        "nightly": {"schedule", "workflow_dispatch"},
        "beta": {"push", "workflow_dispatch"},
        "rc": {"workflow_dispatch"},
        "stable": {"workflow_dispatch"},
    }
    require(event in allowed[channel], f"Event cannot publish channel {channel}")
    if event == "workflow_dispatch":
        event_file = os.environ.get("GITHUB_EVENT_PATH")
        require(bool(event_file), "Missing workflow dispatch event")
        payload = parse_json(
            Path(cast(str, event_file)).read_bytes(), "workflow dispatch event"
        )
        require(
            isinstance(payload, dict)
            and payload.get("inputs", {}).get("channel") == channel,
            f"Workflow dispatch input channel must be {channel}",
        )


def validate_run_provenance(
    gh: GitHub | CreateReadback, run: JSONObject, info: JSONObject, sha: str, attempt: int
) -> None:
    """Check immutable run identity before considering its changing status."""
    require(
        cast(
            str, cast(JSONObject, run.get("repository", {})).get("full_name", "")
        ).lower()
        == gh.repo.lower(),
        "Source run belongs to another repository",
    )
    require(
        cast(
            str, cast(JSONObject, run.get("head_repository", {})).get("full_name", "")
        ).lower()
        == gh.repo.lower(),
        "Source run comes from another repository",
    )
    require(
        run.get("head_sha") == sha and SHA_RE.fullmatch(sha), "Source run SHA mismatch"
    )
    require(run.get("path") == WORKFLOW, "Source run uses an unexpected workflow path")
    require(
        run.get("head_branch") == cast(str, info["default_branch"]),
        "Source run does not target the default branch",
    )
    require(
        run.get("event") in ("push", "schedule", "workflow_dispatch"),
        "Untrusted source run event",
    )
    require(
        run.get("run_attempt") == attempt,
        "Source run was rerun; evidence is not from its latest attempt",
    )


def _execution_timestamp(value: object, label: str) -> datetime:
    """Normalize timezone-explicit Actions timestamps before comparing intervals."""
    require(isinstance(value, str), f"Missing or malformed {label}")
    text = cast(str, value)
    if text.endswith("Z"):
        local_time = text[:-1]
    else:
        local_time, offset = text[:-6], text[-6:]
        require(re.fullmatch(r"[+-](?:[01]\d|2[0-3]):[0-5]\d", offset, re.ASCII) is not None,
                f"Missing or malformed {label}")
    require(re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?", local_time, re.ASCII
    ) is not None, f"Missing or malformed {label}")
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError as error:
        raise ReleaseError(f"Missing or malformed {label}") from error


def _require_job_steps(job: JSONObject, start: datetime, end: datetime,
                       boundary: datetime | None) -> None:
    """Require an executed step list contained in its job's reported interval.

    ``boundary`` is the attempt the steps must reach. It is ``None`` for an
    execution an earlier attempt recorded, where the exact record match already
    supplies that attempt, so the job interval bounds the steps on its own.
    """
    steps = job.get("steps")
    require(isinstance(steps, list) and bool(steps), "Successful job lacks execution steps")
    require(all(isinstance(step, dict) for step in steps), "Malformed job execution step")
    successful_steps = [step for step in cast(list[JSONObject], steps) if step.get("conclusion") == "success"]
    require(bool(successful_steps), "Successful job lacks successful execution steps")
    for step in successful_steps:
        require(step.get("status") == "completed", "Successful job has incomplete execution steps")
        step_start = _execution_timestamp(step.get("started_at"), "step start")
        step_end = _execution_timestamp(step.get("completed_at"), "step completion")
        # GitHub can timestamp its initial runner setup before the enclosing
        # job reports starting. It must still cross the job start in this same
        # attempt.
        setup_boundary = (step is steps[0] and type(step.get("number")) is int
                          and step["number"] == 1 and step.get("name") == "Set up job"
                          and 0 < (start - step_start).total_seconds()
                          <= SETUP_STEP_EARLY_START_SECONDS
                          and (boundary is None or boundary <= step_start)
                          and start <= step_end <= end)
        require(start <= step_start <= step_end <= end or setup_boundary,
                "Executed step lies outside the current job interval")


def _require_fresh_job_timing(job: JSONObject, boundary: datetime) -> None:
    """A cloned success is not proof that its job or steps executed this attempt."""
    start = _execution_timestamp(job.get("started_at"), JOB_START_LABEL)
    end = _execution_timestamp(job.get("completed_at"), "job completion")
    require(boundary <= start <= end, "Successful job predates the current release attempt")
    _require_job_steps(job, start, end, boundary)


def _same_execution(job: JSONObject, recorded: JSONObject) -> bool:
    """Match the execution record Actions copies unchanged into a later attempt."""
    keys = ("name", "head_sha", "started_at", "completed_at", "steps")
    return all(job.get(key) == recorded.get(key) for key in keys)


def _earlier_attempt_jobs(
    gh: GitHub, run_id: int, sha: str, attempt: int
) -> list[JSONObject]:
    """Read earlier attempts' successful executions of this same run.

    Unreadable or unrelated attempt data authorizes nothing: the caller then
    rejects the predating job rather than accepting an unverifiable success.
    """
    recorded: list[JSONObject] = []
    for earlier in range(1, attempt):
        try:
            reported = gh.pages(f"actions/runs/{run_id}/attempts/{earlier}/jobs", "jobs")
        except (ReleaseError, ValueError, OSError, KeyError):
            continue
        if not isinstance(reported, list):
            continue
        recorded.extend(
            job for job in reported
            if isinstance(job, dict)
            and job.get("head_sha") == sha
            and job_attempt_matches(job, earlier)
            and job.get("status") == "completed"
            and job.get("conclusion") == "success"
        )
    return recorded


def require_current_attempt_jobs(
    gh: GitHub, run_id: int, sha: str, attempt: int, jobs: list[JSONObject], *,
    require_active: bool = False, publisher_run: JSONObject | None = None,
) -> JSONObject | None:
    """Keep historical first-attempt compatibility; live proofs need fresh status."""
    if attempt == 1 and not require_active:
        return
    raw_detail = gh.api(f"actions/runs/{run_id}/attempts/{attempt}")
    require(isinstance(raw_detail, dict), "Malformed release attempt metadata")
    detail = cast(JSONObject, raw_detail)
    require(detail.get("id") == run_id and detail.get("run_attempt") == attempt
            and detail.get("head_sha") == sha and detail.get("path") == WORKFLOW,
            "Release attempt metadata identity mismatch")
    if require_active:
        require(isinstance(publisher_run, dict),
                "Publisher proof requires a fresh exact-attempt response")
        detail = require_active_attempt(detail, cast(JSONObject, publisher_run))
        if attempt == 1:
            return detail
    boundary = _execution_timestamp(detail.get("run_started_at"), "release attempt start")
    earlier: list[JSONObject] | None = None
    for job in jobs:
        if job.get("status") != "completed" or job.get("conclusion") != "success":
            continue
        require(job.get("head_sha") == sha and job_attempt_matches(job, attempt),
                "Successful job differs from the current release attempt")
        if _execution_timestamp(job.get("started_at"), JOB_START_LABEL) >= boundary:
            _require_fresh_job_timing(job, boundary)
            continue
        # Re-running only failed jobs leaves successful producers in place. Actions
        # reports them again under this attempt number with their original clocks,
        # so accept exactly the execution the earlier attempt recorded, never an
        # arbitrary stale success.
        if earlier is None:
            earlier = _earlier_attempt_jobs(gh, run_id, sha, attempt)
        require(any(_same_execution(job, recorded) for recorded in earlier),
                "Successful job predates the current release attempt")
        start = _execution_timestamp(job.get("started_at"), JOB_START_LABEL)
        end = _execution_timestamp(job.get("completed_at"), "job completion")
        # Its own attempt, not this one, bounds the recorded step timestamps.
        _require_job_steps(job, start, end, None)
    return detail


def release_gate_ready(
    gh: GitHub, run_id: int, sha: str, attempt: int, *, allow_pending: bool = False,
    publisher_proof: ExecutionJobProof | None = None,
    publisher_run: JSONObject | None = None,
) -> bool:
    """Require exact gate success; optionally report unfinished API metadata."""
    jobs = gh.pages(f"actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs")
    gates = [job for job in jobs if job.get("name") == "Release gate"]
    failure = "Exactly one successful, completed Release gate is required; skipped is not a pass"
    if not gates and allow_pending:
        return False
    require(len(gates) == 1, failure)
    gate = gates[0]
    require(gate.get("head_sha") == sha, "Release gate SHA mismatch")
    if allow_pending and gate.get("status") in {
        "queued",
        "requested",
        "pending",
        "waiting",
        "in_progress",
    }:
        require(gate.get("conclusion") is None, failure)
        return False
    require(
        gate.get("status") == "completed" and gate.get("conclusion") == "success",
        failure,
    )
    current_attempt = require_current_attempt_jobs(
        gh, run_id, sha, attempt, jobs,
        require_active=publisher_proof is not None,
        publisher_run=publisher_run,
    )
    if publisher_proof is not None:
        require(current_attempt is not None, "Publisher attempt metadata was not rechecked")
        current = current_attempt
        matches = [
            job for job in jobs
            if job.get("check_run_url") is not None
            and execution_check_url_id(job.get("check_run_url"), gh.repo)
            == publisher_proof.check_run_id
        ]
        require(len(matches) == 1, "Current publisher job is missing from its attempt")
        job = matches[0]
        require(job.get("run_id") == run_id and job.get("head_sha") == sha
                and job_attempt_matches(job, attempt),
                "Current publisher job differs from its attempt")
        observed = require_executing_job(
            job,
            cast(JSONObject, current),
            gh.repo,
            publisher_proof.check_run_id,
            allow_pending_steps=allow_pending,
        )
        if observed is None:
            return False
        require(observed == publisher_proof,
                "Publisher execution proof is stale or changed")
    return True


# Keep the independently verified provenance fields explicit at each call site.
# pylint: disable-next=too-many-arguments
NEVER_EVALUATED_JOB = frozenset({"cancelled", "abandoned", "timed_out"})


def unplaced_jobs(gh: GitHub, run_id: int, attempt: int) -> tuple[str, ...]:
    """The jobs of a run nobody was placed on, or a refusal naming what it ran.

    A matrix worker GitHub never placed settles `cancelled` with `runner_name: ""`
    and no step, and it makes the run's own conclusion `failure` even when every
    gate in the run succeeded. That absence is returned by name; a job that took a
    step and did not succeed is a verdict and refuses here, and evidence that
    cannot be told apart refuses with what it could not distinguish.
    """
    jobs = gh.pages(f"actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs")
    require(jobs, "Source run recorded no jobs")
    absent = []
    for job in jobs:
        name = str(job.get("name") or "unknown")
        require(job.get("status") == "completed",
                f"Source job {name} has not settled: it is {job.get('status') or 'unknown'}")
        conclusion = str(job.get("conclusion") or "unknown")
        if conclusion in {"success", "skipped"}:
            continue
        runner = str(job.get("runner_name") or "").strip()
        steps = job.get("steps") or []
        if steps:
            raise ReleaseError(
                f"Source job {name} settled {conclusion} after {len(steps)} step(s) on "
                f"{runner or 'no runner'}")
        require(not runner,
                f"Runner {runner} was assigned to {name} and no step is recorded, so "
                "whether it evaluated cannot be told")
        require(conclusion in NEVER_EVALUATED_JOB,
                f"Source job {name} settled {conclusion}, which is a verdict rather than "
                "the absence of a runner")
        absent.append(name)
    return tuple(absent)


def validate_run(
    gh: GitHub,
    run: JSONObject,
    info: JSONObject,
    sha: str,
    attempt: int,
    completed: bool,
    gate: bool = True,
) -> tuple[str, ...]:
    """Verify run provenance and require one explicitly successful Release gate.

    A run GitHub concludes `failure` because a worker was never placed is not a
    verdict: its own gate is, and so is every job that ran. When the conclusion is
    not `success` this reads the run's jobs and returns the ones nobody was placed
    on, so the caller can state them; everything else still refuses.
    """
    validate_run_provenance(gh, run, info, sha, attempt)
    absent: tuple[str, ...] = ()
    if completed:
        if run.get("status") == "completed" and run.get("conclusion") == "success":
            absent = ()
        else:
            require(run.get("status") == "completed",
                    "Source run has not settled: it is "
                    f"{run.get('status') or 'unknown'}")
            absent = unplaced_jobs(gh, positive(run.get("id"), RUN_ID_LABEL), attempt)
            require(absent,
                    "Source run concluded "
                    f"{run.get('conclusion') or 'unknown'} with no unplaced job to explain it")
    else:
        require(
            run.get("status") == "in_progress", "Publication run is not in progress"
        )
    if gate:
        release_gate_ready(gh, positive(run.get("id"), RUN_ID_LABEL), sha, attempt)
    return absent


class ExecutionJobProof(NamedTuple):
    """Ephemeral local identity; never copied from or serialized into API metadata."""

    job_id: int
    check_run_id: int
    runner_id: int
    runner_name: str


def job_attempt_matches(job: JSONObject, attempt: int) -> bool:
    """Use the exact-attempt endpoint when GitHub omits optional job run_attempt."""
    if "run_attempt" not in job:
        return True
    value = job["run_attempt"]
    return type(value) is int and value == attempt


def execution_check_run_id() -> int | None:
    """Only a workflow step's official job context enables the alternate proof."""
    value = os.environ.get("RELEASE_EXECUTION_CHECK_RUN_ID", "")
    if not value:
        return None
    require(re.fullmatch(POSITIVE_INTEGER_PATTERN, value, re.ASCII) is not None,
            "Invalid execution check-run ID")
    return int(value)


def require_active_attempt(current: object, run: JSONObject) -> JSONObject:
    """Do not let an attempt response replace a conflicting or terminal identity."""
    require(isinstance(current, dict), "Malformed execution attempt")
    current = cast(JSONObject, current)
    for key in ("id", "run_attempt", "head_sha", "path", "event"):
        require(type(current.get(key)) is type(run[key]) and current[key] == run[key],
                "Execution attempt identity changed")
    require(current.get("conclusion") is None and current.get("status") in
            {"queued", "requested", "pending", "waiting", "in_progress"},
            "Execution attempt is not active")
    return current


def require_pending_execution_steps(
    steps: list[JSONObject], start: datetime, now: datetime, boundary: datetime,
) -> None:
    """Only consistent queued steps may wait; completed-only or invalid data fails."""
    pending = False
    for step in steps:
        if step.get("status") == "queued":
            require(all(step.get(key) is None for key in
                        ("conclusion", "started_at", "completed_at")),
                    "Queued execution step already started or concluded")
            pending = True
        else:
            require(step.get("status") == "completed"
                    and step.get("conclusion") in {"success", "skipped"},
                    "Invalid pending execution step state")
            if step.get("conclusion") == "skipped" and all(
                step.get(key) is None for key in ("started_at", "completed_at")
            ):
                continue
            step_start = _execution_timestamp(step.get("started_at"), "completed step start")
            step_end = _execution_timestamp(step.get("completed_at"), "completed step end")
            setup_boundary = (
                step is steps[0]
                and type(step.get("number")) is int
                and step["number"] == 1
                and step.get("name") == "Set up job"
                and 0 < (start - step_start).total_seconds() <= 1
                and boundary <= step_start
                and start <= step_end
            )
            require((start <= step_start or setup_boundary) and step_start <= step_end <= now,
                    "Completed step lies outside its current job")
    require(pending, "Executing job has only terminal steps")


def require_executing_job_timing(
    job: JSONObject, run: JSONObject, *, allow_pending_steps: bool = False,
) -> bool:
    """Require a current-attempt job and one presently executing, dated step."""
    boundary = _execution_timestamp(run.get("run_started_at"), "execution attempt start")
    start = _execution_timestamp(job.get("started_at"), "executing job start")
    now = datetime.now(timezone.utc)
    require(boundary <= start <= now, "Executing job predates its attempt or is future-dated")
    steps = job.get("steps")
    require(isinstance(steps, list) and bool(steps), "Executing job lacks steps")
    numbers: set[int] = set()
    active: list[JSONObject] = []
    for step in cast(list[object], steps):
        require(isinstance(step, dict), "Malformed executing job step")
        step = cast(JSONObject, step)
        number = step.get("number")
        require(type(number) is int and number > 0 and number not in numbers,
                "Invalid or duplicate executing step number")
        numbers.add(cast(int, number))
        if step.get("status") == "in_progress":
            active.append(step)
    if not active and allow_pending_steps:
        require_pending_execution_steps(cast(list[JSONObject], steps), start, now, boundary)
        return False
    require(len(active) == 1, "Exactly one executing step is required")
    step = active[0]
    require(step.get("conclusion") is None and step.get("completed_at") is None,
            "Executing step already completed")
    step_start = _execution_timestamp(step.get("started_at"), "executing step start")
    require(start <= step_start <= now, "Executing step lies outside its current job")
    return True


def execution_check_url_id(value: object, repository: str) -> int:
    """Accept only GitHub's exact check route; repository casing is not identity."""
    require(isinstance(value, str), INVALID_EXECUTION_CHECK_RUN_URL)
    match = re.fullmatch(
        r"https://api\.github\.com/repos/([^/]+/[^/]+)/check-runs/([1-9]\d*)",
        cast(str, value), re.ASCII,
    )
    if match is None:
        raise ReleaseError(INVALID_EXECUTION_CHECK_RUN_URL)
    require(REPO_RE.fullmatch(match[1]) and match[1].casefold() == repository.casefold(),
            "Execution check-run repository mismatch")
    return int(match[2])


def require_executing_job(
    job: object, run: JSONObject, repository: str, check_run_id: int,
    *, allow_pending_steps: bool = False,
) -> ExecutionJobProof | None:
    """Bind a REST job to official check-run context, not display or matrix names."""
    require(type(check_run_id) is int and check_run_id > 0, "Invalid execution check-run ID")
    require(isinstance(job, dict), "Malformed executing job")
    job = cast(JSONObject, job)
    for field, value in (("run_id", run["id"]), ("head_sha", run["head_sha"])):
        require(type(job.get(field)) is type(value) and job[field] == value,
                "Executing job identity changed")
    # The attempt-specific jobs endpoint is authoritative for attempt identity.
    # GitHub's REST schema does not require run_attempt on job objects; if it is
    # present, it must still agree with the exact attempt requested above.
    require(job_attempt_matches(job, cast(int, run["run_attempt"])),
            "Executing job attempt differs from its exact-attempt endpoint")
    require(execution_check_url_id(job.get("check_run_url"), repository) == check_run_id,
            "Executing check-run URL changed")
    require(job.get("status") == "in_progress" and job.get("conclusion") is None
            and job.get("completed_at") is None, "Current job is not executing")
    identity, runner = job.get("id"), job.get("runner_id")
    require(type(identity) is int and identity > 0 and type(runner) is int and runner > 0,
            "Executing job lacks positive job/runner IDs")
    runner_name = os.environ.get("RUNNER_NAME", "")
    require(bool(runner_name) and job.get("runner_name") == runner_name,
            "Executing job runner mismatch")
    if not require_executing_job_timing(job, run, allow_pending_steps=allow_pending_steps):
        return None
    return ExecutionJobProof(cast(int, identity), check_run_id, cast(int, runner), runner_name)


def current_execution_job(
    gh: GitHub, run: JSONObject, check_run_id: int,
) -> ExecutionJobProof | None:
    """Select exactly one current job from every page of the exact attempt."""
    jobs = gh.pages(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs", "jobs")
    ids: set[int] = set()
    matches: list[JSONObject] = []
    for job in jobs:
        require(isinstance(job, dict), "Malformed execution job inventory")
        identity = job.get("id")
        require(type(identity) is int and identity > 0 and identity not in ids,
                "Invalid or duplicate execution job ID")
        ids.add(cast(int, identity))
        check_url = job.get("check_run_url")
        if check_url is not None and execution_check_url_id(check_url, gh.repo) == check_run_id:
            matches.append(job)
    require(len(matches) <= 1, "Duplicate current check-run jobs")
    if not matches:
        return None
    job = matches[0]
    for field, value in (("run_id", run["id"]), ("head_sha", run["head_sha"])):
        require(type(job.get(field)) is type(value) and job[field] == value,
                "Executing job identity changed")
    require(job_attempt_matches(job, cast(int, run["run_attempt"])),
            "Executing job attempt differs from its exact-attempt endpoint")
    if job.get("status") in {"queued", "requested", "pending", "waiting"}:
        require(job.get("conclusion") is None and job.get("completed_at") is None,
                "Pending execution job has a conclusion")
        return None
    return require_executing_job(job, run, gh.repo, check_run_id, allow_pending_steps=True)


def execution_deadline(deadline: float) -> None:
    """Do not start another metadata operation or accept results after expiry."""
    require(time.monotonic() < deadline,
            f"Publication metadata was not ready within {EXECUTING_RUN_WAIT_SECONDS} seconds")


def resolve_execution_run(
    gh: GitHub, run: JSONObject, check_run_id: int | None, deadline: float, need_proof: bool,
    channel: str, info: JSONObject,
) -> tuple[JSONObject, ExecutionJobProof | None, bool]:
    """Use actual attempt/job observations without changing their returned status."""
    if check_run_id is None or (run.get("status") == "in_progress" and not need_proof):
        return run, None, run.get("status") == "in_progress"
    execution_deadline(deadline)
    current = gh.api(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}")
    current = require_active_attempt(current, run)
    check_execution(gh, cast(int, run["id"]), channel, info, current)
    validate_run_provenance(gh, current, info,
                            cast(str, run["head_sha"]), cast(int, run["run_attempt"]))
    execution_deadline(deadline)
    if current.get("status") == "in_progress" and not need_proof:
        return current, None, True
    proof = current_execution_job(gh, current, check_run_id)
    execution_deadline(deadline)
    return current, proof, proof is not None


def accepted_execution_run(
    run: JSONObject, proof: ExecutionJobProof | None,
    target: list[ExecutionJobProof] | None, deadline: float,
) -> JSONObject:
    """Expose local proof only after both execution and prerequisite checks pass."""
    execution_deadline(deadline)
    if target is not None and proof is not None:
        target.append(proof)
    return run


# Execution identity is deliberately checked again on every fresh response.
# pylint: disable-next=too-many-arguments
def _wait_for_executing_run_until(
    gh: GitHub,
    run_id: int,
    channel: str,
    info: JSONObject,
    sha: str,
    attempt: int,
    deadline: float,
    gate: bool = True,
    execution_proof: list[ExecutionJobProof] | None = None,
) -> JSONObject:
    """Allow five shared minutes for Actions' run and gate metadata to catch up.

    A workflow carrying official check-run context may establish execution from
    a fresh exact-attempt response or its unique currently executing job. Raw API
    status is never rewritten. Older consumers without this context retain the
    strict aggregate-status path. All paths require the same prerequisite gate;
    terminal/conflicting evidence fails immediately, and historical completed-RC
    validation is unchanged.
    """
    check_run_id = execution_check_run_id()
    if execution_proof is not None:
        execution_proof.clear()
    reported_status = None
    while True:
        run = cast(JSONObject, gh.api(f"actions/runs/{run_id}"))
        require(run.get("id") == run_id, "Execution run identity mismatch")
        check_execution(gh, run_id, channel, info, run)
        validate_run_provenance(gh, run, info, sha, attempt)
        status = run.get("status")
        require(
            run.get("conclusion") is None, "Publication run already has a conclusion"
        )
        require(status in {"queued", "requested", "pending", "waiting", "in_progress"},
                f"Publication run is not active: {status!r}")
        run, proof, executing = resolve_execution_run(
            gh, run, check_run_id, deadline, execution_proof is not None, channel, info
        )
        status = run.get("status")
        if executing and (
            not gate or release_gate_ready(
                gh, run_id, sha, attempt, allow_pending=True,
                publisher_proof=proof, publisher_run=run if proof is not None else None,
            )
        ):
            return accepted_execution_run(run, proof, execution_proof, deadline)
        waiting_for = (
            "Release gate metadata"
            if executing
            else f"aggregate status {status!r}"
        )
        timeout_target = (
            "Release gate did not become successful"
            if executing
            else "Publication run did not become in_progress"
        )
        remaining = deadline - time.monotonic()
        require(
            remaining > 0,
            f"{timeout_target} within {EXECUTING_RUN_WAIT_SECONDS} seconds; "
            f"last status: {status!r}, run: {run_id}, attempt: {attempt}",
        )
        if waiting_for != reported_status:
            print(
                f"Waiting for Actions run {run_id}, attempt {attempt}: "
                f"{waiting_for}; at most {remaining:.0f}s remaining",
                file=sys.stderr,
            )
            reported_status = waiting_for
        time.sleep(min(2, remaining))


def wait_for_executing_run(
    gh: GitHub,
    run_id: int,
    channel: str,
    info: JSONObject,
    sha: str,
    attempt: int,
    gate: bool = True,
    execution_proof: list[ExecutionJobProof] | None = None,
) -> JSONObject:
    """Run the exact-attempt readback under one deadline for every API GET."""
    deadline = time.monotonic() + EXECUTING_RUN_WAIT_SECONDS
    token = _API_READ_DEADLINE.set(deadline)
    try:
        return _wait_for_executing_run_until(
            gh, run_id, channel, info, sha, attempt, deadline,
            gate=gate, execution_proof=execution_proof,
        )
    finally:
        _API_READ_DEADLINE.reset(token)


def closed_push_cycle(gh: GitHub, base: str, kind: str) -> JSONObject | None:
    """Stop automatic betas only for a stable version that was published.

    A tag on its own is what a publication that failed before its release
    object existed leaves behind. It published nothing and holds no bytes, so
    it does not close the cycle: the version is still waiting to be finished,
    and refusing every later candidate for it is how one failed attempt spent
    the number.
    """
    if kind != "push":
        return None
    tag = f"v{version(base)}"
    if published_release(gh, tag) is None:
        return None
    try:
        ref = cast(JSONObject, gh.api(f"git/ref/tags/{quote(tag, safe='')}"))
    except GitHubError as error:
        if error.not_found:
            return None
        raise
    require(
        isinstance(ref, dict)
        and ref.get("ref") == f"refs/tags/{tag}"
        and isinstance(ref.get("object"), dict)
        and cast(JSONObject, ref["object"]).get("type") in {"commit", "tag"}
        and isinstance(cast(JSONObject, ref["object"]).get("sha"), str)
        and re.fullmatch(
            r"[0-9a-f]{40}", cast(str, cast(JSONObject, ref["object"])["sha"])
        ),
        "Invalid stable tag response during automatic beta preparation",
    )
    return {
        "status": "version-required",
        "channel": "beta",
        "version": base,
        "build": "false",
        "plan_artifact": "",
        "reason": (
            f"Stable tag {tag} already exists; prepare and merge the next "
            "committed base version before creating another beta."
        ),
    }


def published_release(gh: GitHub, tag: str) -> JSONObject | None:
    """Return the public release at this tag, if one exists.

    A draft is not a publication: the releases-by-tag endpoint answers 404 for
    one and its inventory is read separately, which is what lets a finished
    attempt adopt what a failed one left behind.
    """
    return cast(JSONObject, gh.optional(f"releases/tags/{quote(tag, safe='')}"))


def unpublished_draft(gh: GitHub, tag: str) -> JSONObject | None:
    """Return an earlier attempt's draft release at this tag, if one exists."""
    drafts = [
        release for release in gh.pages("releases")
        if release.get("tag_name") == tag and release.get("draft") is True
    ]
    require(len(drafts) <= 1, f"More than one draft release exists: {tag}")
    return drafts[0] if drafts else None


def ensure_absent(gh: GitHub, tag: str) -> None:
    """Refuse a version that is already published.

    A version is spent by its release, never by the tag or the draft a failed
    attempt left behind: those carry no published bytes and are adopted by
    `require_publishable` once the publication proves they belong to its own
    source commit. Guarding re-publication is what this owes callers.
    """
    require(
        published_release(gh, tag) is None,
        f"Release already exists: {tag}",
    )


def claim_version(gh: GitHub, tag: str, sha: str) -> JSONObject | None:
    """Claim one unpublished version for this source commit.

    The version is refused only when something published it, or when the tag or
    the draft an earlier attempt left behind belongs to another commit. Either
    leftover is adopted otherwise: a tag with no release and a draft release name
    bytes nobody received, and refusing them is what made one failed attempt
    spend the number for ever.
    """
    require(published_release(gh, tag) is None, f"Release already exists: {tag}")
    draft = unpublished_draft(gh, tag)
    if draft is not None:
        require(
            draft.get("target_commitish") == sha,
            f"Unpublished draft release at {tag} belongs to another source "
            f"({draft.get('target_commitish')!r}, this publication is {sha}). "
            "Publish from that commit or remove that draft deliberately",
        )
    ref = gh.optional(f"git/ref/tags/{quote(tag, safe='')}")
    if ref is not None:
        require(
            isinstance(ref, dict)
            and ref.get("ref") == f"refs/tags/{tag}"
            and isinstance(ref.get("object"), dict)
            and cast(JSONObject, ref["object"]).get("type") == "commit"
            and isinstance(cast(JSONObject, ref["object"]).get("sha"), str),
            f"Invalid tag response for {tag}",
        )
        tagged = cast(str, cast(JSONObject, ref["object"])["sha"])
        require(
            tagged == sha,
            f"Tag {tag} names {tagged}, this publication is {sha}. That tag carries "
            "no release, so publish from the commit it names rather than this one",
        )
    return draft


def _open_draft(
    gh: GitHub, tag: str, sha: str, draft: JSONObject | None, payload: JSONObject,
    confirm_create: Callable[[CreateReadback], None] | None,
) -> tuple[JSONObject, bool]:
    """Finish the draft an earlier attempt left unpublished, or create one.

    A draft published nothing, so completing it spends no new version number.
    The second value reports a resumed draft, whose attachments this attempt has
    to replace rather than trust.
    """
    if draft is not None:
        release_id = positive(draft.get("id"), RELEASE_ID_LABEL)
        release = cast(JSONObject, gh.api(f"releases/{release_id}"))
        require(
            isinstance(release, dict)
            and release.get("draft") is True
            and release.get("tag_name") == tag
            and release.get("published_at") is None
            and release.get("target_commitish") == sha,
            "Draft release changed while resuming publication",
        )
        print(
            f"Resuming the unpublished draft release {release_id} of {tag}",
            file=sys.stderr,
        )
        return release, True
    if confirm_create is None:
        return cast(JSONObject, gh.api("releases", "POST", payload)), False
    try:
        return gh.create_release_once(payload), False
    except AmbiguousCreate as error:
        print(f"{error}; checking only this call's draft without replay", file=sys.stderr)
        return _reconcile_created_release(gh, payload, confirm_create), False


def _attach_verified_assets(
    gh: GitHub, tag: str, release_id: int, directory: Path, *, resumed: bool
) -> None:
    """Make the draft carry exactly the staged bytes, then re-download each one.

    Attachments a resumed draft already holds are removed rather than trusted,
    so the published inventory is the set this attempt verified.
    """
    if resumed:
        for item in gh.pages(f"releases/{release_id}/assets"):
            gh.api(
                f"releases/assets/{positive(item.get('id'), 'release asset ID')}",
                "DELETE",
            )
    for path in sorted(directory.iterdir()):
        gh.upload(tag, path, release_id=release_id)
    uploaded = gh.pages(f"releases/{release_id}/assets")
    expected = {path.name: path for path in directory.iterdir()}
    require(
        len(uploaded) == len(expected)
        and {item.get("name") for item in uploaded} == set(expected),
        "Uploaded asset inventory mismatch; draft left unpublished",
    )
    # Each asset can consume at most one full payload per bounded GET attempt.
    # Failed prefixes remain charged; caller-supplied download caps are unchanged.
    budget = DownloadBudget(sum(path.stat().st_size for path in expected.values()) * API_READ_ATTEMPTS)
    for item in uploaded:
        verify_uploaded_asset(gh, item, expected[cast(str, item["name"])], budget=budget)


def _publish_tag(gh: GitHub, tag: str, sha: str) -> bool:
    """Write the version tag once every byte the release carries is proven.

    Returns True only when this attempt created the ref, so a failure after it
    removes exactly what it added and nothing else.
    """
    try:
        gh.api("git/refs", "POST", {"ref": f"refs/tags/{tag}", "sha": sha})
        return True
    except GitHubError:
        # The tag may already stand from an attempt that died after writing it.
        ref = gh.optional(f"git/ref/tags/{quote(tag, safe='')}")
        if ref is None:
            raise
        require(
            isinstance(ref, dict)
            and ref.get("ref") == f"refs/tags/{tag}"
            and isinstance(ref.get("object"), dict)
            and cast(JSONObject, ref["object"]).get("sha") == sha,
            f"Tag {tag} was created at another commit during publication; "
            "draft left unpublished",
        )
        return False


def _discard_unpublished_tag(gh: GitHub, tag: str, sha: str) -> str:
    """Remove a tag this attempt wrote, while it still names this attempt's source.

    A tag that moved was replaced by someone else's ref, which is not this
    attempt's to delete. Best effort by design: a runner that dies cannot clean
    up, which is why `claim_version` adopts a tag left standing instead of
    refusing the version for ever.
    """
    try:
        ref: object = gh.api(f"git/ref/tags/{quote(tag, safe='')}")
    except GitHubError as error:
        if error.not_found:
            return ""
        print(f"Could not read tag {tag} after the failure: {error}", file=sys.stderr)
        return ""
    except OSError as error:
        print(f"Could not read tag {tag} after the failure: {error}", file=sys.stderr)
        return ""
    if (not isinstance(ref, dict) or not isinstance(ref.get("object"), dict)
            or cast(JSONObject, ref["object"]).get("sha") != sha):
        print(
            f"Tag {tag} no longer names this publication's source; leaving it in place",
            file=sys.stderr,
        )
        return ""
    try:
        gh.api(f"git/refs/tags/{quote(tag, safe='')}", "DELETE")
    except (ReleaseError, OSError) as error:
        print(f"Could not remove tag {tag} after the failure: {error}", file=sys.stderr)
        return ""
    return (
        f" Cleanup removed tag {tag}, which this attempt wrote and published nothing "
        "under, so this version can be published again"
    )


def next_sequence(gh: GitHub, base_version: str, channel: str) -> int:
    """Find an unused beta or RC sequence across all tags and releases."""
    require(channel in ("beta", "rc"), "Sequence only applies to beta and rc")
    prefix = f"v{version(base_version)}-{channel}."
    numbers = []
    tags = [cast(str, item.get("name", "")) for item in gh.pages("tags")]
    tags += [cast(str, item.get("tag_name", "")) for item in gh.pages("releases")]
    for tag in tags:
        if tag.startswith(prefix) and re.fullmatch(
            POSITIVE_INTEGER_PATTERN, tag[len(prefix) :], re.ASCII
        ):
            numbers.append(int(tag[len(prefix) :]))
    return max(numbers, default=0) + 1


# pylint: disable-next=too-many-arguments
def candidate_tag(
    gh: GitHub,
    channel: str,
    base_version: str,
    run_id: int,
    attempt: int,
    sequence: int | None,
    now: datetime,
) -> str:
    """Keep each validated channel, sequence and run identity component explicit."""
    prefix = f"v{version(base_version)}-{channel}."
    if channel == "nightly":
        require(sequence is None, "Nightly tags do not accept a sequence")
        return prefix + now.strftime("%Y%m%d%H%M%S") + f".{run_id}.{attempt}"
    require(channel in ("beta", "rc"), "Invalid candidate channel")
    return prefix + str(
        positive(sequence, "sequence")
        if sequence is not None
        else next_sequence(gh, base_version, channel)
    )


def reject_restricted_assets(names: Iterable[str]) -> None:
    """Reject retired package types using the current repository's static policy."""
    for name in names:
        for restriction in ASSET_RESTRICTIONS:
            if name.casefold().endswith(tuple(restriction["suffixes"])):
                raise ReleaseError(f"{restriction['reason']}: {name}")


def stage_assets(source: Path, destination: Path) -> list[JSONObject]:
    """Snapshot flat regular payload files and hash the private staged bytes."""
    require(
        source.is_dir() and not source.is_symlink(),
        "Assets must be a regular directory",
    )
    entries = sorted(source.iterdir())
    reject_restricted_assets(entry.name for entry in entries)
    assets = []
    folded_names = set()
    for entry in entries:
        require(
            not entry.is_symlink() and entry.is_file(),
            f"Assets must be flat regular files: {entry.name}",
        )
        require(
            NAME_RE.fullmatch(entry.name)
            and entry.name.casefold() != MANIFEST.casefold(),
            f"Unsafe or reserved asset name: {entry.name}",
        )
        require(
            entry.name.casefold() not in folded_names,
            f"Asset name collision: {entry.name}",
        )
        folded_names.add(entry.name.casefold())
        descriptor = os.open(entry, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as stream:
            require(
                stat.S_ISREG(os.fstat(stream.fileno()).st_mode),
                f"Asset is not a regular file: {entry.name}",
            )
            with (destination / entry.name).open("xb") as output:
                identity = stream_identity(stream, output)
        assets.append({"name": entry.name, **identity})
    require(assets, "Cannot publish an empty assets directory")
    return assets


def verify_uploaded_asset(gh: GitHub, item: JSONObject, path: Path, *,
                          budget: DownloadBudget,
                          expected: AssetIdentity | None = None) -> None:
    """Re-download every uploaded byte before making the draft public."""
    with path.open("rb") as source:
        local = stream_identity(source)
    expected = local if expected is None else expected
    require(local == expected, "Staged asset changed before upload readback")
    require(
        item.get("state") == "uploaded" and item.get("size") == expected["size"],
        "Incomplete asset upload; draft left unpublished",
    )
    with tempfile.TemporaryDirectory(prefix="release-readback-") as temporary:
        remote = download_asset(
            gh, item.get("id"), Path(temporary) / "payload", expected=expected,
            budget=budget,
        )
    require(remote == expected, "Uploaded bytes differ; draft left unpublished")
    with path.open("rb") as source:
        require(stream_identity(source) == expected,
                "Staged asset changed during upload readback")


def _release_fence(line: str) -> tuple[str, int, str] | None:
    """Recognize a Markdown fence with at most three leading spaces."""
    content = line.lstrip(" ")
    if len(line) - len(content) > 3 or not content or content[0] not in "`~":
        return None
    marker = content[0]
    length = len(content) - len(content.lstrip(marker))
    if length < 3:
        return None
    return marker, length, content[length:]


def _release_code_span_ends(line: str) -> dict[int, int]:
    """Find equal-length inline backtick pairs in one linear scan and reverse pass."""
    runs = [(match.start(), match.end()) for match in re.finditer(r"`+", line)]
    following: dict[int, int] = {}
    ends: dict[int, int] = {}
    for start, end in reversed(runs):
        length = end - start
        if length in following:
            ends[start] = following[length]
        following[length] = end
    return ends


def _release_comment_line(line: str, comment: bool) -> tuple[str, bool]:
    """Mask comments without shifting offsets or interpreting literal inline code."""
    visible = list(line)
    code_ends = _release_code_span_ends(line)
    position = 0
    while position < len(line):
        if comment:
            end = line.find("-->", position)
            stop = len(line) if end < 0 else end + 3
            visible[position:stop] = [
                char if char in "\r\n" else " " for char in line[position:stop]
            ]
            position = stop
            comment = end < 0
        elif line[position] == "\\":
            position += 2
        elif position in code_ends:
            position = code_ends[position]
        elif line.startswith("<!--", position):
            comment = True
        else:
            position += 1
    return "".join(visible), comment


def _release_fence_closes(
    candidate: tuple[str, int, str] | None, fence: tuple[str, int]
) -> bool:
    return (
        candidate is not None
        and candidate[0] == fence[0]
        and candidate[1] >= fence[1]
        and not candidate[2].strip(" \t\r\n")
    )


def _release_lines(text: str) -> Iterator[tuple[str, bool, bool]]:
    """Yield offset-preserving text, heading eligibility and visible guidance."""
    fence = None
    comment = False
    for line in io.StringIO(text):
        candidate = _release_fence(line)
        if fence is not None:
            closes = _release_fence_closes(candidate, fence)
            yield line, False, not closes
            if closes:
                fence = None
        elif (
            not comment
            and candidate is not None
            and (candidate[0] == "~" or "`" not in candidate[2])
        ):
            fence = candidate[:2]
            yield line, False, False
        elif not comment and line.startswith(("    ", "\t")):
            yield line, False, True
        else:
            visible, comment = _release_comment_line(line, comment)
            yield visible, True, True


def _release_heading_title(content: str) -> str:
    """Remove an optional whitespace-separated ATX closing hash sequence."""
    title = content.strip(" \t\r\n")
    before_hashes = title.rstrip("#")
    if not before_hashes or before_hashes.endswith((" ", "\t")):
        return before_hashes.rstrip(" \t")
    return title


def _release_headings(text: str) -> list[tuple[int, str, int, int]]:
    """Locate release headings outside comments and fenced code examples."""
    headings = []
    offset = 0
    for line, heading_allowed, _ in _release_lines(text):
        indentation = len(line) - len(line.lstrip(" "))
        heading = line[indentation:] if indentation <= 3 else line
        level = len(heading) - len(heading.lstrip("#"))
        if (
            heading_allowed
            and 1 <= level <= 6
            and heading[level : level + 1] in ("", " ", "\t", "\r", "\n")
        ):
            headings.append(
                (level, _release_heading_title(heading[level:]), offset, offset + len(line))
            )
        offset += len(line)
    return headings


def _release_sections(text: str, level: int) -> Iterator[tuple[str, str, str]]:
    """Keep original bodies plus comment-masked bodies for validation."""
    visible = "".join(line for line, _, _ in _release_lines(text))
    headings = [heading for heading in _release_headings(text) if heading[0] <= level]
    for index, (heading_level, title, _, start) in enumerate(headings):
        if heading_level != level:
            continue
        end = headings[index + 1][2] if index + 1 < len(headings) else len(text)
        yield title, text[start:end].strip(), visible[start:end]


def _release_container_content(line: str) -> str:
    """Ignore empty Markdown containers without discarding literal code content."""
    line = line.expandtabs(4).strip()
    marker = re.compile(r">|(?:[-+*]|\d{1,9}[.)])(?=[ \t]|$)", re.ASCII)
    position = 0
    list_item = False
    while match := marker.match(line, position):
        list_item = match.group() != ">"
        position = match.end()
        whitespace = position
        while position < len(line) and line[position] in " \t":
            position += 1
        if position - whitespace >= 5:
            # After the container separator, four spaces introduce literal code.
            return line[whitespace:]
    content = line[position:]
    if list_item and content in ("[ ]", "[x]", "[X]"):
        return ""
    return content


def _release_has_guidance(text: str) -> bool:
    """Require visible content beyond comments, headings and separator markers."""
    for line, heading_allowed, guidance in _release_lines(text):
        if not guidance or not line.strip():
            continue
        if not heading_allowed:
            return True
        line = _release_container_content(line)
        if line.startswith(("    ", "\t")):
            return True
        if not line or re.match(r" {0,3}#{1,6}(?:[ \t\r\n]|$)", line):
            continue
        markers = line.strip().replace(" ", "").replace("\t", "")
        if len(markers) >= 3 and markers[0] in "-*_" and not markers.strip(markers[0]):
            continue
        return True
    return False


def _release_has_setext_heading(text: str) -> bool:
    """Reject unsupported underlined headings within the selected ATX section."""
    paragraph = False
    for raw, (line, heading_allowed, _) in zip(io.StringIO(text), _release_lines(text)):
        if not heading_allowed:
            paragraph = False
            continue
        if not line.strip() and raw.strip():
            # Hidden comment lines cannot make an ambiguous underline harmless.
            continue
        if re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*(?:\r?\n)?", line):
            if paragraph:
                return True
            paragraph = False
        else:
            paragraph = bool(line.strip()) and not re.match(
                r" {0,3}#{1,6}(?:[ \t\r\n]|$)", line
            )
    return False


# pylint: disable-next=too-many-arguments
def release_notes(gh: GitHub, tag: str, sha: str, provenance: str) -> str:
    """Use reviewed notes at the package source commit, retaining build evidence."""
    policy = cast(JSONObject, source_policy_snapshot(gh, sha)["data"])
    source = policy.get("release_notes")
    if source is None:
        return provenance
    require(source == "CHANGELOG.md", "Unsupported release notes source")
    require(TAG_RE.fullmatch(tag), "Invalid release notes tag")
    base_version = cast(re.Match[str], VERSION_RE.match(tag[1:])).group(0)
    response = cast(JSONObject, gh.api(f"contents/CHANGELOG.md?ref={sha}"))
    require(
        isinstance(response, dict)
        and response.get("type") == "file"
        and response.get("path") == source
        and response.get("encoding") == "base64",
        "Release notes must be a regular CHANGELOG.md at the source commit",
    )
    encoded = response.get("content")
    require(
        isinstance(encoded, str) and len(encoded) <= 400_000,
        "Invalid or oversized release notes content",
    )
    try:
        raw = base64.b64decode("".join(cast(str, encoded).split()), validate=True)
        changelog = raw.decode("utf-8").replace("\r\n", "\n")
    except ValueError as exc:
        raise ReleaseError("Invalid release notes encoding") from exc
    require(
        len(raw) <= 250_000 and response.get("size") == len(raw),
        "Release notes size mismatch",
    )
    blob_sha = hashlib.sha1(
        b"blob " + str(len(raw)).encode() + b"\0" + raw, usedforsecurity=False
    ).hexdigest()
    require(response.get("sha") == blob_sha, "Release notes Git blob identity mismatch")
    matches = [
        (section, visible)
        for title, section, visible in _release_sections(changelog, 2)
        if re.fullmatch(
            rf"\[{re.escape(base_version)}\](?:[ \t]+-[ \t]+[^\n]+)?[ \t]*",
            title,
        )
    ]
    require(
        len(matches) == 1 and matches[0][0],
        "Release needs one nonempty changelog section",
    )
    notes, visible_notes = matches[0]
    require(
        not _release_has_setext_heading(notes),
        "Release note sections must use ATX headings, not Setext underlines",
    )
    sections = list(_release_sections(visible_notes, 3))
    for heading in ("Upgrade", "Security"):
        section = next((body for title, _, body in sections if title == heading), None)
        require(
            section and _release_has_guidance(section),
            f"Release notes need {heading} guidance",
        )
    body = f"## Changes in {base_version}\n\n{notes}\n\n## Build provenance\n\n{provenance}"
    require(len(body.encode("utf-8")) <= 125_000, "Release notes are too large")
    return body


def require_release_owner_notes(prerelease: bool, body: str) -> None:
    """Refuse a stable release that would publish the placeholder a cycle opens with.

    A cycle opened by the post-release bump pass carries `TODO(release-owner)` under
    `### Upgrade` and `### Security`, and a prerelease channel publishes it: nightlies
    and betas run daily and must not stop on a note a human has not written yet, and a
    checkout's own release-note suite validates every tag form with that answer. A
    stable release is the one place the marker must never reach, because it is the
    release a person reads and because there is no later run to correct it. So the
    refusal sits in the publisher, where `prerelease` is already known and where
    `release_versioned` and every other publisher meet.
    """
    if prerelease:
        return
    require(
        not RELEASE_OWNER_LINE.search(body),
        f"A stable release may not publish the {RELEASE_OWNER_MARKER} placeholder: `### Upgrade`"
        " and `### Security` are the release owner's guidance, not a note a pass invented",
    )


def publish(
    gh: GitHub, tag: str, sha: str, directory: Path, prerelease: bool, body: str
) -> JSONObject:
    """Keep draft creation, exact-byte upload checks and publication in one transaction."""
    reject_restricted_assets(path.name for path in directory.iterdir())
    body = release_notes(gh, tag, sha, body)
    return _publish_prepared(gh, tag, sha, directory, prerelease, body)


def _matches_release_api_url(value: object, repository: str, release_id: int) -> bool:
    """Match a release endpoint, ignoring case only in its repository identity."""
    if not isinstance(value, str):
        return False
    prefix = "https://api.github.com/repos/"
    suffix = f"/releases/{release_id}"
    if not value.startswith(prefix) or not value.endswith(suffix):
        return False
    actual_repository = value[len(prefix):-len(suffix)]
    return bool(REPO_RE.fullmatch(actual_repository)) and actual_repository.casefold() == repository.casefold()


def _reconcile_created_release(
    gh: GitHub, payload: JSONObject, confirm: Callable[[CreateReadback], None],
) -> JSONObject:
    """Return only this invocation's empty draft to the ordinary upload path."""
    readback = CreateReadback(gh.repo)
    confirm(readback)
    first = readback.pages("releases")
    second = readback.pages("releases")
    require({row["id"]: row.get("tag_name") for row in first}
            == {row["id"]: row.get("tag_name") for row in second},
            "Release inventory changed during readback")
    matches = [row for row in second if row.get("tag_name") == payload["tag_name"]]
    require(len(matches) == 1, "Create readback requires one matching release")
    release_id = positive(matches[0].get("id"), RELEASE_ID_LABEL)

    def checked_release(value: object) -> JSONObject:
        require(isinstance(value, dict), "Invalid create readback release")
        value = cast(JSONObject, value)
        require(type(value.get("id")) is int and value["id"] == release_id
                and _matches_release_api_url(value.get("url"), gh.repo, release_id)
                and value.get("published_at") is None and "published_at" in value
                and value.get("assets") == []
                and isinstance(value.get("author"), dict)
                and all(type(value.get(key)) is type(expected) and value[key] == expected
                        for key, expected in payload.items() if key != "make_latest"),
                "Create readback release differs from the exact request")
        positive(cast(JSONObject, value["author"]).get("id"), "release author ID")
        return value

    original = [row for row in first if row.get("tag_name") == payload["tag_name"]]
    require(len(original) == 1, "Create readback original inventory is contradictory")
    listed = checked_release(matches[0])
    require(checked_release(original[0]).get("author") == listed.get("author"),
            "Create readback listed author changed")
    release = checked_release(readback.json(f"releases/{release_id}"))
    require(release.get("author") == listed.get("author"), "Create readback author differs from inventory")
    require(not readback.pages(f"releases/{release_id}/assets"), "Create readback draft is not empty")
    tag = payload["tag_name"]
    # The version tag is written after the bytes are verified, so an absent ref is
    # the state this readback expects; a ref that exists must still name exactly
    # this publication's source. `confirm_tag` proves the ref it writes later.
    try:
        ref: object = readback.json(f"git/ref/tags/{tag}")
    except GitHubError as error:
        if not error.not_found:
            raise
        ref = None
    require(ref is None
            or (isinstance(ref, dict) and ref.get("ref") == f"refs/tags/{tag}"
                and isinstance(ref.get("object"), dict)
                and ref["object"].get("type") == "commit"
                and ref["object"].get("sha") == payload["target_commitish"]),
            "Create readback tag source changed")
    confirm(readback)
    final = checked_release(readback.json(f"releases/{release_id}"))
    require(final.get("author") == release.get("author"), "Create readback author changed")
    require(not readback.pages(f"releases/{release_id}/assets"), "Create readback draft gained assets")
    readback.check()
    print(f"Reconciled the single release-create call for {gh.repo}, release {release_id}", file=sys.stderr)
    return final


def _publish_prepared(
    gh: GitHub, tag: str, sha: str, directory: Path, prerelease: bool, body: str,
    *, confirm_create: Callable[[CreateReadback], None] | None = None,
    confirm_publish: Callable[[], None] | None = None,
    confirm_final_publish: Callable[[], None] | None = None,
) -> JSONObject:
    """Internal transaction after callers validate immutable source-bound notes.

    Callers that maintain publication state prepare notes before their first
    persistent write. Keep mutable tag/workflow authorization checks here too.
    """
    require_release_owner_notes(prerelease, body)
    verify_required_signatures(directory, gh.repo, sha)
    reject_restricted_assets(path.name for path in directory.iterdir())
    draft = claim_version(gh, tag, sha)
    check_workflow_publication(gh, sha)
    payload: JSONObject = {"tag_name": tag, "target_commitish": sha, "name": tag,
                           "body": body, "draft": True, "prerelease": prerelease,
                           "make_latest": "false"}
    published_tag = False
    try:
        release, resumed = _open_draft(gh, tag, sha, draft, payload, confirm_create)
        require(
            release.get("draft") is True and release.get("tag_name") == tag,
            "Unexpected draft release response",
        )
        release_id = positive(release.get("id"), RELEASE_ID_LABEL)
        _attach_verified_assets(gh, tag, release_id, directory, resumed=resumed)
        # The tag is written last, once the release object exists and carries
        # every verified byte: until then the version must stay free to publish
        # again, and a tag with no release behind it is exactly what made a
        # failed attempt spend the number for ever.
        published_tag = _publish_tag(gh, tag, sha)

        def confirm_tag() -> None:
            ref = cast(JSONObject, gh.api(f"git/ref/tags/{quote(tag, safe='')}"))
            require(
                isinstance(ref, dict) and ref.get("ref") == f"refs/tags/{tag}"
                and isinstance(ref.get("object"), dict)
                and cast(JSONObject, ref["object"]).get("type") == "commit"
                and cast(JSONObject, ref["object"]).get("sha") == sha,
                "Tag moved before publication; draft left unpublished",
            )

        # Run full publisher/provenance validation before the final shared
        # 12-second read deadline; it can require aggregate and paginated jobs
        # reads. Within that deadline, recheck the tag, run the optional final
        # confirmation callback, then recheck the tag again immediately before
        # the public PATCH. The callback may GET the exact publisher attempt,
        # default branch and source ref, during which the tag could move.
        # GitHub has no conditional PATCH that binds those observations, so the
        # checks and flip are not atomic.
        if confirm_publish is not None:
            confirm_publish()
        deadline = time.monotonic() + FINAL_PUBLICATION_READ_TIMEOUT
        deadline_token = _API_READ_DEADLINE.set(deadline)
        try:
            confirm_tag()
            if confirm_final_publish is not None:
                confirm_final_publish()
                confirm_tag()
            require(time.monotonic() < deadline,
                    "Final publication checks exceeded deadline; draft left unpublished")
        finally:
            _API_READ_DEADLINE.reset(deadline_token)
    except Exception as error:
        cleared = _discard_unpublished_tag(gh, tag, sha) if published_tag else ""
        if not cleared:
            raise
        if isinstance(error, GitHubError):
            raise GitHubError(f"{error}.{cleared}", error.not_found) from error
        raise ReleaseError(f"{error}.{cleared}") from error
    except BaseException:
        # A cancellation reaches here without a message to amend; the draft and
        # any tag it left are the next attempt's to adopt.
        if published_tag:
            _discard_unpublished_tag(gh, tag, sha)
        raise
    # Nothing is removed once this request is sent: it may have published the
    # release, and a live release is not this attempt's to delete.
    result = cast(
        JSONObject,
        gh.api(
            f"releases/{release_id}",
            "PATCH",
            {
                "draft": False,
                "prerelease": prerelease,
                "make_latest": "false" if prerelease else "true",
                "body": body,
            },
        ),
    )
    require(
        result.get("draft") is False
        and result.get("tag_name") == tag
        and result.get("prerelease") is prerelease,
        "Publication response did not confirm the requested state",
    )
    return result


def emit_result(result: JSONObject) -> None:
    """Print the result and write validated single-line Actions outputs."""
    print(json.dumps(result, sort_keys=True))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and result.get("status") == "version-required":
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(
                "### Next release version required\n\n"
                f"{result['reason']} No candidate was built or published. "
                "Prepare the next base in a reviewed version PR; versioned consumers "
                "can use `python3 scripts/release.py prepare-version --pr`. "
                "Explicit beta/RC requests retain their strict version checks.\n"
            )
    if summary and result.get("status") == "superseded":
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(
                "### Automatic release superseded\n\n"
                f"Source `{result['source_sha']}` was replaced by default HEAD "
                f"`{result['superseded_by']}`. "
                f"[Replacement run]({result['successor_run_url']}) must pass its own checks; "
                "this does not confirm publication. No tag, release or promotion evidence "
                "was created, and the publication floor was not advanced.\n"
            )
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            for key, value in result.items():
                require(
                    "\n" not in str(value) and "\r" not in str(value),
                    "Unsafe workflow output",
                )
                handle.write(f"{key}={value}\n")


# Keep validation, immutable staging and publication in one auditable sequence.
# pylint: disable-next=too-many-locals
def candidate(args: argparse.Namespace) -> JSONObject:
    """Validate the active run and source policy before publishing a prerelease."""
    gh = GitHub(args.repo)
    base_version = version(args.version)
    require(
        SHA_RE.fullmatch(args.sha),
        "Source SHA must be a full lowercase 40-character commit SHA",
    )
    run_id, attempt = (
        positive(args.run_id, RUN_ID_LABEL),
        positive(args.run_attempt, "run attempt"),
    )
    info = repository_info(gh)
    run = wait_for_executing_run(gh, run_id, args.channel, info, args.sha, attempt)
    policy_snapshot = source_policy_snapshot(gh, args.sha)
    require_release_policy(
        cast(JSONObject, policy_snapshot["data"]),
        gh.repo,
        qualified=args.channel == "rc",
    )
    require(
        not cast(JSONObject, policy_snapshot["data"]).get("versioning"),
        "Versioned policies require the frozen-plan publisher, not post-build allocation",
    )
    check_ancestry(gh, args.sha, cast(str, info["default_branch"]))
    superseded = superseded_candidate(gh, info, run, args.channel)
    if superseded:
        return superseded
    if args.channel in ("beta", "rc"):
        # Once a base version is final, further candidates would mislabel new
        # code as an already released version. Nightlies retain run identities.
        ensure_absent(gh, f"v{base_version}")
    now = datetime.now(timezone.utc)
    tag = candidate_tag(
        gh, args.channel, base_version, run_id, attempt, args.sequence, now
    )
    with tempfile.TemporaryDirectory(prefix="release-candidate-") as temp:
        stage = Path(temp)
        assets = stage_assets(Path(args.assets), stage)
        manifest = {
            "schema": 1,
            "repository": info["full_name"],
            "version": base_version,
            "channel": args.channel,
            "tag": tag,
            "source_sha": args.sha,
            "source_policy": policy_snapshot,
            "workflow_path": WORKFLOW,
            "run_id": run_id,
            "run_attempt": attempt,
            "created_at": now.isoformat(),
            "assets": assets,
        }
        content = json_bytes(manifest)
        (stage / MANIFEST).write_bytes(content)
        superseded = superseded_candidate(gh, info, run, args.channel)
        if superseded:
            return superseded
        body = release_notes(
            gh,
            tag,
            args.sha,
            f"{args.channel} candidate from `{args.sha}`.\n\n"
            f"Validation: https://github.com/{gh.repo}/actions/runs/{run_id}\n\n"
            f"See `{MANIFEST}` for checksums and immutable Actions evidence provenance.",
        )
        EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE.write_bytes(content)
        release = _publish_prepared(
            gh,
            tag,
            args.sha,
            stage,
            True,
            body,
        )
    return {
        "status": "published",
        "tag": tag,
        "release_url": release["html_url"],
        "manifest_path": str(EVIDENCE),
    }


def _validate_manifest_assets(manifest: JSONObject) -> None:
    assets = manifest.get("assets")
    require(isinstance(assets, list) and assets, "Manifest contains no assets")
    names = set()
    for item in cast(list[JSONObject], assets):
        require(isinstance(item, dict), "Invalid manifest asset")
        name = item.get("name")
        require(
            isinstance(name, str)
            and NAME_RE.fullmatch(name)
            and name.casefold() != MANIFEST.casefold(),
            "Unsafe manifest asset name",
        )
        name = cast(str, name)
        require(name.casefold() not in names, "Duplicate manifest asset name")
        names.add(name.casefold())
        require(
            # Reject JSON booleans, which isinstance(value, int) would accept.
            type(item.get("size")) is int  # pylint: disable=unidiomatic-typecheck
            and cast(int, item["size"]) >= 0,
            "Invalid manifest asset size",
        )
        require(
            isinstance(item.get("sha256"), str)
            and re.fullmatch(SHA256_PATTERN, cast(str, item["sha256"])),
            "Invalid asset checksum",
        )


def _validate_manifest_plan(manifest: JSONObject, base_version: str) -> None:
    # Optional imports preserve the standalone legacy engine contract.
    # pylint: disable-next=import-outside-toplevel
    if __package__:
        from .version_plan import plan_digest, validate_plan
    else:
        from version_plan import plan_digest, validate_plan

    plan = validate_plan(
        manifest.get("version_plan"),
        cast(JSONObject, cast(JSONObject, manifest["source_policy"])["data"]),
        cast(str, manifest["source_sha"]),
    )
    require(
        plan["tag"] == manifest["tag"]
        and plan["channel"] == manifest["channel"]
        and plan["base_version"] == base_version
        and manifest.get("plan_sha256") == plan_digest(plan),
        "Manifest differs from the frozen version plan",
    )


def _names_git_directory(path: Path) -> bool:
    """Report a Git directory component, including case-insensitive aliases."""
    return any(part.casefold() == ".git" for part in path.parts)


def reviewed_path(
    path: Path,
    label: str,
    *,
    must_exist: bool,
    roots: Sequence[Path] | None = None,
    scope: str = CHECKOUT_OR_TEMP_SCOPE,
) -> Path:
    """Confine a caller-supplied path to the trusted roots that own it.

    Relative paths resolve against the first trusted root. An explicit ``roots``
    list replaces the default checkout, system temporary directory and
    ``RUNNER_TEMP`` set; every root must be an existing directory and ``scope``
    names them in the refusal message. No component may name a Git directory, and
    an existing input must be a regular file with a single link.
    """
    require(".." not in path.parts, f"{label} cannot contain parent traversal")
    require(not _names_git_directory(path), f"{label} cannot name a Git directory")
    if roots is None:
        trusted = [Path.cwd().resolve(), Path(tempfile.gettempdir()).resolve()]
        runner_temp = os.environ.get("RUNNER_TEMP")
        if runner_temp:
            trusted.append(Path(runner_temp).resolve())
        base = Path.cwd()
    else:
        require(bool(roots), "At least one trusted root is required")
        trusted = [root.resolve() for root in roots]
        base = trusted[0]
    require(all(root.is_dir() for root in trusted),
            f"{label} trusted roots must be existing directories")
    candidate = path if path.is_absolute() else base / path
    require(not candidate.is_symlink(), f"{label} cannot be a symlink")
    resolved = candidate.resolve(strict=must_exist)
    require(any(resolved.is_relative_to(root) for root in trusted),
            f"{label} must be inside {scope}")
    require(not _names_git_directory(resolved), f"{label} cannot name a Git directory")
    if must_exist and resolved.is_file():
        require(resolved.stat().st_nlink == 1, f"{label} cannot be a hard link")
    return resolved


def open_reviewed(
    path: Path,
    label: str,
    *,
    max_bytes: int,
    roots: Sequence[Path] | None = None,
    scope: str = CHECKOUT_OR_TEMP_SCOPE,
) -> int:
    """Open one reviewed regular file without following a final symbolic link.

    The descriptor names the exact inode that was reviewed, so replacing the
    path afterwards cannot redirect a later read or hash.
    """
    resolved = reviewed_path(path, label, must_exist=True, roots=roots, scope=scope)
    descriptor = os.open(resolved, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))  # NOSONAR(S8707) reviewed_path confines the caller path to the trusted roots.
    try:
        metadata = os.fstat(descriptor)
        require(stat.S_ISREG(metadata.st_mode), f"{label} must be a regular file")
        require(metadata.st_nlink == 1, f"{label} cannot be a hard link")
        require(metadata.st_size <= max_bytes, f"{label} is unreasonably large")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def read_reviewed(
    path: Path,
    label: str,
    *,
    max_bytes: int,
    roots: Sequence[Path] | None = None,
    scope: str = CHECKOUT_OR_TEMP_SCOPE,
) -> bytes:
    """Read one reviewed file from its descriptor and recheck the bound."""
    descriptor = open_reviewed(
        path, label, max_bytes=max_bytes, roots=roots, scope=scope)
    with os.fdopen(descriptor, "rb") as source:
        data = source.read(max_bytes + 1)
    require(len(data) <= max_bytes, f"{label} is unreasonably large")
    return data


def read_manifest_input(path: Path) -> bytes:
    """Read a caller-supplied manifest only from a reviewed writable root."""
    return read_reviewed(path, "Manifest", max_bytes=2_000_000)


# pylint: disable-next=too-many-locals
def validate_manifest(
    raw: bytes, repo: str, rc_tag: str, allow_final: bool = False
) -> JSONObject:
    """Reject malformed or ineligible RC manifests before trusting their assets."""
    require(len(raw) <= 2_000_000, "Manifest is unreasonably large")
    manifest = parse_json(raw, MANIFEST)
    require(
        isinstance(manifest, dict)
        # JSON booleans must not qualify as integer schema versions.
        and type(manifest.get("schema")) is int  # pylint: disable=unidiomatic-typecheck
        and manifest["schema"] == 1,
        "Unsupported manifest schema",
    )
    manifest = cast(JSONObject, manifest)
    require(
        isinstance(manifest.get("repository"), str)
        and cast(str, manifest["repository"]).lower() == repo.lower(),
        "Manifest repository mismatch",
    )
    base_version = manifest.get("version")
    require(isinstance(base_version, str), "Missing manifest version")
    base_version = cast(str, base_version)
    version(base_version)
    final = allow_final and manifest.get("channel") == "stable"
    if final:
        require(
            manifest.get("tag") == rc_tag == f"v{base_version}",
            "Final tag/version mismatch",
        )
    else:
        require(
            manifest.get("channel") == "rc", "Only release candidates can be promoted"
        )
        require(
            manifest.get("tag") == rc_tag
            and re.fullmatch(
                rf"v{re.escape(base_version)}-rc\.[1-9]\d*", rc_tag, re.ASCII
            ),
            "Manifest RC tag/version mismatch",
        )
    require(
        isinstance(manifest.get("source_sha"), str)
        and SHA_RE.fullmatch(cast(str, manifest["source_sha"])),
        "Invalid manifest source SHA",
    )
    require(
        manifest.get("workflow_path") == WORKFLOW, "Manifest workflow path mismatch"
    )
    positive(manifest.get("run_id"), "manifest run ID")
    positive(manifest.get("run_attempt"), "manifest run attempt")
    validate_policy_snapshot(manifest.get("source_policy"), repo)
    validate_validation_manifest(manifest)
    versioning = cast(
        JSONObject, cast(JSONObject, manifest["source_policy"])["data"]
    ).get("versioning")
    if versioning:
        _validate_manifest_plan(manifest, base_version)
    plan = manifest.get("version_plan")
    direct = isinstance(plan, dict) and plan.get("direct") is True
    if final:
        versioning = cast(JSONObject, versioning)
        if direct:
            require(
                versioning
                and versioning.get("promotion") in {"promote-bytes", "final-build"},
                "Final package policy is missing",
            )
            require(
                "derived_from_rc" not in manifest,
                "Direct stable manifest cannot claim RC provenance",
            )
        else:
            require(
                versioning and versioning.get("promotion") == "final-build",
                "Final package policy is missing",
            )
            parent = manifest.get("derived_from_rc")
            require(
                isinstance(parent, dict)
                and set(parent) == {"tag", "manifest_sha256", "source_sha", "run_id"},
                "Final manifest needs accepted RC provenance",
            )
            parent = cast(JSONObject, parent)
            require(
                isinstance(parent["tag"], str)
                and re.fullmatch(rf"v{re.escape(base_version)}-rc\.[1-9]\d*", parent["tag"])
                and parent["source_sha"] == cast(str, manifest["source_sha"])
                and isinstance(parent["manifest_sha256"], str)
                and re.fullmatch(SHA256_PATTERN, parent["manifest_sha256"]),
                "Invalid final RC provenance",
            )
            require(
                positive(parent["run_id"], "parent RC run ID") != manifest["run_id"],
                "Final build must use a new run",
            )
    _validate_manifest_assets(manifest)
    return manifest


def release_snapshot(gh: GitHub, tag: str) -> ReleaseSnapshot:
    """Read a candidate tag, release metadata and its complete asset inventory."""
    ref = cast(JSONObject, gh.api(f"git/ref/tags/{quote(tag, safe='')}"))
    require(
        ref.get("ref") == f"refs/tags/{tag}"
        and cast(JSONObject, ref.get("object", {})).get("type") == "commit",
        "Candidate must have a lightweight commit tag",
    )
    release = cast(JSONObject, gh.api(f"releases/tags/{quote(tag, safe='')}"))
    require(
        release.get("tag_name") == tag
        and release.get("draft") is False
        and release.get("prerelease") is True,
        "Candidate is not a published prerelease",
    )
    assets = gh.pages(f"releases/{positive(release.get('id'), 'release ID')}/assets")
    require(
        all(asset.get("state") == "uploaded" for asset in assets),
        "Candidate has incomplete uploads",
    )
    names = [asset.get("name") for asset in assets]
    require(
        all(isinstance(name, str) and NAME_RE.fullmatch(name) for name in names),
        "Unsafe release asset name",
    )
    require(
        len(names) == len({name.casefold() for name in cast(list[str], names)}),
        "Duplicate release assets",
    )
    return ref, release, assets


def snapshot_identity(snapshot: ReleaseSnapshot) -> bytes:
    """Encode the immutable identity fields used to detect candidate changes."""
    ref, release, assets = snapshot
    return json_bytes(
        {
            "ref": ref,
            "release": {
                key: release.get(key)
                for key in (
                    "id",
                    "tag_name",
                    "target_commitish",
                    "draft",
                    "prerelease",
                    "updated_at",
                )
            },
            # A verifier's own GETs increment this counter. Preserve every other
            # field, including unknown metadata, when checking for replacement.
            "assets": sorted(
                (
                    {
                        key: value
                        for key, value in asset.items()
                        if key != "download_count"
                    }
                    for asset in assets
                ),
                key=lambda asset: cast(int, cast(JSONObject, asset)["id"]),
            ),
        }
    )


def verify_evidence(gh: GitHub, manifest: JSONObject, raw: bytes) -> None:
    """Match the manifest to the digest-verified immutable Actions evidence ZIP."""
    artifacts = gh.pages(f"actions/runs/{manifest['run_id']}/artifacts", "artifacts")
    matching = [
        item
        for item in artifacts
        if item.get("name") == "release-evidence" and not item.get("expired")
    ]
    require(
        len(matching) == 1,
        "Exactly one unexpired immutable release-evidence artifact is required",
    )
    artifact = matching[0]
    require(
        cast(JSONObject, artifact.get("workflow_run", {})).get("id")
        == manifest["run_id"]
        and cast(JSONObject, artifact.get("workflow_run", {})).get("head_sha")
        == cast(str, manifest["source_sha"]),
        "Evidence artifact provenance mismatch",
    )
    archive = gh.binary(
        f"actions/artifacts/{positive(artifact.get('id'), 'artifact ID')}/zip"
    )
    require(
        artifact.get("digest") == f"sha256:{digest(archive)}",
        "Evidence must have a matching immutable v4 artifact digest",
    )
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
            entries = [entry for entry in zipped.infolist() if not entry.is_dir()]
            require(
                len(entries) == 1 and entries[0].filename in (MANIFEST, str(EVIDENCE)),
                "Evidence artifact has unexpected contents",
            )
            require(
                entries[0].file_size <= 2_000_000,
                "Evidence artifact manifest is too large",
            )
            require(
                zipped.read(entries[0]) == raw,
                "Release manifest differs from immutable Actions evidence",
            )
    except zipfile.BadZipFile as exc:
        raise ReleaseError("Cannot read release evidence archive") from exc


def require_reviewers(gh: GitHub) -> None:
    """Require the release environment without demanding a manual approval.

    The environment still has to exist so publications stay bound to the
    repository's deployment policy, its branch policy and its history. Reviewers
    are optional: when they are configured GitHub gates the job on a human
    approval, and the pinned owner accepts that cost explicitly. An owner who
    wants an unattended stable lane removes the rule instead, and this check must
    not turn that choice into a release failure.
    """
    environment = cast(JSONObject, gh.api("environments/release"))
    require(
        environment.get("name") == "release", "Protected release environment is missing"
    )


def prepare_stable_distribution(stage: Path, output: Path, manifest: JSONObject, raw: bytes) -> None:
    """Verify all retained RC evidence before copying the exact shipped subset."""
    # Optional imports keep legacy consumers compatible without the new helper.
    # pylint: disable=import-outside-toplevel
    if __package__:
        from .release_distribution import stable_distribution
        from .version_receipt import producer_identity, verify_declared_artifacts, verify_receipts, verify_required_build_receipts
    else:
        from release_distribution import stable_distribution
        from version_receipt import producer_identity, verify_declared_artifacts, verify_receipts, verify_required_build_receipts
    policy = cast(JSONObject, cast(JSONObject, manifest["source_policy"])["data"])
    plan = cast(JSONObject, manifest.get("version_plan"))
    require(isinstance(plan, dict), "Compact distribution requires a frozen version plan")
    require(not policy.get("sign_releases"),
            COMPACT_SIGNING_UNSUPPORTED)
    require(output.is_dir() and not output.is_symlink() and not any(output.iterdir()),
            "Distribution staging must be an empty owned directory")
    try:
        receipts = verify_receipts(stage, plan, cast(list[JSONObject], manifest["assets"]), policy,
                                  producer_identity(manifest["repository"], manifest["run_id"],
                                                    manifest["run_attempt"], manifest["source_sha"]))
        build, validation = receipts, []
        if "fuzzing" in policy:
            if __package__:
                from .release_fuzz import split_receipts
            else:
                from release_fuzz import split_receipts
            build, validation = split_receipts(receipts)
        verify_required_build_receipts(build, policy)
        require(manifest.get("build_receipts") == [
            {"name": item["name"], "sha256": item["sha256"]} for item in build
        ], "RC build receipt evidence differs")
        require(manifest.get("validation_receipts", []) == [
            {"name": item["name"], "sha256": item["sha256"]} for item in validation
        ], "RC validation receipt evidence differs")
        require(verify_declared_artifacts(stage, policy, plan) == manifest.get("package_versions"),
                "RC package metadata differs")
        compact = stable_distribution(manifest, raw)
    except (ValueError, KeyError, TypeError) as error:
        raise ReleaseError(str(error)) from error
    for asset in compact["assets"]:
        shutil.copyfile(stage / asset["name"], output / asset["name"])
    (output / MANIFEST).write_bytes(json_bytes(compact))


def _read_promotion_candidate(
    gh: GitHub, rc_tag: str,
) -> tuple[ReleaseSnapshot, JSONObject, JSONObject, list[JSONObject], bytes, JSONObject]:
    """Read and validate the frozen RC manifest and its exact inventory snapshot."""
    initial = release_snapshot(gh, rc_tag)
    ref, candidate_release, release_assets = initial
    manifest_assets = [asset for asset in release_assets if asset.get("name") == MANIFEST]
    require(len(manifest_assets) == 1, "Candidate manifest is missing")
    raw = gh.binary(
        f"releases/assets/{positive(manifest_assets[0].get('id'), 'manifest asset ID')}"
    )
    manifest = validate_manifest(raw, gh.repo, rc_tag)
    return initial, ref, candidate_release, release_assets, raw, manifest


def _verify_promotion_order(gh: GitHub, manifest: JSONObject) -> None:
    """Enforce the existing allocation order whenever the RC carries a plan."""
    if not manifest.get("version_plan"):
        return
    if __package__:
        from .release_state import verify_promotion_order
    else:
        from release_state import verify_promotion_order
    verify_promotion_order(gh, cast(JSONObject, manifest["version_plan"]))


def _promotion_policy(
    gh: GitHub, manifest: JSONObject,
) -> tuple[JSONObject, bool]:
    """Check the source and driver policies before inspecting candidate bytes."""
    source_sha = cast(str, manifest["source_sha"])
    policy_snapshot = source_policy_snapshot(gh, source_sha)
    require_release_policy(cast(JSONObject, policy_snapshot["data"]), gh.repo, qualified=True)
    driver_sha = checked_out_sha()
    driver_policy = (
        policy_snapshot if driver_sha == source_sha else source_policy_snapshot(gh, driver_sha)
    )
    require_release_policy(cast(JSONObject, driver_policy["data"]), gh.repo, qualified=True)
    compact = compact_stable_distribution(cast(JSONObject, driver_policy["data"]))
    require(
        not compact or not cast(JSONObject, policy_snapshot["data"]).get("sign_releases"),
        COMPACT_SIGNING_UNSUPPORTED,
    )
    require_current_fuzzing(
        gh, cast(JSONObject, policy_snapshot["data"]), checked_out_sha(),
    )
    require(
        cast(JSONObject, cast(JSONObject, policy_snapshot["data"]).get("versioning", {})).get(
            "promotion"
        ) != "final-build",
        "This RC requires a separately validated final build; byte promotion is disabled",
    )
    _verify_promotion_order(gh, manifest)
    return policy_snapshot, compact


def _verify_promotion_source_run(
    gh: GitHub, info: JSONObject, manifest: JSONObject,
    policy_snapshot: JSONObject, current_id: int,
) -> None:
    """Verify the RC run is independent, successful, manual and on the default branch."""
    run_id = cast(int, manifest["run_id"])
    require(run_id != current_id, "Candidate and promotion must use separate runs")
    source_run = cast(JSONObject, gh.api(f"actions/runs/{run_id}"))
    policy = cast(JSONObject, policy_snapshot["data"])
    validate_validation_run(gh, source_run, policy, "rc")
    require(source_run.get("id") == run_id, "Source run identity mismatch")
    validate_run(
        gh, source_run, info, cast(str, manifest["source_sha"]),
        cast(int, manifest["run_attempt"]), completed=True,
    )
    require(source_run.get("event") == "workflow_dispatch",
            "RC must originate from a manual workflow dispatch")
    check_ancestry(gh, cast(str, manifest["source_sha"]), cast(str, info["default_branch"]))


def _validate_promotion_binding(
    ref: JSONObject, manifest: JSONObject, policy_snapshot: JSONObject,
) -> None:
    """Bind the candidate source policy and tag before validating its run."""
    require(
        policy_snapshot == manifest["source_policy"],
        "Manifest policy snapshot differs from the candidate source commit",
    )
    require(
        cast(JSONObject, ref["object"]).get("sha") == manifest["source_sha"],
        "Candidate tag SHA differs from manifest",
    )


def _validate_promotion_evidence(
    gh: GitHub, release_assets: list[JSONObject], manifest: JSONObject, raw: bytes,
    expected: dict[str, JSONObject],
) -> None:
    """Bind immutable evidence, exact inventory, and the published workflow."""
    verify_evidence(gh, manifest, raw)
    require(
        {item["name"] for item in release_assets} == set(expected) | {MANIFEST},
        "Candidate assets differ from manifest inventory",
    )
    check_workflow_publication(gh, cast(str, manifest["source_sha"]))


def _stage_promotion_assets(
    gh: GitHub, rc_tag: str, initial: ReleaseSnapshot, release_assets: list[JSONObject],
    expected: dict[str, JSONObject], manifest: JSONObject, raw: bytes,
    compact: bool, stage: Path,
) -> Path:
    """Download and verify the immutable RC bytes into the private publish stage."""
    budget = DownloadBudget(
        sum(cast(int, item["size"]) for item in expected.values()) * API_READ_ATTEMPTS
    )
    for asset in release_assets:
        name = cast(str, asset["name"])
        if name == MANIFEST:
            if not compact:
                (stage / name).write_bytes(raw)
            identity: AssetIdentity = {"size": len(raw), "sha256": digest(raw)}
        else:
            identity = download_asset(
                gh, asset.get("id"), stage / name,
                expected=cast(AssetIdentity, {
                    key: expected[name][key] for key in ("size", "sha256")
                }),
                budget=budget,
            )
        require(asset.get("size") == identity["size"],
                f"Release asset size mismatch: {name}")
        if name != MANIFEST:
            require(
                identity["size"] == expected[name]["size"]
                and identity["sha256"] == expected[name]["sha256"],
                f"Candidate checksum mismatch: {name}",
            )
    require(
        snapshot_identity(release_snapshot(gh, rc_tag)) == snapshot_identity(initial),
        "Candidate changed during verification",
    )
    verify_required_signatures(stage, gh.repo, cast(str, manifest["source_sha"]))
    return stage


def _promotion_release_notes(
    gh: GitHub, tag: str, manifest: JSONObject, rc_tag: str,
    candidate_release: JSONObject, current_id: int, compact: bool,
) -> str:
    """Compose release text from the verified RC and current promotion run."""
    source_sha = cast(str, manifest["source_sha"])
    run_id = cast(int, manifest["run_id"])
    mark = chr(96)
    body = (
        f"Promoted unchanged from [{rc_tag}]({candidate_release['html_url']}).\n\n"
        f"Source: {mark}{source_sha}{mark}\n\n"
        f"Validation: https://github.com/{gh.repo}/actions/runs/{run_id}\n\n"
        f"Promotion: https://github.com/{gh.repo}/actions/runs/{current_id}\n\n"
    )
    if compact:
        body += (
            "Shipped payloads are byte-for-byte copies of the verified release candidate. "
            f"Build and validation evidence remains in [{rc_tag}]({candidate_release['html_url']}); "
            f"{mark}{MANIFEST}{mark} records its exact manifest hash and the shipped payload inventory."
        )
    else:
        body += f"Assets and {mark}{MANIFEST}{mark} are byte-for-byte copies of the verified release candidate."
    return release_notes(gh, tag, source_sha, body)


def _begin_promotion_publication(
    gh: GitHub, manifest: JSONObject, current_id: int,
    confirm_before_write: Callable[[], None] | None = None,
) -> None:
    """Recheck allocation ordering and record the protected publication start."""
    if not manifest.get("version_plan"):
        if confirm_before_write is not None:
            confirm_before_write()
        return
    plan = cast(JSONObject, manifest["version_plan"])
    _verify_promotion_order(gh, manifest)
    if __package__:
        from .release_state import begin_publication
    else:
        from release_state import begin_publication
    begin_publication(
        gh, plan, current_id, promotion=True,
        confirm_before_write=confirm_before_write,
    )


# Preserve the ordered security checks and staged bytes within one transaction.
# pylint: disable-next=too-many-locals,too-many-statements
def promote(args: argparse.Namespace) -> JSONObject:
    """Verify an approved RC and publish the same bytes under a new stable tag."""
    gh = GitHub(args.repo)
    require(
        re.fullmatch(
            "v" + VERSION_PATTERN + r"-rc\.[1-9]\d*",
            args.rc,
            re.ASCII,
        ),
        "Promotion requires a strict vX.Y.Z-rc.N tag",
    )
    current_id = positive(args.run_id, RUN_ID_LABEL)
    publisher_attempt = positive(os.environ.get("GITHUB_RUN_ATTEMPT"), "current run attempt")
    info = repository_info(gh)
    execution_proof: list[ExecutionJobProof] = []
    initial_publisher_run = wait_for_executing_run(
        gh,
        current_id,
        "stable",
        info,
        checked_out_sha(),
        publisher_attempt,
        gate=False,
        execution_proof=execution_proof,
    )

    def confirm_active_publisher() -> None:
        """Run full publisher and execution provenance checks before publication."""
        raw_current = gh.api(
            f"actions/runs/{current_id}/attempts/{publisher_attempt}"
        )
        current = require_active_attempt(raw_current, initial_publisher_run)
        check_run_id = execution_check_run_id()
        if check_run_id is None:
            latest = cast(JSONObject, gh.api(f"actions/runs/{current_id}"))
            check_execution(gh, current_id, "stable", info, latest)
            validate_run_provenance(
                gh, latest, info, checked_out_sha(), publisher_attempt
            )
            require(latest.get("status") == "in_progress"
                    and latest.get("conclusion") is None,
                    "Publisher aggregate is no longer in progress")
            latest_attempt = gh.api(
                f"actions/runs/{current_id}/attempts/{publisher_attempt}"
            )
            require_active_attempt(latest_attempt, latest)
            return
        require(len(execution_proof) == 1
                and execution_proof[0].check_run_id == check_run_id,
                "Current publisher execution proof is missing")
        observed = current_execution_job(gh, current, check_run_id)
        require(observed == execution_proof[0],
                "Current publisher execution proof is stale or changed")
        # The exact attempt can finish while the paginated jobs inventory is
        # being read. Re-read it after that inventory so a stale in-progress
        # job record cannot authorize the protected state write.
        latest_raw = gh.api(
            f"actions/runs/{current_id}/attempts/{publisher_attempt}"
        )
        require_active_attempt(latest_raw, current)

    def confirm_final_publisher_attempt() -> None:
        """Re-read only the exact publisher attempt at the final write boundary."""
        latest = gh.api(
            f"actions/runs/{current_id}/attempts/{publisher_attempt}"
        )
        require_active_attempt(latest, initial_publisher_run)

    require_reviewers(gh)
    initial, ref, candidate_release, release_assets, raw, manifest = (
        _read_promotion_candidate(gh, args.rc)
    )
    policy_snapshot, compact = _promotion_policy(gh, manifest)
    _validate_promotion_binding(ref, manifest, policy_snapshot)
    _verify_promotion_source_run(gh, info, manifest, policy_snapshot, current_id)
    tag = f"v{manifest['version']}"
    ensure_absent(gh, tag)
    expected = {
        item["name"]: item for item in cast(list[JSONObject], manifest["assets"])
    }
    _validate_promotion_evidence(gh, release_assets, manifest, raw, expected)
    with (tempfile.TemporaryDirectory(prefix="release-promote-") as temp,
          tempfile.TemporaryDirectory(prefix="release-promote-distribution-") as distribution_temp):
        stage = Path(temp)
        _stage_promotion_assets(
            gh, args.rc, initial, release_assets, expected, manifest, raw, compact, stage,
        )
        publish_stage = stage
        if compact:
            publish_stage = Path(distribution_temp)
            prepare_stable_distribution(stage, publish_stage, manifest, raw)
            require(snapshot_identity(release_snapshot(gh, args.rc)) == snapshot_identity(initial),
                    "Candidate changed during distribution verification")
        # Recheck mutable authorization/provenance just before the first write.
        latest_run = cast(JSONObject, gh.api(f"actions/runs/{manifest['run_id']}"))
        validate_validation_run(gh, latest_run, cast(JSONObject, policy_snapshot["data"]), "rc")
        validate_run(
            gh,
            latest_run,
            info,
            cast(str, manifest["source_sha"]),
            cast(int, manifest["run_attempt"]),
            completed=True,
        )
        require_reviewers(gh)
        check_workflow_publication(gh, cast(str, manifest["source_sha"]))
        body = _promotion_release_notes(
            gh, tag, manifest, args.rc, candidate_release, current_id, compact,
        )
        _begin_promotion_publication(
            gh, manifest, current_id, confirm_active_publisher
        )
        release = _publish_prepared(
            gh,
            tag,
            cast(str, manifest["source_sha"]),
            publish_stage,
            False,
            body,
            confirm_publish=confirm_active_publisher,
            confirm_final_publish=confirm_final_publisher_attempt,
        )
    return {"tag": tag, "release_url": release["html_url"]}


def parser() -> argparse.ArgumentParser:
    """Build the CLI for guarded publication and read-only release helpers."""
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    new = commands.add_parser(
        "candidate", help="Publish a checked prerelease from the current Actions run"
    )
    new.add_argument("--repo", required=True)
    new.add_argument("--channel", choices=("nightly", "beta", "rc"), required=True)
    new.add_argument("--version", required=True)
    new.add_argument("--sha", required=True)
    new.add_argument("--run-id", required=True)
    new.add_argument("--run-attempt", required=True)
    new.add_argument("--assets", required=True)
    new.add_argument("--sequence", type=int)
    stable = commands.add_parser(
        "promote", help="Promote an existing verified RC without rebuilding"
    )
    stable.add_argument("--repo", required=True)
    stable.add_argument("--rc", required=True)
    stable.add_argument("--run-id", required=True)
    sequence = commands.add_parser(
        "next", help="Read-only next beta/RC sequence; publication still detects races"
    )
    sequence.add_argument("--repo", required=True)
    sequence.add_argument("--channel", choices=("beta", "rc"), required=True)
    sequence.add_argument("--version", required=True)
    verify = commands.add_parser(
        "verify-manifest", help="Validate a local RC manifest's structure"
    )
    verify.add_argument("--repo", required=True)
    verify.add_argument("--rc", required=True)
    verify.add_argument("--manifest", type=Path, required=True)
    return result


def main(argv: list[str] | None = None) -> int:
    """Execute one release command and report failures without retrying writes."""
    args = parser().parse_args(argv)
    try:
        if args.command == "candidate":
            result = candidate(args)
        elif args.command == "promote":
            result = promote(args)
        elif args.command == "next":
            result = {
                "sequence": next_sequence(GitHub(args.repo), args.version, args.channel)
            }
        else:
            result = validate_manifest(read_manifest_input(args.manifest), args.repo, args.rc)
        emit_result(result)
        return 0
    except (ReleaseError, OSError, KeyError, TypeError) as exc:
        print(f"release-control: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
