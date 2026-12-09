#!/usr/bin/env python3
"""Run a manual Codex task with only its workspace and the configured model API."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from zerorepo.experiments.config import load_config
from zerorepo.rtl_impl.codex_debug.provider import API_KEY_ENV, model_catalog, provider_config, provider_environment
from zerorepo.rtl_impl.codex_debug.provider_bridge import isolated_codex
from zerorepo.rtl_impl.codex_debug.runner import CodexDebugRunner, TASK_SOURCE_POLICY
from zerorepo.rtl_impl.debug_agent.config import OpenAIConfig


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', type=Path, required=True, help='Directory containing only the files for this task')
    parser.add_argument('--spec-dir', type=Path, help='Additional task specifications mounted read-only')
    parser.add_argument('--config', type=Path, default=ROOT / 'configs/zerorepo_config.yaml')
    parser.add_argument('--prompt', required=True)
    args = parser.parse_args()
    workspace = args.workspace.resolve(strict=True)
    spec = args.spec_dir.resolve(strict=True) if args.spec_dir else None
    for directory in filter(None, (workspace, spec)):
        if not directory.is_dir() or ROOT.is_relative_to(directory):
            parser.error('Choose the specific task directory instead of the repository or a parent directory')
    if spec and workspace.is_relative_to(spec):
        parser.error('The editable workspace must be outside the read-only specification directory')

    cfg = load_config(args.config)
    llm = cfg['llm']
    shared = OpenAIConfig(model=llm['model'], api_key=llm.get('api_key'), base_url=llm.get('base_url'),
                          reasoning_effort=llm.get('extra', {}).get('reasoning_effort'))
    settings = provider_config(shared)
    provider = settings['model_provider']
    base_url = settings['model_providers'][provider]['base_url']
    key = provider_environment(shared)[API_KEY_ENV]
    with tempfile.TemporaryDirectory(prefix='manual-codex-', dir='/tmp') as directory:
        home = Path(directory)
        catalog = model_catalog(settings)
        if catalog:
            (home / 'models.json').write_text(json.dumps(catalog))
            settings['model_catalog_json'] = str(home / 'models.json')
        settings.update(approval_policy='never', web_search='disabled',
                        features={'plugins': False, 'apps': False, 'multi_agent': False,
                                  'browser_use': False, 'computer_use': False})
        config_path = home / 'config.toml'
        config_path.write_text(CodexDebugRunner._serialize_toml(settings))
        mounts = [(path, path) for path in (config_path, home / 'models.json') if path.is_file()]
        if spec:
            mounts.append((spec, spec))
        program = cfg.get('rtl_debug', {}).get('codex_bin', 'codex')
        command = [program, 'exec', '--ignore-rules', '--sandbox', 'danger-full-access',
                   '--skip-git-repo-check', '--cd', str(workspace), '-']
        with isolated_codex(command, provider=provider, base_url=base_url, model=shared.model, api_key=key,
                            offset=2, cwd=workspace, env={**os.environ, 'CODEX_HOME': str(home)},
                            writable=(workspace, home), mounts=mounts) as (argv, env):
            prompt = f'Read the task specifications in {spec}.\n\n' if spec else ''
            return subprocess.run(argv, env=env, cwd=workspace, text=True,
                                  input=TASK_SOURCE_POLICY + '\n\n' + prompt + args.prompt).returncode


if __name__ == '__main__':
    raise SystemExit(main())
