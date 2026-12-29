"""Shared runtime boundary; importing it never loads planner/model code."""
PLANNING_VERSION = 'planning_compact_v3'
NATIVE_PLANNING_VERSION = 'planning_native_v2'
UPGRADE_FROM = 'planning_compact_v1'
MODULE_FLOW_VERSION = 'module_flow_v3'


class PlanningEnvironmentError(RuntimeError):
    """Recoverable infrastructure interruption, not an agent functional failure."""


class StructureUnavailable(PlanningEnvironmentError):
    """Compilation passed, but static structural facts are incomplete."""


def require_case_version(root, expected=PLANNING_VERSION):
    from pathlib import Path
    import json
    root = Path(root)
    marker = root / 'plan/state/planning_version.json'
    if marker.is_file():
        version = json.loads(marker.read_text()).get('version')
        if version == expected:return
        upgrade = marker.with_name('planner_upgrade.json')
        if expected == PLANNING_VERSION and upgrade.is_file():
            data = json.loads(upgrade.read_text())
            if version == data.get('from_version') == UPGRADE_FROM and data.get('to_version') == PLANNING_VERSION:
                return
    else:
        # main.py initializes KG before PlannerRunner.run(). This connection
        # state is infrastructure metadata, not evidence of a legacy plan.
        # Native module planning also materializes the public ChipVerilog
        # contract before it reaches this guard.  That contract is an input
        # boundary artifact, so it must not make a fresh case look legacy.
        bootstrap = root / 'plan/state/kg/rtl_kg_state.json'
        public_contract = root / 'plan/stage0/public_contract.json'
        allowed_bootstrap = {bootstrap, public_contract}
        if not any(path not in allowed_bootstrap for path in (root / 'plan').rglob('*.json')):
            return
    raise ValueError(f'Legacy planning case is read-only with {expected}; use the matching frozen runtime or a new output directory')


def require_batch_version(manifest):
    if not any(r['agent'] == 'zerorepo' for r in manifest.get('runs', [])):
        return
    if manifest.get('rtl_flow') == 'module' and manifest.get('rtl_flow_version') != MODULE_FLOW_VERSION:
        raise ValueError('Legacy ZeroRepo module batch is read-only with this runtime. Continue with '
                         'the matching module runtime or start a new batch.')
    expected = NATIVE_PLANNING_VERSION if manifest.get('planner_runtime') == 'codex' else PLANNING_VERSION
    if manifest.get('planning_version') != expected:
        raise ValueError(f'Legacy ZeroRepo batch is read-only with {PLANNING_VERSION}. Continue with '
                         'the frozen runtime matching the batch planning version or start a new batch.')
