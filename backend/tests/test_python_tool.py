"""Python Code (app/sandbox, app/nodes/executors/tool_python.py).

Three layers: reading the code's main() (no execution), the program that runs inside the sandbox
(run here with this interpreter — its protocol needs no Docker), and real containers (skipped
where Docker isn't running; CI has it)."""

import asyncio
import json
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest

import app.nodes.executors.tool_python as tool_python
import app.sandbox as sandbox
from app.core.config import Settings
from app.engine.compiler import compile_flow
from app.engine.context import RunContext
from app.engine.executor import not_runnable_issues
from app.engine.runner import Runner
from app.engine.tools import agent_tools, call_tool
from app.sandbox import (
    CodeProblem,
    SandboxError,
    SandboxFailure,
    SandboxResult,
    docker_command,
    inspect_code,
    run_python,
)
from tests.conftest import requires_docker
from tests.flows import edge, flow, node, tool_edge

WORDS = '''
def main(text: str, limit: int = 10) -> dict:
    """Count the words of a text.

    Use it for anything about length.
    """
    return {"words": len(text.split()[:limit])}
'''


class TestReadingTheCode:
    def test_parameters_come_from_mains_signature(self) -> None:
        info = inspect_code(WORDS)
        assert info.parameters == {
            "type": "object",
            "properties": {"text": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["text"],
            "additionalProperties": False,
        }
        assert info.doc == "Count the words of a text.\n\nUse it for anything about length."

    @pytest.mark.parametrize(
        ("annotation", "schema"),
        [
            ("str", {"type": "string"}),
            ("int", {"type": "integer"}),
            ("float", {"type": "number"}),
            ("bool", {"type": "boolean"}),
            ("dict", {"type": "object"}),
            ("dict[str, int]", {"type": "object"}),
            ("list", {"type": "array", "items": {"type": "string"}}),
            ("list[int]", {"type": "array", "items": {"type": "integer"}}),
            ("tuple[float, float]", {"type": "array", "items": {"type": "number"}}),
            ("int | None", {"type": "integer"}),
            ("None | list[str]", {"type": "array", "items": {"type": "string"}}),
            ("Optional[bool]", {"type": "boolean"}),
            ("typing.Optional[float]", {"type": "number"}),
            ("Decimal", {"type": "string"}),  # unknown: text, like every other tool's arguments
        ],
    )
    def test_annotations_become_json_types(self, annotation: str, schema: dict) -> None:
        info = inspect_code(f"def main(value: {annotation}):\n    return value\n")
        assert info.parameters["properties"] == {"value": schema}

    def test_every_kind_of_parameter(self) -> None:
        info = inspect_code(
            "async def main(a, b=1, /, c: int = 2, *rest, d: bool, e=None, **more):\n    pass\n"
        )
        assert list(info.parameters["properties"]) == ["a", "b", "c", "d", "e"]
        assert info.parameters["properties"]["a"] == {"type": "string"}  # not annotated
        assert info.parameters["required"] == ["a", "d"]
        assert info.parameters["additionalProperties"] is True  # **more takes anything
        assert info.doc is None

    def test_the_last_main_at_the_top_level_counts(self) -> None:
        code = (
            "def main(old): pass\n"
            "class Tools:\n    def main(self, inner): pass\n"
            "def helper():\n    def main(nested): pass\n"
            "def main(new: int): pass\n"
        )
        assert list(inspect_code(code).parameters["properties"]) == ["new"]

    @pytest.mark.parametrize(
        ("code", "problem"),
        [
            ("def main(:\n    pass\n", "The code has a syntax error on line 1: invalid syntax"),
            ("x = 1\n\ndef helper():\n  return x\n", "The code needs a function called main"),
            ("main = lambda text: text\n", "The code needs a function called main"),
            ("", "The code needs a function called main"),
        ],
    )
    def test_code_that_cannot_be_a_tool(self, code: str, problem: str) -> None:
        with pytest.raises(CodeProblem, match=problem):
            inspect_code(code)


def test_the_container_is_locked_down() -> None:
    command = docker_command("mesh-py-1", "python:3.12-alpine", 256)
    text = " ".join(command[:-1])
    assert text.startswith("docker run --rm --interactive --name mesh-py-1 --pull never")
    for flags in (
        "--network none",
        "--read-only",
        "--tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m",
        "--user 65534:65534",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--memory 256m --memory-swap 256m",
        "--cpus 1",
        "--pids-limit 64",
        "--ulimit nofile=256:256",
    ):
        assert flags in text
    assert "--volume" not in text and "-v " not in text and "--privileged" not in text
    assert command[-5:-1] == ["python:3.12-alpine", "python", "-I", "-c"]
    assert command[-1] == sandbox.HARNESS


# ── The program inside the sandbox ───────────────────────────────────────────


def inside(code: str, arguments: dict[str, Any] | None = None, timeout: int = 20) -> dict:
    """What the sandbox's program answers for `code` — run with this interpreter."""
    marker = "<<test-marker>>"
    payload = {"code": code, "arguments": arguments or {}, "timeout": timeout, "marker": marker}
    done = subprocess.run(
        [sys.executable, "-I", "-c", sandbox.HARNESS],
        input=json.dumps(payload).encode(),
        capture_output=True,
        timeout=60,
        check=False,
    )
    lines = [x for x in done.stdout.decode().splitlines() if x.startswith(marker)]
    assert len(lines) == 1, (done.stdout, done.stderr)
    return json.loads(lines[0][len(marker) :])


class TestInsideTheSandbox:
    def test_main_gets_its_arguments_and_its_return_value_is_the_result(self) -> None:
        answer = inside(WORDS, {"text": "one two three", "limit": 2})
        assert answer == {"ok": True, "value": {"words": 2}, "output": ""}
        assert inside(WORDS, {"text": "a b"})["value"] == {"words": 2}  # the default applies

    def test_arguments_main_has_no_parameter_for_are_left_out(self) -> None:
        assert inside("def main(a):\n    return a\n", {"a": 1, "zzz": 2})["value"] == 1
        code = "def main(a, /, b, *, c=0, **more):\n    return [a, b, c, more]\n"
        answer = inside(code, {"a": 1, "b": 2, "c": 3, "d": 4})
        assert answer["value"] == [1, 2, 3, {"d": 4}]
        assert inside("def main():\n    return 'no arguments'\n", {"x": 1})["value"] == (
            "no arguments"
        )

    def test_async_main(self) -> None:
        code = "import asyncio\nasync def main(n):\n    await asyncio.sleep(0)\n    return n * 2\n"
        assert inside(code, {"n": 21})["value"] == 42

    def test_what_the_code_prints_is_kept_apart_from_the_result(self) -> None:
        code = (
            "import sys\nprint('loading')\n"
            "def main():\n    print('working'); print('careful', file=sys.stderr)\n    return 1\n"
        )
        assert inside(code) == {"ok": True, "value": 1, "output": "loading\nworking\ncareful\n"}

    def test_printing_without_end_is_cut(self) -> None:
        answer = inside("def main():\n    print('x' * 50_000)\n    return 'done'\n")
        assert answer["value"] == "done"
        assert answer["output"].endswith("[… 30001 more characters]")
        assert len(answer["output"]) < 20_100

    def test_values_json_does_not_know_become_readable(self) -> None:
        code = (
            "import datetime\n"
            "def main():\n"
            "    return {'set': {3, 1, 2}, 'bytes': b'hi', 'day': datetime.date(2026, 1, 2),\n"
            "            'tuple': (1, 2), 'other': complex(1, 2)}\n"
        )
        assert inside(code)["value"] == {
            "set": [1, 2, 3],
            "bytes": "hi",
            "day": "2026-01-02",
            "tuple": [1, 2],
            "other": "(1+2j)",
        }

    @pytest.mark.parametrize(
        ("body", "message"),
        [
            ("return float('nan')", "can't be sent as JSON"),
            ("return {(1, 2): 'tuple key'}", "can't be sent as JSON"),
            ("return 'x' * 1_000_001", r"returned too much: 1,000,003 characters as JSON"),
        ],
    )
    def test_results_that_cannot_be_returned(self, body: str, message: str) -> None:
        answer = inside(f"def main():\n    {body}\n")
        assert answer["ok"] is False and answer["kind"] == "result"
        assert re.search(message, answer["error"])

    def test_an_exception_is_reported_with_its_line_in_the_code(self) -> None:
        code = (
            "def helper(x):\n    return 10 / x\n\n"
            "def main(n):\n    print('before')\n    return helper(n)\n"
        )
        answer = inside(code, {"n": 0})
        assert answer["ok"] is False and answer["kind"] == "error"
        assert answer["error"] == "ZeroDivisionError: division by zero"
        assert answer["line"] == 2 and answer["output"] == "before\n"
        # The traceback is about the code, not about the program that runs it.
        assert 'File "<code>", line 6, in main' in answer["traceback"]
        assert "return 10 / x" in answer["traceback"]
        assert "harness" not in answer["traceback"] and "_call" not in answer["traceback"]

    def test_problems_before_main_is_called(self) -> None:
        syntax = inside("def main()\n    return 1\n")
        assert (syntax["kind"], syntax["line"]) == ("syntax", 1)
        assert syntax["error"].startswith("SyntaxError: expected ':'")
        assert inside("x = 1\n")["kind"] == "no_main"
        failing = inside("import nothing_like_this\ndef main():\n    return 1\n")
        assert failing["error"].startswith("ModuleNotFoundError") and failing["line"] == 1
        missing = inside("def main(needed):\n    return needed\n")
        assert missing["error"].startswith("TypeError: main() missing 1 required")

    def test_exit_is_not_a_result(self) -> None:
        answer = inside("import sys\ndef main():\n    sys.exit(2)\n")
        assert answer["ok"] is False
        assert answer["error"] == "The code called exit(2) instead of returning"

    @pytest.mark.skipif(sys.platform == "win32", reason="the sandbox is Linux: no SIGALRM here")
    def test_the_code_is_interrupted_at_its_time_limit(self) -> None:
        code = (
            "def main():\n    try:\n        while True: pass\n"
            "    except Exception:\n        return 'swallowed'\n"
        )
        start = time.monotonic()
        answer = inside(code, timeout=1)
        assert answer["ok"] is False and answer["kind"] == "timeout"
        assert answer["error"] == "The code didn't finish within 1 s"
        assert time.monotonic() - start < 10


# ── Around the container: what the backend makes of how it ended ─────────────


class TestOutcomes:
    """`_run_container` (the one place that talks to Docker) replaced by canned endings."""

    def run(
        self, monkeypatch: pytest.MonkeyPatch, *endings: Any, **settings: Any
    ) -> tuple[Any, list[list[str]]]:
        commands: list[list[str]] = []
        left = list(endings)

        def fake(command, name, payload, deadline, cancel):
            commands.append(command)
            ending = left.pop(0)
            if isinstance(ending, Exception):
                raise ending
            if callable(ending):
                ending = ending(json.loads(payload))
            return ending

        monkeypatch.setattr(sandbox, "_run_container", fake)
        monkeypatch.setattr(sandbox, "get_settings", lambda: Settings(**settings))
        try:
            result = asyncio.run(run_python("def main(): pass", {"a": 1}, time_limit=7))
        except SandboxError as exc:
            return exc, commands
        return result, commands

    @staticmethod
    def answered(**result: Any):
        def ending(payload: dict) -> sandbox._Finished:
            assert payload["arguments"] == {"a": 1} and payload["timeout"] == 7
            line = payload["marker"] + json.dumps(result)
            # Whatever else the code wrote straight to the terminal is not the answer.
            return sandbox._Finished(0, f"noise\n{{}}\n{line}\n".encode(), b"")

        return ending

    def test_a_result(self, monkeypatch: pytest.MonkeyPatch) -> None:
        result, commands = self.run(
            monkeypatch,
            self.answered(ok=True, value=[1, 2], output="hi\n"),
            python_sandbox_image="python:3.13-slim",
            python_sandbox_memory_mb=512,
        )
        assert result == SandboxResult([1, 2], "hi\n", [])
        [command] = commands
        assert "python:3.13-slim" in command and "512m" in command

    @pytest.mark.parametrize(
        ("answer", "message"),
        [
            (
                {"kind": "error", "error": "KeyError: 'x'", "line": 4, "traceback": "tb"},
                "The code failed: KeyError: 'x' (line 4)",
            ),
            ({"kind": "error", "error": "The code called exit(2)"}, "The code failed: The code"),
            (
                {"kind": "syntax", "error": "SyntaxError: invalid syntax", "line": 2},
                "The code has a syntax error on line 2: invalid syntax",
            ),
            (
                {"kind": "timeout", "error": "The code didn't finish within 7 s"},
                "The code didn't finish within 7 s",
            ),
            ({"kind": "no_main", "error": "The code doesn't define a function called main"}, "The"),
        ],
    )
    def test_the_codes_own_failures(
        self, monkeypatch: pytest.MonkeyPatch, answer: dict, message: str
    ) -> None:
        failure, _ = self.run(monkeypatch, self.answered(ok=False, output="seen\n", **answer))
        assert isinstance(failure, SandboxFailure) and str(failure).startswith(message)
        assert failure.output == "seen\n" and failure.traceback == answer.get("traceback", "")

    @pytest.mark.parametrize(
        ("ending", "message"),
        [
            (sandbox._Finished(137, b"", b"", timed_out=True), "The code didn't finish within 7 s"),
            (sandbox._Finished(137, b"", b"", flooded=True), "The code wrote too much output"),
            (sandbox._Finished(137, b"", b""), "The code ran out of memory (the limit is 256 MB)"),
            (
                sandbox._Finished(3, b"", b"Fatal Python error: Segmentation fault\n"),
                "The code stopped without a result (exit code 3): Fatal Python error: Segment",
            ),
            (sandbox._Finished(1, b"half a line", b""), "The code stopped without a result (exit"),
            (
                sandbox._Finished(
                    125, b"", b"docker: Cannot connect to the Docker daemon at unix:///x.\n"
                ),
                "Docker isn't running on this server",
            ),
            (
                sandbox._Finished(
                    125, b"", b"docker: error during connect: this error may indicate ...\n"
                ),
                "Docker isn't running on this server",
            ),
            (
                sandbox._Finished(125, b"", b"docker: invalid reference format.\nSee --help\n"),
                "Docker couldn't start the sandbox: See --help",
            ),
            (FileNotFoundError("docker"), "Python code runs in Docker, which isn't installed"),
        ],
    )
    def test_endings_without_an_answer(
        self, monkeypatch: pytest.MonkeyPatch, ending: Any, message: str
    ) -> None:
        error, _ = self.run(monkeypatch, ending)
        assert isinstance(error, SandboxError) and str(error).startswith(message)

    def test_a_missing_image_is_downloaded_once_then_the_code_runs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pulled: list[str] = []
        monkeypatch.setattr(sandbox, "_pull", pulled.append)
        missing = sandbox._Finished(
            125, b"", b"docker: Error response from daemon: No such image: python:3.12-alpine\n"
        )
        result, commands = self.run(monkeypatch, missing, self.answered(ok=True, value=1))
        assert pulled == ["python:3.12-alpine"] and len(commands) == 2
        assert result.value == 1
        assert result.notes == ["Downloaded the Python image “python:3.12-alpine” (first use)"]

        # Still missing after the download: reported, not tried for ever.
        error, commands = self.run(monkeypatch, missing, missing)
        assert len(commands) == 2 and str(error).startswith("Docker couldn't start the sandbox")

    def test_switched_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        error, commands = self.run(monkeypatch, python_sandbox="off")
        assert str(error).startswith("Python code is switched off on this server")
        assert commands == []


class TestManyAtOnce:
    def test_calls_queue_for_a_free_sandbox_and_a_stopped_one_never_starts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lock = threading.Lock()
        go_on = threading.Event()
        seen = {"running": 0, "most": 0, "started": 0}

        def fake(command, name, payload, deadline, cancel):
            with lock:
                seen["started"] += 1
                seen["running"] += 1
                seen["most"] = max(seen["most"], seen["running"])
            go_on.wait(10)
            with lock:
                seen["running"] -= 1
            answer = json.loads(payload)["marker"] + json.dumps({"ok": True, "value": "done"})
            return sandbox._Finished(0, answer.encode(), b"")

        pool = ThreadPoolExecutor(2)  # what PYTHON_SANDBOX_MAX_CONCURRENT=2 makes
        monkeypatch.setattr(sandbox, "_workers", pool)
        monkeypatch.setattr(sandbox, "_run_container", fake)

        async def five_calls() -> list[Any]:
            calls = [
                asyncio.create_task(run_python("def main(): pass", {}, time_limit=5))
                for _ in range(5)
            ]
            await asyncio.sleep(0.3)
            assert seen["started"] == 2  # the others wait
            calls[4].cancel()  # the run was stopped while this one was still waiting
            go_on.set()
            return await asyncio.gather(*calls, return_exceptions=True)

        try:
            results = asyncio.run(five_calls())
        finally:
            go_on.set()
            pool.shutdown()
        assert [r.value for r in results[:4]] == ["done"] * 4
        assert isinstance(results[4], asyncio.CancelledError)
        assert seen == {"running": 0, "most": 2, "started": 4}

    def test_stopping_asks_again_until_the_container_is_gone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A container still being created when the first kill arrives must not be missed."""
        kills: list[str] = []

        class Process:
            def wait(self, timeout: float | None = None) -> int:
                if len(kills) < 3:
                    raise subprocess.TimeoutExpired("docker", timeout or 0)
                return 137

            def kill(self) -> None:
                raise AssertionError("the container went away: no need to kill the CLI")

        monkeypatch.setattr(sandbox, "_kill", kills.append)
        sandbox._stop(Process(), "mesh-py-1")  # type: ignore[arg-type]
        assert kills == ["mesh-py-1"] * 3


# ── The tool ─────────────────────────────────────────────────────────────────


def plan_with(code: str, **data: Any):
    return compile_flow(
        flow(
            [
                node("t", "trigger_manual", "trigger", input="one two three"),
                node("a", "agent_node", "lead", model="mock/tools"),
                node("p", "tool_python", "counter", label="Counter", code=code, **data),
            ],
            [edge("t", "a"), tool_edge("a", "p")],
        )
    )


class TestTheTool:
    def call(
        self, monkeypatch: pytest.MonkeyPatch, arguments: str, outcome: Any, **data: Any
    ) -> tuple[str, list[dict], list[tuple]]:
        calls: list[tuple] = []

        async def fake(code: str, arguments: dict, *, time_limit: int) -> SandboxResult:
            calls.append((arguments, time_limit))
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr("app.nodes.executors.tool_python.run_python", fake)
        plan = plan_with(WORDS, **data)
        out: list[dict] = []
        ctx = RunContext(plan, run_id="r", input=None, sink=out.append).node("a")
        tools = {t.name: t for t in agent_tools(plan, "a")}
        return asyncio.run(call_tool(ctx, tools, "c1", "counter", arguments)), out, calls

    def test_the_model_is_told_about_main(self) -> None:
        [tool] = agent_tools(plan_with(WORDS), "a")
        assert tool.schema() == {
            "type": "function",
            "function": {
                "name": "counter",
                "description": "Count the words of a text.\n\nUse it for anything about length.",
                "parameters": {
                    "type": "object",
                    "properties": {"text": {"type": "string"}, "limit": {"type": "integer"}},
                    "required": ["text"],
                    "additionalProperties": False,
                },
            },
        }
        [plain] = agent_tools(plan_with("def main(): return 1"), "a")
        assert plain.description == "Run the “Counter” Python function and get what it returns."
        [described] = agent_tools(plan_with(WORDS, tool_description="Counts words."), "a")
        assert described.description == "Counts words."

    def test_a_call_runs_main_with_the_models_arguments(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        done = SandboxResult({"words": 3}, "counting\n\nstill counting\n", ["a note"])
        text, out, calls = self.call(monkeypatch, '{"text": "one two three"}', done)
        assert json.loads(text) == {"words": 3}
        assert calls == [({"text": "one two three"}, 30)]
        logs = [(e["level"], e["message"]) for e in out if e["type"] == "log"]
        assert logs == [
            ("info", "a note"),
            ("info", "print: counting"),
            ("info", "print: still counting"),
        ]
        assert out[-1]["status"] == "succeeded" and out[-1]["output"] == {"words": 3}

    def test_a_failure_goes_back_to_the_model_and_its_traceback_to_the_log(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        failure = SandboxFailure(
            "The code failed: KeyError: 'x' (line 4)", output="so far\n", traceback="Traceback…\n"
        )
        text, out, _ = self.call(monkeypatch, '{"text": "x"}', failure)
        assert json.loads(text) == {"error": "The code failed: KeyError: 'x' (line 4)"}
        logs = [(e["level"], e["message"]) for e in out if e["type"] == "log"]
        assert logs == [("info", "print: so far"), ("warning", "Traceback…")]
        assert out[-1]["status"] == "failed"

        text, out, _ = self.call(monkeypatch, '{"text": "x"}', SandboxError("Docker isn't running"))
        assert json.loads(text) == {"error": "Docker isn't running"}

    def test_a_call_without_mains_arguments_never_reaches_the_sandbox(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        text, _, calls = self.call(monkeypatch, '{"words": "x"}', SandboxResult(1))
        assert json.loads(text)["error"] == (
            "Missing argument: text. This tool doesn't take: words. Its arguments are: text, limit."
        )
        assert calls == []

    def test_long_output_is_logged_in_part(self, monkeypatch: pytest.MonkeyPatch) -> None:
        printed = "".join(f"line {i}\n" for i in range(45))
        _, out, _ = self.call(monkeypatch, '{"text": "x"}', SandboxResult(1, printed))
        messages = [e["message"] for e in out if e["type"] == "log"]
        assert len(messages) == 31 and messages[-1] == "… and 15 more printed lines"

    def test_the_time_limit_stays_inside_one_tool_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, _, calls = self.call(monkeypatch, '{"text": "x"}', SandboxResult(1), timeout_seconds=5)
        assert calls[0][1] == 5

        def limit(setting: Any) -> int:
            ctx = SimpleNamespace(data={"timeout_seconds": setting})
            return tool_python._timeout(ctx)  # type: ignore[arg-type]

        # A tool call may take 120 s, and the container's start has to fit in as well.
        assert [limit(v) for v in (1, 100, 500)] == [1, 100, 100]
        assert [limit(v) for v in (None, 0, -3, "12", True, 2.5)] == [30] * 6  # the default
        short = Settings(tool_timeout_seconds=25)
        monkeypatch.setattr(tool_python, "get_settings", lambda: short)
        assert [limit(v) for v in (1, 30, None)] == [1, 5, 5]

    def test_code_that_cannot_work_stops_the_run_before_it_starts(self) -> None:
        assert not_runnable_issues(plan_with(WORDS)) == []
        # (Empty code never gets this far: "Code is required" stops it in the editor.)
        assert tool_python._problem(SimpleNamespace(data={"code": " "})) is None  # type: ignore[arg-type]
        [issue] = not_runnable_issues(plan_with("def main(:\n    pass\n"))
        assert issue.id == "not-runnable:p" and issue.node_id == "p"
        assert issue.message == "“Counter”: The code has a syntax error on line 1: invalid syntax"
        [issue] = not_runnable_issues(plan_with("print('no function here')\n"))
        assert issue.message.startswith("“Counter”: The code needs a function called main")
        # The model still gets a (harmless) definition if such a plan is looked at.
        [tool] = agent_tools(plan_with("def main(:\n"), "a")
        assert tool.parameters["properties"] == {}

    def test_the_starter_code_is_a_working_tool(self) -> None:
        from app.nodes.catalog import PYTHON_STARTER, get_spec
        from app.schemas.node_types import NodeType

        spec = get_spec(NodeType.TOOL_PYTHON)
        assert spec.coming_soon is False and spec.default_data["code"] == PYTHON_STARTER
        info = inspect_code(PYTHON_STARTER)
        assert info.doc == "Count the words and characters of a text."
        assert info.parameters["required"] == ["text"]
        assert inside(PYTHON_STARTER, {"text": "a bc"})["value"] == {"words": 2, "characters": 4}


# ── Real containers ──────────────────────────────────────────────────────────


def real(code: str, arguments: dict[str, Any] | None = None, time_limit: int = 20) -> Any:
    try:
        return asyncio.run(run_python(code, arguments or {}, time_limit=time_limit))
    except SandboxError as exc:
        return exc


def containers() -> list[str]:
    listed = subprocess.run(
        ["docker", "ps", "--all", "--filter", "name=mesh-py-", "--format", "{{.Names}}"],
        capture_output=True,
        timeout=30,
        check=True,
    )
    return listed.stdout.decode().split()


@requires_docker
class TestInDocker:
    def test_it_runs_as_nobody_and_leaves_nothing_behind(self) -> None:
        code = (
            "import os, sys\n"
            "def main(text: str):\n"
            "    print('hello from inside')\n"
            "    secret = [k for k in os.environ if 'API' in k or 'TOKEN' in k or 'SECRET' in k]\n"
            "    return {'upper': text.upper(), 'uid': os.getuid(), 'cwd': os.getcwd(),\n"
            "            'python': sys.version_info[0], 'env': secret}\n"
        )
        result = real(code, {"text": "héllo ✓"})
        assert isinstance(result, SandboxResult), result
        assert result.value == {
            "upper": "HÉLLO ✓",
            "uid": 65534,
            "python": 3,
            "cwd": "/tmp",
            "env": [],  # none of the server's secrets
        }
        assert result.output == "hello from inside\n"
        assert containers() == []

    def test_no_network(self) -> None:
        code = (
            "import socket\ndef main():\n    socket.create_connection(('1.1.1.1', 53), timeout=3)\n"
        )
        failure = real(code)
        assert isinstance(failure, SandboxFailure)
        assert "Network unreachable" in str(failure) or "OSError" in str(failure)

    def test_files_only_in_scratch_space_that_is_gone_afterwards(self) -> None:
        write = (
            "def main(path: str):\n    open(path, 'w').write('x')\n    return open(path).read()\n"
        )
        assert "Read-only file system" in str(real(write, {"path": "/etc/mesh"}))
        assert "Read-only file system" in str(real(write, {"path": "/home/mesh"}))
        assert real(write, {"path": "/tmp/mesh"}).value == "x"
        gone = real("import os\ndef main():\n    return os.listdir('/tmp')\n")
        assert gone.value == []
        too_big = "def main():\n    open('/tmp/big', 'wb').write(bytes(80 * 1024 * 1024))\n"
        assert "No space left on device" in str(real(too_big))

    def test_the_time_limit(self) -> None:
        start = time.monotonic()
        failure = real("import time\ndef main():\n    time.sleep(60)\n", time_limit=1)
        assert str(failure) == "The code didn't finish within 1 s"
        assert time.monotonic() - start < 15
        assert containers() == []

    def test_the_memory_limit(self) -> None:
        failure = real("def main():\n    return len(bytearray(600 * 1024 * 1024))\n")
        assert str(failure) == "The code ran out of memory (the limit is 256 MB)"

    def test_output_without_end_is_stopped(self) -> None:
        code = "import os\ndef main():\n    while True:\n        os.write(1, b'x' * 65536)\n"
        start = time.monotonic()
        assert str(real(code, time_limit=60)) == "The code wrote too much output and was stopped"
        assert time.monotonic() - start < 30
        assert containers() == []

    def test_no_new_processes_without_end(self) -> None:
        code = (
            "import os, time\n"
            "def main():\n"
            "    made = 0\n"
            "    try:\n"
            "        while made < 500:\n"
            "            if os.fork() == 0:\n"
            "                time.sleep(30); os._exit(0)\n"
            "            made += 1\n"
            "    except OSError:\n"
            "        return made\n"
            "    return made\n"
        )
        result = real(code)
        assert isinstance(result, SandboxResult), result
        assert 0 < result.value < 64  # the process limit, minus what Python itself uses

    def test_stopping_the_run_stops_the_container(self) -> None:
        async def scenario() -> float:
            task = asyncio.create_task(
                run_python("import time\ndef main():\n    time.sleep(90)\n", {}, time_limit=95)
            )
            for _ in range(100):  # until the container is up
                await asyncio.sleep(0.2)
                if await asyncio.to_thread(containers):
                    break
            else:
                raise AssertionError("the container never started")
            stopped_at = time.monotonic()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            while await asyncio.to_thread(containers):
                await asyncio.sleep(0.2)
                assert time.monotonic() - stopped_at < 30
            return time.monotonic() - stopped_at

        assert asyncio.run(scenario()) < 30

    def test_an_agent_calls_it_in_a_run(self) -> None:
        events: list[dict] = []
        plan = plan_with(WORDS)
        outcome = asyncio.run(Runner(plan, run_id="r", input=None, sink=events.append).run())
        assert outcome.status == "succeeded", outcome.error
        # mock/tools passes the trigger's text as every argument: "limit" isn't a number, so
        # main() fails on it — and the agent is told why, as with any tool.
        [result] = [e for e in events if e["type"] == "tool_result"]
        assert result["status"] == "failed"
        assert result["error"].startswith("The code failed: TypeError: slice indices")

        simple = plan_with("def main(text: str):\n    return len(text.split())\n")
        outcome = asyncio.run(Runner(simple, run_id="r", input=None, sink=events.append).run())
        assert outcome.outputs["a"] == "Tool results: counter: 3"
