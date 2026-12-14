"""
DockerExecutor: runs code inside an isolated Docker container.

Stronger isolation than the subprocess CodeExecutor: the container has its own
filesystem, no network (--network none), and a hard memory cap that is actually
enforced (unlike RLIMIT_AS on macOS).

Lifecycle: a timeout in subprocess.run kills the `docker run` CLI client, not
the container. The daemon would keep running the user's code (an infinite loop
keeps burning a CPU) and --rm would never fire. So every container gets a known
name, and on timeout we `docker kill` it by that name.
"""

import subprocess
import shutil
import uuid


class DockerExecutor:
    def __init__(self, timeout=10, memory_mb=100, cpus="1.0", image="python:3.12-slim"):
        self.timeout = timeout
        self.memory_mb = memory_mb
        self.cpus = cpus
        self.image = image

    @staticmethod
    def is_available():
        """True only if the docker CLI exists AND the daemon is responding."""
        if shutil.which("docker") is None:
            return False
        try:
            result = subprocess.run(
                ["docker", "info"],
                capture_output=True,
                timeout=5,
            )
            return result.returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            return False

    def _build_command(self, code, name):
        return [
            "docker", "run",
            "--rm",
            "--name", name,
            "--network", "none",
            f"--memory={self.memory_mb}m",
            f"--memory-swap={self.memory_mb}m",   # no swap past the memory cap
            f"--cpus={self.cpus}",
            "--pids-limit", "64",                 # no fork bombs
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--read-only", "--tmpfs", "/tmp:size=16m",
            "--user", "65534:65534",              # nobody, not root
            self.image,
            "python3", "-c", code,
        ]

    def _kill(self, name):
        """Stop a container by name. Returns True if it is gone afterwards."""
        try:
            subprocess.run(["docker", "kill", name], capture_output=True, timeout=10)
            # --rm removes it once it stops; rm -f covers a daemon that never
            # started it far enough for --rm to apply.
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=10)
            check = subprocess.run(
                ["docker", "ps", "-aq", "--filter", f"name=^{name}$"],
                capture_output=True, text=True, timeout=10,
            )
            return check.returncode == 0 and check.stdout.strip() == ""
        except (subprocess.TimeoutExpired, OSError):
            return False

    def execute(self, code):
        name = f"agent-exec-{uuid.uuid4().hex[:12]}"
        try:
            result = subprocess.run(
                self._build_command(code, name),
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
            return {
                "success": result.returncode == 0,
                "output": result.stdout,
                "error": result.stderr,
                "returncode": result.returncode,
            }
        except subprocess.TimeoutExpired:
            killed = self._kill(name)
            error = f"Execution exceeded {self.timeout}s limit"
            if not killed:
                error += f"; WARNING: container {name} may still be running (docker kill {name})"
            return {
                "success": False,
                "output": "",
                "error": error,
                "returncode": None,
                "container_killed": killed,
            }


if __name__ == "__main__":
    ex = DockerExecutor()
    print("Docker available:", DockerExecutor.is_available())
    if DockerExecutor.is_available():
        print("normal:", ex.execute("print(2 + 2)"))
        print("crash: ", ex.execute("print(1/0)")["success"])
        print("network blocked:", ex.execute(
            "import urllib.request; urllib.request.urlopen('http://example.com')"
        )["success"])