"""The Python sandbox: runs a user's code in a throwaway Docker container.

    result = await run_python(code, {"text": "hi"}, time_limit=30)
    result.value, result.output

Each call is one `docker run` of a stock Python image, with:

- no network, a read-only file system (64 MB of scratch space in /tmp), no capabilities, no new
  privileges, an unprivileged user;
- limits on memory, CPU (one core), processes and open files;
- a time limit, enforced twice: inside (the code is interrupted and says so) and from outside
  (the container is killed — also when the run is stopped).

Nothing of the host is mounted and nothing persists between calls. The code and its arguments go
in on stdin and the result comes back on stdout, both as JSON (app/sandbox/harness.py is the
program that runs inside).

The backend needs a Docker daemon it may use (`docker` on the PATH). Where there is none — e.g.
serverless container hosts — set PYTHON_SANDBOX=off; Python Code nodes then say so instead of
running. `inspect_code` (no Docker involved) reads a code's `main` for the tool definition.

Failures raise `SandboxError` with a message meant for the user.
"""

import ast
import asyncio
import inspect
import json
import secrets
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.config import get_settings

HARNESS = Path(__file__).with_name("harness.py").read_text("utf-8")

#: On top of the code's own time limit: starting the container (seconds on Docker Desktop).
STARTUP_GRACE_SECONDS = 15
#: Bytes of the container's stdout / stderr kept (the result itself is capped inside).
STREAM_LIMIT = 4_000_000
PULL_TIMEOUT_SECONDS = 600
SCRATCH_MB = 64
_POLL_SECONDS = 0.2
_KILL_ATTEMPTS = 10
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

Schema = dict[str, Any]


class SandboxError(Exception):
    """The code couldn't be run or failed; the message is meant for the user."""


class SandboxFailure(SandboxError):
    """The code itself failed: carries what it printed before, and Python's traceback."""

    def __init__(self, message: str, *, output: str = "", traceback: str = "") -> None:
        super().__init__(message)
        self.output = output
        self.traceback = traceback


@dataclass(frozen=True)
class SandboxResult:
    #: What main() returned (JSON data).
    value: Any
    #: What the code printed (capped).
    output: str = ""
    #: Things worth telling the user (e.g. the image was downloaded first).
    notes: list[str] = field(default_factory=list)


# ── Reading the code (no execution) ──────────────────────────────────────────


class CodeProblem(Exception):
    """The code can't work as a tool; the message is meant for the user."""


@dataclass(frozen=True)
class MainInfo:
    #: JSON schema of main()'s arguments.
    parameters: Schema
    #: main()'s docstring, tidied (None: it has none).
    doc: str | None


_JSON_TYPES = {
    "str": "string",
    "int": "integer",
    "float": "number",
    "bool": "boolean",
    "list": "array",
    "tuple": "array",
    "set": "array",
    "dict": "object",
}


def _json_type(annotation: ast.expr | None) -> Schema:
    """The JSON schema for a parameter annotated like this. Unknown or missing → text, like the
    arguments of every other tool."""
    node = annotation
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):  # `int | None`
        sides = [node.left, node.right]
        node = next((s for s in sides if not _is_none(s)), None)
    if isinstance(node, ast.Subscript) and _name(node.value) == "Optional":
        node = node.slice
    items: ast.expr | None = None
    if isinstance(node, ast.Subscript):  # `list[str]`
        items = node.slice
        node = node.value
    kind = _JSON_TYPES.get(_name(node) or "", "string")
    if kind == "array":
        inner = items.elts[0] if isinstance(items, ast.Tuple) and items.elts else items
        return {"type": "array", "items": _json_type(inner)}
    return {"type": kind}


def _name(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):  # typing.Optional
        return node.attr
    return None


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def inspect_code(code: str) -> MainInfo:
    """What `code`'s main() takes, from its source: every parameter becomes an argument (typed by
    its annotation; required unless it has a default). Raises CodeProblem when the code has a
    syntax error or no main."""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        raise CodeProblem(f"The code has a syntax error on line {exc.lineno}: {exc.msg}") from exc
    except (ValueError, RecursionError) as exc:  # null bytes, absurd nesting
        raise CodeProblem(f"The code can't be read: {exc}") from exc
    functions = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == "main"
    ]
    if not functions:
        raise CodeProblem(
            "The code needs a function called main: the agent calls it, and what it returns is "
            "the result"
        )
    main = functions[-1]  # like Python: the last definition wins
    args = main.args
    positional = [*args.posonlyargs, *args.args]
    optional = {a.arg for a in positional[len(positional) - len(args.defaults) :]}
    optional |= {
        a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is not None
    }
    properties: dict[str, Schema] = {}
    for arg in [*positional, *args.kwonlyargs]:
        properties[arg.arg] = _json_type(arg.annotation)
    doc = ast.get_docstring(main)
    return MainInfo(
        {
            "type": "object",
            "properties": properties,
            "required": [name for name in properties if name not in optional],
            # **kwargs: main takes whatever it is given.
            "additionalProperties": args.kwarg is not None,
        },
        inspect.cleandoc(doc).strip() or None if doc else None,
    )


# ── Docker ───────────────────────────────────────────────────────────────────


def docker_command(name: str, image: str, memory_mb: int) -> list[str]:
    """The `docker run` that starts one sandbox (see the module docstring for what it locks)."""
    return [
        "docker",
        "run",
        "--rm",
        "--interactive",
        "--name",
        name,
        "--pull",
        "never",  # pulled explicitly (with its own time limit) when it's missing
        "--network",
        "none",
        "--read-only",
        "--tmpfs",
        f"/tmp:rw,nosuid,nodev,noexec,size={SCRATCH_MB}m",
        "--workdir",
        "/tmp",
        "--user",
        "65534:65534",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--ipc",
        "none",
        "--memory",
        f"{memory_mb}m",
        "--memory-swap",
        f"{memory_mb}m",  # the same as --memory: no swap
        "--cpus",
        "1",
        "--pids-limit",
        "64",
        "--ulimit",
        "nofile=256:256",
        "--env",
        "HOME=/tmp",
        "--env",
        "PYTHONDONTWRITEBYTECODE=1",
        image,
        "python",
        "-I",  # isolated: no user site, no environment variables, no current directory on the path
        "-c",
        HARNESS,
    ]


@dataclass
class _Finished:
    exit_code: int
    stdout: bytes
    stderr: bytes
    #: Killed from outside because it ran past its deadline.
    timed_out: bool = False
    cancelled: bool = False
    #: It wrote more than STREAM_LIMIT.
    flooded: bool = False


class _Pump(threading.Thread):
    """Reads a pipe to its end, keeping the first `limit` bytes (so a process that writes
    without end neither blocks nor fills the backend's memory)."""

    def __init__(self, stream: Any, limit: int) -> None:
        super().__init__(daemon=True)
        self._stream = stream
        self._limit = limit
        self.data = bytearray()
        self.flooded = False
        self.start()

    def run(self) -> None:
        while chunk := self._stream.read(65536):
            room = self._limit - len(self.data)
            self.data += chunk[:room]
            self.flooded = self.flooded or len(chunk) > room


def _quiet(command: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        creationflags=_NO_WINDOW,
        check=False,
    )


def _kill(name: str) -> None:
    """Stops the container whatever it is doing; `--rm` then removes it."""
    try:
        _quiet(["docker", "kill", name], 20)
    except (OSError, subprocess.SubprocessError):
        pass  # nothing more to try: the container's own time limit still applies


def _stop(process: subprocess.Popen[bytes], name: str) -> None:
    """Kills the container and waits for `docker run` to end. Asked again while it hasn't: a
    container that was still being created when the first kill came isn't missed."""
    for _ in range(_KILL_ATTEMPTS):
        _kill(name)
        try:
            process.wait(2)
            return
        except subprocess.TimeoutExpired:
            pass
    process.kill()  # the CLI itself is stuck; the container was told to stop
    process.wait()


def _feed(stream: Any, data: bytes) -> None:
    try:
        stream.write(data)
        stream.close()
    except OSError:
        pass  # the container went away first; its exit says why


def _run_container(
    command: list[str], name: str, payload: bytes, deadline: float, cancel: threading.Event
) -> _Finished:
    """One `docker run`, to its end, its deadline or `cancel` — whichever comes first. Blocking."""
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_NO_WINDOW,
    )
    out = _Pump(process.stdout, STREAM_LIMIT)
    err = _Pump(process.stderr, STREAM_LIMIT)
    threading.Thread(target=_feed, args=(process.stdin, payload), daemon=True).start()
    timed_out = cancelled = flooded = False
    while True:
        try:
            process.wait(_POLL_SECONDS)
            break
        except subprocess.TimeoutExpired:
            pass
        cancelled = cancel.is_set()
        timed_out = time.monotonic() > deadline
        flooded = out.flooded or err.flooded
        if cancelled or timed_out or flooded:
            _stop(process, name)
            break
    out.join(5)
    err.join(5)
    return _Finished(
        process.returncode, bytes(out.data), bytes(err.data), timed_out, cancelled, flooded
    )


_pull_lock = threading.Lock()
_workers: ThreadPoolExecutor | None = None
_workers_lock = threading.Lock()


def _pool() -> ThreadPoolExecutor:
    """The threads that sandboxes run on: as many as may run at once, so further calls queue
    (their wait counts against the caller's time). Its own pool, not asyncio's shared one — a
    queue of slow code must not hold up everything else that borrows a thread."""
    global _workers
    with _workers_lock:
        if _workers is None:
            _workers = ThreadPoolExecutor(
                get_settings().python_sandbox_max_concurrent, thread_name_prefix="mesh-python"
            )
        return _workers


def _docker_problem(stderr: str) -> str:
    """Why `docker run` itself failed (exit 125), in the user's terms."""
    low = stderr.lower()
    if "cannot connect to the docker daemon" in low or "error during connect" in low:
        return "Docker isn't running on this server, and Python code runs in it. Start Docker."
    if "permission denied" in low and "docker" in low:
        return "The server isn't allowed to use Docker, and Python code runs in it."
    detail = next((line for line in reversed(stderr.strip().splitlines()) if line.strip()), "")
    return f"Docker couldn't start the sandbox: {detail.strip()[:300] or 'unknown error'}"


def _missing_image(stderr: str) -> bool:
    low = stderr.lower()
    return "no such image" in low or "unable to find image" in low


def _pull(image: str) -> None:
    try:
        pulled = _quiet(["docker", "pull", image], PULL_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise SandboxError(
            f"Downloading the Python image “{image}” took too long. Run `docker pull {image}` "
            "on the server, then try again."
        ) from exc
    if pulled.returncode != 0:
        detail = pulled.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
        raise SandboxError(
            f"The Python image “{image}” couldn't be downloaded: {''.join(detail)[:300]}"
        )


def _run_blocking(
    code: str, arguments: dict[str, Any], timeout: int, cancel: threading.Event
) -> SandboxResult | None:
    """The whole call, in a worker thread. None: cancelled."""
    settings = get_settings()
    image = settings.python_sandbox_image
    memory_mb = settings.python_sandbox_memory_mb
    marker = f"<<mesh:{secrets.token_hex(16)}>>"
    payload = json.dumps(
        {"code": code, "arguments": arguments, "timeout": timeout, "marker": marker},
        default=str,
    ).encode()
    notes: list[str] = []

    for attempt in (1, 2):
        if cancel.is_set():
            return None
        name = f"mesh-py-{secrets.token_hex(8)}"
        deadline = time.monotonic() + timeout + STARTUP_GRACE_SECONDS
        try:
            done = _run_container(
                docker_command(name, image, memory_mb), name, payload, deadline, cancel
            )
        except FileNotFoundError as exc:
            raise SandboxError(
                "Python code runs in Docker, which isn't installed on this server."
            ) from exc
        if done.cancelled:
            return None
        stderr = done.stderr.decode("utf-8", "replace")
        if done.exit_code == 125 and attempt == 1 and _missing_image(stderr):
            with _pull_lock:
                _pull(image)
            notes.append(f"Downloaded the Python image “{image}” (first use)")
            continue
        break

    line = next(
        (
            entry
            for entry in reversed(done.stdout.decode("utf-8", "replace").splitlines())
            if entry.startswith(marker)
        ),
        None,
    )
    if line is not None:
        try:
            result = json.loads(line[len(marker) :])
        except ValueError:
            result = None
        if isinstance(result, dict):
            return _from_harness(result, notes)
    if done.timed_out:
        raise SandboxError(f"The code didn't finish within {timeout} s")
    if done.flooded:
        raise SandboxError("The code wrote too much output and was stopped")
    if done.exit_code == 125:
        raise SandboxError(_docker_problem(stderr))
    if done.exit_code == 137:  # killed, and not by us: the memory limit
        raise SandboxError(f"The code ran out of memory (the limit is {memory_mb} MB)")
    detail = stderr.strip().splitlines()[-1:]  # e.g. Python's own "Fatal Python error: …"
    raise SandboxError(
        f"The code stopped without a result (exit code {done.exit_code})"
        + (f": {detail[0][:300]}" if detail else "")
    )


def _from_harness(result: dict[str, Any], notes: list[str]) -> SandboxResult:
    output = str(result.get("output") or "")
    if result.get("ok"):
        return SandboxResult(result.get("value"), output, notes)
    error = str(result.get("error") or "unknown error")
    line = result.get("line")
    kind = result.get("kind")
    if kind == "syntax":
        message = (
            f"The code has a syntax error on line {line}: {error.removeprefix('SyntaxError: ')}"
        )
    elif kind in ("timeout", "no_main", "result"):
        message = error
    else:
        message = f"The code failed: {error}" + (f" (line {line})" if line else "")
    raise SandboxFailure(message, output=output, traceback=str(result.get("traceback") or ""))


async def run_python(code: str, arguments: dict[str, Any], *, time_limit: int) -> SandboxResult:
    """Calls `code`'s main(**arguments) in a fresh sandbox and returns what it returned. At most
    `time_limit` seconds of running (plus the container's start). Cancelling the awaiting task stops
    the container."""
    if get_settings().python_sandbox == "off":
        raise SandboxError(
            "Python code is switched off on this server (PYTHON_SANDBOX=off): it needs Docker."
        )
    cancel = threading.Event()
    running = asyncio.get_running_loop().run_in_executor(
        _pool(), _run_blocking, code, arguments, time_limit, cancel
    )
    try:
        result = await running
    except asyncio.CancelledError:
        # Still queued: it never starts. Running: the worker thread notices within a moment and
        # kills the container.
        cancel.set()
        raise
    if result is None:  # only when cancelled, and then nobody is waiting
        raise asyncio.CancelledError
    return result


def docker_available() -> bool:
    """Whether a Docker daemon answers (for tests and diagnostics; takes a moment)."""
    try:
        return _quiet(["docker", "info", "--format", "{{.ServerVersion}}"], 20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


__all__ = [
    "CodeProblem",
    "MainInfo",
    "SandboxError",
    "SandboxFailure",
    "SandboxResult",
    "docker_available",
    "docker_command",
    "inspect_code",
    "run_python",
]
