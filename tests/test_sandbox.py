"""
Execution isolation: fail closed without Docker, and never leave a container
running after a timeout.

These tests fake the docker CLI (subprocess.run), so they run anywhere,
including CI machines without Docker. test_real_docker_* run only where a
Docker daemon is up.
"""

import asyncio
import os
import subprocess

import pytest

from src.execution import docker_executor as dx
from src.execution.docker_executor import DockerExecutor
from src.tools.code_exec import CodeExecutionTool


def run(coro):
    return asyncio.run(coro)


# --- fail closed --------------------------------------------------------------

def test_no_docker_refuses_to_run_code(monkeypatch):
    monkeypatch.setattr(DockerExecutor, "is_available", staticmethod(lambda: False))
    monkeypatch.delenv(CodeExecutionTool.OPT_IN_ENV, raising=False)
    tool = CodeExecutionTool()
    assert tool.engine == "disabled"

    result = run(tool.execute("print('should not run')"))
    assert result["success"] is False
    assert result["blocked"] is True
    assert "Docker is not available" in result["error"]


def test_no_docker_never_starts_a_host_process(monkeypatch):
    monkeypatch.setattr(DockerExecutor, "is_available", staticmethod(lambda: False))
    monkeypatch.delenv(CodeExecutionTool.OPT_IN_ENV, raising=False)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a) or pytest.fail("subprocess ran"))
    run(CodeExecutionTool().execute("print(1)"))
    assert calls == []


def test_explicit_opt_in_uses_subprocess(monkeypatch):
    monkeypatch.setattr(DockerExecutor, "is_available", staticmethod(lambda: False))
    monkeypatch.setenv(CodeExecutionTool.OPT_IN_ENV, "1")
    tool = CodeExecutionTool()
    assert tool.engine == "subprocess"
    result = run(tool.execute("print(2 + 2)"))
    assert result["success"] is True
    assert "4" in result["result"]


def test_opt_in_needs_exactly_1(monkeypatch):
    # "true", "yes", "0" are not consent; only the documented value is.
    monkeypatch.setattr(DockerExecutor, "is_available", staticmethod(lambda: False))
    for value in ("0", "true", "", "yes"):
        monkeypatch.setenv(CodeExecutionTool.OPT_IN_ENV, value)
        assert CodeExecutionTool().engine == "disabled", value


def test_validator_still_runs_before_the_refusal(monkeypatch):
    monkeypatch.setattr(DockerExecutor, "is_available", staticmethod(lambda: False))
    monkeypatch.delenv(CodeExecutionTool.OPT_IN_ENV, raising=False)
    result = run(CodeExecutionTool().execute("import os\nos.system('echo pwned')"))
    assert result["blocked"] is True
    assert result["error"] == "Code blocked by validator"


def test_docker_preferred_when_available(monkeypatch):
    monkeypatch.setattr(DockerExecutor, "is_available", staticmethod(lambda: True))
    monkeypatch.setenv(CodeExecutionTool.OPT_IN_ENV, "1")
    assert CodeExecutionTool().engine == "docker"


# --- container lifecycle ------------------------------------------------------

class FakeDocker:
    """Records docker CLI calls; `docker run` times out, the rest succeed."""

    def __init__(self, ps_output=""):
        self.calls = []
        self.ps_output = ps_output

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
        out = self.ps_output if cmd[:2] == ["docker", "ps"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    def run_name(self):
        cmd = self.calls[0]
        return cmd[cmd.index("--name") + 1]


def test_timeout_kills_the_container_by_name(monkeypatch):
    fake = FakeDocker()
    monkeypatch.setattr(dx.subprocess, "run", fake)

    result = DockerExecutor(timeout=1).execute("while True: pass")

    name = fake.run_name()
    assert name.startswith("agent-exec-")
    assert ["docker", "kill", name] in fake.calls
    assert ["docker", "rm", "-f", name] in fake.calls
    assert result["success"] is False
    assert result["container_killed"] is True
    assert "exceeded 1s limit" in result["error"]


def test_timeout_reports_a_container_that_survived(monkeypatch):
    fake = FakeDocker(ps_output="3f2a9c1b\n")
    monkeypatch.setattr(dx.subprocess, "run", fake)

    result = DockerExecutor(timeout=1).execute("while True: pass")

    assert result["container_killed"] is False
    assert "may still be running" in result["error"]


def test_each_run_gets_its_own_container_name(monkeypatch):
    names = []
    for _ in range(3):
        fake = FakeDocker()
        monkeypatch.setattr(dx.subprocess, "run", fake)
        DockerExecutor(timeout=1).execute("pass")
        names.append(fake.run_name())
    assert len(set(names)) == 3


def test_container_is_locked_down():
    cmd = DockerExecutor()._build_command("print(1)", "agent-exec-test")
    joined = " ".join(cmd)
    for flag in ("--network none", "--pids-limit", "--cap-drop ALL", "no-new-privileges",
                 "--read-only", "--user 65534:65534", "--memory-swap=100m"):
        assert flag in joined, flag
    # The code is one argv element, never shell-interpolated.
    assert cmd[-3:] == ["python3", "-c", "print(1)"]


# --- real Docker (skipped without a daemon) ----------------------------------

docker_only = pytest.mark.skipif(not DockerExecutor.is_available(), reason="Docker daemon not available")
# Override when Docker Hub is unreachable and a local Python image is used.
IMAGE = os.environ.get("AGENT_TEST_DOCKER_IMAGE", "python:3.12-slim")


@docker_only
def test_real_docker_timeout_leaves_no_container():
    ex = DockerExecutor(timeout=3, image=IMAGE)
    result = ex.execute("while True: pass")
    assert result["success"] is False
    assert result["container_killed"] is True
    left = subprocess.run(["docker", "ps", "-q", "--filter", "name=agent-exec-"],
                          capture_output=True, text=True).stdout.strip()
    assert left == ""


@docker_only
def test_real_docker_runs_code():
    result = DockerExecutor(timeout=30, image=IMAGE).execute("print(6 * 7)")
    assert result["success"] is True, result["error"]
    assert "42" in result["output"]
