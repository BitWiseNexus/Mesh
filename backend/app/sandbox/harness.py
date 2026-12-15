"""Runs inside the sandbox container — never imported by the backend, which passes this file's
text to `python -I -c` (see app/sandbox/__init__.py). Standard library only.

In:  one JSON document on stdin — {"code", "arguments", "timeout", "marker"}.
Out: one line on stdout — the marker followed by a JSON document:
     {"ok": true, "value": …, "output": "…"}  or
     {"ok": false, "kind": "syntax" | "no_main" | "timeout" | "error" | "result",
      "error": "…", "line": 3, "traceback": "…", "output": "…"}

The code defines `main`; it is called with the arguments it accepts (by name) and what it
returns is the value. What the code prints is collected as "output", not mixed into the result.
"""

import asyncio
import contextlib
import inspect
import io
import json
import linecache
import signal
import sys
import traceback

FILENAME = "<code>"
#: Characters of printed output kept.
OUTPUT_LIMIT = 20_000
#: Characters of the result as JSON.
RESULT_LIMIT = 1_000_000


class _Capped(io.TextIOBase):
    """A text stream that keeps the first `limit` characters and counts the rest."""

    def __init__(self, limit):
        super().__init__()
        self._parts = []
        self._room = limit
        self.dropped = 0

    def writable(self):
        return True

    def write(self, text):
        text = str(text)
        kept = text[: self._room]
        if kept:
            self._parts.append(kept)
            self._room -= len(kept)
        self.dropped += len(text) - len(kept)
        return len(text)

    def getvalue(self):
        text = "".join(self._parts)
        return text + (f"\n[… {self.dropped} more characters]" if self.dropped else "")


class _TimedOut(BaseException):
    """Not an Exception: the code's own `except Exception` mustn't swallow it."""


def _on_alarm(signum, frame):
    raise _TimedOut


def _fail(kind, error, **extra):
    return {"ok": False, "kind": kind, "error": error, **extra}


def _line(tb):
    """The last line of the code the traceback passes through, and the traceback from the code's
    first frame on (this harness's own frames are of no use to the author)."""
    first = None
    line = None
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == FILENAME:
            first = first or tb
            line = tb.tb_lineno
        tb = tb.tb_next
    return line, first


def _describe(exc):
    line, first = _line(exc.__traceback__)
    text = "".join(traceback.format_exception(type(exc), exc, first)) if first else ""
    message = str(exc)
    name = type(exc).__name__
    return _fail(
        "error", f"{name}: {message}" if message else name, line=line, traceback=text[-4000:]
    )


def _call(main, arguments):
    """`main` with the arguments it has parameters for (all of them if it takes **kwargs)."""
    try:
        parameters = inspect.signature(main).parameters.values()
    except (TypeError, ValueError):  # a builtin or similar: give it everything
        return main(**arguments)
    positional = []
    named = {}
    for parameter in parameters:
        if parameter.kind is parameter.VAR_KEYWORD:
            named.update({k: v for k, v in arguments.items() if k not in named})
        elif parameter.name not in arguments:
            continue  # its default applies (or Python reports it as missing)
        elif parameter.kind is parameter.POSITIONAL_ONLY:
            positional.append(arguments[parameter.name])
        elif parameter.kind is not parameter.VAR_POSITIONAL:
            named[parameter.name] = arguments[parameter.name]
    taken = {p.name for p in parameters if p.kind is p.POSITIONAL_ONLY}
    return main(*positional, **{k: v for k, v in named.items() if k not in taken})


async def _awaited(value):
    return await value


def _jsonable(value):
    """For json.dumps: the common non-JSON values as something readable."""
    if isinstance(value, (set, frozenset)):
        try:
            return sorted(value)
        except TypeError:
            return list(value)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _run(payload):
    code = payload["code"]
    # So tracebacks can show the code's lines.
    linecache.cache[FILENAME] = (len(code), None, code.splitlines(True), FILENAME)
    try:
        compiled = compile(code, FILENAME, "exec")
    except SyntaxError as exc:
        return _fail("syntax", f"SyntaxError: {exc.msg}", line=exc.lineno)
    scope = {"__name__": "__mesh__"}
    try:
        exec(compiled, scope)
        main = scope.get("main")
        if not callable(main):
            return _fail("no_main", "The code doesn't define a function called main")
        value = _call(main, payload["arguments"])
        if inspect.isawaitable(value):
            value = asyncio.run(_awaited(value))
    except _TimedOut:
        raise
    except SystemExit as exc:
        return _fail("error", f"The code called exit({exc.code or ''}) instead of returning")
    except BaseException as exc:  # whatever the code raises is the code's result
        return _describe(exc)
    try:
        text = json.dumps(value, allow_nan=False, default=_jsonable)
    except (TypeError, ValueError, RecursionError) as exc:
        return _fail("result", f"main() returned something that can't be sent as JSON ({exc})")
    if len(text) > RESULT_LIMIT:
        return _fail(
            "result",
            f"main() returned too much: {len(text):,} characters as JSON "
            f"(the limit is {RESULT_LIMIT:,})",
        )
    return {"ok": True, "value": json.loads(text)}


def _main():
    payload = json.loads(sys.stdin.read())
    printed = _Capped(OUTPUT_LIMIT)
    timeout = int(payload["timeout"])
    if hasattr(signal, "SIGALRM"):  # not on Windows (where only the tests run this directly)
        signal.signal(signal.SIGALRM, _on_alarm)
        signal.alarm(timeout)
    try:
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            result = _run(payload)
    except _TimedOut:
        result = _fail("timeout", f"The code didn't finish within {timeout} s")
    finally:
        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)
    result["output"] = printed.getvalue()
    out = sys.__stdout__
    out.write("\n" + payload["marker"] + json.dumps(result) + "\n")
    out.flush()


_main()
