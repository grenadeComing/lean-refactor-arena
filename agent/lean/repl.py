# File: the Lean REPL process of one problem. It loads the problem's context (the file's imports and the text before
# the theorem) once, then checks proofs against it. It restarts itself after 100 commands or a crash.

import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import time
from typing import Any


# this is for: errors from the REPL (it died, timed out, or the context did not load).
class ReplError(RuntimeError):
    pass


# this is for: clamping each blocking Lean call to the shared monotonic finalization deadline.
def bounded_timeout(timeout, deadline):
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Finalization deadline reached")
    return min(timeout, remaining)


# this is for: the error messages in one REPL reply.
def response_errors(response: dict[str, Any]) -> list[dict[str, Any]]:
    errors = [m for m in response.get("messages", []) if m.get("severity") == "error"]
    if response.get("message"):
        errors.append({"severity": "error", "data": str(response["message"])})
    return errors


# this is for: keeping one Lean REPL process alive for a problem and talking to it over stdin/stdout.
class PersistentLeanRepl:
    # this is for: remembering how to start the REPL (nothing starts yet).
    def __init__(self, project_root: Path, command: list[str], context: str,
                 timeout: float = 60, startup_timeout: float = 300,
                 restart_after: int = 100):
        self.project_root = project_root.resolve()
        self.command = list(command)
        self.context = context
        self.timeout = timeout
        self.startup_timeout = startup_timeout
        self.restart_after = restart_after
        self.deadline = None
        self.process: subprocess.Popen | None = None
        self.selector: selectors.BaseSelector | None = None
        self.base_env: int | None = None
        self.generation = 0
        self.requests = 0
        self.buffer = b""
        self.stderr = b""
        self.exchanges: list[dict] | None = None

    # this is for: making sure the REPL runs with the problem's context loaded; (re)starts it when needed and returns
    # the environment id that proofs are checked in.
    # this is for: making sure the REPL runs with the problem's context loaded; (re)starts it when needed and returns
    # the environment id that proofs are checked in.
    def ensure_base(self) -> int:
        bounded_timeout(self.startup_timeout, self.deadline)
        if self.process is None or self.process.poll() is not None or self.requests >= self.restart_after:
            self.close()
            self.buffer, self.stderr, self.requests = b"", b"", 0
            self.process = subprocess.Popen(
                self.command, cwd=self.project_root,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0, start_new_session=True,
            )
            self.selector = selectors.DefaultSelector()
            self.selector.register(self.process.stdout, selectors.EVENT_READ, "stdout")
            self.selector.register(self.process.stderr, selectors.EVENT_READ, "stderr")
            try:
                response = self.send({"cmd": self.context}, self.startup_timeout)
                if response_errors(response) or type(response.get("env")) is not int:
                    raise ReplError(f"Context failed to load: {response}")
                self.base_env = response["env"]
                self.generation += 1
            except Exception as error:
                self.close()
                raise ReplError(f"Context failed to load: {error}") from error
        assert self.base_env is not None
        return self.base_env

    # this is for: loading a helper (the measuring or the profiling commands) on top of the problem's context. Helpers
    # need Lean.Elab, which a file without imports (e.g. a plain List utilities file) cannot reach; then the helper is
    # loaded in the context with `import Lean` added. Proofs are still checked in the file's own context (base_env), and
    # everything a pass produces is checked there again before it is recorded.
    def load_helper(self, helper: str) -> dict[str, Any]:
        loaded = self.send({"cmd": helper, "env": self.ensure_base()})
        if response_errors(loaded):
            # A module-system file must keep `module` first, and there only a public import makes Lean.Elab visible
            # to the helper (tested on the final's Strata v4.31.0 files: `import Lean` and `meta import Lean` fail).
            module = re.search(r"^module[ \t]*$", self.context, re.MULTILINE)
            context = (self.context[:module.end()] + "\npublic import Lean" + self.context[module.end():] if module
                       else "import Lean\n" + self.context)
            with_lean = self.send({"cmd": context}, self.startup_timeout)
            if not response_errors(with_lean):
                loaded = self.send({"cmd": helper, "env": with_lean["env"]})
        return loaded

    # this is for: sending one JSON command to the REPL and reading its reply, with a timeout; each exchange can be
    # recorded for the tool output files.
    # this is for: sending one JSON command to the REPL and reading its reply, with a timeout; each exchange can be
    # recorded for the tool output files.
    def send(self, payload: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        if self.process is None or self.selector is None:
            raise ReplError("REPL is not running")
        deadline = time.monotonic() + bounded_timeout(self.timeout if timeout is None else timeout, self.deadline)
        exchange = {"request": payload}
        stderr_chunks = []
        raw = None
        try:
            self.process.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n\n").encode())
            self.process.stdin.flush()
            while b"\n\n" not in self.buffer:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Lean REPL request timed out")
                events = self.selector.select(remaining)
                if not events:
                    raise TimeoutError("Lean REPL request timed out")
                for key, _ in events:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        self.selector.unregister(key.fileobj)
                        if key.data == "stdout":
                            raise ReplError("Lean REPL closed stdout: " + self.stderr.decode(errors="replace"))
                        continue
                    if key.data == "stdout":
                        self.buffer += chunk
                        if len(self.buffer) > 16 * 1024 * 1024:
                            raise ReplError("REPL response exceeds 16 MiB")
                    else:
                        stderr_chunks.append(chunk)
                        self.stderr = (self.stderr + chunk)[-8192:]
            raw, self.buffer = self.buffer.split(b"\n\n", 1)
            response = json.loads(raw)
            if not isinstance(response, dict):
                raise ReplError("REPL response must be a JSON object")
            self.requests += 1
            exchange["response"] = response
            return response
        except (OSError, ValueError, TimeoutError, ReplError) as error:
            exchange["error"] = str(error)
            exchange["stdout"] = (raw if raw is not None else self.buffer).decode(errors="replace")
            self.close()
            raise
        finally:
            exchange["stderr"] = b"".join(stderr_chunks).decode(errors="replace")
            if self.exchanges is not None:
                self.exchanges.append(exchange)

    # this is for: stopping the REPL process (and its children).
    def close(self) -> None:
        process, self.process = self.process, None
        self.base_env = None
        if process is not None:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=10)
                    except (ProcessLookupError, subprocess.TimeoutExpired):
                        pass   # stuck in disk I/O (seen on a loaded node): the kernel ends it later; never raise here
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        if self.selector is not None:
            self.selector.close()
            self.selector = None

    # this is for: using the REPL in a `with` block, so it is always stopped.
    def __enter__(self):
        return self

    # this is for: stopping the REPL at the end of the `with` block.
    def __exit__(self, *_exc):
        self.close()
