# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Bounded shell-free process execution and cleanup contracts."""

import asyncio
import contextvars
import errno
import gc
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import async_process


def release_runner_supported() -> bool:
    """Whether the supervised release runner may start on this host."""
    try:
        async_process._require_supported_runtime()
    except NotImplementedError:
        return False
    return True


RELEASE_PROCESS_RUNNER = unittest.skipUnless(
    release_runner_supported(),
    "release process runner requires Linux Python 3.12+ or macOS Python 3.13+ with waitid(WNOWAIT)",
)


async def cancel_test_task(task, timeout=5):
    """Drain an owned test task without catching cancellation of its caller."""
    task.cancel()
    _done, pending = await asyncio.wait({task}, timeout=timeout)
    if pending:
        raise AssertionError("owned test task did not finish within cleanup timeout")
    if not task.cancelled():
        task.result()


def deadline_after_condition(real_launch, observed, message: str, budget: float,
                             clock: dict | None = None):
    """Start the caller deadline once the condition the case is about holds.

    These cases assert what a deadline does while a child is already running and
    has already written to its pipes. Starting the clock at launch instead makes
    them assert how fast an interpreter starts on the runner, which is how a
    loaded shared machine reddened them; the supervisor keeps a budget it cannot
    reach and the caller's short deadline is handed to the run afterwards.
    """

    def launch(*args, **kwargs):
        kwargs["timeout"] = 60
        supervised = real_launch(*args, **kwargs)
        deadline = time.monotonic() + 15
        while not observed() and time.monotonic() < deadline:
            time.sleep(0.01)
        if not observed():
            raise AssertionError(message)
        supervised.deadline = time.monotonic() + budget
        if clock is not None:
            clock["started"] = supervised.deadline - budget
        return supervised

    return launch


def descendant_pipe_fixture(directory: str, after_start: str) -> tuple[Path, Path, Path, str]:
    """Build one child fixture whose descendant inherits the captured pipes."""
    root = Path(directory)
    started = root / "descendant-started"
    pid_file = root / "descendant.pid"
    gate = root / "release-descendant"
    survived = root / "descendant-survived"
    descendant = (
        "from pathlib import Path; import os,time; "
        f"Path({str(pid_file)!r}).write_text(str(os.getpid())); "
        f"Path({str(started)!r}).write_text('started'); gate=Path({str(gate)!r}); "
        "exec('while not gate.exists(): time.sleep(.01)'); "
        f"Path({str(survived)!r}).write_text('alive')"
    )
    parent = (
        "from pathlib import Path; import os,subprocess,sys,time; "
        f"subprocess.Popen([sys.executable, '-c', {descendant!r}]); "
        f"started=Path({str(started)!r}); "
        f"exec('while not started.exists(): time.sleep(.01)'); {after_start}"
    )
    return started, pid_file, survived, parent


@RELEASE_PROCESS_RUNNER
class AsyncProcessTests(unittest.TestCase):
    def assert_process_stopped(self, pid_file: Path, timeout: float = 3.0) -> None:
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            # kill(pid, 0) also succeeds for zombies. They cannot run or hold
            # pipes, so distinguish them before declaring leaked live work.
            status = async_process.run_process(
                ["/bin/ps", "-o", "stat=", "-p", str(pid)],
                check=False, timeout=1, text=True,
            )
            if status.returncode != 0 or status.stdout.strip().startswith("Z"):
                return
            time.sleep(0.02)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            # The process exited between the bounded liveness check and kill.
            return
        self.fail(f"descendant process {pid} remained after bounded cleanup")

    def test_captures_both_streams_and_preserves_nonzero_status(self):
        result = async_process.run_process(
            [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(7)"],
            timeout=5,
            check=False,
        )
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, b"out\n")
        self.assertEqual(result.stderr, b"err\n")
        with self.assertRaisesRegex(async_process.ProcessExecutionError, "status 7"):
            async_process.run_process(
                [sys.executable, "-c", "raise SystemExit(7)"], timeout=5,
            )

    def test_text_mode_keeps_text_output(self):
        result = async_process.run_process(
            [sys.executable, "-c", "print('ok')"], timeout=5, text=True,
        )
        self.assertEqual(result.stdout, "ok\n")
        self.assertEqual(result.stderr, "")

    def test_early_child_exit_returns_process_result_with_large_stdin(self):
        result = async_process.run_process(
            [sys.executable, "-c", "pass"],
            timeout=5,
            check=False,
            input=b"x" * (4 * 1024 * 1024),
        )
        self.assertEqual(result.returncode, 0)

    def test_output_limit_is_shared_by_stdout_and_stderr(self):
        script = (
            "import sys; "
            "sys.stdout.buffer.write(b'o' * 700); sys.stdout.flush(); "
            "sys.stderr.buffer.write(b'e' * 700); sys.stderr.flush()"
        )
        with self.assertRaises(async_process.ProcessOutputLimit):
            async_process.run_process(
                [sys.executable, "-c", script], timeout=5, max_output_bytes=1000,
            )

    def test_timeout_preserves_partial_stdout_and_stderr(self):
        script = (
            "from pathlib import Path; import sys,time; "
            "print('ready', flush=True); print('detail', file=sys.stderr, flush=True); "
            "time.sleep(60)"
        )
        with tempfile.TemporaryDirectory() as directory:
            ready = Path(directory) / "partial-output-written"
            script = script.replace(
                "time.sleep(60)", f"Path({str(ready)!r}).write_text('ready'); time.sleep(60)"
            )

            with patch.object(
                async_process, "_launch_supervised_process",
                side_effect=deadline_after_condition(
                    async_process._launch_supervised_process,
                    lambda: ready.exists(), "child never flushed its partial output", 0.2,
                ),
            ):
                with self.assertRaises(async_process.ProcessTimeout) as raised:
                    async_process.run_process(
                        [sys.executable, "-c", script], timeout=0.2, text=True,
                    )
        self.assertEqual(raised.exception.stdout, "ready\n")
        self.assertEqual(raised.exception.stderr, "detail\n")

    @unittest.skipUnless(os.name == "posix", "process-group cleanup is POSIX-specific")
    def test_late_output_limit_does_not_replace_timeout_result(self):
        with tempfile.TemporaryDirectory() as directory:
            gate = Path(directory) / "write-after-timeout"
            ready = Path(directory) / "initial-output-written"
            overflowed = Path(directory) / "overflow-written"
            script = (
                "from pathlib import Path; import sys,time; "
                "sys.stdout.buffer.write(b'a' * 100); sys.stdout.flush(); "
                f"ready=Path({str(ready)!r}); gate=Path({str(gate)!r}); "
                f"overflowed=Path({str(overflowed)!r}); ready.write_text('ready'); "
                "exec('while not gate.exists(): time.sleep(.005)'); "
                "sys.stdout.buffer.write(b'b' * 2000); sys.stdout.flush(); "
                "overflowed.write_text('yes'); time.sleep(60)"
            )
            launch = async_process._launch_supervised_process
            kill = async_process._kill_owned_process

            def start_after_initial_output(*args, **kwargs):
                supervised = launch(*args, **kwargs)
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    if async_process._process_has_exited(supervised.process):
                        break
                    time.sleep(0.005)
                if not ready.exists():
                    try:
                        group_error = kill(supervised.process)
                        if group_error is not None:
                            async_process._reap_after_group_signal_error(
                                supervised.process, group_error,
                            )
                        supervised.process.wait(timeout=2)
                    finally:
                        async_process._close_supervisor_fd(supervised.control_fd)
                        async_process._close_supervisor_stream(supervised.status_stream)
                        for stream in (
                            supervised.process.stdin,
                            supervised.process.stdout,
                            supervised.process.stderr,
                        ):
                            async_process._close_supervisor_stream(stream)
                    raise AssertionError("child did not flush initial output before timeout starts")
                return supervised

            def delayed_kill(process):
                gate.write_text("release")
                deadline = time.monotonic() + 2
                while not overflowed.exists() and time.monotonic() < deadline:
                    time.sleep(0.005)
                if not overflowed.exists():
                    raise AssertionError("child did not write overflowing output after timeout")
                kill(process)

            with patch.object(async_process, "_launch_supervised_process", side_effect=start_after_initial_output), \
                    patch.object(async_process, "_kill_owned_process", side_effect=delayed_kill):
                with self.assertRaises(async_process.ProcessTimeout) as raised:
                    async_process.run_process(
                        [sys.executable, "-c", script], timeout=1, max_output_bytes=1024,
                    )
            self.assertTrue(overflowed.exists(), "regression did not actually exceed output bound")
            self.assertEqual(raised.exception.stdout, b"a" * 100)

    @unittest.skipUnless(os.name == "posix", "process-group cleanup is POSIX-specific")
    def test_timeout_kills_descendant_that_inherits_capture_pipes(self):
        with tempfile.TemporaryDirectory() as directory:
            started, pid_file, survived, parent = descendant_pipe_fixture(
                directory, "time.sleep(60)",
            )
            clock = {}
            with patch.object(
                async_process, "_launch_supervised_process",
                side_effect=deadline_after_condition(
                    async_process._launch_supervised_process,
                    started.exists, "test descendant did not start before timeout", 0.5,
                    clock=clock,
                ),
            ):
                with self.assertRaises(async_process.ProcessTimeout):
                    async_process.run_process([sys.executable, "-c", parent], timeout=0.5)
            self.assertLess(time.monotonic() - clock["started"], 5)
            self.assertTrue(started.exists(), "test descendant did not start before timeout")
            self.assert_process_stopped(pid_file)
            self.assertFalse(survived.exists(), "descendant kept running after parent timeout")

    @unittest.skipUnless(os.name == "posix", "process-group cleanup is POSIX-specific")
    def test_target_completion_kills_group_after_leader_exits_without_reaping_wrapper(self):
        with tempfile.TemporaryDirectory() as directory:
            started = Path(directory) / "leader-exit-descendant-started"
            gate = Path(directory) / "release-leader-exit-descendant"
            survived = Path(directory) / "leader-exit-descendant-survived"
            descendant = (
                "from pathlib import Path; import os,time; "
                f"Path({str(started)!r}).write_text('started'); gate=Path({str(gate)!r}); "
                "exec('while not gate.exists(): time.sleep(.01)'); "
                f"Path({str(survived)!r}).write_text('alive')"
            )
            leader = (
                "from pathlib import Path; import subprocess,sys,time; "
                f"subprocess.Popen([sys.executable, '-c', {descendant!r}]); "
                f"started=Path({str(started)!r}); "
                "exec('while not started.exists(): time.sleep(.01)')"
            )
            result = async_process.run_process([sys.executable, "-c", leader], timeout=3)
            self.assertEqual(result.returncode, 0)
            self.assertTrue(started.exists(), "descendant did not start before leader exit")
            deadline = time.monotonic() + 2
            while not survived.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(survived.exists(), "same-group descendant survived leader timeout")

    @unittest.skipUnless(os.name == "posix", "process-group cleanup is POSIX-specific")
    def test_expired_deadline_kills_descendant_before_reaping_exited_leader(self):
        with tempfile.TemporaryDirectory() as directory:
            started = Path(directory) / "detached-pipe-descendant-started"
            pid_file = Path(directory) / "detached-pipe-descendant.pid"
            gate = Path(directory) / "release-detached-pipe-descendant"
            survived = Path(directory) / "detached-pipe-descendant-survived"
            descendant = (
                "from pathlib import Path; import os,time; "
                f"Path({str(started)!r}).write_text('started'); "
                f"Path({str(pid_file)!r}).write_text(str(os.getpid())); "
                f"gate=Path({str(gate)!r}); "
                "exec('while not gate.exists(): time.sleep(.005)'); "
                f"Path({str(survived)!r}).write_text('alive')"
            )
            leader = (
                "from pathlib import Path; import subprocess,sys,time; "
                f"subprocess.Popen([sys.executable, '-c', {descendant!r}], "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                f"started=Path({str(started)!r}); "
                "exec('while not started.exists(): time.sleep(.005)'); time.sleep(60)"
            )
            with patch.object(
                async_process, "_launch_supervised_process",
                side_effect=deadline_after_condition(
                    async_process._launch_supervised_process,
                    pid_file.exists, "descendant never wrote its pid", 0.3,
                ),
            ):
                with self.assertRaises(async_process.ProcessTimeout):
                    async_process.run_process([sys.executable, "-c", leader], timeout=0.3)
            self.assert_process_stopped(pid_file)
            self.assertFalse(survived.exists(), "descendant ran after completion cleanup")

    def test_process_group_kill_observes_owned_leader_before_kill_and_reap(self):
        class FakeProcess:
            pid = 12345

            def __init__(self, events):
                self.events = events
                self.returncode = None

            def wait(self, timeout=None):
                self.events.append("reap")
                self.returncode = -signal.SIGKILL
                return self.returncode

        events = []
        process = FakeProcess(events)
        selector = async_process.selectors.DefaultSelector()
        status_read, status_write = os.pipe()
        control_read, control_write = os.pipe()
        status = os.fdopen(status_read, "rb", buffering=0)
        os.write(status_write, async_process.struct.pack("!4sBi", b"IVSP", 1, 0))
        os.close(status_write)
        state = async_process._OwnedProcessState(
            process=process,
            command=("/bin/true",),
            selector=selector,
            opened_streams=[status],
            captured={"stdout": bytearray(), "stderr": bytearray()},
            input_view=memoryview(b""),
            max_output_bytes=1024,
            text=False,
            timeout=None,
            deadline=None,
            cancel_event=None,
            status_stream=status,
            control_fd=control_write,
        )
        try:
            with (
                patch.object(async_process.os, "waitid", side_effect=lambda *_: events.append("observe")),
                patch.object(async_process.os, "killpg", side_effect=lambda *_: events.append("killpg")),
            ):
                async_process._read_owned_process_status(state, status)
                async_process._complete_owned_process(state)
            self.assertEqual(events, ["observe", "killpg", "reap"])
        finally:
            selector.close()
            status.close()
            os.close(control_read)
            if state.control_fd >= 0:
                os.close(state.control_fd)

    def test_supervisor_status_frame_rejects_bad_shape_magic_and_version(self):
        malformed_frames = (
            b"short",
            async_process.struct.pack("!4sBi", b"NOPE", 1, 0),
            async_process.struct.pack("!4sBi", b"IVSP", 2, 0),
        )
        for frame in malformed_frames:
            with self.subTest(frame=frame):
                with self.assertRaises(async_process.ProcessCleanupError):
                    async_process._decode_supervisor_status(frame)

    def test_supervisor_status_pipe_eof_fails_closed(self):
        class FakeProcess:
            pid = 12345

        selector = async_process.selectors.DefaultSelector()
        status_read, status_write = os.pipe()
        status = os.fdopen(status_read, "rb", buffering=0)
        os.close(status_write)
        state = async_process._OwnedProcessState(
            process=FakeProcess(),
            command=("/bin/true",),
            selector=selector,
            opened_streams=[status],
            captured={"stdout": bytearray(), "stderr": bytearray()},
            input_view=memoryview(b""),
            max_output_bytes=1024,
            text=False,
            timeout=None,
            deadline=None,
            cancel_event=None,
            status_stream=status,
        )
        try:
            async_process._read_owned_process_status(state, status)
            self.assertIsInstance(state.failure, async_process.ProcessCleanupError)
            self.assertIn("without a complete status frame", str(state.failure))
        finally:
            selector.close()
            status.close()

    def test_target_spawn_failure_is_reported_without_waiting_for_caller_timeout(self):
        started = time.monotonic()
        with self.assertRaises(FileNotFoundError):
            async_process.run_process(
                ["/definitely/not/a/release-helper"], timeout=5,
            )
        self.assertLess(time.monotonic() - started, 2)

    def test_supervisor_launch_preserves_cleanup_failure_and_chains_setup_error(self):
        class Stream:
            closed = False

            def close(self):
                self.closed = True

        class FakeProcess:
            def __init__(self):
                self.stdin = Stream()
                self.stdout = Stream()
                self.stderr = Stream()

        process = FakeProcess()
        launch_error = OSError("private config write failed")
        cleanup_error = async_process.ProcessCleanupError("wrapper could not be reaped")
        with (
            patch.object(async_process.subprocess, "Popen", return_value=process),
            patch.object(async_process, "_write_supervisor_config", side_effect=launch_error),
            patch.object(
                async_process, "_reap_owned_process_after_error", side_effect=cleanup_error,
            ),
            self.assertRaises(async_process.ProcessCleanupError) as raised,
        ):
            async_process._launch_supervised_process(
                (sys.executable, "-c", "pass"), env=None, cwd=None, input_enabled=False,
            )
        self.assertIs(raised.exception, cleanup_error)
        self.assertIs(raised.exception.__cause__, launch_error)
        self.assertTrue(all(stream.closed for stream in (
            process.stdin, process.stdout, process.stderr,
        )))

    def test_config_writer_times_out_when_caller_deadline_is_expired(self):
        read_fd, write_fd = os.pipe()
        try:
            with patch.object(async_process.time, "monotonic", return_value=10.0):
                with self.assertRaises(async_process.ProcessTimeout) as raised:
                    async_process._write_supervisor_config(
                        write_fd, (sys.executable, "-c", "pass"), {}, "/",
                        deadline=9.0, timeout=0.25,
                    )
            self.assertEqual(raised.exception.timeout, 0.25)
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_config_writer_treats_stalled_handshake_wait_as_caller_timeout(self):
        class WaitingSelector:
            def __init__(self):
                self.registered = None
                self.timeout = None
                self.closed = False

            def register(self, fileobj, events):
                self.registered = (fileobj, events)

            def select(self, timeout):
                self.timeout = timeout
                return []

            def close(self):
                self.closed = True

        selector = WaitingSelector()
        read_fd, write_fd = os.pipe()
        try:
            with (
                patch.object(async_process.selectors, "DefaultSelector", return_value=selector),
                patch.object(async_process.time, "monotonic", return_value=10.0),
                self.assertRaises(async_process.ProcessTimeout) as raised,
            ):
                async_process._write_supervisor_config(
                    write_fd, (sys.executable, "-c", "pass"), {}, "/",
                    deadline=11.0, timeout=0.25,
                )
            self.assertEqual(selector.registered, (write_fd, async_process.selectors.EVENT_WRITE))
            self.assertEqual(selector.timeout, 1.0)
            self.assertTrue(selector.closed)
            self.assertEqual(raised.exception.timeout, 0.25)
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_config_writer_keeps_handshake_cap_when_caller_deadline_is_later(self):
        class WaitingSelector:
            def register(self, _fileobj, _events):
                pass

            def select(self, timeout):
                self.timeout = timeout
                return []

            def close(self):
                pass

        selector = WaitingSelector()
        read_fd, write_fd = os.pipe()
        try:
            with (
                patch.object(async_process.selectors, "DefaultSelector", return_value=selector),
                patch.object(async_process.time, "monotonic", return_value=10.0),
                self.assertRaises(async_process.ProcessCleanupError),
            ):
                async_process._write_supervisor_config(
                    write_fd, (sys.executable, "-c", "pass"), {}, "/",
                    deadline=20.0, timeout=10.0,
                )
            self.assertEqual(selector.timeout, async_process.CLEANUP_TIMEOUT_SECONDS)
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_expired_launch_handshake_preserves_timeout_after_confirmed_cleanup(self):
        class Stream:
            closed = False

            def close(self):
                self.closed = True

        class FakeProcess:
            def __init__(self):
                self.stdin = Stream()
                self.stdout = Stream()
                self.stderr = Stream()

        process = FakeProcess()
        timeout = 0.25
        observed = {}

        def expire_during_handshake(*_args, **kwargs):
            observed.update(kwargs)
            raise async_process.ProcessTimeout(timeout, b"", b"")

        with (
            patch.object(async_process.subprocess, "Popen", return_value=process),
            patch.object(async_process, "_write_supervisor_config", side_effect=expire_during_handshake),
            patch.object(async_process, "_reap_owned_process_after_error") as reap,
            self.assertRaises(async_process.ProcessTimeout) as raised,
        ):
            async_process._launch_supervised_process(
                (sys.executable, "-c", "pass"), env=None, cwd=None,
                input_enabled=False, timeout=timeout,
            )

        self.assertEqual(observed["timeout"], timeout)
        self.assertIsInstance(observed["deadline"], float)
        self.assertEqual(raised.exception.timeout, timeout)
        reap.assert_called_once_with(process, control_fd=-1)
        self.assertTrue(all(stream.closed for stream in (
            process.stdin, process.stdout, process.stderr,
        )))

    def test_expired_launch_handshake_cleanup_failure_remains_fatal(self):
        class Stream:
            closed = False

            def close(self):
                self.closed = True

        class FakeProcess:
            def __init__(self):
                self.stdin = Stream()
                self.stdout = Stream()
                self.stderr = Stream()

        process = FakeProcess()
        timeout_error = async_process.ProcessTimeout(0.25, b"", b"")
        cleanup_error = async_process.ProcessCleanupError("wrapper could not be reaped")
        with (
            patch.object(async_process.subprocess, "Popen", return_value=process),
            patch.object(async_process, "_write_supervisor_config", side_effect=timeout_error),
            patch.object(
                async_process, "_reap_owned_process_after_error", side_effect=cleanup_error,
            ),
            self.assertRaises(async_process.ProcessCleanupError) as raised,
        ):
            async_process._launch_supervised_process(
                (sys.executable, "-c", "pass"), env=None, cwd=None,
                input_enabled=False, timeout=0.25,
            )

        self.assertIs(raised.exception, cleanup_error)
        self.assertIs(raised.exception.__cause__, timeout_error)
        self.assertTrue(all(stream.closed for stream in (
            process.stdin, process.stdout, process.stderr,
        )))

    @unittest.skipUnless(os.name == "posix", "supervisor process groups are POSIX-specific")
    def test_repeated_quick_exit_boundary_preserves_target_status(self):
        for _ in range(12):
            result = async_process.run_process(
                [sys.executable, "-c", "raise SystemExit(7)"], timeout=5, check=False,
            )
            self.assertEqual(result.returncode, 7)

    def test_target_arguments_are_not_present_in_wrapper_command_line(self):
        argument_marker = "wrapper-argument-sentinel"
        with tempfile.TemporaryDirectory() as directory:
            target = (
                "import os; print(os.environ['TARGET_SECRET']); print(os.getcwd())"
            )
            real_popen = async_process.subprocess.Popen
            calls = []

            def observe_wrapper_argv(*args, **kwargs):
                calls.append((args[0], kwargs["env"], kwargs["cwd"]))
                return real_popen(*args, **kwargs)

            with patch.object(async_process.subprocess, "Popen", side_effect=observe_wrapper_argv):
                result = async_process.run_process(
                    [sys.executable, "-c", target],
                    env={"TARGET_SECRET": argument_marker}, cwd=directory, timeout=5,
                )
            self.assertEqual(
                result.stdout.decode().splitlines(),
                [argument_marker, os.path.realpath(directory)],
            )
            self.assertEqual(len(calls), 1)
            wrapper_argv, wrapper_env, wrapper_cwd = calls[0]
            self.assertNotIn(argument_marker, " ".join(wrapper_argv))
            self.assertNotIn(directory, " ".join(wrapper_argv))
            self.assertNotIn(argument_marker, repr(wrapper_env))
            self.assertNotIn(directory, repr(wrapper_env))
            self.assertEqual(wrapper_cwd, "/")

    @unittest.skipUnless(os.name == "posix", "supervisor process groups are POSIX-specific")
    def test_supervisor_control_pipe_eof_kills_owned_group(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "control-eof-target.pid"
            target = (
                "from pathlib import Path; import os,time; "
                f"Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(60)"
            )
            launch = async_process._launch_supervised_process(
                (sys.executable, "-c", target),
                env=None, cwd=None, input_enabled=False,
            )
            try:
                deadline = time.monotonic() + 5
                while not pid_file.exists() and time.monotonic() < deadline:
                    if async_process._process_has_exited(launch.process):
                        break
                    time.sleep(0.01)
                self.assertTrue(pid_file.exists(), "control-EOF target never started")
                os.close(launch.control_fd)
                launch.control_fd = -1
                returncode = launch.process.wait(timeout=5)
                self.assertEqual(returncode, -signal.SIGKILL)
            finally:
                if launch.control_fd >= 0:
                    async_process._close_supervisor_fd(launch.control_fd)
                async_process._close_supervisor_stream(launch.status_stream)
                for stream in (launch.process.stdin, launch.process.stdout, launch.process.stderr):
                    async_process._close_supervisor_stream(stream)
            self.assert_process_stopped(pid_file)

    def test_process_group_kill_fails_closed_if_leader_was_reaped_elsewhere(self):
        class FakeProcess:
            pid = 12345

        process = FakeProcess()
        kill_group = unittest.mock.Mock()
        with (
            patch.object(async_process.os, "waitid", side_effect=ChildProcessError),
            patch.object(async_process.os, "killpg", kill_group),
        ):
            with self.assertRaises(async_process.ProcessCleanupError):
                async_process._kill_owned_process(process)
        kill_group.assert_not_called()

    def test_non_permission_group_oserror_falls_back_only_to_owned_live_leader(self):
        events = []

        class FakeProcess:
            pid = 12345

            def kill(self):
                events.append("leader-kill")
                raise OSError("leader signal denied")

        def observe(*_args):
            events.append("observe")
            return None

        def fail_group_signal(*_args):
            events.append("killpg")
            raise OSError("group signal I/O failure")

        with (
            patch.object(async_process.os, "waitid", side_effect=observe),
            patch.object(async_process.os, "killpg", side_effect=fail_group_signal),
        ):
            group_error = async_process._kill_owned_process(FakeProcess())

        self.assertEqual(events, ["observe", "killpg", "observe", "leader-kill"])
        self.assertIsInstance(group_error, OSError)

    @unittest.skipUnless(os.name == "posix", "process-group cleanup is POSIX-specific")
    def test_group_signal_error_reports_escaped_descendant_after_wrapper_reap(self):
        for signal_error in (
            PermissionError("group signal denied"),
            OSError("unexpected group signal failure"),
        ):
            with self.subTest(error=type(signal_error).__name__), tempfile.TemporaryDirectory() as directory:
                started = Path(directory) / "closed-pipe-descendant-started"
                pid_file = Path(directory) / "closed-pipe-descendant.pid"
                descendant = (
                    "from pathlib import Path; import time; "
                    f"Path({str(started)!r}).write_text('started'); time.sleep(60)"
                )
                parent = (
                    "from pathlib import Path; import subprocess,sys,time; "
                    f"child=subprocess.Popen([sys.executable, '-c', {descendant!r}], "
                    "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
                    "preexec_fn=__import__('os').setpgrp); "
                    f"Path({str(pid_file)!r}).write_text(str(child.pid)); "
                    f"started=Path({str(started)!r}); "
                    "deadline=time.monotonic()+3; "
                    "exec('while not started.exists() and time.monotonic()<deadline: time.sleep(.005)'); "
                    "assert started.exists()"
                )
                processes = []
                real_popen = async_process.subprocess.Popen
                events = []

                def record_owned_process(*args, **kwargs):
                    process = real_popen(*args, **kwargs)
                    processes.append(process)
                    wait = process.wait

                    def record_wait(*wait_args, **wait_kwargs):
                        events.append("reap")
                        return wait(*wait_args, **wait_kwargs)

                    def record_wrapper_kill():
                        events.append("wrapper-kill")
                        return original_kill()

                    process.wait = record_wait
                    original_kill = process.kill
                    process.kill = record_wrapper_kill
                    return process

                def fail_group_signal(*_args):
                    events.append("killpg-error")
                    raise signal_error

                def observe_live_leader(*_args):
                    events.append("observe")
                    return None

                try:
                    with (
                        patch.object(async_process.subprocess, "Popen", side_effect=record_owned_process),
                        patch.object(async_process.os, "waitid", side_effect=observe_live_leader),
                        patch.object(async_process.os, "killpg", side_effect=fail_group_signal),
                    ):
                        with self.assertRaises(async_process.ProcessCleanupError) as raised:
                            async_process.run_process(
                                [sys.executable, "-c", parent], timeout=5,
                            )
                    self.assertIs(raised.exception.__cause__, signal_error)
                    self.assertTrue(started.exists(), "closed-pipe descendant did not start")
                    self.assertEqual(
                        events,
                        ["observe", "killpg-error", "observe", "wrapper-kill", "reap"],
                    )
                    self.assertEqual(len(processes), 1)
                    self.assertIsNotNone(processes[0].returncode, "leader was not reaped")
                    descendant_pid = int(pid_file.read_text())
                    self.assertEqual(os.getsid(descendant_pid), processes[0].pid)
                    self.assertNotEqual(os.getpgid(descendant_pid), processes[0].pid)
                    os.kill(descendant_pid, 0)
                finally:
                    if pid_file.exists():
                        try:
                            os.kill(int(pid_file.read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            # The child exited after the assertion and before cleanup.
                            pass

    @unittest.skipUnless(os.name == "posix", "process-group cleanup is POSIX-specific")
    def test_output_limit_kills_descendant_that_holds_capture_pipe_open(self):
        with tempfile.TemporaryDirectory() as directory:
            started, pid_file, survived, parent = descendant_pipe_fixture(
                directory,
                "sys.stdout.buffer.write(b'x' * 4096); sys.stdout.flush(); time.sleep(60)",
            )
            start_time = time.monotonic()
            with self.assertRaises(async_process.ProcessOutputLimit):
                async_process.run_process(
                    [sys.executable, "-c", parent], timeout=5, max_output_bytes=1024,
                )
            self.assertLess(time.monotonic() - start_time, 5)
            self.assertTrue(started.exists(), "test descendant did not start before output limit")
            self.assert_process_stopped(pid_file)
            self.assertFalse(survived.exists(), "descendant kept running after output limit")

    @unittest.skipUnless(os.name == "posix", "escaped-process pipe check is POSIX-specific")
    def test_leader_exit_with_escaped_pipe_holder_fails_cleanup_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "descendant.pid"
            child = (
                "import os,time; "
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
            )
            parent = (
                "import subprocess,sys,time; "
                f"subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session=True); "
                "time.sleep(.05)"
            )
            try:
                # The bound only has to outlast interpreter start: the leader exits
                # after 50 ms, and the escape is what this test observes. A bound
                # tight enough to expire first measures the host, not the code —
                # it reports ProcessTimeout before the leader has spawned anything.
                try:
                    with self.assertRaises(async_process.ProcessCleanupError):
                        async_process.run_process([sys.executable, "-c", parent], timeout=60)
                except async_process.ProcessTimeout as error:
                    self.fail(
                        "the leader did not exit inside the bound, so the escaped pipe "
                        "holder was never reached — the host could not start the "
                        "interpreter in time: " + str(error)
                    )
                self.assertTrue(pid_file.exists(), "escaped pipe holder did not start")
            finally:
                if pid_file.exists():
                    try:
                        os.kill(int(pid_file.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        # The expected escaped child may have exited between checks.
                        pass

    def test_requires_absolute_executable_and_positive_bounds(self):
        with self.assertRaisesRegex(ValueError, "absolute path"):
            async_process.run_process(["python", "-V"], timeout=5)
        with self.assertRaisesRegex(ValueError, "positive"):
            async_process.run_process([sys.executable, "-V"], timeout=0)
        with self.assertRaisesRegex(ValueError, "output limit"):
            async_process.run_process([sys.executable, "-V"], timeout=5, max_output_bytes=0)

    def test_supported_runtime_matrix_is_explicit(self):
        supported = async_process._runtime_supported
        self.assertTrue(supported("linux", (3, 12), "posix"))
        self.assertTrue(supported("linux", (3, 13), "posix"))
        self.assertFalse(supported("linux", (3, 11), "posix"))
        self.assertTrue(supported("darwin", (3, 13), "posix"))
        self.assertFalse(supported("darwin", (3, 12), "posix"))
        self.assertFalse(supported("win32", (3, 13), "nt"))

    def test_unsupported_macos_python_fails_before_spawning(self):
        with (
            patch.object(async_process, "POSIX_PROCESS_RUNNER", True),
            patch.object(async_process.sys, "platform", "darwin"),
            patch.object(async_process.sys, "version_info", (3, 12, 9)),
            patch.object(async_process.os, "name", "posix"),
            patch.object(async_process.subprocess, "Popen") as popen,
        ):
            with self.assertRaisesRegex(NotImplementedError, "macOS Python 3.13"):
                async_process.run_process([sys.executable, "-c", "pass"], timeout=1)
        popen.assert_not_called()

    def test_prelaunch_cancellation_does_not_create_process(self):
        cancelled = threading.Event()
        cancelled.set()
        with patch.object(async_process.subprocess, "Popen") as popen:
            with self.assertRaises(async_process._ProcessCancelled):
                async_process._run_owned_process(
                    (sys.executable, "-c", "pass"), env=None, cwd=None,
                    input_bytes=None, max_output_bytes=100, text=False,
                    timeout=1, cancel_event=cancelled,
                )
        popen.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "process-group cleanup is POSIX-specific")
    def test_selector_creation_failure_reaps_owned_process(self):
        real_popen = async_process.subprocess.Popen
        real_selector = async_process.selectors.DefaultSelector
        processes = []
        selector_calls = 0

        def tracked_popen(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process

        def fail_runtime_selector():
            nonlocal selector_calls
            selector_calls += 1
            if selector_calls == 1:
                return real_selector()  # private config writer
            raise OSError("no selector")

        with (
            patch.object(async_process.subprocess, "Popen", side_effect=tracked_popen),
            patch.object(async_process.selectors, "DefaultSelector", side_effect=fail_runtime_selector),
        ):
            with self.assertRaisesRegex(OSError, "no selector"):
                async_process.run_process(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    timeout=5, input=b"payload",
                )
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].returncode, "selector failure leaked its child")
        self.assertTrue(all(stream is None or stream.closed for stream in (
            processes[0].stdin, processes[0].stdout, processes[0].stderr,
        )), "selector failure leaked an owned pipe")

    @unittest.skipUnless(os.name == "posix", "process-group cleanup is POSIX-specific")
    def test_nonblocking_setup_failure_closes_all_owned_pipes(self):
        real_popen = async_process.subprocess.Popen
        real_set_blocking = async_process.os.set_blocking
        processes = []
        blocking_calls = 0

        def tracked_popen(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process

        def fail_runtime_set_blocking(fd, blocking):
            nonlocal blocking_calls
            blocking_calls += 1
            if blocking_calls == 1:
                return real_set_blocking(fd, blocking)  # private config writer
            raise OSError("fd setup failed")

        with (
            patch.object(async_process.subprocess, "Popen", side_effect=tracked_popen),
            patch.object(async_process.os, "set_blocking", side_effect=fail_runtime_set_blocking),
        ):
            with self.assertRaisesRegex(OSError, "fd setup failed"):
                async_process.run_process(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    timeout=5, input=b"payload",
                )
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].returncode, "fd setup failure leaked its child")
        self.assertTrue(all(stream is None or stream.closed for stream in (
            processes[0].stdin, processes[0].stdout, processes[0].stderr,
        )), "fd setup failure leaked an owned pipe")

    @unittest.skipUnless(os.name == "posix", "process-group cleanup is POSIX-specific")
    def test_terminal_wait_crossing_deadline_reports_timeout(self):
        real_wait = async_process._wait_owned_process

        def delayed_wait(process):
            status = real_wait(process)
            time.sleep(0.55)
            return status

        with patch.object(async_process, "_wait_owned_process", side_effect=delayed_wait):
            with self.assertRaises(async_process.ProcessTimeout):
                async_process.run_process(
                    [sys.executable, "-c", "pass"], timeout=0.5,
                )

    @unittest.skipUnless(os.name == "posix", "selector behavior is POSIX-specific")
    def test_empty_selector_waits_while_child_runs_without_pipes(self):
        real_sleep = time.sleep
        sleeps = []

        def observed_sleep(duration):
            sleeps.append(duration)
            return real_sleep(duration)

        class UnreapedProcess:
            """A leader the loop can neither select on nor see as reaped."""

            pid = 4242

            def __init__(self):
                self.returncode = None

            def wait(self, timeout=None):
                self.returncode = -signal.SIGKILL
                return self.returncode

        selector = async_process.selectors.DefaultSelector()
        state = async_process._OwnedProcessState(
            process=UnreapedProcess(),
            command=("/bin/true",),
            selector=selector,
            opened_streams=[],
            captured={"stdout": bytearray(), "stderr": bytearray()},
            input_view=memoryview(b""),
            max_output_bytes=1024,
            text=False,
            timeout=10,
            deadline=None,
            cancel_event=None,
            target_returncode=0,
            supervisor_signaled=True,
        )
        # The window is the one the loop must wait out: every captured pipe is
        # closed, so there is nothing to select on, and the leader is not yet
        # reaped. Winning that race against a real child is what made this case
        # red on a loaded runner, so the state is driven directly instead.
        reaped = iter((False, False, True))
        try:
            with (
                patch.object(async_process, "_process_has_exited",
                             side_effect=lambda process: next(reaped)),
                patch.object(async_process.time, "sleep", side_effect=observed_sleep),
            ):
                result = async_process._drive_owned_process(state)
        finally:
            selector.close()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(sleeps), 2, "empty selector loop spun without sleeping")


class GroupSignalClearingTests(unittest.TestCase):
    """A denied group signal must clear only when the group holds no live member.

    Darwin reports EPERM for a group whose only remaining member is the leader we
    still hold unreaped, while Linux reports success or ESRCH in that state.
    """

    class FakeProcess:
        pid = 4242

        def __init__(self):
            self.direct_kills = 0

        def kill(self):
            self.direct_kills += 1

    def settle(self, *, leader_exited, members):
        process = self.FakeProcess()
        with patch.object(async_process, "_process_has_exited", return_value=leader_exited), \
                patch.object(async_process, "_live_group_members", return_value=members), \
                patch.object(async_process.os, "killpg",
                             side_effect=PermissionError(errno.EPERM, "denied")) as killpg:
            error = async_process._kill_owned_process(process)
        killpg.assert_called_once_with(process.pid, signal.SIGKILL)
        return error, process

    def test_denied_group_signal_with_only_the_exited_leader_is_complete(self):
        error, process = self.settle(leader_exited=True, members=set())
        self.assertIsNone(error)
        self.assertEqual(process.direct_kills, 0)

    def test_denied_group_signal_with_a_live_member_fails_closed(self):
        error, _process = self.settle(leader_exited=True, members={4343})
        self.assertIsInstance(error, PermissionError)

    def test_denied_group_signal_without_a_group_listing_fails_closed(self):
        error, _process = self.settle(leader_exited=True, members=None)
        self.assertIsInstance(error, PermissionError)

    def test_denied_group_signal_with_a_live_leader_fails_closed(self):
        error, process = self.settle(leader_exited=False, members=set())
        self.assertIsInstance(error, PermissionError)
        self.assertEqual(process.direct_kills, 1)


@RELEASE_PROCESS_RUNNER
@unittest.skipUnless(os.name == "posix", "process-group cleanup is POSIX-specific")
class AsyncCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.loop_exceptions = []
        self.previous_exception_handler = self.loop.get_exception_handler()
        self.loop.set_exception_handler(
            lambda _loop, context: self.loop_exceptions.append(context),
        )

    async def asyncTearDown(self):
        # Flush callbacks and collect completed futures before checking that
        # cancellation did not orphan a shield wrapper's exception.
        await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)
        self.loop.set_exception_handler(self.previous_exception_handler)
        self.assertEqual(
            self.loop_exceptions,
            [],
            "asyncio reported an unretrieved cancellation/worker exception",
        )

    async def test_cancellation_kills_owned_process_group(self):
        with tempfile.TemporaryDirectory() as directory:
            started = Path(directory) / "descendant-started"
            gate = Path(directory) / "release-descendant"
            survived = Path(directory) / "descendant-survived"
            descendant = (
                "from pathlib import Path; import time; "
                f"Path({str(started)!r}).write_text('started'); gate=Path({str(gate)!r}); "
                "exec('while not gate.exists(): time.sleep(.01)'); "
                f"Path({str(survived)!r}).write_text('alive')"
            )
            parent = (
                "from pathlib import Path; import subprocess,sys,time; "
                f"subprocess.Popen([sys.executable, '-c', {descendant!r}]); "
                f"started=Path({str(started)!r}); "
                "exec('while not started.exists(): time.sleep(.01)'); time.sleep(60)"
            )
            task = asyncio.create_task(async_process.run_process_async(
                [sys.executable, "-c", parent],
            ))
            try:
                deadline = asyncio.get_running_loop().time() + 5
                while not started.exists() and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.01)
                self.assertTrue(started.exists(), "test descendant did not start")
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=5)
                gate.write_text("release")
                await asyncio.sleep(0.2)
                self.assertFalse(survived.exists(), "spawn cancellation left a descendant running")
            finally:
                if not task.done():
                    await cancel_test_task(task)

    async def test_test_task_cleanup_accepts_owned_task_cancellation(self):
        task = asyncio.create_task(asyncio.sleep(60))
        await cancel_test_task(task)
        self.assertTrue(task.cancelled())

    async def test_test_task_cleanup_propagates_caller_cancellation(self):
        started = asyncio.Event()
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def owned_task():
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await release_cleanup.wait()

        task = asyncio.create_task(owned_task())
        await asyncio.wait_for(started.wait(), timeout=1)
        cleanup = asyncio.create_task(cancel_test_task(task))
        try:
            await asyncio.wait_for(cleanup_started.wait(), timeout=1)
            cleanup.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(cleanup, timeout=1)
            self.assertFalse(task.done(), "caller cancellation interrupted owned task cleanup")
        finally:
            release_cleanup.set()
            _done, pending = await asyncio.wait({cleanup, task}, timeout=1)
            self.assertFalse(pending, "test cleanup left pending tasks")
        self.assertTrue(task.cancelled())

    async def test_test_task_cleanup_remains_bounded(self):
        started = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def owned_task():
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                await release_cleanup.wait()

        task = asyncio.create_task(owned_task())
        await asyncio.wait_for(started.wait(), timeout=1)
        try:
            with self.assertRaisesRegex(AssertionError, "cleanup timeout"):
                await cancel_test_task(task, timeout=0.01)
            self.assertFalse(task.done())
        finally:
            release_cleanup.set()
            _done, pending = await asyncio.wait({task}, timeout=1)
            self.assertFalse(pending, "test cleanup left a pending task")
        self.assertTrue(task.cancelled())

    async def test_test_task_cleanup_preserves_owned_task_failure(self):
        failure = RuntimeError("owned test task cleanup failed")

        async def owned_task():
            raise failure

        task = asyncio.create_task(owned_task())
        _done, pending = await asyncio.wait({task}, timeout=1)
        self.assertFalse(pending, "owned task did not fail within the test timeout")
        with self.assertRaises(RuntimeError) as raised:
            await cancel_test_task(task)
        self.assertIs(raised.exception, failure)

    async def test_repeated_cancellation_waits_until_owned_process_cleanup_finishes(self):
        kill_started = threading.Event()
        process_started = threading.Event()
        release_kill = threading.Event()
        real_kill = async_process._kill_owned_process
        real_popen = async_process.subprocess.Popen

        def started_popen(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            process_started.set()
            return process

        def held_kill(process):
            real_kill(process)
            kill_started.set()
            if not release_kill.wait(timeout=5):
                raise AssertionError("test did not release the process cleanup gate")

        with (
            patch.object(async_process.subprocess, "Popen", side_effect=started_popen),
            patch.object(async_process, "_kill_owned_process", side_effect=held_kill),
        ):
            task = asyncio.create_task(async_process.run_process_async(
                [sys.executable, "-c", "import time; time.sleep(60)"],
            ))
            try:
                self.assertTrue(await asyncio.to_thread(process_started.wait, 3))
                task.cancel()
                self.assertTrue(await asyncio.to_thread(kill_started.wait, 3))
                task.cancel()
                await asyncio.sleep(0.05)
                self.assertFalse(task.done(), "repeated cancellation abandoned the owned worker")
                release_kill.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=5)
            finally:
                release_kill.set()
                if not task.done():
                    task.cancel()
                    _done, pending = await asyncio.wait({task}, timeout=5)
                    self.assertFalse(pending, "owned worker did not finish after cleanup")
                    if not task.cancelled():
                        task.result()
                    self.assertTrue(task.cancelled(), "cleanup unexpectedly completed without cancellation")

    async def test_caller_cancellation_wins_over_output_limit_after_worker_cleanup(self):
        worker_started = threading.Event()

        def output_limit_after_cancel(*_args, cancel_event, **_kwargs):
            worker_started.set()
            if not cancel_event.wait(timeout=3):
                raise AssertionError("caller cancellation did not reach the process worker")
            raise async_process.ProcessOutputLimit("fixture output limit")

        with patch.object(async_process, "_run_owned_process", side_effect=output_limit_after_cancel):
            task = asyncio.create_task(async_process.run_process_async(
                [sys.executable, "-c", "pass"],
            ))
            self.assertTrue(await asyncio.to_thread(worker_started.wait, 3))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=3)


    async def test_escaped_pipe_holder_during_cancellation_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            started = Path(directory) / "escaped-descendant-started"
            pid_file = Path(directory) / "escaped-descendant.pid"
            gate = Path(directory) / "release-descendant"
            survived = Path(directory) / "escaped-descendant-survived"
            descendant = (
                "from pathlib import Path; import os,time; "
                f"Path({str(started)!r}).write_text('started'); "
                f"Path({str(pid_file)!r}).write_text(str(os.getpid())); "
                f"gate=Path({str(gate)!r}); "
                "exec('while not gate.exists(): time.sleep(.01)'); "
                f"Path({str(survived)!r}).write_text('alive')"
            )
            parent = (
                "import subprocess,sys,time; "
                f"subprocess.Popen([sys.executable, '-c', {descendant!r}], start_new_session=True); "
                "time.sleep(60)"
            )
            task = asyncio.create_task(async_process.run_process_async(
                [sys.executable, "-c", parent], max_output_bytes=1024,
            ))
            try:
                deadline = asyncio.get_running_loop().time() + 5
                while not started.exists() and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.01)
                self.assertTrue(started.exists(), "escaped test descendant did not start")
                task.cancel()
                with self.assertRaises(async_process.ProcessCleanupError):
                    await asyncio.wait_for(task, timeout=8)
                self.assertTrue(pid_file.exists())
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
                gate.write_text("release")
                await asyncio.sleep(0.2)
                self.assertFalse(survived.exists(), "escaped pipe holder survived cleanup")
            finally:
                if not task.done():
                    task.cancel()
                    try:
                        await asyncio.wait_for(task, timeout=8)
                    except asyncio.CancelledError:
                        # Cancellation completed its cleanup; other failures propagate.
                        pass

    async def test_cancellation_reaps_wrapper_and_stops_owned_target(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "cancel-target.pid"
            started = Path(directory) / "cancel-target.started"
            script = (
                "from pathlib import Path; import os,time; "
                f"Path({str(pid_file)!r}).write_text(str(os.getpid())); "
                f"Path({str(started)!r}).write_text('ready'); time.sleep(60)"
            )
            real_popen = async_process.subprocess.Popen
            wrappers = []

            def capture_wrapper(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                wrappers.append(process)
                return process

            with patch.object(async_process.subprocess, "Popen", side_effect=capture_wrapper):
                task = asyncio.create_task(async_process.run_process_async(
                    [sys.executable, "-c", script],
                ))
                try:
                    deadline = asyncio.get_running_loop().time() + 5
                    while not started.exists() and asyncio.get_running_loop().time() < deadline:
                        await asyncio.sleep(0.01)
                    self.assertTrue(started.exists(), "cancel target did not start")
                    start = time.monotonic()
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(task, timeout=8)
                    self.assertLess(time.monotonic() - start, 8)
                    self.assertEqual(len(wrappers), 1)
                    self.assertIsNotNone(wrappers[0].returncode, "supervisor wrapper was not reaped")
                    self.assertTrue(wrappers[0].stdout.closed)
                    self.assertTrue(wrappers[0].stderr.closed)
                finally:
                    if not task.done():
                        task.cancel()
                        try:
                            await asyncio.wait_for(task, timeout=8)
                        except asyncio.CancelledError:
                            # Cancellation completed its cleanup; other failures propagate.
                            pass
                if pid_file.exists():
                    try:
                        os.kill(int(pid_file.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        # The target exited after the prior assertion and before cleanup.
                        pass
            AsyncProcessTests.assert_process_stopped(self, pid_file)

    async def test_unsupported_platform_fails_before_spawning(self):
        with patch.object(async_process, "POSIX_PROCESS_RUNNER", False), \
                patch.object(async_process.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(NotImplementedError, "Linux Python 3.12"):
                await async_process.run_process_async([sys.executable, "-c", "pass"])
            with self.assertRaisesRegex(NotImplementedError, "Linux Python 3.12"):
                async_process.run_process([sys.executable, "-c", "pass"], timeout=1)
        popen.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "waitid capability test is POSIX-specific")
    def test_missing_nonreaping_wait_capability_fails_before_spawning(self):
        with patch.object(async_process.os, "waitid", None), \
                patch.object(async_process.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(NotImplementedError, r"waitid\(WNOWAIT\)"):
                async_process.run_process([sys.executable, "-c", "pass"], timeout=1)
        popen.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "process-group cleanup is POSIX-specific")
    def test_missing_process_group_falls_back_only_to_observed_live_leader(self):
        class FakeProcess:
            pid = 12345

            def __init__(self):
                self.killed = False

            def kill(self):
                self.killed = True

        process = FakeProcess()
        with (
            patch.object(async_process.os, "waitid", return_value=None),
            patch.object(async_process.os, "killpg", side_effect=ProcessLookupError),
        ):
            self.assertIsNone(async_process._kill_owned_process(process))
        self.assertTrue(process.killed)


@RELEASE_PROCESS_RUNNER
class AsyncRunnerShutdownTests(unittest.TestCase):
    def test_asyncio_run_shutdown_waits_for_executor_before_caller_finalizes(self):
        worker_started = threading.Event()
        worker_finished = threading.Event()
        outcomes = []

        def blocked_worker(*_args, cancel_event, **_kwargs):
            worker_started.set()
            if not cancel_event.wait(timeout=3):
                raise AssertionError("caller shutdown did not signal worker cancellation")
            worker_finished.set()
            return async_process.ProcessResult((sys.executable, "-c", "pass"), 0, b"", b"")

        def record_outcome(task):
            outcomes.append((worker_finished.is_set(), task.cancelled()))

        async def start_worker_task():
            task = asyncio.create_task(async_process.run_process_async([sys.executable, "-c", "pass"]))
            task.add_done_callback(record_outcome)
            if not await asyncio.to_thread(worker_started.wait, 3):
                self.fail("executor worker did not start")

        with patch.object(async_process, "_run_owned_process", side_effect=blocked_worker):
            asyncio.run(start_worker_task())

        self.assertEqual(outcomes, [(True, True)], "caller finalized before worker cleanup")

    def test_run_process_async_preserves_contextvars(self):
        request_id = contextvars.ContextVar("request_id", default=None)
        request_id.set("release-test")
        observed = []

        def read_context(*_args, **_kwargs):
            observed.append(request_id.get())
            return async_process.ProcessResult((sys.executable, "-c", "pass"), 0, b"", b"")

        async def run():
            return await async_process.run_process_async([sys.executable, "-c", "pass"])

        with patch.object(async_process, "_run_owned_process", side_effect=read_context):
            result = asyncio.run(run())

        self.assertEqual(result.returncode, 0)
        self.assertEqual(observed, ["release-test"])


if __name__ == "__main__":
    unittest.main()
