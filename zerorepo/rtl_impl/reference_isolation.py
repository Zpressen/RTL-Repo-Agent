"""Filesystem boundary for native agents and compilation of model-written RTL."""

from __future__ import annotations

from pathlib import Path
import json
import os
import shutil
import sys


POLICY = "reference-isolation-v2"
ENVIRONMENT_FLAG = "ZEROREPO_REFERENCE_ISOLATION"
COMPILER_HEADERS_ENV = "ZEROREPO_RTL_COMPILER_HEADERS"


def enabled() -> bool:
    return bool(os.environ.get(ENVIRONMENT_FLAG) or os.environ.get("ZEROREPO_RTL_MODULE_DESCRIPTOR"))


def executable(command: str, environment: dict[str, str]) -> Path:
    found = shutil.which(command, path=environment.get("PATH"))
    if not found:
        raise RuntimeError(f"Sandbox executable unavailable: {command}")
    return Path(found).absolute().resolve()


def command_for(command: list[str], *, cwd: Path, read_only=(), writable=(), mounts=(), links=(),
                offline=False, isolate_network=False) -> list[str]:
    bwrap = shutil.which("bwrap", path="/usr/bin:/bin")
    if not bwrap:
        raise RuntimeError("Reference isolation requires Linux bubblewrap (bwrap)")
    args = [bwrap, "--die-with-parent", "--unshare-user", "--unshare-pid", "--unshare-ipc",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/agent-home",
            "--setenv", "TMPDIR", "/tmp"]
    if isolate_network:
        args.extend(['--unshare-net', '--cap-drop', 'ALL'])
    for name in ("/usr", "/bin", "/lib", "/lib64", "/etc/ld.so.cache", "/etc/resolv.conf",
                 "/etc/hosts", "/etc/nsswitch.conf", "/etc/ssl/certs", "/etc/localtime", "/etc/alternatives"):
        if Path(name).exists():
            args.extend(["--ro-bind", name, name])
    for mode, paths in (("--ro-bind", read_only), ("--bind", writable)):
        for path in dict.fromkeys(Path(path).absolute() for path in paths):
            if path.resolve() != path:
                raise ValueError(f"Sandbox mount cannot be a symlink: {path}")
            args.extend([mode, str(path), str(path)])
    for source, target in mounts:
        args.extend(["--ro-bind", str(source), str(target)])
    for source, target in links:
        args.extend(["--symlink", str(source), str(target)])
    wrapper = Path(__file__).with_name("reference_sandbox.py")
    return [sys.executable, "-I", str(wrapper), "offline" if offline else "online",
            *args, "--chdir", str(cwd), "--", *command]


def native_command(command: list[str], *, cwd: Path, env: dict[str, str], read_only=(), writable=(), mounts=(),
                   launcher=()):
    program = executable(command[0], env)
    runtime = [program]
    path = ["/usr/local/bin", "/usr/bin", "/bin"]
    # npm installs a small JS launcher and its optional native platform package together.
    if program.suffix in {".js", ".mjs", ".cjs"}:
        node = executable("node", env)
        runtime.append(node)
        path.insert(0, str(node.parent))
        package = next((parent for parent in program.parents if (parent / "package.json").is_file()), None)
        if package is not None:
            name = json.loads((package / "package.json").read_text()).get("name")
            if name in {"@openai/codex", "@anthropic-ai/claude-code"}:
                runtime.append(package)
    python_runtime, links = _script_runtime(program)
    public_env = {key: value for key, value in env.items() if key in {
        "LANG", "LC_ALL", "TERM", "CODEX_HOME",
        "ZEROREPO_CODEX_LLM_API_KEY",
    }}
    public_env.update(HOME="/agent-home", TMPDIR="/tmp", PATH=os.pathsep.join(path))
    return command_for([*launcher, str(program), *command[1:]], cwd=cwd,
                       read_only=(*read_only, *runtime, *python_runtime), writable=writable,
                       mounts=mounts, links=links, isolate_network=True), public_env


def _script_runtime(program: Path) -> tuple[list[Path], list[tuple[Path, Path]]]:
    with program.open('rb') as stream:
        first_line = stream.readline(256)
    if not first_line.startswith(b'#!') or not first_line[2:].strip():
        return [], []
    interpreter = Path(os.fsdecode(first_line[2:].strip().split(maxsplit=1)[0]))
    if not interpreter.is_absolute() or not interpreter.name.startswith('python'):
        return [], []
    resolved = interpreter.resolve()
    links = [(resolved, interpreter)] if resolved != interpreter and not interpreter.is_relative_to('/usr') else []
    return [resolved, resolved.parent.parent / 'lib'], links


def compiler_command(command: list[str], *, cwd: Path, headers=()) -> list[str]:
    tool = executable(command[0], os.environ)
    runtime = [] if tool.is_relative_to(cwd) else [tool]
    # A packaged Verilator launcher needs its adjacent binary, runtime libraries and HDL support files.
    prefix = tool.parent.parent
    if prefix != Path("/usr") and tool.name == "verilator":
        runtime.extend(p for p in (tool.with_name("verilator_bin"), prefix / "share/verilator", prefix / "lib")
                       if p.exists())
    python_runtime, links = _script_runtime(tool)
    # A forced include can itself include another frozen public header.
    # Mount these files in the invocation's include directories without mounting the directories.
    fixed_headers = ()
    if setting := os.environ.get(COMPILER_HEADERS_ENV):
        include_dirs = {(cwd / arg[2:]).resolve() for arg in command[1:] if arg.startswith("-I") and len(arg) > 2}
        fixed_headers = tuple(path for name in json.loads(setting) if (path := Path(name)).parent in include_dirs)
    return command_for([str(tool), *command[1:]], cwd=cwd,
                       read_only=(*runtime, *python_runtime, *headers, *fixed_headers),
                       writable=(cwd,), links=links, offline=True)
