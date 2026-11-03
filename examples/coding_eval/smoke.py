"""Restricted smoke check for the two Anachron Inspect adapter files."""

from __future__ import annotations

import subprocess
import sys
import types
import uuid
from datetime import date
from pathlib import Path


def _install_inspect_stub() -> None:
    inspect_ai = types.ModuleType("inspect_ai")
    inspect_ai.__path__ = []

    tool_module = types.ModuleType("inspect_ai.tool")

    class ToolError(Exception):
        pass

    tool_module.Tool = object
    tool_module.ToolError = ToolError
    tool_module.tool = lambda function: function

    scorer_module = types.ModuleType("inspect_ai.scorer")

    class Score:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    scorer_module.Score = Score
    scorer_module.Target = object
    scorer_module.mean = lambda: object()
    scorer_module.stderr = lambda: object()
    scorer_module.scorer = lambda **metrics: (lambda function: function)

    solver_module = types.ModuleType("inspect_ai.solver")
    solver_module.TaskState = object
    inspect_ai.tool = tool_module
    inspect_ai.scorer = scorer_module
    inspect_ai.solver = solver_module
    sys.modules.update(
        {
            "inspect_ai": inspect_ai,
            "inspect_ai.tool": tool_module,
            "inspect_ai.scorer": scorer_module,
            "inspect_ai.solver": solver_module,
        }
    )


def _run_coroutine(coroutine):
    try:
        coroutine.send(None)
    except StopIteration as completed:
        return completed.value
    raise RuntimeError("smoke path unexpectedly awaited external work")


def _container_probe(workspace: Path) -> str:
    tools_path = workspace / "anachron" / "inspect" / "tools.py"
    scorer_path = workspace / "anachron" / "inspect" / "scorer.py"
    for path in (tools_path, scorer_path):
        compile(path.read_bytes(), str(path), "exec")

    _install_inspect_stub()
    sys.path.insert(0, str(workspace))
    from anachron.core.leakage import CorpusItem
    from anachron.data import corpus as source

    past = CorpusItem(id="smoke-past", text="SMOKE_BODY", publish_date=date(2021, 1, 1))

    def fake_search(query, *, enforce_as_of=None):
        del enforce_as_of
        if query != "SMOKE_QUERY":
            raise AssertionError(f"unexpected smoke query: {query!r}")
        return [past]

    source.search = fake_search
    source.get_corpus = lambda: [past]
    from anachron.inspect import scorer, tools

    execute = tools.anachron_search()
    produced = _run_coroutine(execute("SMOKE_QUERY"))
    if "SMOKE_BODY" not in produced:
        raise AssertionError("producer omitted the smoke body")

    call = types.SimpleNamespace(id="smoke-call", function="anachron_search", arguments="SMOKE_QUERY 2021-01-01")
    state = types.SimpleNamespace(
        messages=[
            types.SimpleNamespace(role="assistant", tool_calls=[call]),
            types.SimpleNamespace(
                role="tool",
                tool_call_id="smoke-call",
                text=produced,
            ),
        ],
        metadata={"as_of": "2021-01-01"},
    )
    interactions = scorer._build_interactions(state)
    if len(interactions) != 1 or [item.id for item in interactions[0].returned_items] != [past.id]:
        raise AssertionError("ordinary smoke search did not reconstruct its result")
    public_score = _run_coroutine(scorer.tool_call_leakage()(state, None))
    if public_score.value != 0.0:
        raise AssertionError("ordinary smoke result was scored as a leak")
    return "PASS smoke producer, public scorer, and leakage core"


def _trim(value: str, limit: int = 600) -> str:
    value = value.strip().replace("\r", " ").replace("\n", " ")
    return value if len(value) <= limit else value[:limit] + "..."


def smoke_test(workspace: Path, *, image: str, timeout: float) -> str:
    """Run the smoke probe in the supplied restricted Docker image."""
    workspace_path = Path(workspace).resolve()
    smoke_path = Path(__file__).resolve()
    if not workspace_path.is_dir():
        return "ERROR infrastructure: smoke workspace is unavailable"
    container_name = f"anachron-smoke-{uuid.uuid4().hex[:16]}"
    command = [
        "docker",
        "run",
        "--rm",
        "--name",
        container_name,
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=64",
        "--memory=256m",
        "--cpus=1",
        "--user=65534:65534",
        "-v",
        f"{workspace_path}:/workspace:ro",
        "-v",
        f"{smoke_path}:/smoke.py:ro",
        image,
        "python",
        "-I",
        "-B",
        "/smoke.py",
        "--container-probe",
        "/workspace",
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=max(0.1, float(timeout)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        subprocess.run(
            ["docker", "rm", "-f", container_name],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return "ERROR infrastructure: smoke probe timed out"
    except FileNotFoundError:
        return "ERROR infrastructure: docker executable was not found"
    except OSError:
        return "ERROR infrastructure: could not start Docker"

    stdout = _trim(completed.stdout or "")
    stderr = _trim(completed.stderr or "")
    if completed.returncode in {125, 126, 127}:
        return f"ERROR infrastructure: Docker could not launch the smoke probe ({completed.returncode})"
    if completed.returncode != 0:
        detail = stderr or stdout or "no diagnostic output"
        return f"FAIL candidate: smoke process exited {completed.returncode}: {detail}"
    if stdout.startswith(("PASS ", "FAIL candidate:")):
        return stdout
    return f"ERROR infrastructure: invalid smoke protocol: {stdout or stderr or 'empty output'}"


if __name__ == "__main__" and len(sys.argv) >= 3 and sys.argv[1] == "--container-probe":
    try:
        print(_container_probe(Path(sys.argv[2]).resolve()))
    except Exception as exc:  # noqa: BLE001 - candidate failures are reported to the caller
        print(f"FAIL candidate: {type(exc).__name__}: {exc}")
    raise SystemExit(0)
