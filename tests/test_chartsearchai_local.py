from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_make_exposes_one_canonical_local_entrypoint():
    makefile = _read("Makefile")

    assert "chartsearchai-local:" in makefile
    assert "./scripts/chartsearchai-local.sh" in makefile
    assert "if m.get('visibility') == 'product'" in makefile


def test_local_default_configures_only_the_hub_product_service():
    example = _read(".env.chartsearch.example")

    assert "CHARTSEARCH_HUB_ENDPOINT_URL=http://med-agent-hub:8080/v1/chat/completions" in example
    assert "CHARTSEARCH_HUB_PROFILE_ID" not in example
    assert "CHARTSEARCH_REMOTE_ENDPOINTS" not in example
    assert "LM Studio" not in example
    assert "lmstudio" not in example.lower()
    assert "CHARTSEARCH_LOCAL_WARM=off" in example


def test_local_default_declares_two_router_slots_and_live_residency_proof():
    example = _read(".env.chartsearch.example")
    local = _read("scripts/chartsearchai-local.sh")
    makefile = _read("Makefile")

    assert "LLAMA_ROUTER_MODELS_MAX=2" in example
    assert 'LLAMA_ROUTER_MODELS_MAX="${LLAMA_ROUTER_MODELS_MAX:-2}"' in local
    assert "llama-router-small-model-proof:" in makefile
    assert "verify-small-model-residency.py" in makefile


@pytest.mark.parametrize("router_port", ["8077", "18077"])
def test_router_launcher_forwards_configured_small_model_limit(tmp_path, router_port):
    example = _read(".env.chartsearch.example")
    configured = next(
        line.split("=", 1)[1]
        for line in example.splitlines()
        if line.startswith("LLAMA_ROUTER_MODELS_MAX=")
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    capture = tmp_path / "llama-server-args.txt"
    llama_server = fake_bin / "llama-server"
    llama_server.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" > "$LLAMA_ARGS_CAPTURE"\n',
        encoding="utf-8",
    )
    llama_server.chmod(0o755)
    model_dir = tmp_path / "models"
    model_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    runtime_dir = tmp_path / "runtime"
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
            "LLAMA_ARGS_CAPTURE": str(capture),
            "LLAMA_MODEL_DIR": str(model_dir),
            "LLAMA_ROUTER_MODELS_MAX": configured,
            "LLAMA_ROUTER_PORT": router_port,
            "LLAMA_ROUTER_RUNTIME_DIR": str(runtime_dir),
        }
    )

    subprocess.run(
        ["bash", str(ROOT / "scripts/llama-router-up.sh")],
        cwd=ROOT,
        env=env,
        check=True,
    )

    args = capture.read_text(encoding="utf-8").splitlines()
    assert configured == "2"
    assert args[args.index("--models-max") + 1] == configured
    assert args[args.index("--port") + 1] == router_port
    assert args[args.index("--models-preset") + 1] == str(
        ROOT / "scripts/llama-router.ini"
    )


def test_router_launcher_does_not_mutate_the_real_runtime_symlink(tmp_path):
    """A prior version of this script hardcoded its runtime symlink to
    `${ROOT}/artifacts/llama-router/models` with no override, so any test that ran the
    real script against the real ROOT (as the test above does, to observe the argv it
    forwards) repointed the LIVE repo's runtime symlink at the test's disposable
    tmp_path. Once pytest cleaned that tmp_path up, every subsequent JIT model load
    through the real router failed with "failed to load" for any model not already
    resident in a running llama-server. LLAMA_ROUTER_RUNTIME_DIR must isolate the
    runtime symlink from the real repo without needing a full ROOT copy."""
    real_runtime_models = ROOT / "artifacts/llama-router/models"

    def runtime_state() -> tuple[str, str | None]:
        if real_runtime_models.is_symlink():
            return ("symlink", os.readlink(real_runtime_models))
        if real_runtime_models.exists():
            return ("path", str(real_runtime_models.stat().st_mode))
        return ("missing", None)

    before = runtime_state()

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    llama_server = fake_bin / "llama-server"
    llama_server.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    llama_server.chmod(0o755)
    model_dir = tmp_path / "models"
    model_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    runtime_dir = tmp_path / "runtime"
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
            "LLAMA_MODEL_DIR": str(model_dir),
            "LLAMA_ROUTER_RUNTIME_DIR": str(runtime_dir),
        }
    )

    subprocess.run(
        ["bash", str(ROOT / "scripts/llama-router-up.sh")],
        cwd=ROOT,
        env=env,
        check=True,
    )

    assert runtime_state() == before, (
        "scripts/llama-router-up.sh mutated the real runtime symlink instead of "
        "honoring LLAMA_ROUTER_RUNTIME_DIR"
    )
    assert (runtime_dir / "models").resolve() == model_dir.resolve()


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _run_macos_router_daemon(
    base: Path,
    *,
    router_port: str,
    launchctl_print_fails: bool = False,
    launchd_label: str | None = None,
) -> tuple[Path, list[str], dict[str, str]]:
    fake_bin = base / "bin"
    fake_bin.mkdir(parents=True)
    ready = base / "router-ready"
    active = base / "launchd-active"
    launchctl_args = base / "launchctl-args.txt"
    for name, body in {
        "llama-server": "#!/bin/sh\nexit 0\n",
        "uname": "#!/bin/sh\nprintf 'Darwin\\n'\n",
        "curl": (
            "#!/bin/sh\n"
            'case "$*" in *"http://127.0.0.1:${EXPECTED_PORT}/v1/models"*) ;; '
            "*) exit 2;; esac\n"
            '[ -f "$ROUTER_READY" ]\n'
        ),
        "launchctl": (
            "#!/bin/sh\n"
            'if [ "$1" = submit ]; then\n'
            '  printf "%s\\n" "$@" > "$LAUNCHCTL_ARGS"\n'
            '  touch "$ROUTER_READY" "$LAUNCHD_ACTIVE"\n'
            'elif [ "$1" = print ]; then\n'
            '  [ -f "$LAUNCHD_ACTIVE" ] || exit 1\n'
            '  [ "$LAUNCHCTL_PRINT_FAIL" = 1 ] && exit 1\n'
            "  printf 'pid = 123\\n'\n"
            'elif [ "$1" = remove ]; then\n'
            '  rm -f "$ROUTER_READY" "$LAUNCHD_ACTIVE"\n'
            "fi\n"
        ),
    }.items():
        _write_executable(fake_bin / name, body)

    model_dir = base / "models"
    model_dir.mkdir()
    home = base / "home"
    home.mkdir()
    runtime_dir = base / "runtime"
    env = os.environ.copy()
    env.update(
        {
            "EXPECTED_PORT": router_port,
            "HOME": str(home),
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
            "LAUNCHCTL_ARGS": str(launchctl_args),
            "LAUNCHCTL_PRINT_FAIL": "1" if launchctl_print_fails else "0",
            "LAUNCHD_ACTIVE": str(active),
            "LLAMA_MODEL_DIR": str(model_dir),
            "LLAMA_ROUTER_MODELS_MAX": "2",
            "LLAMA_ROUTER_PORT": router_port,
            "LLAMA_ROUTER_RUNTIME_DIR": str(runtime_dir),
            "ROUTER_READY": str(ready),
        }
    )
    if launchd_label is not None:
        env["LLAMA_ROUTER_LAUNCHD_LABEL"] = launchd_label

    subprocess.run(
        ["bash", str(ROOT / "scripts/llama-router-up.sh"), "--daemon"],
        cwd=ROOT,
        env=env,
        check=True,
    )
    return runtime_dir, launchctl_args.read_text(encoding="utf-8").splitlines(), env


@pytest.mark.parametrize("router_port", ["8077", "18077"])
@pytest.mark.parametrize("launchctl_print_fails", [False, True])
def test_local_router_daemon_uses_scoped_launchd_job_on_macos(
    tmp_path, router_port, launchctl_print_fails
):
    runtime_dir, args, _env = _run_macos_router_daemon(
        tmp_path,
        router_port=router_port,
        launchctl_print_fails=launchctl_print_fails,
    )

    label = args[2]
    assert args[:2] == ["submit", "-l"]
    assert label.startswith(f"org.openclinai.llama-router.{router_port}.")
    assert ["-o", str(runtime_dir / "router.stdout.log")] == args[3:5]
    assert ["-e", str(runtime_dir / "router.log")] == args[5:7]
    assert f"LLAMA_ROUTER_RUNTIME_DIR={runtime_dir}" in args
    assert "LLAMA_ROUTER_MODELS_MAX=2" in args
    assert f"LLAMA_ROUTER_PORT={router_port}" in args
    assert str(ROOT / "scripts/llama-router-up.sh") in args
    assert (runtime_dir / "router.port").read_text(encoding="utf-8") == (
        f"{router_port}\n"
    )
    assert (runtime_dir / "router.label").read_text(encoding="utf-8") == (
        f"{label}\n"
    )
    if launchctl_print_fails:
        assert not (runtime_dir / "router.pid").exists()
    else:
        assert (runtime_dir / "router.pid").read_text(encoding="utf-8") == "123\n"


def test_local_router_daemon_scopes_launchd_labels_per_runtime(tmp_path):
    first_runtime, _first_args, _first_env = _run_macos_router_daemon(
        tmp_path / "first", router_port="8077"
    )
    second_runtime, _second_args, _second_env = _run_macos_router_daemon(
        tmp_path / "second", router_port="8077"
    )

    first_label = (first_runtime / "router.label").read_text(encoding="utf-8")
    second_label = (second_runtime / "router.label").read_text(encoding="utf-8")
    assert first_label != second_label


def test_local_router_daemon_accepts_explicit_launchd_label(tmp_path):
    configured = "org.openclinai.llama-router.explicit-test"
    runtime_dir, args, _env = _run_macos_router_daemon(
        tmp_path,
        router_port="18077",
        launchd_label=configured,
    )

    assert args[2] == configured
    assert (runtime_dir / "router.label").read_text(encoding="utf-8") == (
        f"{configured}\n"
    )


@pytest.mark.parametrize("router_port", ["8077", "18077"])
def test_local_router_daemon_propagates_port_and_stops_on_linux(tmp_path, router_port):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    ready = tmp_path / "router-ready"
    capture = tmp_path / "llama-server-args.txt"
    for name, body in {
        "uname": "#!/bin/sh\nprintf 'Linux\\n'\n",
        "curl": (
            "#!/bin/sh\n"
            'case "$*" in *"http://127.0.0.1:${EXPECTED_PORT}/v1/models"*) ;; '
            "*) exit 2;; esac\n"
            '[ -f "$ROUTER_READY" ]\n'
        ),
        "llama-server": (
            "#!/bin/sh\n"
            'printf "%s\\n" "$@" > "$LLAMA_ARGS_CAPTURE"\n'
            'touch "$ROUTER_READY"\n'
            "trap 'exit 0' TERM INT\n"
            "while :; do sleep 1; done\n"
        ),
        "ps": (
            "#!/bin/sh\n"
            'printf "llama-server --models-preset %s/scripts/llama-router.ini '
            '--models-max 4 --port %s --host 0.0.0.0\\n" '
            '"$PROJECT_ROOT" "$EXPECTED_PORT"\n'
        ),
    }.items():
        _write_executable(fake_bin / name, body)

    model_dir = tmp_path / "models"
    model_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    runtime_dir = tmp_path / "runtime"
    env = os.environ.copy()
    env.update(
        {
            "EXPECTED_PORT": router_port,
            "HOME": str(home),
            "LLAMA_ARGS_CAPTURE": str(capture),
            "LLAMA_MODEL_DIR": str(model_dir),
            "LLAMA_ROUTER_PORT": router_port,
            "LLAMA_ROUTER_RUNTIME_DIR": str(runtime_dir),
            "LLAMA_ROUTER_SHUTDOWN_TIMEOUT_SECONDS": "3",
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
            "PROJECT_ROOT": str(ROOT),
            "ROUTER_READY": str(ready),
        }
    )
    pid = None
    try:
        subprocess.run(
            ["bash", str(ROOT / "scripts/llama-router-up.sh"), "--daemon"],
            cwd=ROOT,
            env=env,
            check=True,
        )
        pid = int((runtime_dir / "router.pid").read_text(encoding="utf-8"))
        args = capture.read_text(encoding="utf-8").splitlines()
        assert args[args.index("--port") + 1] == router_port
        assert (runtime_dir / "router.port").read_text(encoding="utf-8") == (
            f"{router_port}\n"
        )
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/llama-router-down.sh")],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert f"stopped on :{router_port}" in result.stdout
        assert not (runtime_dir / "router.pid").exists()
        assert not (runtime_dir / "router.port").exists()
    finally:
        if pid is not None:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass


def test_local_router_daemon_uses_wall_clock_timeout_and_reports_both_logs(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    active = tmp_path / "launchd-active"
    for name, body in {
        "llama-server": "#!/bin/sh\nexit 0\n",
        "uname": "#!/bin/sh\nprintf 'Darwin\\n'\n",
        "curl": (
            "#!/bin/sh\n"
            '[ -f "$LAUNCHD_ACTIVE" ] || exit 1\n'
            "limit=3\n"
            'while [ "$#" -gt 0 ]; do\n'
            '  if [ "$1" = --max-time ]; then shift; limit="$1"; fi\n'
            "  shift\n"
            "done\n"
            'sleep "$limit"\n'
            "exit 1\n"
        ),
        "launchctl": (
            "#!/bin/sh\n"
            'if [ "$1" = submit ]; then\n'
            '  touch "$LAUNCHD_ACTIVE"\n'
            '  printf "stdout diagnostic\\n" > "$LLAMA_ROUTER_RUNTIME_DIR/router.stdout.log"\n'
            '  printf "stderr diagnostic\\n" > "$LLAMA_ROUTER_RUNTIME_DIR/router.log"\n'
            'elif [ "$1" = print ]; then\n'
            '  [ -f "$LAUNCHD_ACTIVE" ] || exit 1\n'
            "  printf 'pid = 999999\\n'\n"
            'elif [ "$1" = remove ]; then\n'
            '  rm -f "$LAUNCHD_ACTIVE"\n'
            "fi\n"
        ),
    }.items():
        _write_executable(fake_bin / name, body)

    model_dir = tmp_path / "models"
    model_dir.mkdir()
    runtime_dir = tmp_path / "runtime"
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(tmp_path / "home"),
            "LAUNCHD_ACTIVE": str(active),
            "LLAMA_MODEL_DIR": str(model_dir),
            "LLAMA_ROUTER_READY_TIMEOUT_SECONDS": "1",
            "LLAMA_ROUTER_RUNTIME_DIR": str(runtime_dir),
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
        }
    )

    started = time.monotonic()
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/llama-router-up.sh"), "--daemon"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    elapsed = time.monotonic() - started

    assert result.returncode == 1
    assert elapsed < 2.5
    assert "was not ready within 1s on :8077" in result.stderr
    assert "stdout diagnostic" in result.stderr
    assert "stderr diagnostic" in result.stderr
    assert not (runtime_dir / "router.label").exists(), result.stderr
    assert not (runtime_dir / "router.port").exists(), result.stderr


@pytest.mark.parametrize("timeout", ["0", "not-a-number"])
def test_local_router_daemon_rejects_invalid_readiness_timeout(tmp_path, timeout):
    model_dir = tmp_path / "models"
    model_dir.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(tmp_path / "home"),
            "LLAMA_MODEL_DIR": str(model_dir),
            "LLAMA_ROUTER_READY_TIMEOUT_SECONDS": timeout,
            "LLAMA_ROUTER_RUNTIME_DIR": str(tmp_path / "runtime"),
        }
    )

    result = subprocess.run(
        ["bash", str(ROOT / "scripts/llama-router-up.sh"), "--daemon"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "must be a positive integer" in result.stderr


def test_local_router_down_waits_for_launchd_and_supports_missing_pid(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    active = tmp_path / "launchd-active"
    removing = tmp_path / "launchd-removing"
    print_count = tmp_path / "print-count"
    removed_label = tmp_path / "removed-label"
    ready = tmp_path / "router-ready"
    active.touch()
    _write_executable(fake_bin / "uname", "#!/bin/sh\nprintf 'Darwin\\n'\n")
    _write_executable(fake_bin / "llama-server", "#!/bin/sh\nexit 0\n")
    _write_executable(
        fake_bin / "curl",
        "#!/bin/sh\n"
        '[ -f "$ROUTER_READY" ]\n',
    )
    _write_executable(
        fake_bin / "launchctl",
        "#!/bin/sh\n"
        'if [ "$1" = submit ]; then\n'
        '  rm -f "$LAUNCHD_REMOVING" "$LAUNCHD_PRINT_COUNT"\n'
        '  touch "$LAUNCHD_ACTIVE" "$ROUTER_READY"\n'
        'elif [ "$1" = print ]; then\n'
        '  [ -f "$LAUNCHD_ACTIVE" ] || exit 1\n'
        '  if [ -f "$LAUNCHD_REMOVING" ]; then\n'
        '    count="$(cat "$LAUNCHD_PRINT_COUNT" 2>/dev/null || printf 0)"\n'
        '    count=$((count + 1)); printf "%s\\n" "$count" > "$LAUNCHD_PRINT_COUNT"\n'
        '    if [ "$count" -ge 2 ]; then rm -f "$LAUNCHD_ACTIVE"; exit 1; fi\n'
        "  fi\n"
        "  printf 'pid = 123\\n'\n"
        'elif [ "$1" = remove ]; then\n'
        '  printf "%s\\n" "$2" > "$REMOVED_LABEL"\n'
        '  touch "$LAUNCHD_REMOVING"\n'
        '  rm -f "$ROUTER_READY"\n'
        "fi\n",
    )

    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    label = "org.openclinai.llama-router.18077.test"
    (runtime_dir / "router.label").write_text(f"{label}\n", encoding="utf-8")
    (runtime_dir / "router.port").write_text("18077\n", encoding="utf-8")
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(tmp_path / "home"),
            "LAUNCHD_ACTIVE": str(active),
            "LAUNCHD_PRINT_COUNT": str(print_count),
            "LAUNCHD_REMOVING": str(removing),
            "LLAMA_ROUTER_RUNTIME_DIR": str(runtime_dir),
            "LLAMA_ROUTER_SHUTDOWN_TIMEOUT_SECONDS": "3",
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
            "REMOVED_LABEL": str(removed_label),
            "ROUTER_READY": str(ready),
        }
    )

    started = time.monotonic()
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/llama-router-down.sh")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    elapsed = time.monotonic() - started

    assert elapsed >= 0.8
    assert removed_label.read_text(encoding="utf-8") == f"{label}\n"
    assert "stopped on :18077" in result.stdout
    assert not (runtime_dir / "router.label").exists()
    assert not (runtime_dir / "router.port").exists()
    assert not (runtime_dir / "router.pid").exists()

    model_dir = tmp_path / "models"
    model_dir.mkdir()
    env["LLAMA_MODEL_DIR"] = str(model_dir)
    subprocess.run(
        ["bash", str(ROOT / "scripts/llama-router-up.sh"), "--daemon"],
        cwd=ROOT,
        env=env,
        check=True,
    )
    assert (runtime_dir / "router.label").exists()
    assert (runtime_dir / "router.port").read_text(encoding="utf-8") == "8077\n"


def test_local_router_down_retains_ownership_when_launchctl_remove_fails(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _write_executable(fake_bin / "uname", "#!/bin/sh\nprintf 'Darwin\\n'\n")
    _write_executable(
        fake_bin / "launchctl",
        "#!/bin/sh\n"
        '[ "$1" = print ] && { printf "pid = 123\\n"; exit 0; }\n'
        '[ "$1" = remove ] && exit 1\n'
        "exit 1\n",
    )
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    (runtime_dir / "router.label").write_text("org.openclinai.test\n", encoding="utf-8")
    (runtime_dir / "router.port").write_text("8077\n", encoding="utf-8")
    env = os.environ.copy()
    env.update(
        {
            "LLAMA_ROUTER_RUNTIME_DIR": str(runtime_dir),
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
        }
    )

    result = subprocess.run(
        ["bash", str(ROOT / "scripts/llama-router-down.sh")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "ownership files were retained" in result.stderr
    assert "stopped" not in result.stdout
    assert (runtime_dir / "router.label").exists()
    assert (runtime_dir / "router.port").exists()


def test_local_router_down_never_calls_launchctl_without_recorded_label(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    launchctl_calls = tmp_path / "launchctl-calls"
    _write_executable(fake_bin / "uname", "#!/bin/sh\nprintf 'Darwin\\n'\n")
    _write_executable(
        fake_bin / "launchctl",
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$LAUNCHCTL_CALLS"\n',
    )
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    (runtime_dir / "router.port").write_text("8077\n", encoding="utf-8")
    env = os.environ.copy()
    env.update(
        {
            "LAUNCHCTL_CALLS": str(launchctl_calls),
            "LLAMA_ROUTER_RUNTIME_DIR": str(runtime_dir),
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
        }
    )

    result = subprocess.run(
        ["bash", str(ROOT / "scripts/llama-router-down.sh")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "ownership is incomplete" in result.stderr
    assert not launchctl_calls.exists()
    assert (runtime_dir / "router.port").exists()


def test_local_router_down_escalates_verified_non_macos_process(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    ready = tmp_path / "router-ready"
    for name, body in {
        "uname": "#!/bin/sh\nprintf 'Linux\\n'\n",
        "curl": "#!/bin/sh\n[ -f \"$ROUTER_READY\" ]\n",
        "llama-server": (
            "#!/bin/sh\n"
            'touch "$ROUTER_READY"\n'
            "trap '' TERM\n"
            "while :; do sleep 1; done\n"
        ),
        "ps": (
            "#!/bin/sh\n"
            'printf "llama-server --models-preset %s/scripts/llama-router.ini '
            '--models-max 4 --port 18077 --host 0.0.0.0\\n" "$PROJECT_ROOT"\n'
        ),
    }.items():
        _write_executable(fake_bin / name, body)
    model_dir = tmp_path / "models"
    model_dir.mkdir()
    runtime_dir = tmp_path / "runtime"
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(tmp_path / "home"),
            "LLAMA_MODEL_DIR": str(model_dir),
            "LLAMA_ROUTER_PORT": "18077",
            "LLAMA_ROUTER_RUNTIME_DIR": str(runtime_dir),
            "LLAMA_ROUTER_SHUTDOWN_TIMEOUT_SECONDS": "1",
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
            "PROJECT_ROOT": str(ROOT),
            "ROUTER_READY": str(ready),
        }
    )
    pid = None
    try:
        subprocess.run(
            ["bash", str(ROOT / "scripts/llama-router-up.sh"), "--daemon"],
            cwd=ROOT,
            env=env,
            check=True,
        )
        pid = int((runtime_dir / "router.pid").read_text(encoding="utf-8"))
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/llama-router-down.sh")],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )

        assert "sending SIGKILL" in result.stderr
        assert "stopped on :18077" in result.stdout
        assert not (runtime_dir / "router.pid").exists()
        assert not (runtime_dir / "router.port").exists()
    finally:
        if pid is not None:
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass


def test_chartsearch_and_local_stack_share_managed_router_lifecycle():
    chartsearch = _read("scripts/chartsearchai-local.sh")
    local_up = _read("scripts/local-stack-up.sh")
    local_down = _read("scripts/local-stack-down.sh")

    assert "./scripts/llama-router-up.sh --daemon" in chartsearch
    assert '"${ROOT}/scripts/llama-router-up.sh" --daemon' in local_up
    assert '"${ROOT}/scripts/llama-router-down.sh"' in local_down
    assert "stop_managed_router()" not in local_down
    daemon_call = chartsearch.split("./scripts/llama-router-up.sh --daemon", 1)[1]
    assert 'wait_http "llama.cpp router"' not in daemon_call.split("fi", 1)[0]


def test_chartsearch_managed_router_is_stopped_by_local_stack_down(tmp_path):
    project = tmp_path / "project"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    for name in (
        "llama-router-up.sh",
        "llama-router-down.sh",
        "local-stack-down.sh",
        "llama-router.ini",
    ):
        shutil.copy2(ROOT / "scripts" / name, scripts / name)
    _write_executable(scripts / "stack-down.sh", "#!/bin/sh\nexit 0\n")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    active = tmp_path / "launchd-active"
    ready = tmp_path / "router-ready"
    _write_executable(fake_bin / "uname", "#!/bin/sh\nprintf 'Darwin\\n'\n")
    _write_executable(fake_bin / "llama-server", "#!/bin/sh\nexit 0\n")
    _write_executable(fake_bin / "curl", '#!/bin/sh\n[ -f "$ROUTER_READY" ]\n')
    _write_executable(
        fake_bin / "launchctl",
        "#!/bin/sh\n"
        'if [ "$1" = submit ]; then\n'
        '  touch "$LAUNCHD_ACTIVE" "$ROUTER_READY"\n'
        'elif [ "$1" = print ]; then\n'
        '  [ -f "$LAUNCHD_ACTIVE" ] || exit 1\n'
        "  printf 'pid = 999999\\n'\n"
        'elif [ "$1" = remove ]; then\n'
        '  rm -f "$LAUNCHD_ACTIVE" "$ROUTER_READY"\n'
        "fi\n",
    )

    model_dir = tmp_path / "models"
    model_dir.mkdir()
    runtime_dir = tmp_path / "runtime"
    (project / ".env.chartsearch").write_text(
        f"LLAMA_ROUTER_PORT=18077\nLLAMA_ROUTER_RUNTIME_DIR={runtime_dir}\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(tmp_path / "home"),
            "LAUNCHD_ACTIVE": str(active),
            "LLAMA_MODEL_DIR": str(model_dir),
            "LLAMA_ROUTER_PORT": "18077",
            "LLAMA_ROUTER_RUNTIME_DIR": str(runtime_dir),
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
            "ROUTER_READY": str(ready),
        }
    )

    subprocess.run(
        ["bash", str(scripts / "llama-router-up.sh"), "--daemon"],
        cwd=project,
        env=env,
        check=True,
    )
    assert active.exists()
    result = subprocess.run(
        ["bash", str(scripts / "local-stack-down.sh")],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    assert "Stopping llama-router" in result.stdout
    assert "stopped on :18077" in result.stdout
    assert not active.exists()
    assert not (runtime_dir / "router.label").exists()
    assert not (runtime_dir / "router.port").exists()
    assert not (runtime_dir / "router.pid").exists()


def test_readme_documents_managed_router_ownership_and_operations():
    readme = _read("README.md")

    assert "make llama-router-down" in readme
    assert "router.port" in readme
    assert "router.label" in readme
    assert "router.pid" in readme
    assert "LLAMA_ROUTER_RUNTIME_DIR" in readme
    assert "LLAMA_ROUTER_LAUNCHD_LABEL" in readme
    assert "LLAMA_ROUTER_READY_TIMEOUT_SECONDS" in readme
    assert "LLAMA_ROUTER_SHUTDOWN_TIMEOUT_SECONDS" in readme
    assert "router.stdout.log" in readme


def test_local_router_down_does_not_kill_unrelated_non_macos_pid(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    uname = fake_bin / "uname"
    uname.write_text("#!/bin/sh\nprintf 'Linux\\n'\n", encoding="utf-8")
    uname.chmod(0o755)

    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    unrelated = subprocess.Popen(["sleep", "30"])
    try:
        (runtime_dir / "router.pid").write_text(
            f"{unrelated.pid}\n", encoding="utf-8"
        )
        (runtime_dir / "router.port").write_text("8077\n", encoding="utf-8")
        env = os.environ.copy()
        env.update(
            {
                "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
                "LLAMA_ROUTER_RUNTIME_DIR": str(runtime_dir),
            }
        )

        result = subprocess.run(
            ["bash", str(ROOT / "scripts/llama-router-down.sh")],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 1
        assert unrelated.poll() is None
        assert f"refusing to stop unverified PID {unrelated.pid}" in result.stderr
        assert (runtime_dir / "router.pid").exists()
        assert (runtime_dir / "router.port").exists()
        assert "stopped" not in result.stdout
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=5)


def test_chartsearch_configure_writes_only_current_hub_properties():
    configure = _read("scripts/chartsearch-configure.sh")

    assert 'set_openmrs_property "chartsearchai.hub.endpointUrl"' in configure
    assert "chartsearchai.hub.profileId" not in configure
    assert "querystore.embedding" not in configure
    assert "chartsearchai.llm.remote.endpointUrl" not in configure
    assert "chartsearchai.llm.remote.modelName" not in configure
    assert "chartsearchai.llm.remote.endpoints" not in configure


def test_querystore_configuration_is_an_explicit_optional_step():
    configure = _read("scripts/querystore-configure.sh")
    local = _read("scripts/chartsearchai-local.sh")

    assert 'set_openmrs_property "querystore.embedding.modelFilePath"' in configure
    assert 'set_openmrs_property "querystore.embedding.vocabFilePath"' in configure
    assert local.index("querystore-configure.sh") < local.index("chartsearch-configure.sh")


def test_router_preset_has_no_developer_specific_or_lm_studio_paths():
    preset = _read("scripts/llama-router.ini")

    assert "/Users/" not in preset
    assert ".lmstudio" not in preset.lower()
    assert "artifacts/llama-router/models/gemma-e4b.gguf" in preset


def test_esm_build_uses_declared_yarn_and_immutable_lockfile():
    script = _read("scripts/chartsearch-esm-build.sh")

    assert 'json.load(open(sys.argv[1]))["packageManager"]' in script
    assert "install --immutable" in script


def test_local_hub_is_loopback_addressable_and_has_no_privileged_defaults():
    compose = _read("compose/openmrs-2.8-refapp.yml")

    assert '"127.0.0.1:${MED_AGENT_HUB_PORT:-18081}:8080"' in compose
    assert "QUERYSTORE_USERNAME: ${QUERYSTORE_USERNAME:-}" in compose
    assert "QUERYSTORE_PASSWORD: ${QUERYSTORE_PASSWORD:-}" in compose
    assert "QUERYSTORE_USERNAME:-admin" not in compose
    assert "QUERYSTORE_PASSWORD:-Admin123" not in compose
    assert "HUB_TIMEZONE: ${HUB_TIMEZONE:-UTC}" in compose
    assert 'user: "${MED_AGENT_HUB_UID:-65532}:${MED_AGENT_HUB_GID:-65532}"' in compose
    hub_service = compose.split("  med-agent-hub:", 1)[1].split("\n  db:", 1)[0]
    assert 'test: ["CMD", "curl"' not in hub_service


def test_local_hub_image_is_labeled_with_the_exact_source_revision():
    dockerfile = _read("targets/med-agent-hub/Dockerfile")
    compose = _read("compose/openmrs-2.8-refapp.yml")
    local = _read("scripts/chartsearchai-local.sh")
    makefile = _read("Makefile")

    assert "ARG HUB_BUILD_REVISION" in dockerfile
    assert "org.opencontainers.image.revision" in dockerfile
    assert "HUB_BUILD_REVISION: ${HUB_BUILD_REVISION" in compose
    assert 'HUB_BUILD_REVISION="$(git -C targets/med-agent-hub rev-parse HEAD)"' in local
    assert "export HUB_BUILD_REVISION" in local
    assert "HUB_BUILD_REVISION=$$(git -C targets/med-agent-hub rev-parse HEAD)" in makefile


def test_stack_status_supplies_the_exact_hub_revision_to_compose():
    status = _read("scripts/stack-status.sh")

    assert 'HUB_BUILD_REVISION="${HUB_BUILD_REVISION:-$(git -C targets/med-agent-hub rev-parse HEAD)}"' in status
    assert "export HUB_BUILD_REVISION" in status


def test_focused_hub_start_reuses_saved_least_privileged_source_credentials():
    makefile = _read("Makefile")
    target = makefile.split("med-agent-hub-up:", 1)[1].split("med-agent-hub-logs:", 1)[0]

    assert "artifacts/chartsearchai-local/querystore-service.env" in target
    assert "docker compose -f compose/openmrs-2.8-refapp.yml up -d --build med-agent-hub" in target
    assert "State.Health.Status" in target
    assert "med-agent-hub did not become healthy within 60s" in target
    assert "override_source_set=$${QUERYSTORE_BASE_URL+x}" in target
    assert 'QUERYSTORE_BASE_URL="$$override_source"' in target
    assert 'HUB_ANCHOR="$$override_anchor"' in target
    assert "MED_AGENT_HUB_UID=$$(id -u) MED_AGENT_HUB_GID=$$(id -g)" in target
    assert "Path('/app/trace/.write-probe')" in target
    assert 'if [ "$$(id -u)" = "0" ]' in target


def test_shared_stack_start_maps_hub_trace_writes_to_the_host_user():
    script = _read("scripts/stack-up.sh")

    assert 'export MED_AGENT_HUB_UID="${MED_AGENT_HUB_UID:-$(id -u)}"' in script
    assert 'export MED_AGENT_HUB_GID="${MED_AGENT_HUB_GID:-$(id -g)}"' in script
    assert 'if [[ "$(id -u)" == "0" ]]' in script


def test_validation_run_reuses_the_credential_aware_hub_target():
    makefile = _read("Makefile")
    target = makefile.split("validate-run:", 1)[1].split("validate-judge-prep:", 1)[0]

    assert "HUB_ANCHOR=$(REFERENCE_DATE) $(MAKE) med-agent-hub-up" in target
    assert "$(if $(RESUME),--resume $(RESUME),)" in target
    assert "docker compose" not in target


def test_preflight_probes_the_context_source_from_inside_the_hub():
    preflight = _read("scripts/validate-preflight.sh")

    assert 'artifacts/chartsearchai-local/querystore-service.env' in preflight
    assert "make chartsearchai-local" in preflight
    assert 'HUB_BUILD_REVISION="$(git -C targets/med-agent-hub rev-parse HEAD)"' in preflight
    assert "export HUB_BUILD_REVISION" in preflight
    assert 'docker exec -i -e SOURCE_PROBE_PATIENT="${SOURCE_PROBE_PATIENT}" harness-med-agent-hub' in preflight
    assert 'required = ("QUERYSTORE_BASE_URL", "QUERYSTORE_USERNAME", "QUERYSTORE_PASSWORD")' in preflight
    assert "urllib.request.urlopen(request, timeout=30)" in preflight
    assert 'assert isinstance(payload.get("results"), list)' in preflight
    assert 'chk "hub context source" "authenticated patient record" ok' in preflight
    assert "python3 scripts/check-querystore-drift.py" in preflight
    assert "python3 scripts/verify-validation-corpus.py" in preflight


def test_seed_rejects_unverified_dump_before_database_mutation():
    seed = _read("scripts/seed-local.sh")

    verify = seed.index('scripts/verify-portable-dump.py')
    stop_backend = seed.index('docker stop "$BACKEND"')
    drop_database = seed.index("DROP DATABASE IF EXISTS")
    assert verify < stop_backend < drop_database
    assert "--require-portable" in seed
    assert "reconciling consumer-module Liquibase state" not in seed
    assert "DELETE FROM liquibasechangelog" not in seed
    assert "artifacts/chartsearchai-local/corpus-provenance.json" in seed


def test_querystore_recreate_is_explicit_and_read_store_scoped():
    makefile = _read("Makefile")
    script = _read("scripts/querystore-recreate-index.sh")

    target = makefile.split("querystore-recreate-index:", 1)[1].split(
        "chartsearch-configure:", 1
    )[0]
    assert "querystore-build" in target
    assert "ALLOW_QUERYSTORE_INDEX_RESET" in target
    assert '[[ "${ALLOW_QUERYSTORE_INDEX_RESET:-}" != "1" ]]' in script
    assert "_cat/indices/querystore_*" in script
    assert "DELETE FROM querystore_bootstrap_progress" in script
    assert "DELETE FROM patient" not in script
    assert "DELETE FROM obs" not in script
    assert "scripts/check-querystore-drift.py" in script
    assert 'payload.get("complete") is True' in script
    assert '[[ "${generation_state}" == "complete" ]]' in script
    assert 'docker start "${PROXY}"' in script
    assert '"http://localhost:${PORT}/__proxy_health"' in script
    assert 'status endpoint busy; indexing continues' in script
    assert 'cp "${QUERYSTORE_OMOD_PROVENANCE}" "${DEPLOYED_QUERYSTORE_PROVENANCE}"' in script
    assert script.index('docker start "${PROXY}"') < script.index(
        'echo "==> waiting for the clean autostart generation'
    )


def test_local_startup_keeps_optional_test_warmup_before_relay_proof():
    script = _read("scripts/chartsearchai-local.sh")

    provision = script.index("provision-querystore-service-account.py")
    hub_start = script.index("make med-agent-hub-up")
    configure = script.index("chartsearch-configure.sh")
    warm = script.index("warm-hub-profile.py")
    relay_probe = script.index("probe-chartsearchai-relay.py")

    assert provision < hub_start < configure < warm < relay_probe
    assert "QUERYSTORE_BASE_URL=http://backend:8080/openmrs" in script
    assert '--patient "${DEFAULT_PATIENT}"' in script
    assert '--question "${WARM_QUESTION}"' in script
    assert 'WARM_QUESTION="${CHARTSEARCH_LOCAL_WARM_QUESTION:-' in script
    assert 'WARM_MODE="${CHARTSEARCH_LOCAL_WARM:-off}"' in script
    assert 'if [ "${WARM_MODE}" != "off" ]; then' in script


def test_demo_warmup_primes_the_real_patient_and_exact_first_question():
    script = _read("scripts/demo-warmup-chartsearchai.sh")

    assert 'PATIENT="${E2E_PATIENT_UUID:-' in script
    assert 'QUESTION="${DEMO_WARMUP_QUESTION:-' in script
    assert '--patient "${PATIENT}"' in script
    assert '--question "${QUESTION}"' in script


def test_local_startup_proves_the_real_openmrs_relay_and_persistence():
    script = _read("scripts/chartsearchai-local.sh")
    probe = _read("scripts/probe-chartsearchai-relay.py")

    assert "--output artifacts/chartsearchai-local/relay-probe.json" in script
    assert "--clear-after" in script
    assert 'f"{api}/chat/stream"' in probe
    assert 'f"{api}/chat?' in probe
    assert 'row.get("messageId") == streamed["message_id"]' in probe
    assert 'hydrated_audit_log_id != streamed["stream_audit_log_id"]' in probe
    assert 'hydrated_envelope_sha256 == streamed["final_envelope_sha256"]' in probe
    assert 'event == "turn_done"' in probe
    assert '"chartsearchai_relay_probe.v2"' in probe
    assert 'f"{api}/chat/new"' in probe
    assert '"runtime_identity"' in probe
    assert '"deployment"' in probe


def test_local_builds_require_source_bound_artifact_provenance():
    makefile = _read("Makefile")
    local = _read("scripts/chartsearchai-local.sh")
    probe = _read("scripts/probe-chartsearchai-relay.py")

    assert makefile.count("artifact-provenance.py write") >= 3
    assert "artifacts/chartsearchai-local/module-provenance" in makefile
    assert 'CHARTSEARCH_OMOD_PROVENANCE="artifacts/chartsearchai-local/module-provenance/chartsearchai-1.0.0-SNAPSHOT.omod.provenance.json"' in local
    assert 'QUERYSTORE_OMOD_PROVENANCE="artifacts/chartsearchai-local/module-provenance/querystore-1.0.0-SNAPSHOT.omod.provenance.json"' in local
    assert "artifacts/chartsearchai-local/module-provenance" in probe
    assert "remove_legacy_module_manifests" in local
    assert "artifact-provenance.py verify" in local
    assert "DEPLOYED_CHARTSEARCH_PROVENANCE" in local
    assert '"mounted_sha256"' in probe
    assert '"served_files"' in probe
    assert '"import_map_target"' in probe


def test_local_start_uses_the_single_available_hub_advertised_default():
    script = _read("scripts/chartsearchai-local.sh")

    assert "x.get('available') and x.get('default')" in script
    assert "assert len(defaults) == 1" in script
    assert "print(defaults[0]['id'])" in script
    assert 'HUB_PROFILE="$(curl' in script


def test_repeat_start_preserves_warm_services_and_refreshes_only_changed_module_caches():
    script = _read("scripts/chartsearchai-local.sh")

    assert "up -d --build --force-recreate" not in script
    assert 'if [ "${MODULES_CHANGED}" = "1" ]' in script
    assert "/openmrs/data/.openmrs-lib-cache/chartsearchai" in script
    assert "/openmrs/data/.openmrs-lib-cache/querystore" in script


def test_explicit_environment_values_override_dotenv_defaults():
    script = _read("scripts/chartsearchai-local.sh")

    assert 'printenv "${name}" >/dev/null 2>&1 && return' in script
    assert "CHARTSEARCH_HUB_PROFILE_ID" not in script
    assert "LLAMA_MODEL_DIR" in script
    assert "CHARTSEARCH_LOCAL_WARM" in script
    assert "HUB_TIMEZONE" in script


def test_local_start_derives_portable_host_timezone_with_utc_fallback():
    script = _read("scripts/chartsearchai-local.sh")

    assert "readlink /etc/localtime" in script
    assert '*/zoneinfo/*' in script
    assert 'HUB_TIMEZONE="UTC"' in script
    assert "export HUB_TIMEZONE" in script


def test_existing_router_is_checked_before_local_binary_and_model_requirements():
    script = _read("scripts/chartsearchai-local.sh")

    router_probe = script.index("ROUTER_REACHABLE=0")
    binary_requirement = script.index("require_command llama-server")
    assert router_probe < binary_requirement


def test_check_reuses_existing_router_without_selecting_a_profile(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for name in ("curl", "docker", "python3"):
        command = fake_bin / name
        command.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        command.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "LLAMA_MODEL_DIR": "/definitely/not/a/model/directory",
        "CHARTSEARCH_LOCAL_BUILD": "never",
    }

    result = subprocess.run(
        ["bash", str(ROOT / "scripts/chartsearchai-local.sh"), "--check"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "router: existing" in result.stdout
    assert "selected profile" not in result.stdout


def test_local_preflight_checks_artifact_specific_build_tools():
    script = _read("scripts/chartsearchai-local.sh")

    assert "artifact_needs_build" in script
    for command in ("make", "mvn", "node", "yarn", "rsync"):
        assert f"require_command {command}" in script
    assert script.index("require_command mvn") < script.index('"${COMPOSE[@]}" config --quiet')
    assert script.index("require_command yarn") < script.index('"${COMPOSE[@]}" config --quiet')


def test_external_patient_source_uses_its_configured_verification_url():
    script = _read("scripts/chartsearchai-local.sh")

    assert 'SOURCE_VERIFY_BASE_URL="${QUERYSTORE_VERIFY_BASE_URL:-${QUERYSTORE_BASE_URL}}"' in script
    assert '"${SOURCE_VERIFY_BASE_URL%/}/ws/rest/v1/querystore/patientrecord' in script


def test_local_start_requires_stable_repeated_patient_source_reads():
    script = _read("scripts/chartsearchai-local.sh")

    assert 'SOURCE_FIRST="$(curl' in script
    assert 'SOURCE_SECOND="$(curl' in script
    assert script.count("patientrecord?patient=${DEFAULT_PATIENT}&limit=1") == 2
    assert 'first["totalCount"] == second["totalCount"]' in script
    assert 'first["results"] == second["results"]' in script
    assert 'snapshotId' not in script


def test_module_freshness_includes_nested_maven_build_files():
    script = _read("scripts/chartsearchai-local.sh")

    assert "targets/chartsearchai/api/pom.xml targets/chartsearchai/omod/pom.xml" in script
    assert "targets/querystore/api/pom.xml targets/querystore/omod/pom.xml" in script


def test_local_shell_entrypoint_is_syntactically_valid():
    script = ROOT / "scripts/chartsearchai-local.sh"

    result = subprocess.run(
        ["bash", "-n", str(script)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
