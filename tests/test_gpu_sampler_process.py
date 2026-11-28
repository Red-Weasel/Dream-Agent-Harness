"""Real child-process failure containment; fake roots only, no GPU/engine access."""

import json
import os
import subprocess
import sys
import time
from dataclasses import asdict

import pytest

from dream.telemetry.gpu import GpuSampler, GpuSnapshot, _decode_snapshot


def wait_for(predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate(), "telemetry condition did not arrive"


@pytest.fixture
def sampler(tmp_path):
    drm, proc = tmp_path / "drm", tmp_path / "proc"
    dev = drm / "card0" / "device"
    dev.mkdir(parents=True)
    proc.mkdir()
    (dev / "vendor").write_text("0x8086\n")
    (dev / "uevent").write_text("PCI_SLOT_NAME=0000:04:00.0\n")
    result = GpuSampler(0.02, drm_root=drm, proc_root=proc, xpu_smi=None)
    yield result
    result.stop()
    assert result._process is None
    assert result._thread is None


def inject(monkeypatch, sampler, code):
    command = [sys.executable, "-I", "-S", "-c",
               "import resource; resource.setrlimit(resource.RLIMIT_CORE, (0, 0)); " + code]
    launches = []
    def worker():
        launches.append(command)
        return command
    monkeypatch.setattr(sampler, "_worker_command", worker)
    return launches


@pytest.mark.parametrize("code,reason", [
    ("import os,signal; os.kill(os.getpid(), signal.SIGSEGV)", "signal 11"),
    ("import os; os._exit(23)", "exit 23"),
    ("pass", "exit 0"),
])
def test_child_crash_cannot_kill_parent_or_restart_itself(sampler, monkeypatch, code, reason):
    parent_pid = os.getpid()
    launches = inject(monkeypatch, sampler, code)
    sampler.start()
    thread = sampler._thread
    wait_for(lambda: not thread.is_alive())
    assert os.getpid() == parent_pid
    assert not sampler.snapshot().ok
    assert reason in sampler.snapshot().reason
    assert sampler._process is None  # reaped, not left as zombie
    sampler.start()  # no hidden restart after failure; explicit stop/start is required
    assert len(launches) == 1


@pytest.mark.parametrize("code", [
    "print('not JSON', flush=True)",
    "print('{\"ok\":true}', flush=True)",
    "import sys; sys.stdout.write('x' * (1024*1024+1)); sys.stdout.flush()",
])
def test_malformed_or_oversized_child_output_disables_sampling(sampler, monkeypatch, code):
    inject(monkeypatch, sampler, code)
    sampler.start()
    wait_for(lambda: not sampler._thread.is_alive())
    assert not sampler.snapshot().ok
    assert "unavailable" in sampler.snapshot().reason
    assert sampler._process is None


def test_stalled_child_times_out_and_is_reaped(sampler, monkeypatch):
    inject(monkeypatch, sampler, "import time; time.sleep(60)")
    sampler._SAMPLE_TIMEOUT = 0.15
    sampler.start()
    wait_for(lambda: not sampler._thread.is_alive())
    assert "timed out" in sampler.snapshot().reason
    assert sampler._process is None


def test_stderr_flood_does_not_block_stop(sampler, monkeypatch):
    inject(monkeypatch, sampler, "import os,time; os.write(2, b'x'*2000000); time.sleep(60)")
    sampler.start()
    wait_for(lambda: sampler._process is not None)
    proc = sampler._process
    thread = sampler._thread
    started = time.monotonic()
    sampler.stop()
    assert time.monotonic() - started < 2
    assert not thread.is_alive()
    assert proc.returncode is not None


def test_normal_worker_uses_clean_interpreter_and_survives_repeated_start_stop(sampler, monkeypatch, tmp_path):
    # If startup imported sitecustomize (or inherited Python paths), this would
    # create a marker. -I -S must ignore it without touching the host sys/proc.
    marker = tmp_path / "site-hook-ran"
    (tmp_path / "sitecustomize.py").write_text(f"open({str(marker)!r}, 'w').close()")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    command = sampler._worker_command()
    assert command[1:3] == ["-I", "-S"]
    for _ in range(3):
        sampler.start()
        wait_for(lambda: sampler.snapshot().ok)
        proc = sampler._process
        thread = sampler._thread
        assert proc.pid != os.getpid()
        assert sampler.snapshot().devices[0].bdf == "0000:04:00.0"
        sampler.start()
        assert sampler._thread is thread
        sampler.stop()
        assert not thread.is_alive()
        assert proc.returncode is not None
        assert sampler._process is None
        sampler.stop()
    assert not marker.exists()


def test_default_constructor_defers_all_discovery(sampler):
    # Test the production defaults in a clean child, with discovery replaced by
    # a hard failure BEFORE construction. No hardware path can be scanned, and
    # the test suite's parent constructor guard stays intact.
    source = sampler._worker_command()[3]
    code = f"""
import runpy
module = runpy.run_path({source!r})
cls = module['GpuSampler']
def forbidden(self):
    raise AssertionError('production constructor scanned hardware')
cls._discover = forbidden
result = cls()
assert result.snapshot().reason == 'not started'
assert not result._discovered
"""
    result = subprocess.run([sys.executable, "-I", "-S", "-c", code],
                            capture_output=True, timeout=3)
    assert result.returncode == 0, result.stderr.decode()


@pytest.mark.parametrize("field,value", [("ok", 1), ("ts", float("nan")), ("devices", {}), ("reason", 2)])
def test_invalid_snapshot_types_are_rejected(field, value):
    payload = asdict(GpuSnapshot(ok=True))
    payload[field] = value
    with pytest.raises(ValueError):
        _decode_snapshot(json.dumps(payload).encode())


def test_cleanup_timeout_keeps_ownership_and_blocks_replacement(sampler, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    signals = []
    def timeout(**kwargs):
        raise subprocess.TimeoutExpired("owned fixture", kwargs["timeout"])
    proc = SimpleNamespace(pid=987654, returncode=None, stdout=BytesIO(), wait=timeout)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    sampler._process = proc
    try:
        sampler._cleanup_worker(proc)
        assert sampler._process is proc
        assert "cleanup pending" in sampler.snapshot().reason
        sampler.start()
        assert sampler._thread is None
        assert len(signals) == 1

        def reaped(**kwargs):
            proc.returncode = -9
            return -9
        proc.wait = reaped
        sampler.stop()
        assert sampler._process is None
        assert proc.stdout.closed
        assert len(signals) == 2
    finally:
        # Never let fixture teardown signal a synthetic PID after monkeypatch
        # restores killpg, including when any assertion above fails.
        sampler._process = None


@pytest.mark.parametrize("end", ["eof", "stop"])
def test_worker_cleanup_terminates_its_owned_helper(sampler, monkeypatch, tmp_path, end):
    import signal
    from pathlib import Path

    marker = tmp_path / "helper-pid"
    code = (
        "import subprocess,sys,os,time; "
        "helper=subprocess.Popen([sys.executable,'-I','-S','-c','import time; time.sleep(60)'], "
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
        f"open({str(marker)!r},'w').write(str(helper.pid)); "
        + ("os.close(1); " if end == "eof" else "")
        + "time.sleep(60)"
    )
    inject(monkeypatch, sampler, code)
    sampler.start()
    wait_for(lambda: marker.exists() and marker.read_text())
    helper_pid = int(marker.read_text())
    def helper_running():
        try:
            # Only this test's child PID is observed; a zombie is terminated,
            # though its new system parent may not have reaped it yet.
            return Path(f"/proc/{helper_pid}/stat").read_text().split(") ", 1)[1][0] != "Z"
        except FileNotFoundError:
            return False
    try:
        if end == "stop":
            sampler.stop()
        else:
            wait_for(lambda: not sampler._thread.is_alive())
        wait_for(lambda: not helper_running(), timeout=1)
        assert sampler._process is None
    finally:
        # A failed regression must not leave its own helper behind.
        if helper_running():
            os.kill(helper_pid, signal.SIGKILL)
