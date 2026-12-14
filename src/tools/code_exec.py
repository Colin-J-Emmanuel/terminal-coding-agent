"""
CodeExecutionTool: validate-then-execute gate.

Runs code through the AST validator first; only code that passes reaches the
sandboxed executor. Blocked code never runs.

Fail closed: the code comes from an LLM, so it is untrusted. Without Docker the
only sandbox left is a host subprocess with best-effort rlimits: it can read
your files and reach the network. So if Docker is unavailable the tool refuses
to run code, unless the user opts in explicitly with
AGENT_ALLOW_SUBPROCESS_EXEC=1 (or allow_subprocess=True in code).
"""

import os

from src.tools.base import BaseTool
from src.execution.validator import CodeValidator
from src.execution.executor import CodeExecutor
from src.execution.docker_executor import DockerExecutor


class CodeExecutionTool(BaseTool):
    name = "execute_code"
    description = "Executes Python code in a sandbox (Docker container) and returns its output"
    input_schema = {
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "Python code to execute"},
        },
        "required": ["code"],
    }

    OPT_IN_ENV = "AGENT_ALLOW_SUBPROCESS_EXEC"

    def __init__(self, timeout=5, cpu_seconds=2, memory_mb=100, allow_subprocess=None):
        self.validator = CodeValidator()
        if allow_subprocess is None:
            allow_subprocess = os.environ.get(self.OPT_IN_ENV) == "1"
        if DockerExecutor.is_available():
            self.executor = DockerExecutor(timeout=timeout + 5, memory_mb=memory_mb)
            self.engine = "docker"
        elif allow_subprocess:
            self.executor = CodeExecutor(timeout=timeout, cpu_seconds=cpu_seconds, memory_mb=memory_mb)
            self.engine = "subprocess"
        else:
            self.executor = None
            self.engine = "disabled"

    async def execute(self, code):
        # Gate 1: validate. Blocked code never reaches the executor.
        check = self.validator.validate(code)
        if not check["safe"]:
            return {
                "success": False,
                "blocked": True,
                "error": "Code blocked by validator",
                "violations": check["violations"],
            }

        # Gate 2: refuse when there is no real sandbox (fail closed).
        if self.executor is None:
            return {
                "success": False,
                "blocked": True,
                "error": (
                    "Code execution is disabled: Docker is not available, and running "
                    "untrusted code directly on this machine needs explicit permission. "
                    f"Start Docker, or set {self.OPT_IN_ENV}=1 to accept the weaker "
                    "subprocess sandbox."
                ),
                "violations": [],
            }

        # Gate 3: run in the sandbox.
        result = self.executor.execute(code)
        return {
            "success": result["success"],
            "blocked": False,
            "result": result["output"],
            "error": result["error"],
        }


if __name__ == "__main__":
    import asyncio
    tool = CodeExecutionTool()

    print("=== safe code that runs ===")
    print(asyncio.run(tool.execute("print(2 + 2)")))

    print("\n=== dangerous code (blocked, never runs) ===")
    print(asyncio.run(tool.execute("import os\nos.system('echo pwned')")))

    print("\n=== safe code that runs but crashes ===")
    print(asyncio.run(tool.execute("print(1/0)")))