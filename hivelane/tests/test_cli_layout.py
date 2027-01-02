"""How cli.py and the modules it was split into may import each other: what a
hook pays for, what every command pays for, and no way back to cli.py."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path


from hivelane import cli
from hivelane.tests.test_hook_fast import HEAVY

PACKAGE = Path(cli.__file__).parent
# What the commands run on, next to the *_cli modules that hold them.
SHARED = (
    "cli_common",
    "agent_setup",
    "display_name",
    "doctor",
    "relay_rooms",
    "repo_connect",
    "room_args",
    "room_config",
    "up",
)


def _modules_after(code: str) -> set[str]:
    code += "; print('\\n'.join(m for m in sys.modules))"
    done = subprocess.run(
        [sys.executable, "-c", "import sys; " + code], capture_output=True, text=True, timeout=60, check=True
    )
    return set(done.stdout.split())


def test_no_command_module_imports_the_cli_back() -> None:
    for path in [*PACKAGE.glob("*_cli.py"), *(PACKAGE / f"{name}.py" for name in SHARED)]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                names = {f"{node.module}.{alias.name}" for alias in node.names} | {node.module}
            elif isinstance(node, ast.Import):
                names = {alias.name for alias in node.names}
            else:
                continue
            assert "hivelane.cli" not in names, f"{path.name} imports hivelane.cli"


def test_importing_the_cli_loads_only_what_a_hook_needs() -> None:
    loaded = {m for m in _modules_after("import hivelane.cli") if m.startswith("hivelane.")}
    hook = {m for m in loaded if m.startswith(("hivelane.hook_", "hivelane.adapters"))}
    assert loaded - hook == {"hivelane.cli", "hivelane.cli_common"}


def test_building_the_parser_does_not_load_what_commands_run_on() -> None:
    loaded = _modules_after("from hivelane import cli; cli.build_parser()")
    assert not {m.split(".")[0] for m in loaded} & HEAVY
    for name in ("daemon", "mcp_server", *(name for name in SHARED if name != "cli_common")):
        assert f"hivelane.{name}" not in loaded, f"--help loads hivelane.{name}"
