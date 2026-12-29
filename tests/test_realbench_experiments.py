"""Module experiments: no model calls, including real worker and verifier processes."""
from collections import Counter
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from zerorepo.experiments import adapters
from zerorepo.experiments.cli import main
from zerorepo.experiments.common import ROOT, SCRIPT, atomic_json, read_json, tree_fingerprint
from zerorepo.experiments.config import discover_tasks, load_config, preflight
from zerorepo.experiments.realbench import snapshot, simulate, calibrate, parse_simulation, validate_snapshot, select_tasks, interfaces
from zerorepo.experiments.verification import verify


def test_preprocessed_interface_is_complete_and_rejects_changed_ports(tmp_path):
    from zerorepo.experiments.realbench import interface_ports
    from zerorepo.rtl_impl.module_planner.utils.compiler_check import compiler_binary

    (tmp_path / 'pins.vh').write_text('`define WIDTH 4\n')
    (tmp_path / 'original.sv').write_text(
        '`include "pins.vh"\nmodule dut(a, y); input [`WIDTH-1:0] a; output y; assign y = |a; endmodule\n')
    candidate = tmp_path / 'candidate.sv'
    candidate.write_text('module dut(input [3:0] a, output y); assign y = |a; endmodule\n')
    verilator = compiler_binary()
    expected = interface_ports(verilator, tmp_path, ['original.sv'], 'dut')
    assert set(expected) == {'a', 'y'}
    assert interface_ports(verilator, tmp_path, [candidate.name], 'dut') == expected
    candidate.write_text('module dut(input [2:0] a, output y); assign y = |a; endmodule\n')
    assert interface_ports(verilator, tmp_path, [candidate.name], 'dut') != expected


@pytest.mark.parametrize('source_error', [False, True])
def test_interface_preprocessing_retries_warning_exit_only(tmp_path, monkeypatch, source_error):
    from zerorepo.experiments.realbench import interface_ports

    calls = []

    def preprocess(argv, **kwargs):
        calls.append(argv)
        if '-Wno-fatal' in argv:
            return subprocess.CompletedProcess(argv, 0, 'module dut(input a, output y); endmodule\n', '')
        diagnostics = '%Warning-REDEFMACRO: BD_EMPTY was redefined\n%Error: Exiting due to 1 warning(s)\n'
        if source_error:
            diagnostics += '%Error: Define or directive not defined\n'
        return subprocess.CompletedProcess(argv, 1, '', diagnostics)

    monkeypatch.setattr(subprocess, 'run', preprocess)
    if source_error:
        with pytest.raises(ValueError, match='Define or directive not defined'):
            interface_ports('verilator', tmp_path, ['dut.v'], 'dut')
        assert len(calls) == 1
    else:
        assert set(interface_ports('verilator', tmp_path, ['dut.v'], 'dut')) == {'a', 'y'}
        assert len(calls) == 2 and '-Wno-fatal' not in calls[0] and '-Wno-fatal' in calls[1]


FAKE_VERILATOR = r'''import pathlib, sys, time
if '--version' in sys.argv:
    print('Verilator module-fixture'); raise SystemExit(0)
files = [pathlib.Path(x) for x in sys.argv[1:] if x.endswith(('.v','.sv'))]
text = '\n'.join(p.read_text() for p in files)
if '-E' in sys.argv:
    print(text); raise SystemExit(0)
if 'COMPILE_ERROR' in text:
    print('%Error: injected compile error',file=sys.stderr);raise SystemExit(1)
if 'WARN_FATAL' in text and '-Wno-fatal' not in sys.argv:
    print('%Warning: new tool warning\n%Error: Exiting due to 1 warning(s)',file=sys.stderr);raise SystemExit(1)
if 'STALL_COMPILE' in text:time.sleep(20)
print('%Warning: harmless fixture warning', file=sys.stderr)
if '--lint-only' in sys.argv:raise SystemExit(0)
obj=pathlib.Path('obj_dir');obj.mkdir(exist_ok=True)
fault='FAULT' in text
wave='$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! a $end\n$var wire 1 " y_ref $end\n$var wire 1 # y_dut $end\n$scope module top_module1 $end\n$var wire 1 ! a $end\n$var wire 1 # y $end\n$upscope $end\n$scope module good1 $end\n$var wire 1 ! a $end\n$var wire 1 " y $end\n$upscope $end\n$upscope $end\n$enddefinitions $end\n#0\n0!\n0"\n0#\n#5\n1!\n1"\n'+('0#' if fault else '1#')+'\n#10\n'
message=('total has 8 mismatches. First at time 5\ny has 8 mismatches. First at time 5\n' if fault else '')+'Hint: Total mismatched samples is '+('8' if fault else '0')+' out of 20 samples\nSimulation finished at 10 ps\n'
if 'NO_SUMMARY' in text:message='finished without checks'
top=sys.argv[sys.argv.index('--top')+1]
script=obj/('V'+top)
script.write_text('#!'+sys.executable+'\nfrom pathlib import Path\nimport time\n'+('time.sleep(20)\n' if 'STALL_SIM' in text else '')+'Path("wave.vcd").write_text('+repr(wave)+')\nprint('+repr(message)+')\n')
script.chmod(0o755)
'''


@pytest.fixture
def module_case(tmp_path):
    dataset = tmp_path / 'RealBench'
    dataset.mkdir()
    (dataset/'benchmark_info.py').write_text("benchmark_info={'aes':{'dut':[],'other':[]}}\n")
    for name in ('dut', 'other'):
        d=dataset/'aes'/name
        v=d/'verification';v.mkdir(parents=True)
        (d/(name+'.md')).write_text('Build module '+name+'. ![](figures/diagram.png)')
        (d/'figures').mkdir();(d/'figures/diagram.png').write_bytes(b'fixture-image')
        (v/(name+'_top.sv')).write_text(f'module {name}(input a, output y); assign y=a; endmodule\n')
        (v/(name+'_ref.sv')).write_text(f'module ref_{name}(input a, output y); assign y=a; endmodule\n')
        (v/(name+'_testbench.sv')).write_text(f'module tb; wire a,y_ref,y_dut; ref_{name} good1(a,y_ref); {name} top_module1(a,y_dut); endmodule\n')
        (v/(name+'_stimulus_gen.sv')).write_text('module stimulus_gen; endmodule\n')
        (v/'Makefile').write_text('VERILATOR_FLAGS += --binary --trace --timing -j 4 --top tb\n')
        (v/'helper.v').write_text('module fixed_helper(input a, output y); assign y=~a; endmodule\n')
        (v/'defs.v').write_text('`define FROZEN_CONSTANT 1\n')
    tools=tmp_path/'tools';tools.mkdir()
    binary=tools/'verilator';binary.write_text('#!'+sys.executable+'\n'+FAKE_VERILATOR);binary.chmod(0o755)
    tasks=discover_tasks(dataset,'realbench')
    task=tasks['dut']
    desc={**task,**snapshot(task,tmp_path/'public',tmp_path/'private'),
          'snapshot':str(tmp_path/'public'),'toolchain_bin':str(tools)}
    desc['input_fingerprint']=tree_fingerprint(tmp_path/'public')
    desc['calibration']=calibrate(desc,tmp_path/'cache')
    descriptor=tmp_path/'descriptor.json';atomic_json(descriptor,desc)
    generated=tmp_path/'generated';generated.mkdir()
    (generated/'dut.v').write_text('module dut(input a, output y); assign y=a; endmodule\n')
    agent=tmp_path/'agent.py'
    agent.write_text('''import json,os,subprocess,sys,time
from pathlib import Path
rtl,spec,verify=map(Path,sys.argv[1:4]); name=spec.stem
with open(os.environ['EVENTS'],'a') as f:f.write(json.dumps({'event':'start','task':name,'time':time.time()})+'\\n')
assert not any('assign y=' in p.read_text() for p in spec.parent.rglob('*.v'))
context=json.loads((spec.parent/'task_context.json').read_text());assert context['top_module']==name
text='module '+name+'(input a,output y); assign y=a; endmodule\\n'
(rtl/(name+'.v')).write_text(text+'//FAULT')
subprocess.run([sys.executable,str(verify),str(rtl)],check=False)
(rtl/(name+'.v')).write_text(text)
subprocess.run([sys.executable,str(verify),str(rtl)],check=True)
with open(os.environ['EVENTS'],'a') as f:f.write(json.dumps({'event':'end','task':name,'time':time.time()})+'\\n')
print('修复轮数: 1')
''')
    config={'llm':{'model':'deepseek-flash','api_key':'test-key','provider':'openai','base_url':'https://api.deepseek.com'},
            'rtl_debug':{'enabled':False},'experiments':{'toolchain_bin':str(tools), 'agents':{
                'fake':{'command':['{python}',str(agent),'{rtl_dir}','{spec}','{verify_script}'],
                        'env':{'EVENTS':str(tmp_path/'events.jsonl')}}}}}
    config_path=tmp_path/'config.yaml';config_path.write_text(yaml.safe_dump(config))
    return dict(root=tmp_path,dataset=dataset,tasks=tasks,descriptor=descriptor,desc=desc,
                generated=generated,tools=tools,config=config_path,output=tmp_path/'output')


def test_conditional_interfaces_preserve_guards_and_exclude_implementation():
    text = '''module dut(a, y
`ifdef EXTRA
, extra
`endif
);
input a; output y;
`ifdef EXTRA
input extra;
`endif
`ifdef FAST
parameter MODE=1;
`elsif SLOW
parameter MODE=2;
`else
parameter MODE=3;
`endif
`ifdef IMPLEMENTATION_ONLY
assign y = a;
`else `ifdef NESTED_IMPLEMENTATION
assign y = ~a;
`endif
`endif
function hidden; input secret; hidden=secret; endfunction
endmodule'''
    frame = interfaces(text)['dut']
    assert 'input a;' in frame and 'output y;' in frame
    assert '`ifdef EXTRA\ninput extra;\n`endif' in frame
    assert '`ifdef FAST\nparameter MODE=1;\n`elsif SLOW\nparameter MODE=2;\n`else\nparameter MODE=3;\n`endif' in frame
    assert not any(word in frame for word in ['IMPLEMENTATION_ONLY', 'assign', 'hidden', 'secret'])


def test_public_snapshot_boundary_and_original_images(module_case):
    c=module_case
    assert c['desc']['calibration']['status']=='pass'
    public=Path(c['desc']['snapshot'])
    assert (public/'figures/diagram.png').is_file()
    assert 'assign' not in (public/'dut.md').read_text()
    assert 'assign' not in (public/'task_context.json').read_text()
    assert not list(public.rglob('*_ref.sv'))
    assert (public/'defs.v').read_text()=='`define FROZEN_CONSTANT 1\n'
    assert c['desc']['external_modules']==['fixed_helper']


def test_loader_lists_all_local_realbench_modules():
    from zerorepo.config.paths import realbench_root
    root=realbench_root()
    tasks=discover_tasks(root,'realbench')
    assert len(tasks)==60
    assert {family:sum(t['family']==family for t in tasks.values()) for family in ('aes','sdc','e203_hbirdv2')}=={'aes':6,'sdc':14,'e203_hbirdv2':40}
    selected, order=select_tasks(tasks,['sdc_controller_top'])
    assert list(selected)==order==[name for name,t in tasks.items() if t['family']=='sdc']
    assert len(order)==14 and order[-1]=='sdc_controller'
    assert select_tasks(tasks,['sdc'])[1]==order
    for root,count in [('aes_cipher_top',4),('aes_inv_cipher_top',5),('e203_cpu_top',40),
                       ('e203_ifu',6),('e203_exu_alu',8)]:
        selected,order=select_tasks(tasks,[root])
        assert len(selected)==count and order==list(selected)
        assert root in selected
        assert select_tasks(tasks,['module:'+root])==({root:tasks[root]},None)
    assert 'e203_cpu' in select_tasks(tasks,['e203_cpu_top'])[0]
    selected,order=select_tasks(tasks,['sdc_controller_top','aes_cipher_top','aes_inv_cipher_top','e203_cpu_top'])
    assert len(selected)==len(order)==60


def test_system_groups_include_transitive_tasks_and_skip_fixed_dependencies():
    graph={'aes_sbox':[], 'aes_rcon':[], 'aes_inv_sbox':[],
           'aes_key_expand_128':['aes_sbox','aes_rcon'],
           'aes_cipher_top':['aes_key_expand_128','aes_sbox','external_fixed'],
           'aes_inv_cipher_top':['aes_key_expand_128','aes_inv_sbox']}
    tasks={name:{'family':'aes','dependencies':deps} for name,deps in graph.items()}
    positive=['aes_sbox','aes_rcon','aes_key_expand_128','aes_cipher_top']
    inverse=['aes_sbox','aes_rcon','aes_inv_sbox','aes_key_expand_128','aes_inv_cipher_top']
    assert select_tasks(tasks,['aes_cipher_top'])[1]==positive
    assert select_tasks(tasks,['aes_inv_cipher_top'])[1]==inverse
    assert list(select_tasks(tasks,['aes'])[0])==list(tasks)
    assert select_tasks(tasks,['module:aes_cipher_top'])==({'aes_cipher_top':tasks['aes_cipher_top']},None)
    assert len(select_tasks(tasks,['aes_cipher_top','aes_inv_cipher_top'])[0])==6
    with pytest.raises(ValueError,match='module:missing'):select_tasks(tasks,['module:missing'])


def test_group_expansion_dry_run_and_duplicate_selection(module_case,capsys):
    c=module_case
    selected,order=select_tasks(c['tasks'],['dut','aes','other'])
    assert list(selected)==order==['dut','other']
    assert select_tasks(c['tasks'],['all'])==(c['tasks'],None)
    assert select_tasks(c['tasks'],['other','dut'])[1] is None
    with pytest.raises(ValueError,match='all by itself'):select_tasks(c['tasks'],['all','aes'])
    with pytest.raises(ValueError,match='Unknown tasks'):select_tasks(c['tasks'],['missing_group'])
    assert main(['run','--benchmark','realbench','--dataset',str(c['dataset']), '--tasks','aes',
                 '--agents','fake','--repeats','3','--concurrency-per-task','2',
                 '--config',str(c['config']),'--output-root',str(c['output']),'--dry-run','--json'])==0
    report=json.loads(capsys.readouterr().out)
    assert report['task_order']==['dut','other'] and report['total']==6
    assert report['maximum_total_concurrency']==1 and report['module_attempt_limit']==3
    assert [r['task'] for r in report['runs']]==['dut']*3+['other']*3
    assert not c['output'].exists()
    assert main(['run','--benchmark','realbench','--dataset',str(c['dataset']), '--tasks','module:dut',
                 '--agents','fake','--config',str(c['config']),'--output-root',str(c['output']),'--dry-run','--json'])==0
    report=json.loads(capsys.readouterr().out)
    assert report['task_order'] is None and report['total']==5
    assert report['module_attempt_limit']==5 and report['stop_after_first_pass']


def test_nonmutating_dry_run_and_default_global_limit(module_case,capsys):
    c=module_case
    before=tree_fingerprint(c['dataset'])
    assert main(['run','--benchmark','realbench','--dataset',str(c['dataset']), '--tasks','all',
                 '--agents','fake','--config',str(c['config']),'--output-root',str(c['output']), '--dry-run','--json'])==0
    report=json.loads(capsys.readouterr().out)
    assert report['max_active_runs']==5
    assert report['benchmark']=='realbench'
    assert not c['output'].exists()
    assert before==tree_fingerprint(c['dataset'])
    assert main(['run','--benchmark','realbench','--dataset',str(c['dataset']), '--tasks','all',
                 '--agents','fake','--config',str(c['config']),'--repeats','6',
                 '--output-root',str(c['output']),'--dry-run'])==2
    assert '--repeats must be <= 5' in capsys.readouterr().err
    assert not c['output'].exists()


def test_blocked_unstarted_runs_resume_without_new_attempts(module_case):
    from zerorepo.experiments.runner import create_batch
    from zerorepo.experiments.continuation import continuation_plan
    c = module_case
    config = load_config(c['config'])
    report = {'agents': {'fake': {'errors': []}}, 'tasks': {'dut': {'errors': []}},
              'toolchain_bin': str(c['tools'])}
    batch, _ = create_batch(c['config'], config, {'dut': c['tasks']['dut']}, ['fake'], 2, 1,
        c['output'], report, .05, 100, None)
    manifest = read_json(batch/'manifest.json')
    states = [read_json(Path(r['directory'])/'experiment.json') for r in manifest['runs']]
    states[0]['execution_status'] = 'blocked'
    states[1].update(execution_status='completed', evaluation_status='fail')
    before = tree_fingerprint(batch)
    plan = continuation_plan(batch, manifest, states, config)
    assert len(plan) == 1 and plan[0]['run_id'] == states[0]['run_id']
    assert plan[0]['directory'] == states[0]['directory'] and not plan[0]['started']
    assert tree_fingerprint(batch) == before


def test_adaptive_module_progress_preserves_dispatch_diagnostics(tmp_path):
    from zerorepo.experiments.cli import native_module_progress

    state = dict(planner_runtime="codex", rtl_flow="module", native_method="adaptive_v2",
                 task="dut", directory=str(tmp_path))
    root = tmp_path/"workspace"
    atomic_json(root/"plan/stage4/planning_gate_report.json", {"plan_revision": "rev"})
    atomic_json(root/"plan/revisions/rev/plan.json", {"indices": {"dut": ["a", "b"]}})
    atomic_json(root/"plan/state/native/progress.json", {"module": "dut", "granularity": "group"})
    rows = {"a": {"status": "accepted"}}
    atomic_json(root/"generate/metadata/fragments/dut.json", rows)
    progress = native_module_progress(state)
    assert (progress["stage"], progress["accepted"], progress["total"]) == ("stage5", 1, 2)
    rows["b"] = {"status": "pending", "budget_exhausted": True,
                 "dispatch_failure": {"started_at": 1, "seconds": 90}}
    atomic_json(root/"generate/metadata/fragments/dut.json", rows)
    progress = native_module_progress(state)
    assert progress["budget_blocked"] == ["b"] and progress["granularity"] == "group"
    assert progress["last_dispatch_failure"]["seconds"] == 90


def test_adaptive_worker_resumes_degraded_module_through_final_verification(module_case, monkeypatch):
    import shutil
    import signal
    import time
    from dataclasses import dataclass
    from test_rtl_workflow import FakeRTL
    from zerorepo.experiments import runner, native_module_repair
    from zerorepo.experiments.config import module_config
    from zerorepo.experiments.continuation import continuation_plan, queue_continuation
    from zerorepo.rtl_impl.module_planner.workflow import NativePlannerRunner
    from zerorepo.rtl_impl.debug_agent import system_debug_runner

    c = module_case
    config = load_config(c["config"])
    report = {"agents": {"zerorepo": {"errors": []}}, "tasks": {"dut": {"errors": []}},
              "toolchain_bin": str(c["tools"])}
    batch, credentials = runner.create_batch(c["config"], config, {"dut": c["tasks"]["dut"]}, ["zerorepo"],
        1, 1, c["output"], report, .05, 100, None, rtl_flow="module")
    for key, value in credentials.items():
        monkeypatch.setenv(key, value)
    manifest = read_json(batch/"manifest.json")
    root = Path(manifest["runs"][0]["directory"])
    path = root/"experiment.json"
    state = read_json(path)
    public = root/"input/rtl_dataset/dut"
    workspace = root/"workspace"
    (workspace/"generate/rtl").mkdir(parents=True)
    shutil.copy2(public/"defs.v", workspace/"generate/rtl")
    planner = NativePlannerRunner(output_root=workspace, runtime=FakeRTL(invalid="coverage"),
                                  settings=module_config(config)["rtl_module_planner"])
    planner.run(dict(task_id="dut", spec_md_files=[str(public/"dut.md")], required_top_module="dut",
                     rtl_flow="module", module_task_context=read_json(public/"task_context.json")),
                end_stage="stage6", run_system_debug=False)
    state.update(execution_status="error", evaluation_status="generation_incomplete", exit_code=0,
                 started_at=time.time()-10, duration_seconds=10)
    atomic_json(path, state)
    plan = continuation_plan(batch, manifest, [state], config, recover_native=True)
    assert plan[0]["phase"] == "final_verification"
    queue_continuation(batch, [state], plan, recover_native=True)

    @dataclass
    class Report:
        generated_dir: str
        status: str = "fixed"

    class Debug:
        codex_validation_trials = 1
        def __init__(self, **kwargs):
            self.debug_root = workspace/"debug/system"
            assert kwargs["config"].max_trials == 30

        def run_system(self, **kwargs):
            assert kwargs["force_repair"]
            assert json.loads(kwargs["contract_json"])["responsibility_trace"]["boundary_only"] == "dut"
            candidate = self.debug_root/"dut/merged"
            shutil.copytree(kwargs["candidate_root"], candidate)
            (candidate/"dut.v").write_text("module dut(input a, output y); assign y=a; endmodule\n")
            return Report(str(candidate))

    monkeypatch.setattr(system_debug_runner, "SystemDebugRunner", Debug)
    real_process = runner.run_process
    def execute(command, **kwargs):
        if "_native_module_repair" in command:
            return native_module_repair.repair(path), ""
        assert "_verify" in command
        return real_process(command, **kwargs)
    monkeypatch.setattr(runner, "run_process", execute)
    monkeypatch.setattr(signal, "signal", lambda *a: None)
    result = runner.worker(path)
    final = read_json(path)
    assert result == 0, final["reason"]
    assert final["evaluation_status"] == final["benchmark_status"] == "pass"
    assert final["repair_rounds_used"] == 1 and final["elapsed_before_resume"] == 10
    assert final["initial_rtl_fingerprint"] != final["final_rtl_fingerprint"]


@pytest.mark.parametrize("limit", [7, 30])
def test_adaptive_module_batch_and_preview(module_case, monkeypatch, capsys, limit):
    from zerorepo.experiments import cli
    from zerorepo.experiments.common import config_fingerprint
    from zerorepo.experiments.runner import make_attempt

    c = module_case
    raw = yaml.safe_load(c["config"].read_text())
    raw["rtl_debug"]["max_trials"] = limit
    c["config"].write_text(yaml.safe_dump(raw))
    config = load_config(c["config"])
    def check(effective, tasks, agents):
        assert effective["rtl_module_planner"]["method"] == "adaptive_v2"
        assert effective["rtl_module_planner"]["include_spec_images"] is False
        return {"agents": {"zerorepo": {"errors": []}}, "tasks": {"dut": {"errors": []}},
                "toolchain_bin": str(c["tools"])}
    monkeypatch.setattr(cli, "preflight", check)
    monkeypatch.setattr(cli, "schedule", lambda *args, **kwargs: 0)
    args = ["run", "--benchmark", "realbench", "--dataset", str(c["dataset"]), "--tasks", "module:dut",
            "--config", str(c["config"]), "--repeats", "1", "--output-root", str(c["output"])]
    assert main([*args, "--dry-run", "--json"]) == 0
    preview, = json.loads(capsys.readouterr().out)["runs"]
    assert preview["rtl_flow"] == "module" and preview["max_repair_rounds"] == limit
    assert main([*args, "--rtl-flow", "module"]) == 0
    batch = next((c["output"]/"_batches").iterdir())
    manifest = read_json(batch/"manifest.json")
    assert manifest["config_fingerprint"] == config_fingerprint(config)
    assert main(["status", "--batch", str(batch)]) == 0
    assert "method=adaptive_v2" in capsys.readouterr().out
    record, = manifest["runs"]
    assert record["run_id"] == preview["run_id"] == "dut--adaptive_v2--001"
    assert record["agent"] == "zerorepo" and "native_comparison" not in manifest
    for attempt in (1, 2):
        if attempt == 2:
            make_attempt(batch, manifest, record, config, manifest["preflight"])
        directory = Path(record["directory"])
        state = read_json(directory/"experiment.json")
        assert state["max_repair_rounds"] == limit and state["native_method"] == "adaptive_v2"
        launch = adapters.prepare(state, config)
        assert "--generate" in launch["command"] and "--rtl-flow" in launch["command"]
        effective = yaml.safe_load((directory/"runtime/config.yaml").read_text())
        assert effective["rtl_module_planner"]["method"] == "adaptive_v2"
        assert effective["rtl_debug"]["max_trials"] == limit
        assert f"{limit} 轮修复" in (directory/"prompt.txt").read_text()
        assert "planning_sources" in read_json(directory/"input/rtl_dataset/dut/task_context.json")


@pytest.mark.parametrize('agent',['zerorepo','codex','claude_code'])
@pytest.mark.parametrize('configured_trials',[30,7])
def test_builtin_module_adapters_no_model_requests(module_case,agent,configured_trials):
    c=module_case
    from zerorepo.experiments.runner import create_batch
    config=load_config(c['config'])
    config.setdefault('rtl_debug',{})['max_trials']=configured_trials
    report={'agents':{agent:{'errors':[]}},'tasks':{'dut':{'errors':[]}},'toolchain_bin':str(c['tools'])}
    batch,_=create_batch(c['config'],config,{'dut':c['tasks']['dut']},[agent],1,1,c['output'],report,.05,100,None)
    manifest=read_json(batch/'manifest.json');state=read_json(Path(manifest['runs'][0]['directory'])/'experiment.json')
    prepared=adapters.prepare(state,config)
    prompt=(Path(state['directory'])/'prompt.txt').read_text()
    assert 'RealBench 模块 `dut`' in prompt and 'wave' in prompt
    assert 'external_modules' in prompt and '15 轮' in prompt and '30 轮' not in prompt
    if agent=='zerorepo':
        assert '--rtl-task-context' in prepared['command']
        assert prepared['env']['ZEROREPO_RTL_MODULE_DESCRIPTOR']==state['task_descriptor']
        assert (Path(state['directory'])/'runtime/oracle/system_task/dut/verify_test/dut_testbench.sv').exists()
        runtime=yaml.safe_load((Path(state['directory'])/'runtime/config.yaml').read_text())
        assert runtime['rtl_debug']['max_trials']==min(15,configured_trials)
        assert config['rtl_debug']['max_trials']==configured_trials


@pytest.mark.parametrize('text,exit_code,status',[
    ('total has 8 mismatches. First at time 5\nHint: Total mismatched samples is 8 out of 20 samples\nSimulation finished at 10 ps',0,'fail'),
    ('Hint: Total mismatched samples is 0 out of 20 samples\nSimulation finished at 10 ps',0,'pass'),
    ('Hint: Total mismatched samples is 0 out of 20 samples\nSimulation finished at 10 ps',1,'fail'),
    ('everything looks good',0,'inconclusive'),
    ('Hint: Total mismatched samples is 0 out of 0 samples\nSimulation finished at 10 ps',0,'inconclusive'),
    ('Hint: Total mismatched samples is 0 out of 20 samples',0,'inconclusive'),
    ('clk_aon has 20 mismatches. First at time 5\nHint: Total mismatched samples is 0 out of 20 samples\nSimulation finished at 10 ps',0,'fail'),
])
def test_strict_function_verdict(text,exit_code,status):
    assert parse_simulation(text,exit_code)['status']==status


def test_incomplete_sample_count_is_not_pass():
    text='Hint: Total mismatched samples is 0 out of 1 samples\nSimulation finished at 10 ps'
    assert parse_simulation(text,0,20)['status']=='inconclusive'


def test_verification_rejects_fixed_modules_and_changed_resources(module_case):
    c=module_case
    (c['generated']/'bad.v').write_text('module fixed_helper; endmodule')
    assert verify(c['descriptor'],c['generated'],c['root']/'conflict')['failure_kind']=='submission'
    assert 'bad.v' in read_json(c['root']/'conflict/source_manifest.json')['generated_files']
    (Path(c['desc']['oracle_snapshot'])/'helper.v').write_text('changed')
    assert verify(c['descriptor'],c['generated'],c['root']/'tampered')['status']=='tool_error'


def test_public_input_tampering_blocks(module_case):
    c=module_case
    (Path(c['desc']['snapshot'])/'dut.md').write_text('modified')
    with pytest.raises(ValueError,match='snapshot changed'):validate_snapshot(c['desc'])


@pytest.mark.parametrize('marker,kind,status',[
    ('','', 'pass'),('FAULT','function','fail'),('COMPILE_ERROR','compile','fail'),
    ('NO_SUMMARY','incomplete_simulation','inconclusive'),
    ('STALL_SIM','simulation_timeout','tool_error'),('STALL_COMPILE','compile_timeout','tool_error')])
def test_backend_outcomes_and_evidence(module_case,marker,kind,status):
    c=module_case
    with (c['generated']/'dut.v').open('a') as f:f.write('//'+marker)
    desc={**c['desc'],'simulation_timeout':.1 if marker=='STALL_SIM' else 2,
          'compile_timeout':.1 if marker=='STALL_COMPILE' else 30}
    result=simulate(desc,c['generated'],c['root']/'check')
    assert result['status']==status
    if kind:assert result['failure_kind']==kind
    assert (c['root']/'check/evaluation.json').exists()
    if marker in ('','FAULT'):
        assert (c['root']/'check/wave.vcd').is_file()
        assert read_json(c['root']/'check/trace_report.json')['vcd_timescale']=='1ns'


def test_wave_queries_are_read_only(module_case):
    from zerorepo.experiments.wave import query
    c=module_case
    (c['generated']/'dut.v').write_text('module dut(input a,output y);assign y=a;endmodule //FAULT')
    simulate(c['desc'],c['generated'],c['root']/'check')
    before=tree_fingerprint(c['root']/'check')
    assert query(c['root']/'check','signals',[])['status']=='ok'
    assert query(c['root']/'check','probe',['tb.y_dut'],[0,10])['status']=='ok'
    divergence=query(c['root']/'check','first-divergence',[])
    assert divergence['status'] in {'ok','stable_values_match_but_tb_edge_mismatch'}
    assert before==tree_fingerprint(c['root']/'check')


def test_scheduler_global_limit_repair_and_independent_final_check(module_case):
    c=module_case
    command=[sys.executable,str(SCRIPT),'run','--benchmark','realbench','--dataset',str(c['dataset']),
             '--tasks','all','--agents','fake','--repeats','2','--concurrency-per-task','2',
             '--max-active-runs','2','--config',str(c['config']),'--output-root',str(c['output']),'--poll-interval','.05']
    proc=subprocess.run(command,cwd=ROOT,text=True,capture_output=True,timeout=120)
    assert proc.returncode==0,proc.stdout+proc.stderr
    batch=next((c['output']/'_batches').iterdir());manifest=read_json(batch/'manifest.json')
    assert manifest['max_active_runs']==2
    active=peak=0
    for item in map(json.loads,(c['root']/'events.jsonl').read_text().splitlines()):
        active+=1 if item['event']=='start' else -1;peak=max(peak,active)
    assert peak==2 and active==0
    states=[read_json(Path(r['directory'])/'experiment.json') for r in manifest['runs']]
    assert Counter(s['execution_status'] for s in states)=={'completed':2,'skipped':2}
    for state in (s for s in states if s['execution_status']=='completed'):
        assert state['initial_evaluation_status']=='fail'
        assert state['evaluation_status']=='pass'
        assert state['verification_calls']==2
        assert Path(state['evaluation_file']).is_file()
        assert state['benchmark']=='realbench' and state['family']=='aes'
    for state in (s for s in states if s['execution_status']=='skipped'):
        assert state.get('started_at') is None and state['evaluation_status']=='not_run'
    assert main(['watch','--batch',str(batch),'--interval','.05'])==0
    original=Path(manifest['runs'][0]['directory'])
    fingerprint=tree_fingerprint(original)
    assert main(['retry','--batch',str(batch)])==0
    assert fingerprint==tree_fingerprint(original)


def test_module_attempts_are_serial_and_agent_passes_are_independent(module_case):
    c=module_case
    config=yaml.safe_load(c['config'].read_text())
    config['experiments']['agents']['second']=deepcopy(config['experiments']['agents']['fake'])
    c['config'].write_text(yaml.safe_dump(config))
    agent=c['root']/'agent.py'
    agent.write_text('''import sys
from pathlib import Path
rtl, spec, _ = map(Path, sys.argv[1:4])
attempt = rtl.parents[2].name
agent = rtl.parents[5].name
name = spec.stem
fault = agent == 'fake' and name == 'dut' and attempt == 'run_001'
fault = fault or (agent == 'second' and name == 'other')
(rtl / (name + '.v')).write_text(f'module {name}(input a,output y); assign y=a; endmodule' + (' //FAULT' if fault else ''))
''')
    assert main(['run','--benchmark','realbench','--dataset',str(c['dataset']), '--tasks','aes',
                 '--agents','fake','second','--concurrency-per-task','4','--max-active-runs','4',
                 '--config',str(c['config']),'--output-root',str(c['output']),'--poll-interval','.05'])==1
    batch=next((c['output']/'_batches').iterdir())
    manifest=read_json(batch/'manifest.json')
    assert manifest['task_order']==['dut','other'] and manifest['module_attempt_limit']==5
    summary=read_json(batch/'summary.json')
    outcomes={(r['task'],r['agent']):r for r in summary['module_results']}
    assert {key:(r['status'],r['attempts_started']) for key,r in outcomes.items()}=={
        ('dut','fake'):('pass',2),('dut','second'):('pass',1),
        ('other','fake'):('pass',1),('other','second'):('fail',5),
    }
    started=[s for s in summary['runs'] if s.get('started_at') is not None]
    assert max(s['ended_at'] for s in started if s['task']=='dut') <= min(s['started_at'] for s in started if s['task']=='other')
    for key in outcomes:
        attempts=[s for s in started if (s['task'],s['agent'])==key]
        assert all(a['ended_at'] <= b['started_at'] for a,b in zip(attempts,attempts[1:]))
    assert summary['execution_counts']=={'completed':9,'skipped':11}
    assert main(['retry','--batch',str(batch)])==2
    assert read_json(batch/'manifest.json')==manifest


@pytest.mark.parametrize("parallelism", [1, 5])
def test_round_robin_attempts_every_module_before_retrying_failures(module_case, capsys, parallelism):
    c = module_case
    (c['root'] / 'agent.py').write_text('''import sys
import time
from pathlib import Path
rtl, spec, _ = map(Path, sys.argv[1:4])
name = spec.stem
if name == 'dut':
    time.sleep(1)
fault = ' //FAULT' if name == 'other' and rtl.parents[2].name == 'run_001' else ''
(rtl / (name + '.v')).write_text(f'module {name}(input a, output y); assign y=a; endmodule' + fault)
''')
    command = [
        '--benchmark', 'realbench', '--dataset', str(c['dataset']),
        '--tasks', 'module:other', 'module:dut', '--agents', 'fake', '--repeats', '3',
        '--round-robin', '--max-active-runs', str(parallelism),
        '--config', str(c['config']), '--output-root', str(c['output']),
        '--poll-interval', '.05',
    ]
    assert main(['run', *command, '--dry-run', '--json']) == 0
    preview = json.loads(capsys.readouterr().out)
    expected = ['other--fake--001', 'dut--fake--001', 'other--fake--002',
                'dut--fake--002', 'other--fake--003', 'dut--fake--003']
    assert preview['round_robin'] and preview['maximum_total_concurrency'] == min(parallelism, 2)
    assert [r['run_id'] for r in preview['runs']] == expected

    assert main(['run', *command]) == 0
    batch = next((c['output'] / '_batches').iterdir())
    manifest = read_json(batch / 'manifest.json')
    assert manifest['round_robin'] and manifest['task_order'] == ['other', 'dut']
    summary = read_json(batch / 'summary.json')
    started = sorted((r for r in summary['runs'] if r.get('started_at')), key=lambda r: r['started_at'])
    assert [r['run_id'] for r in started] == expected[:3]
    assert [r['evaluation_status'] for r in started] == ['fail', 'pass', 'pass']
    first, second, retry = started
    if parallelism == 1:
        assert first['ended_at'] <= second['started_at']
    else:
        assert second['started_at'] < first['ended_at']
    assert max(first['ended_at'], second['ended_at']) <= retry['started_at']
    assert summary['execution_counts'] == {'completed': 3, 'skipped': 3}


@pytest.mark.parametrize('exhaust_budget',[False,True,'pass','final_fail'])
def test_builtin_adapters_execute_fake_agents_and_repair(module_case,exhaust_budget):
    """Exercise the actual argv/stdin/env paths without invoking any model CLI."""
    c=module_case
    wrapper=c['root']/'fake_native_agent'
    wrapper.write_text('#!'+sys.executable+'''\nimport json,os,subprocess,sys,time
from pathlib import Path
if '--version' in sys.argv:
    print('fake native agent');raise SystemExit(0)
if '--help' in sys.argv:
    print('--bare --ignore-user-config');raise SystemExit(0)
zero=len(sys.argv)>1 and Path(sys.argv[1]).name=='main.py'
native=zero or '--bare' in sys.argv or 'exec' in sys.argv[1:2]
if not native:
    os.execv(REAL_PYTHON,[REAL_PYTHON,*sys.argv[1:]])
workspace=Path.cwd();attempt=workspace.parent
if zero:
    assert '--rtl-task-context' in sys.argv
    context=Path(sys.argv[sys.argv.index('--rtl-task-context')+1])
    assert os.environ['ZEROREPO_RTL_MODULE_DESCRIPTOR']
    rtl=workspace/'generate/rtl'
else:
    prompt=sys.stdin.read()
    assert 'external_modules' in prompt and 'wave' in prompt
    context=next((attempt/'input/rtl_dataset').glob('*/task_context.json'))
    rtl=workspace/'rtl'
    if '--bare' in sys.argv:
        assert os.environ['CLAUDE_CONFIG_DIR'].startswith(str(attempt))
    else:
        assert os.environ['CODEX_HOME'].startswith(str(attempt))
data=json.loads(context.read_text());name=data['top_module']
assert not list(context.parent.rglob('*_ref.sv'))
assert 'assign' not in context.read_text()
rtl.mkdir(parents=True,exist_ok=True)
text='module '+name+'(input a,output y);assign y=a;endmodule\\n'
target=rtl/(name+'.v')
verify=[REAL_PYTHON,str(attempt/'input/verify.py'),str(rtl)]
if EXHAUST_MODE:
    child=workspace/'delayed_child.py'
    child.write_text('import time;from pathlib import Path;time.sleep(60);Path('+repr(str(workspace/'child_survived'))+').touch()')
    subprocess.Popen([REAL_PYTHON,str(child)],start_new_session=True)
    if EXHAUST_MODE=='final_fail':
        target.write_text(text+'//FAULT 0')
        subprocess.run(verify)
        target.write_text(text+'//FAULT 1')
        raise SystemExit(0)
    for i in range(20):
        target.write_text(text+('//last permitted pass' if EXHAUST_MODE=='pass' and i==1 else '//FAULT '+str(i)))
        subprocess.run(verify)
    (workspace/'agent_survived').touch()
    time.sleep(60)
    raise SystemExit(0)
target.write_text(text+'//FAULT')
assert subprocess.run(verify).returncode==1
target.write_text(text)
assert subprocess.run(verify).returncode==0
print(json.dumps({'type':'result','subtype':'success','result':'修复轮数: 1'}))
'''.replace('REAL_PYTHON',repr(sys.executable)).replace(
        'EXHAUST_MODE',repr(exhaust_budget if isinstance(exhaust_budget,str) else ('1' if exhaust_budget else ''))))
    wrapper.chmod(0o755)
    raw=yaml.safe_load(c['config'].read_text())
    # This stub implements the legacy mutable-RTL submission protocol, without a native handoff.
    raw['rtl_module_planner'] = {'runtime': 'legacy'}
    raw['experiments']['python']=str(wrapper)
    raw['experiments']['agents']={name:{'binary':str(wrapper)} for name in ('codex','claude_code')}
    c['config'].write_text(yaml.safe_dump(raw))
    if exhaust_budget:
        from zerorepo.experiments.runner import create_batch,schedule
        config=load_config(c['config'])
        tasks={'dut':c['tasks']['dut']};agents=['codex'] if isinstance(exhaust_budget,str) else ['zerorepo','codex','claude_code']
        report=preflight(config,tasks,agents)
        batch,credentials=create_batch(c['config'],config,tasks,agents,1,1,c['output'],report,.05,100,None)
        for record in read_json(batch/'manifest.json')['runs']:
            state=read_json(Path(record['directory'])/'experiment.json')
            ledger=Path(state['repair_budget_dir'])/'budget.json'
            data=read_json(ledger);data['max_repairs']=1;atomic_json(ledger,data)
            if exhaust_budget=='pass':
                # A queued legacy state gets bound when its new worker starts.
                state['task_descriptor']=state.pop('final_task_descriptor')
                for key in ('repair_budget_dir','candidate_submissions','max_repair_rounds','repair_rounds_used','repair_budget_exhausted'):
                    state.pop(key,None)
                atomic_json(Path(record['directory'])/'experiment.json',state)
        assert schedule(batch,credentials)==(0 if exhaust_budget=='pass' else 1)
    else:
        assert main(['run','--benchmark','realbench','--dataset',str(c['dataset']), '--tasks','dut',
                     '--agents','zerorepo','codex','claude_code','--config',str(c['config']),
                     '--output-root',str(c['output']),'--poll-interval','.05','--max-active-runs','2'])==0
    batch=next((c['output']/'_batches').iterdir())
    records=read_json(batch/'manifest.json')['runs']
    assert {r['agent'] for r in records}==({'codex'} if isinstance(exhaust_budget,str) else {'zerorepo','codex','claude_code'})
    for record in records:
        directory=Path(record['directory'])
        state=read_json(directory/'experiment.json')
        if record['repeat'] > 1:
            assert state['execution_status']=='skipped' and state.get('started_at') is None
            continue
        if exhaust_budget:
            assert state['execution_status']==('completed' if exhaust_budget=='pass' else 'repair_budget_exhausted'), state['reason']
            assert state['stop_reason']=='repair_budget_exhausted'
            assert state['evaluation_status']==('pass' if exhaust_budget=='pass' else 'fail')
            assert state['candidate_submissions']==2 and state['repair_rounds_used']==1
            assert not (directory/'workspace/agent_survived').exists()
            child = directory/'workspace/delayed_child.py'
            assert child.is_file()
            for argv in Path('/proc').glob('[0-9]*/cmdline'):
                try:
                    active = os.fsencode(child) in argv.read_bytes().split(b'\0')
                except OSError:
                    continue
                assert not active, f'Verification budget left a live agent child: {argv}'
            assert ('//last permitted pass' if exhaust_budget=='pass' else '//FAULT 1') in (directory/'verification/final/rtl/dut.v').read_text()
            assert read_json(Path(state['evaluation_file']))['failure_kind']==(None if exhaust_budget=='pass' else 'function')
            continue
        assert state['execution_status']=='completed', state['reason']
        assert state['initial_evaluation_status']=='fail' and state['evaluation_status']=='pass'
        assert state['verification_calls']==2
        assert (directory/'verification/final/rtl/dut.v').exists()
        assert Path(state['evaluation_file']).exists()


def test_scoped_syntax_fixed_dependencies(module_case,monkeypatch):
    from zerorepo.experiments.module_context import syntax_checker
    c=module_case
    monkeypatch.setenv('ZEROREPO_RTL_MODULE_DESCRIPTOR',str(c['descriptor']))
    monkeypatch.setenv('TMPDIR',str(c['root']))
    passed,output=syntax_checker(str(c['generated']/'dut.v'),top_module='dut',support_files=[])
    assert passed
    assert '%Warning' in json.loads(output)['stderr']


def test_submission_cannot_read_reference_through_hdl(module_case):
    c = module_case
    target = c['generated'] / 'dut.v'
    original = target.read_text()
    probes = [
        f'`include "{c["desc"]["oracle_snapshot"]}/dut_ref.sv"\n{original}',
        '`include "dut_ref.sv"\n' + original,
        original.replace('assign y=a;', 'initial $readmemh("dut_ref.sv", mem); assign y=a;'),
    ]
    for index, source in enumerate(probes):
        target.write_text(source)
        result = simulate(c['desc'], c['generated'], c['root'] / f'probe-{index}')
        assert result['failure_kind'] == 'submission'
        assert not (c['root'] / f'probe-{index}' / 'compile.log').exists()


def test_private_compile_diagnostics_are_only_for_submitted_sources(tmp_path):
    from zerorepo.experiments.realbench import public_evaluation

    atomic_json(tmp_path / 'source_manifest.json', {'generated_files': ['dut.v']})
    result = public_evaluation({'status': 'fail', 'failure_kind': 'compile', 'message': (
        '%Error: dut.v:5:7: Missing semicolon\n'
        '%Error: dut_ref.sv:12:3: private implementation\n'
        '  12 | assign private_signal = secret;\n'
    )}, tmp_path)
    assert result['message'] == '%Error: dut.v:5:7: Missing semicolon'


def test_stage2_preserves_target_and_excludes_external_generation(module_case):
    from zerorepo.rtl_impl.module_planner.schemas.compact import Architecture, Module
    from zerorepo.rtl_impl.module_planner.utils.compact_planning import architecture_issues
    valid = Architecture(modules=[Module(name='dut', goal='target', requirement_refs=[])])
    assert not architecture_issues(valid, top='dut', requirements=[], forbidden=['fixed_helper'])
    invalid = Architecture(modules=[Module(name='fixed_helper', goal='forbidden', requirement_refs=[])])
    errors = architecture_issues(invalid, top='dut', requirements=[], forbidden=['fixed_helper'])
    assert any('fixed module' in issue.message for issue in errors)
    assert any('Required top' in issue.message for issue in errors)


def test_warning_only_native_exit_is_retried_without_weakening_errors(module_case):
    c=module_case
    with (c['generated']/'dut.v').open('a') as f:f.write('//WARN_FATAL')
    result=simulate(c['desc'],c['generated'],c['root']/'warning')
    assert result['status']=='pass'
    assert result['warning_policy']=='nonfatal_after_native_warning_only_exit'
    assert (c['root']/'warning/compile_native.log').exists()
    assert '-Wno-fatal' in read_json(c['root']/'warning/compile_output.json')['command']


def test_wrong_target_interface_cannot_pass_tb(module_case):
    c=module_case
    (c['generated']/'dut.v').write_text('module dut(input a,input extra,output y);assign y=a;endmodule')
    result=simulate(c['desc'],c['generated'],c['root']/'bad_interface')
    assert result['status']=='fail' and result['failure_kind']=='interface'
    assert 'extra' in result['actual_ports']


def test_calibration_cache_is_bound_to_tool_version(module_case):
    c=module_case
    first=calibrate(c['desc'],c['root']/'cache')
    assert first['cache_key']==c['desc']['calibration']['cache_key']
    executable=c['tools']/'verilator'
    executable.write_text(executable.read_text().replace('Verilator module-fixture','Verilator changed-fixture'))
    second=calibrate(c['desc'],c['root']/'cache')
    assert second['status']=='pass' and second['cache_key']!=first['cache_key']


def test_zero_module_functional_debug_uses_shared_verifier(module_case):
    from types import SimpleNamespace
    from zerorepo.experiments.runner import create_batch
    from zerorepo.rtl_impl.debug_agent.debug_runner import RtlDebugConfig
    from zerorepo.rtl_impl.debug_agent.system_debug_runner import SystemDebugRunner
    from zerorepo.rtl_impl.module_planner.schemas import PlannerTaskInput
    c=module_case;config=load_config(c['config'])
    report={'agents':{'zerorepo':{'errors':[]}},'tasks':{'dut':{'errors':[]}},'toolchain_bin':str(c['tools'])}
    batch,_=create_batch(c['config'],config,{'dut':c['tasks']['dut']},['zerorepo'],1,1,c['output'],report,.05,100,None)
    record=read_json(batch/'manifest.json')['runs'][0]
    state=read_json(Path(record['directory'])/'experiment.json')
    adapters.prepare(state,config)
    directory=Path(state['directory']);workspace=directory/'workspace'
    target=workspace/'generate/rtl/dut.v';target.write_text('module dut(input a,output y);assign y=a;endmodule\n')
    context=read_json(directory/'input/rtl_dataset/dut/task_context.json')
    task=PlannerTaskInput(task_id='dut',spec_md_files=[str(directory/'input/rtl_dataset/dut/dut.md')],module_task_context=context)
    runner=SystemDebugRunner(config=RtlDebugConfig(enabled=True,backend='repo_react',oracle_root=str(directory/'runtime/oracle')),
                            workspace_root=workspace,output_root=workspace,repo_root=ROOT)
    from zerorepo.experiments.verification_service import ModuleVerificationService
    service=ModuleVerificationService(state).start()
    try:
        result=runner.run_system(top_module='dut',task=task,spec_text='dut',contract_json='{}',
                                 merged_records=[SimpleNamespace(module='dut',merged_file=str(target))])
    finally:
        service.close()
    assert result.status=='pass'
    assert result.dut_instance=='top_module1'
    assert Path(result.workdir,'wave.vcd').is_file()
    calls=(directory/'verification/history/calls.jsonl').read_text().splitlines()
    assert len(calls)==1 and json.loads(calls[0])['status']=='pass'


@pytest.mark.parametrize('exhausted', [False, True])
def test_zero_module_resume_preserves_original_attempt_and_context(module_case, exhausted):
    from zerorepo.experiments.runner import create_batch
    c=module_case
    wrapper=c['root']/'python_wrapper'
    wrapper.write_text('#!'+sys.executable+'''\nimport json,os,sys
from pathlib import Path
if len(sys.argv)>1 and Path(sys.argv[1]).name=='main.py':
    assert '--resume' in sys.argv and '--rtl-task-context' in sys.argv
    context=json.loads(Path(sys.argv[sys.argv.index('--rtl-task-context')+1]).read_text())
    assert context['top_module']=='dut'
    assert os.environ['ZEROREPO_RTL_MODULE_DESCRIPTOR']
    workspace=Path(sys.argv[sys.argv.index('--rtl-output-dir')+1])
    (workspace.parent/'model_invoked').touch()
    assert (workspace/'plan/sentinel').read_text()=='old planning'
    (workspace/'plan/sentinel').write_text('continued planning')
    (workspace/'generate/rtl/dut.v').write_text('module dut(input a,output y);assign y=a;endmodule')
else:
    os.execv('''+repr(sys.executable)+''',['''+repr(sys.executable)+''',*sys.argv[1:]])
''');wrapper.chmod(0o755)
    raw=yaml.safe_load(c['config'].read_text());raw['experiments']['python']=str(wrapper)
    c['config'].write_text(yaml.safe_dump(raw));config=load_config(c['config'])
    report={'agents':{'zerorepo':{'errors':[]}},'tasks':{'dut':{'errors':[]}},'toolchain_bin':str(c['tools'])}
    batch,_=create_batch(c['config'],config,{'dut':c['tasks']['dut']},['zerorepo'],1,1,c['output'],report,.05,100,None)
    legacy=read_json(batch/'manifest.json'); legacy.pop('module_attempt_limit'); atomic_json(batch/'manifest.json',legacy)
    record=read_json(batch/'manifest.json')['runs'][0];old=Path(record['directory'])
    (old/'workspace/plan').mkdir();(old/'workspace/plan/sentinel').write_text('old planning')
    state=read_json(old/'experiment.json');state.update(execution_status='interrupted',started_at=1)
    atomic_json(old/'experiment.json',state)
    from zerorepo.experiments import repair_budget
    if exhausted:
        ledger=Path(state['repair_budget_dir'])/'budget.json'
        data=read_json(ledger);data['max_repairs']=0;atomic_json(ledger,data)
    (c['generated']/'dut.v').write_text('module dut(input a,output y);assign y=a;endmodule //FAULT')
    repair_budget.verify_submission(Path(state['repair_budget_dir']),c['generated'],old/'verification/history/check-seed',
                                    lambda source,output:verify(Path(state['final_task_descriptor']),source,output))
    original_budget=tree_fingerprint(Path(state['repair_budget_dir']))
    original=tree_fingerprint(old)
    assert main(['resume','--checkpoint','--batch',str(batch),'--dry-run'])==0
    assert tree_fingerprint(old)==original
    assert main(['resume','--checkpoint','--batch',str(batch)])==(1 if exhausted else 0)
    updated=read_json(batch/'manifest.json');current=Path(updated['runs'][0]['directory'])
    assert current!=old and current.name=='attempt_002'
    assert updated['max_active_runs']==5
    resumed=read_json(current/'experiment.json')
    if exhausted:
        assert not (current/'model_invoked').exists()
        assert (current/'workspace/plan/sentinel').read_text()=='old planning'
        assert resumed['execution_status']=='repair_budget_exhausted'
        assert resumed['evaluation_status']=='fail'
        assert resumed['candidate_submissions']==1 and resumed['repair_rounds_used']==0
        assert '//FAULT' in (current/'verification/final/rtl/dut.v').read_text()
    else:
        assert (current/'model_invoked').exists()
        assert (current/'workspace/plan/sentinel').read_text()=='continued planning'
        assert resumed['evaluation_status']=='pass'
        assert resumed['candidate_submissions']==2
        assert resumed['repair_rounds_used']==1
    assert tree_fingerprint(old)==original
    assert tree_fingerprint(Path(state['repair_budget_dir']))==original_budget


def test_batch_resume_continues_same_codex_attempt_and_skips_all_finished_results(module_case):
    import time
    from zerorepo.experiments.runner import create_batch
    from zerorepo.experiments import repair_budget
    c=module_case
    wrapper=c['root']/'fake_continue_codex'
    wrapper.write_text('#!'+sys.executable+'''\nimport json,os,sys
from pathlib import Path
if not (len(sys.argv)>1 and sys.argv[1]=='exec'):
    os.execv(PYTHON,[PYTHON,*sys.argv[1:]])
attempt=Path.cwd().parent
rtl=Path.cwd()/'rtl'
marker=Path.cwd()/'continue_marker'
prompt=sys.stdin.read()
if marker.exists():
    assert 'resume' in sys.argv and sys.argv[sys.argv.index('resume')+1]=='11111111-1111-4111-8111-111111111111'
    assert '//saved progress' in (rtl/'dut.v').read_text()
    assert '继续被中断' in prompt
    name='dut'
else:
    assert 'resume' not in sys.argv
    name='other'
(rtl/(name+'.v')).write_text('module '+name+'(input a,output y);assign y=a;endmodule')
with open('continue_events','a') as stream:stream.write(name+'\\n')
print(json.dumps({'type':'turn.completed','usage':{'input_tokens':100,'cached_input_tokens':80,'output_tokens':20}}))
'''.replace('PYTHON',repr(sys.executable)))
    wrapper.chmod(0o755)
    raw=yaml.safe_load(c['config'].read_text());raw['experiments']['python']=str(wrapper)
    raw['experiments']['agents']['codex']={'binary':str(wrapper)}
    c['config'].write_text(yaml.safe_dump(raw));config=load_config(c['config'])
    report={'agents':{'codex':{'errors':[],'executable':str(wrapper)}},
            'tasks':{n:{'errors':[]} for n in c['tasks']},'toolchain_bin':str(c['tools'])}
    batch,_=create_batch(c['config'],config,c['tasks'],['codex'],3,2,c['output'],report,.05,100,None,
                         max_active_runs=2,task_order=['dut','other'])
    manifest=read_json(batch/'manifest.json'); manifest.pop('module_attempt_limit'); atomic_json(batch/'manifest.json',manifest)
    finished={};interrupted=None
    for r in manifest['runs']:
        d=Path(r['directory']);state=read_json(d/'experiment.json')
        if r['task']=='dut' and r['repeat']<3 or r['task']=='other' and r['repeat']==3:
            state.update(execution_status='completed' if r['task']=='dut' else 'blocked',
                         evaluation_status='pass' if r['repeat']==2 else 'fail',reason='original terminal result')
            atomic_json(d/'experiment.json',state);finished[str(d)]=tree_fingerprint(d)
        elif r['task']=='dut':
            interrupted=d
            adapters.prepare(state,config)
            rtl=d/'workspace/rtl';(rtl/'dut.v').write_text('module dut(input a,output y);assign y=a;endmodule //saved progress //FAULT')
            repair_budget.verify_submission(Path(state['repair_budget_dir']),rtl,d/'verification/history/seed',
                lambda source,output:verify(Path(state['final_task_descriptor']),source,output))
            session=d/'runtime/codex_home/sessions/saved.jsonl';session.parent.mkdir(parents=True)
            session.write_text(json.dumps({'type':'session_meta','payload':{'id':'11111111-1111-4111-8111-111111111111','cwd':str(d/'workspace')}})+'\n')
            (d/'workspace/continue_marker').touch();(d/'logs/stdout.log').write_text('old interrupted output\n')
            state.update(execution_status='interrupted',started_at=time.time()-1000,duration_seconds=10,
                         phase='agent',heartbeat_at=time.time(),repair_rounds_used=0)
            atomic_json(d/'experiment.json',state)
        else:
            state['execution_status']='cancelled';atomic_json(d/'experiment.json',state)
    before=tree_fingerprint(interrupted)
    assert main(['resume','--batch',str(batch),'--dry-run'])==0
    assert tree_fingerprint(interrupted)==before and read_json(batch/'manifest.json')==manifest
    assert main(['resume','--batch',str(batch),'--run-ids','dut--codex--001','--dry-run'])==2
    assert tree_fingerprint(interrupted)==before
    # Existing terminal failures keep the whole batch's exit status nonzero.
    assert main(['resume','--batch',str(batch)])==1
    assert read_json(batch/'manifest.json')==manifest
    for d,fingerprint in finished.items():assert tree_fingerprint(Path(d))==fingerprint
    current=read_json(interrupted/'experiment.json')
    assert current['attempt']==1 and current['resume_count']==1
    assert current['evaluation_status']=='pass' and current['candidate_submissions']==2
    assert current['repair_rounds_used']==1 and current['duration_seconds']<100
    assert 'old interrupted output' in (interrupted/'logs/stdout.log').read_text()
    assert [p.read_text().strip() for r in manifest['runs']
            if (p:=Path(r['directory'])/'workspace/continue_events').is_file()]==['dut','other','other']
    assert main(['resume','--batch',str(batch)])==0
    assert [p.read_text().strip() for r in manifest['runs']
            if (p:=Path(r['directory'])/'workspace/continue_events').is_file()]==['dut','other','other']


def test_codex_connection_progress_resets_retries_without_a_wall_clock_limit(monkeypatch):
    from zerorepo.experiments import native_codex

    monkeypatch.setattr(native_codex.time, 'time', lambda: 12.0)
    connection = native_codex.ModelConnection()
    reconnect = json.dumps({'type': 'error', 'message': 'Reconnecting... waiting for network'})
    for _ in range(native_codex.MODEL_CONNECTION_RETRY_LIMIT - 1):
        connection.observe_stdout(reconnect)
    assert connection.snapshot() == (0.0, None)

    connection.observe_relay('response', None)
    connection.observe_stdout(json.dumps({'type': 'item.updated', 'item': {'type': 'reasoning'}}))
    monkeypatch.setattr(native_codex.time, 'time', lambda: 1800.0)
    assert connection.snapshot() == (12.0, None)

    for _ in range(native_codex.MODEL_CONNECTION_RETRY_LIMIT - 1):
        connection.observe_stdout(reconnect)
    assert connection.snapshot() == (12.0, None)
    connection.observe_stdout(reconnect)
    progress, failure = connection.snapshot()
    assert progress == 12.0 and failure['consecutive_failures'] == native_codex.MODEL_CONNECTION_RETRY_LIMIT


@pytest.mark.parametrize('initial_status,kind,failures', [
    (None, 'local_proxy_unreachable', 3),
    (401, 'upstream_auth_failed', 1),
    (503, 'upstream_unavailable', 3),
])
def test_codex_connection_failure_pauses_and_resumes_same_batch(module_case, initial_status, kind, failures):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from zerorepo.rtl_impl.codex_debug.provider_bridge import BASE_URL

    class Upstream(BaseHTTPRequestHandler):
        status = initial_status
        requests = []

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            self.requests.append((self.path, self.headers['Authorization'], body['model']))
            self.send_response(self.status)
            self.end_headers()
            self.wfile.write(b'{}')

        def log_message(self, *_args):
            pass

    c = module_case
    wrapper = c['root'] / 'fake_codex_connection'
    wrapper.write_text('#!' + sys.executable + '''
import json, os, sys, time, tomllib, urllib.request, uuid
from pathlib import Path

if '--version' in sys.argv:
    print('Codex connection fixture')
    raise SystemExit(0)
if '--help' in sys.argv:
    print('--ignore-user-config')
    raise SystemExit(0)

sys.stdin.read()
home = Path(os.environ['CODEX_HOME'])
settings = tomllib.loads((home / 'config.toml').read_text())
provider = settings['model_providers']['zerorepo_llm']
address = provider['base_url']
prefix = 'model_providers.zerorepo_llm.base_url='
assert address == LOCAL_URL
assert [arg for arg in sys.argv if arg.startswith(prefix)] == [prefix + json.dumps(address)]
assert 'host-model-credential' not in str(os.environ) + str(sys.argv) + (home / 'config.toml').read_text()
assert 'RTL_EXPERIMENT_BASE_URL' not in os.environ and not (home.parent / 'config.yaml').exists()
runtimes = home / 'sessions'
runtimes.mkdir(exist_ok=True)
session = runtimes / 'test.jsonl'
resumed = 'resume' in sys.argv
if resumed:
    thread = sys.argv[sys.argv.index('resume') + 1]
    assert json.loads(session.read_text())['payload']['id'] == thread
else:
    thread = str(uuid.uuid4())
    session.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': thread, 'cwd': str(Path.cwd())}}) + '\\n')
print(json.dumps({'type': 'thread.started', 'thread_id': thread}), flush=True)
print(json.dumps({'type': 'turn.started'}), flush=True)
request = urllib.request.Request(address + '/responses', method='POST',
    data=json.dumps({'model': settings['model'], 'tools': []}).encode(),
    headers={'Authorization': 'Bearer ' + os.environ[provider['env_key']]})
for _ in range(3):
    try:
        if OFFLINE_FIRST and not resumed:
            raise ConnectionError
        with urllib.request.urlopen(request, timeout=3) as response:
            assert response.status == 200
        break
    except OSError:
        print(json.dumps({'type': 'error', 'message': 'Reconnecting... waiting for network'}), flush=True)
else:
    time.sleep(20)
    raise SystemExit(1)

context = next(Path.cwd().parent.glob('input/rtl_dataset/*/task_context.json'))
name = json.loads(context.read_text())['top_module']
(Path('rtl') / (name + '.v')).write_text(f'module {name}(input a, output y); assign y=a; endmodule')
print(json.dumps({'type': 'turn.completed'}), flush=True)
'''.replace('LOCAL_URL', repr(BASE_URL)).replace('OFFLINE_FIRST', repr(initial_status is None)))
    wrapper.chmod(0o755)
    with ThreadingHTTPServer(('127.0.0.1', 0), Upstream) as model:
        server = Thread(target=model.serve_forever, daemon=True)
        server.start()
        try:
            raw = yaml.safe_load(c['config'].read_text())
            raw['llm'].update(base_url=f'http://127.0.0.1:{model.server_port}/v1', api_key='host-model-credential')
            raw['experiments']['agents']['codex'] = {'binary': str(wrapper)}
            c['config'].write_text(yaml.safe_dump(raw))

            assert main(['run', '--benchmark', 'realbench', '--dataset', str(c['dataset']),
                         '--tasks', 'dut', 'other', '--agents', 'codex', '--repeats', '2',
                         '--max-active-runs', '2', '--config', str(c['config']), '--output-root', str(c['output']),
                         '--poll-interval', '.05', '--timeout-seconds', '15']) == 1
            batch = next((c['output'] / '_batches').iterdir())
            manifest = read_json(batch / 'manifest.json')
            summary = read_json(batch / 'summary.json')
            assert summary['controller_status'] == 'paused' and kind in summary['pause_reason']
            assert summary['execution_counts'] == {'interrupted': 2, 'queued': 2}
            for run in summary['runs']:
                if run['repeat'] == 1:
                    failure = run['model_connection_failure']
                    assert failure['kind'] == kind and failure['http_status'] == initial_status
                    assert failure['consecutive_failures'] >= failures
                    assert run['last_activity_at'] == run['segment_started_at']
                    assert run['candidate_submissions'] == 0
                else:
                    assert run.get('started_at') is None
            assert bool(Upstream.requests) == (initial_status is not None)
            before = len(Upstream.requests)

            Upstream.status = 200
            assert main(['resume', '--batch', str(batch)]) == 0
            assert read_json(batch / 'manifest.json') == manifest
            summary = read_json(batch / 'summary.json')
            assert summary['execution_counts'] == {'completed': 2, 'skipped': 2}
            assert Upstream.requests[before:] == [('/v1/responses', 'Bearer host-model-credential', 'deepseek-flash')] * 2
            for run in summary['runs']:
                if run['repeat'] == 1:
                    assert run['attempt'] == run['resume_count'] == 1
                    assert run['evaluation_status'] == 'pass'
                    assert 'model_connection_failure' not in run
        finally:
            model.shutdown()
            server.join()


def test_batch_resume_final_verification_does_not_launch_agent_or_reset_budget(module_case):
    import shutil,time
    from zerorepo.experiments.runner import create_batch
    from zerorepo.experiments import repair_budget
    c=module_case
    wrapper=c['root']/'never_launch_codex'
    wrapper.write_text('#!'+sys.executable+'\nimport os,sys\n'
        'if len(sys.argv)>1 and sys.argv[1]=="exec":raise RuntimeError("must not call agent during final verification resume")\n'
        'os.execv('+repr(sys.executable)+',['+repr(sys.executable)+',*sys.argv[1:]])\n')
    wrapper.chmod(0o755)
    raw=yaml.safe_load(c['config'].read_text());raw['experiments']['python']=str(wrapper)
    raw['experiments']['agents']['codex']={'binary':str(wrapper)}
    c['config'].write_text(yaml.safe_dump(raw));config=load_config(c['config'])
    report={'agents':{'codex':{'errors':[],'executable':str(wrapper)}},
            'tasks':{'dut':{'errors':[]}},'toolchain_bin':str(c['tools'])}
    batch,_=create_batch(c['config'],config,{'dut':c['tasks']['dut']},['codex'],1,1,c['output'],report,.05,100,None)
    r=read_json(batch/'manifest.json')['runs'][0];d=Path(r['directory']);state=read_json(d/'experiment.json')
    shutil.copytree(c['generated'],d/'verification/final/rtl')
    (d/'verification/final/partial.log').write_text('interrupted verification evidence')
    repair_budget.freeze_final(Path(state['repair_budget_dir']),c['generated'])
    state.update(execution_status='interrupted',started_at=time.time()-30,duration_seconds=2,
                 phase='final_verification',exit_code=0)
    atomic_json(d/'experiment.json',state)
    assert main(['resume','--batch',str(batch)])==0
    state=read_json(d/'experiment.json')
    assert state['evaluation_status']=='pass' and state['attempt']==1 and state['candidate_submissions']==1
    assert state['repair_rounds_used']==0
    assert (d/'verification/final/partial.log').read_text()=='interrupted verification evidence'
    assert 'final-resume-' in state['evaluation_file']


def test_batch_resume_rejects_missing_codex_session_without_mutation(module_case):
    from zerorepo.experiments.continuation import continuation_plan
    from zerorepo.experiments.runner import create_batch
    c=module_case;config=load_config(c['config'])
    report={'agents':{'codex':{'errors':[]}},'tasks':{'dut':{'errors':[]}},'toolchain_bin':str(c['tools'])}
    batch,_=create_batch(c['config'],config,{'dut':c['tasks']['dut']},['codex'],1,1,c['output'],report,.05,100,None)
    r=read_json(batch/'manifest.json')['runs'][0];d=Path(r['directory']);state=read_json(d/'experiment.json')
    state['execution_status']='interrupted';(d/'logs/stdout.log').write_text('partial progress')
    before=tree_fingerprint(d)
    with pytest.raises(ValueError,match='refusing to regenerate'):
        continuation_plan(batch,read_json(batch/'manifest.json'),[state],config)
    assert tree_fingerprint(d)==before


def test_batch_resume_codex_usage_includes_interrupted_turn_without_double_count(tmp_path):
    from zerorepo.experiments.runner import native_result
    root=tmp_path/'attempt';(root/'workspace').mkdir(parents=True);(root/'logs').mkdir()
    session=root/'runtime/codex_home/sessions/saved.jsonl';session.parent.mkdir(parents=True)
    events=[{'type':'session_meta','payload':{'id':'our-session','cwd':str(root/'workspace')}}]
    for i in (1,2):
        events.append({'type':'event_msg','payload':{'type':'token_count','info':{'total_token_usage':{
            'input_tokens':100*i,'cached_input_tokens':80*i,'output_tokens':20*i,'reasoning_output_tokens':10*i}}}})
    session.write_text(''.join(json.dumps(e)+'\n' for e in events))
    # Appended native events include overlapping cumulative numbers after resume.
    (root/'logs/stdout.log').write_text(''.join(json.dumps({'type':'turn.completed','usage':{
        'input_tokens':100*i,'cached_input_tokens':80*i,'output_tokens':20*i}})+'\n' for i in (1,2)))
    state={'directory':str(root),'agent':'codex','session_id':'our-session'}
    native_result(state,[])
    assert len(state['native_usage'])==1
    assert state['native_usage'][0]['input_tokens']==200
    assert state['native_usage'][0]['output_tokens']==40
    assert state['native_usage'][0]['reasoning_output_tokens']==20


@pytest.mark.parametrize('agent',['zerorepo','codex','claude_code'])
def test_builtin_in_place_resume_reuses_runtime_and_preserves_rtl(module_case,agent):
    from zerorepo.experiments.runner import create_batch
    c=module_case;config=load_config(c['config'])
    report={'agents':{agent:{'errors':[]}},'tasks':{'dut':{'errors':[]}},'toolchain_bin':str(c['tools'])}
    batch,_=create_batch(c['config'],config,{'dut':c['tasks']['dut']},[agent],1,1,c['output'],report,.05,100,None)
    r=read_json(batch/'manifest.json')['runs'][0];d=Path(r['directory']);state=read_json(d/'experiment.json')
    adapters.prepare(state,config)
    rtl=d/('workspace/generate/rtl' if agent=='zerorepo' else 'workspace/rtl')
    (rtl/'dut.v').write_text('module dut; endmodule //original interrupted RTL')
    state.update(in_place_resume=True,continued_at=1,resume_count=1,resume_phase='agent',continuation_session_id='original-session')
    launch=adapters.prepare(state,config)
    assert (rtl/'dut.v').read_text().endswith('//original interrupted RTL')
    if agent=='codex':
        assert launch['command'][-3:]==['resume','original-session','-']
        assert '--last' not in launch['command']
    else:
        assert '--resume' in launch['command']
    if agent=='claude_code':assert launch['command'][-2:]==['--resume','original-session']


def test_batch_resume_run_ids_never_launches_unselected_queue(module_case):
    from zerorepo.experiments.runner import create_batch
    c=module_case;config=load_config(c['config'])
    report={'agents':{'fake':{'errors':[]}},'tasks':{'dut':{'errors':[]}},'toolchain_bin':str(c['tools'])}
    batch,_=create_batch(c['config'],config,{'dut':c['tasks']['dut']},['fake'],3,1,c['output'],report,.05,100,None)
    records=read_json(batch/'manifest.json')['runs']
    for r in records:
        d=Path(r['directory']);state=read_json(d/'experiment.json');state['execution_status']='cancelled'
        atomic_json(d/'experiment.json',state)
    assert main(['resume','--batch',str(batch),'--run-ids','dut--fake--002'])==0
    for record in (records[0],records[2]):
        state=read_json(Path(record['directory'])/'experiment.json')
        assert state['execution_status']=='skipped' and state.get('started_at') is None
    selected=Path(records[1]['directory'])
    assert read_json(selected/'experiment.json')['evaluation_status']=='pass'
    assert len((c['root']/'events.jsonl').read_text().splitlines())==2


def test_batch_resume_codex_interrupted_during_bootstrap_launches_first_session(module_case,capsys):
    import sqlite3,time
    from zerorepo.experiments.runner import create_batch
    c=module_case
    wrapper=c['root']/'bootstrap_codex_stub'
    wrapper.write_text('#!'+sys.executable+'\nimport json,os,sys\nfrom pathlib import Path\n'
        'if len(sys.argv)>1 and sys.argv[1]=="exec":\n'
        '    assert "resume" not in sys.argv\n'
        '    sys.stdin.read()\n'
        '    (Path.cwd()/"rtl/dut.v").write_text("module dut(input a,output y);assign y=a;endmodule")\n'
        '    print(json.dumps({"type":"turn.completed","usage":{"input_tokens":100,"output_tokens":10}}))\n'
        'else:os.execv('+repr(sys.executable)+',['+repr(sys.executable)+',*sys.argv[1:]])\n')
    wrapper.chmod(0o755)
    raw=yaml.safe_load(c['config'].read_text());raw['experiments']['python']=str(wrapper)
    raw['experiments']['agents']['codex']={'binary':str(wrapper)}
    c['config'].write_text(yaml.safe_dump(raw));config=load_config(c['config'])
    report={'agents':{'codex':{'errors':[],'executable':str(wrapper)}},'tasks':{'dut':{'errors':[]}},'toolchain_bin':str(c['tools'])}
    batch,_=create_batch(c['config'],config,{'dut':c['tasks']['dut']},['codex'],1,1,c['output'],report,.05,100,None)
    record=read_json(batch/'manifest.json')['runs'][0];d=Path(record['directory']);state=read_json(d/'experiment.json')
    adapters.prepare(state,config)
    for name in ('stdout.log','stderr.log'):(d/'logs'/name).touch()
    with sqlite3.connect(d/'runtime/codex_home/state_5.sqlite') as connection:
        connection.execute('CREATE TABLE threads (id TEXT)')
    state.update(execution_status='interrupted',phase='agent',started_at=time.time()-7,duration_seconds=7,
                 agent_identity={'pid':999999999,'start_ticks':'0'},native_usage=[])
    atomic_json(d/'experiment.json',state)
    before=tree_fingerprint(d)
    capsys.readouterr()
    assert main(['resume','--batch',str(batch),'--dry-run'])==0
    plan=json.loads(capsys.readouterr().out)
    assert plan['runs'][0]['recovery']=='launch_after_bootstrap'
    assert plan['runs'][0]['started'] is False
    assert tree_fingerprint(d)==before
    assert main(['resume','--batch',str(batch)])==0
    resumed=read_json(d/'experiment.json')
    assert resumed['attempt']==1 and resumed['evaluation_status']=='pass'
    assert resumed['candidate_submissions']==1 and resumed['repair_rounds_used']==0
    assert resumed['elapsed_before_resume']==7 and 'resume' not in resumed['command']
    assert read_json(batch/'manifest.json')['runs'][0]['attempts']==[str(d)]
