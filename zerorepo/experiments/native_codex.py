"""Verification and waveform bridge for a network-isolated Codex experiment."""

from contextlib import contextmanager, ExitStack
import json
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingUnixStreamServer
import subprocess
import tempfile
import threading
import time
import tomllib

from zerorepo.rtl_impl.codex_debug import provider_bridge
from zerorepo.rtl_impl.codex_debug.provider import API_KEY_ENV, provider_config
from zerorepo.rtl_impl.debug_agent.config import OpenAIConfig

from .common import SCRIPT, read_json
from .realbench import public_evaluation


VERIFY_SOCKET = '/run/zerorepo-native-verify.sock'
MODEL_CONNECTION_RETRY_LIMIT = 3
VERIFY_CLIENT = '''
import argparse, json, socket, sys
from pathlib import Path

if len(sys.argv) > 1 and sys.argv[1] == 'wave':
    parser = argparse.ArgumentParser()
    parser.add_argument('--check-dir', required=True)
    parser.add_argument('--mode', required=True, choices=['signals', 'probe', 'first-divergence'])
    parser.add_argument('--signals', nargs='*', default=[])
    parser.add_argument('--time-range', type=int, nargs=2)
    parser.add_argument('--pattern', default='')
    parser.add_argument('--limit', type=int, default=100)
    request = dict(vars(parser.parse_args(sys.argv[2:])), action='wave')
else:
    if len(sys.argv) != 2:
        raise SystemExit('Usage: verify.py <generated-rtl-directory>')
    expected = Path(__file__).resolve().parents[1] / 'workspace/rtl'
    if Path(sys.argv[1]).resolve() != expected:
        raise SystemExit('Only this experiment workspace/rtl can be verified')
    request = {'action': 'verify'}

with socket.socket(socket.AF_UNIX) as s:
    s.connect('/run/zerorepo-native-verify.sock')
    s.sendall((json.dumps(request) + '\\n').encode())
    with s.makefile('rb') as stream:
        result = json.loads(stream.readline())
if request['action'] == 'wave':
    print(json.dumps(result))
else:
    print(result.get('message', ''))
    if 'check_dir' in result:
        print('Artifacts: ' + result['check_dir'])
    print('PASS' if result['status'] == 'pass' else 'FAIL')
    raise SystemExit(0 if result['status'] == 'pass' else 1)
'''


class ModelConnection:
    """Track real progress and consecutive connection errors from both sides of the relay."""

    def __init__(self):
        self.lock = threading.Lock()
        self.progress_at = 0.0
        self.reconnects = 0
        self.upstream_failures = 0
        self.upstream_error = None
        self.responded = False

    def observe_relay(self, event, status):
        with self.lock:
            if event in {'response', 'stream'}:
                self.progress_at = time.time()
                self.responded = True
                self.upstream_failures = 0
                self.upstream_error = None
            else:
                self.upstream_failures += 1
                self.upstream_error = (event, status)

    def observe_stdout(self, line):
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        kind = event.get('type')
        if kind == 'error' and str(event.get('message', '')).startswith('Reconnecting'):
            with self.lock:
                self.reconnects += 1
        elif kind in {'item.started', 'item.updated', 'item.completed', 'turn.completed'}:
            with self.lock:
                self.progress_at = time.time()
                self.reconnects = 0

    def snapshot(self, *, exited_with_error=False):
        with self.lock:
            if not self.reconnects and not self.upstream_failures:
                return self.progress_at, None
            failure = self.upstream_error or (
                'upstream_stream_interrupted' if self.responded else 'local_proxy_unreachable', None)
            kind, status = failure
            # An HTTP failure and Codex's reconnect for it may describe the same request.
            consecutive = max(self.reconnects, self.upstream_failures)
            if not exited_with_error and kind != 'upstream_auth_failed' and consecutive < MODEL_CONNECTION_RETRY_LIMIT:
                return self.progress_at, None
            return self.progress_at, {'kind': kind, 'http_status': status, 'consecutive_failures': consecutive}


@contextmanager
def verification_bridge(state: dict, environment: dict):
    attempt = Path(state['directory'])
    history = attempt / 'verification/history'
    lock = threading.Lock()

    def verify_current() -> dict:
        output = Path(tempfile.mkdtemp(prefix='check-', dir=history))
        candidate = attempt / 'workspace/rtl'
        if state.get('ablation_group'):
            from .ablation import _capture_rtl
            _capture_rtl(candidate, output / 'rtl')
            candidate = output / 'rtl'
        argv = [state['python'], str(SCRIPT), '_verify', state['task_descriptor'],
                str(candidate), str(output)]
        with (output / 'native_verifier.log').open('wb') as log:
            subprocess.run(argv, env=environment, cwd=output, stdout=log, stderr=subprocess.STDOUT)
        result = read_json(output / 'evaluation.json', {'status': 'tool_error', 'message': 'Verification did not complete'})
        if not result.get('budget_managed'):
            with (history / 'calls.jsonl').open('a') as stream:
                stream.write(json.dumps({'time': time.time(), 'output': str(output), 'status': result['status'],
                                         'source_fingerprint': result.get('source_fingerprint')}) + '\n')
        if state.get('benchmark') == 'realbench':
            result = public_evaluation(result, output)
        elif state.get('ablation_group'):
            from .verification import public_system_evaluation
            result = public_system_evaluation(result)
        else:
            result = {'status': result['status'], 'message': f"Verification status: {result['status']}"}
        return {**result, 'check_dir': output.name}

    class Request(StreamRequestHandler):
        def handle(self):
            from .wave import query

            self.request.settimeout(10)
            try:
                request = json.loads(self.rfile.readline(65537))
                if request['action'] == 'verify':
                    with lock:
                        result = verify_current()
                elif request['action'] == 'wave':
                    name = Path(request['check_dir'])
                    mode = request['mode']
                    output = history / name
                    if name != Path(name.name) or not name.name.startswith('check-') or output.is_symlink():
                        raise ValueError('Unknown verification check')
                    if not (output / 'evaluation.json').is_file() or mode not in {'signals', 'probe', 'first-divergence'}:
                        raise ValueError('Unrecognized verification check or waveform mode')
                    result = query(output, mode, request['signals'], request['time_range'],
                                   request['pattern'], max(1, min(1000, int(request['limit']))))
                else:
                    raise ValueError('Unknown verification request')
                self.wfile.write((json.dumps(result) + '\n').encode())
            except (KeyError, TypeError, ValueError, OSError):
                try:
                    self.wfile.write(b'{"status":"tool_error","message":"Invalid or interrupted verification request"}\n')
                except OSError:
                    pass

    with tempfile.TemporaryDirectory(prefix='rtl-native-verify-', dir='/tmp') as directory:
        address = Path(directory) / 'verify.sock'
        with ThreadingUnixStreamServer(str(address), Request) as server:
            server.daemon_threads = True
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .1}, daemon=True)
            thread.start()
            try:
                yield address
            finally:
                server.shutdown()
                thread.join()


@contextmanager
def isolated_experiment(state, config, launch):
    attempt = Path(state['directory'])
    workspace, inputs = attempt / 'workspace', attempt / 'input'
    env = launch['env']
    home = Path(env['CODEX_HOME'])
    native_repair = state.get('ablation_phase') == 'codex_repair'
    output = attempt / 'logs' / ('repair_final_message.txt' if native_repair else 'final_message.txt')
    output.touch(exist_ok=True)
    llm = config['llm']
    settings = provider_config(OpenAIConfig(model=llm['model'], api_key=llm.get('api_key'), base_url=llm.get('base_url')))
    provider = settings['model_provider']
    config_path = home / 'config.toml'
    try:
        local = tomllib.loads(config_path.read_text(encoding='utf-8'))
        relay = local['model_providers'][provider]
        if (local['model_provider'] != provider or relay['base_url'] != provider_bridge.BASE_URL
                or relay['env_key'] != API_KEY_ENV):
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError):
        raise provider_bridge.RelayConfigurationError('Experiment Codex config must use the local model relay') from None
    command = launch['command'].copy()
    command[command.index('--sandbox') + 1] = 'danger-full-access'
    command[command.index('sandbox_mode="workspace-write"')] = 'sandbox_mode="danger-full-access"'
    config_mounts = [(path, path) for path in (config_path, home / 'models.json') if path.is_file()]
    connection = ModelConnection()
    with ExitStack() as resources:
        mounts = config_mounts
        if native_repair or state.get('ablation_group') != 'ours_p_codex_gr':
            address = resources.enter_context(verification_bridge(state, env))
            mounts = [(address, VERIFY_SOCKET), *mounts]
        command, environment = resources.enter_context(provider_bridge.isolated_codex(
            command, provider=provider, base_url=settings['model_providers'][provider]['base_url'],
            model=llm['model'], api_key=llm.get('api_key'), offset=None, cwd=workspace, env=env,
            read_only=(inputs,), writable=(workspace, home, output, attempt / 'process.md'),
            mounts=mounts,
            observer=connection.observe_relay,
        ))
        yield command, environment, connection
