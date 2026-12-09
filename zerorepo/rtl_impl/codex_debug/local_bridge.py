"""Connect a jailed Codex MCP client to the host-owned verification session."""

from contextlib import contextmanager
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile


SOCKET_PATH = "/run/zerorepo-debug.sock"

# Run with the sandbox's system Python. The proxy has no access to the verifier,
# its Python environment, or the private run descriptor.
CLIENT = '''
import os, socket, sys, threading

sock = socket.socket(socket.AF_UNIX)
sock.connect(sys.argv[1])

def send():
    try:
        while True:
            chunk = os.read(0, 65536)
            if not chunk:
                break
            sock.sendall(chunk)
        sock.shutdown(socket.SHUT_WR)
    except OSError:
        pass

threading.Thread(target=send, daemon=True).start()
with sock:
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()
'''


@contextmanager
def serve_mcp(descriptor: Path, cwd: Path, env: dict[str, str], *, timeout: float | None = None):
    host_env = {**env, "PYTHONPATH": str(Path(__file__).resolve().parents[3])}
    host_env.pop("ZEROREPO_TOOL_BRIDGE", None)
    with tempfile.TemporaryDirectory(prefix="rtl-debug-", dir="/tmp") as directory, \
            socket.socket(socket.AF_UNIX) as listener, \
            (descriptor.parent / "mcp_stderr.log").open("ab") as log:
        address = Path(directory) / "mcp.sock"
        listener.bind(str(address))
        listener.listen(1)
        ready_read, ready_write = os.pipe()
        process = None
        try:
            try:
                process = subprocess.Popen(
                    [sys.executable, "-m", "zerorepo.rtl_impl.codex_debug.mcp_server",
                     "--run-descriptor", str(descriptor), "--listener-fd", str(listener.fileno()),
                     "--ready-fd", str(ready_write)],
                    cwd=cwd, env=host_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                    pass_fds=(listener.fileno(), ready_write), start_new_session=True,
                )
            finally:
                os.close(ready_write)
            if not select.select([ready_read], [], [], timeout)[0]:
                raise TimeoutError(f"RTL Debug MCP host initialization timed out after {timeout:.1f}s. See {log.name}")
            if os.read(ready_read, 1) != b"1":
                raise RuntimeError(f"RTL Debug MCP host exited before initialization completed. See {log.name}")
            yield address
        finally:
            os.close(ready_read)
            if process is not None:
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
