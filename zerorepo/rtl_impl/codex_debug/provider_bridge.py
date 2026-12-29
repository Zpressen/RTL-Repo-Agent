"""Only the configured model's Responses API crosses the Codex network boundary."""

from contextlib import contextmanager
import fcntl
import http.client
from http.server import BaseHTTPRequestHandler
import json
import logging
from pathlib import Path
from socketserver import ThreadingUnixStreamServer
import tempfile
import threading
import time
import tomllib
from urllib.parse import urlsplit


SOCKET_PATH = '/run/zerorepo-provider.sock'
PORT = 18957
BASE_URL = f'http://127.0.0.1:{PORT}/v1'
LOCAL_KEY = 'zerorepo-local-model-bridge'
RESPONSES_PATHS = {'/v1/responses', '/v1/responses/compact'}
RECOVERY_ENV = 'ZEROREPO_MODEL_RECOVERY_DIR'
TRANSIENT_FAILURES = {'upstream_unavailable', 'upstream_stream_interrupted'}
RETRY_DELAYS = (3, 10)


class RelayConfigurationError(ValueError):
    """The Codex launch configuration does not use the isolated relay."""


class ProviderRecovery:
    """Share a cooldown and a single recovery request across batch workers."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.state = self.directory / 'provider.json'

    def _read(self):
        try:
            return json.loads(self.state.read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def _save(self, state):
        pending = self.state.with_suffix('.tmp')
        pending.write_text(json.dumps(state))
        pending.replace(self.state)

    @contextmanager
    def lock(self, deadline):
        with (self.directory / 'provider.lock').open('a') as stream:
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Timed out waiting for the model endpoint to recover')
                    time.sleep(.25)
            yield stream

    @contextmanager
    def admit(self):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            with self.lock(deadline) as stream:
                state = self._read()
                now = time.time()
                wait = state.get('next_request_at', 0) - now
                if wait <= 0:
                    probing = state.get('recovering', False)
                    if not probing:
                        if now < state.get('ramp_until', 0):
                            self._save({**state, 'next_request_at': now + .5})
                        fcntl.flock(stream, fcntl.LOCK_UN)
                    yield probing
                    return
            time.sleep(min(wait, .5))
        raise TimeoutError('Timed out waiting for the model endpoint cooldown')

    def settled(self, probing, success, delay):
        if probing:
            now = time.time()
            self._save({'ramp_until': now + 5} if success else
                       {'recovering': True, 'next_request_at': now + delay})
        elif not success:
            try:
                with self.lock(time.monotonic() + 1):
                    state = self._read()
                    self._save({'recovering': True,
                                'next_request_at': max(state.get('next_request_at', 0), time.time() + delay)})
            except TimeoutError:
                # Another request is already probing on behalf of this batch.
                pass

# Runs inside the isolated network namespace. Only its loopback listener and
# the mounted Unix socket are needed to carry streaming model responses.
CLIENT = '''
import socket, socketserver, subprocess, sys, threading

class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX) as upstream:
            upstream.connect(sys.argv[1])
            def send():
                try:
                    while True:
                        data = self.request.recv(65536)
                        if not data:
                            upstream.shutdown(socket.SHUT_WR)
                            return
                        upstream.sendall(data)
                except OSError:
                    pass
            thread = threading.Thread(target=send, daemon=True)
            thread.start()
            try:
                while True:
                    data = upstream.recv(65536)
                    if not data:
                        break
                    self.request.sendall(data)
            except OSError:
                pass

class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True

with Server(('127.0.0.1', int(sys.argv[2])), Relay) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    sys.exit(subprocess.call(sys.argv[3:]))
'''


def _local_tools(tools) -> bool:
    if not isinstance(tools, list):
        return False
    for tool in tools:
        if not isinstance(tool, dict):
            return False
        kind = tool.get('type')
        if kind == 'namespace':
            if not _local_tools(tool.get('tools')):
                return False
        elif kind not in {'function', 'custom'}:
            return False
    return True


class _ProviderRequests(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(30)
        super().setup()

    def observe(self, event, status=None):
        if self.server.observer is not None:
            self.server.observer(event, status)

    def upstream_response(self, body):
        upstream = self.server.upstream
        connection_type = http.client.HTTPSConnection if upstream.scheme == 'https' else http.client.HTTPConnection
        recovery = self.server.recovery

        def request():
            connection = connection_type(upstream.hostname, upstream.port, timeout=600)
            try:
                connection.request('POST', upstream.path.rstrip('/') + self.path.removeprefix('/v1'), body=body,
                                   headers={'Authorization': f'Bearer {self.server.api_key}',
                                            'Content-Type': 'application/json', 'Accept': 'text/event-stream, application/json'})
                return connection, connection.getresponse()
            except (OSError, http.client.HTTPException):
                connection.close()
                raise

        if recovery is None:
            return request()
        for index, delay in enumerate((*RETRY_DELAYS, RETRY_DELAYS[-1])):
            with recovery.admit() as probing:
                try:
                    connection, response = request()
                except (OSError, http.client.HTTPException) as exc:
                    recovery.settled(probing, False, delay)
                    logging.getLogger(__name__).warning('Model endpoint connection failed (%s)', type(exc).__name__)
                    if index == len(RETRY_DELAYS):
                        raise
                    continue
                retryable = response.status in {408, 429} or response.status >= 500
                recovery.settled(probing, not retryable, delay)
                if not retryable or index == len(RETRY_DELAYS):
                    return connection, response
                response.close()
                connection.close()

    def do_POST(self):
        self.close_connection = True
        if self.path not in RESPONSES_PATHS:
            self.send_error(404)
            return
        if self.headers.get('Authorization') != f'Bearer {LOCAL_KEY}' or self.headers.get('Transfer-Encoding'):
            self.send_error(403)
            return
        try:
            length = int(self.headers.get('Content-Length', 0))
            if not 0 < length <= 32 * 1024 * 1024:
                raise ValueError('Invalid request length')
            body = self.rfile.read(length)
            payload = json.loads(body)
            if (len(body) != length or not isinstance(payload, dict) or payload.get('model') != self.server.model
                    or not _local_tools(payload.get('tools', []))):
                raise ValueError('Unexpected model or hosted tool')
        except (ValueError, OSError, RecursionError):
            self.send_error(400, 'Only requests for the configured model using local tools are permitted')
            return

        try:
            connection, response = self.upstream_response(body)
        except (OSError, http.client.HTTPException):
            self.observe('upstream_unavailable')
            self.send_error(502, 'Could not connect to the configured model endpoint')
            return
        accepted = 200 <= response.status < 300
        if response.status in {401, 403}:
            self.observe('upstream_auth_failed', response.status)
        elif response.status in {408, 429} or response.status >= 500:
            self.observe('upstream_unavailable', response.status)
        elif accepted:
            self.observe('response')
        try:
            self.send_response(response.status)
            self.send_header('Content-Type', response.getheader('Content-Type', 'application/json'))
            self.send_header('Connection', 'close')
            self.end_headers()
            while True:
                try:
                    chunk = response.read1(65536)
                except (OSError, http.client.HTTPException):
                    if accepted:
                        self.observe('upstream_stream_interrupted')
                    break
                if not chunk:
                    break
                if accepted:
                    self.observe('stream')
                self.wfile.write(chunk)
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()

    def log_message(self, *_args):
        pass


@contextmanager
def serve_provider(base_url: str, model: str, api_key: str, *, observer=None, recovery_dir=None):
    try:
        upstream = urlsplit(base_url)
        upstream.port  # Validate the configured port before opening the relay.
    except ValueError:
        raise RelayConfigurationError('Invalid isolated Codex upstream URL') from None
    if (upstream.scheme not in {'https', 'http'} or not upstream.hostname
            or upstream.username or upstream.password or upstream.query or upstream.fragment or not api_key):
        raise RelayConfigurationError('Isolated Codex requires a configured HTTP Responses endpoint and provider credential')
    with tempfile.TemporaryDirectory(prefix='rtl-provider-', dir='/tmp') as directory:
        address = Path(directory) / 'provider.sock'
        with ThreadingUnixStreamServer(str(address), _ProviderRequests) as server:
            server.daemon_threads = True
            server.upstream, server.model, server.api_key = upstream, model, api_key
            server.observer = observer
            server.recovery = ProviderRecovery(recovery_dir) if recovery_dir else None
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.1}, daemon=True)
            thread.start()
            try:
                yield address
            finally:
                server.shutdown()
                thread.join()


def _validate_relay_arguments(command, expected):
    values = {key: [] for key in expected}
    args = iter(command[1:])
    for arg in args:
        if arg == '--':
            break
        if arg in {'-c', '--config'}:
            assignment = next(args, '')
        elif arg.startswith('--config='):
            assignment = arg.removeprefix('--config=')
        elif arg.startswith('-c'):
            assignment = arg[2:].removeprefix('=')
        else:
            continue
        key, separator, value = assignment.partition('=')
        key = key.strip()
        if separator and any(name.startswith(key + '.') for name in expected):
            raise RelayConfigurationError('Codex provider arguments must use explicit relay configuration keys')
        if key.startswith('model_providers.') and key.endswith('.base_url') and key not in expected:
            raise RelayConfigurationError('Codex must have exactly one local relay URL')
        if key not in expected or not separator:
            continue
        try:
            values[key].append(tomllib.loads("value = " + value)['value'])
        except tomllib.TOMLDecodeError:
            raise RelayConfigurationError('Invalid isolated Codex provider argument') from None
    if any(values[key] != [value] for key, value in expected.items()):
        raise RelayConfigurationError('Codex must have exactly one local relay URL and one relay credential argument')


@contextmanager
def isolated_codex(command, *, provider, base_url, model, api_key, offset, cwd, env, read_only=(), writable=(), mounts=(),
                   observer=None, recovery_dir=None):
    from zerorepo.rtl_impl.reference_isolation import native_command
    from .provider import API_KEY_ENV

    if not provider.replace('_', '').replace('-', '').isalnum():
        raise RelayConfigurationError('Invalid Codex provider name')
    prefix = f'model_providers.{provider}'
    expected = {f'{prefix}.base_url': BASE_URL, f'{prefix}.env_key': API_KEY_ENV}
    if offset is None:
        expected['model_provider'] = provider
    else:
        overrides = [arg for key, value in expected.items() for arg in ('--config', f'{key}={json.dumps(value)}')]
        command = [*command[:offset], *overrides, *command[offset:]]
    _validate_relay_arguments(command, expected)
    with serve_provider(base_url, model, api_key, observer=observer, recovery_dir=recovery_dir) as address:
        yield native_command(
            command, cwd=cwd, env={**env, API_KEY_ENV: LOCAL_KEY}, read_only=read_only, writable=writable,
            mounts=(*mounts, (address, SOCKET_PATH)),
            launcher=('/usr/bin/python3', '-I', '-c', CLIENT, SOCKET_PATH, str(PORT)),
        )
