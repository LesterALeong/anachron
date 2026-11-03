"""Validate, run, or replay the pinned Anachron coding task."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import time
from difflib import unified_diff
from math import comb
from pathlib import Path

from agent import attempt, verify_runtime
from grader import grade
from smoke import smoke_test

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FROZEN_INPUTS = (
    ".gitattributes",
    "TASK.md",
    "PROTOCOL.md",
    "contract.json",
    "run.py",
    "agent.py",
    "grader.py",
    "probe.py",
    "smoke.py",
    "controls/json.patch",
    "controls/line.patch",
    "controls/anchor-only.patch",
)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(data, out, ensure_ascii=True, indent=2, sort_keys=True)
        out.write("\n")


def text_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def file_digest(path: Path) -> str:
    # Canonical LF across Git checkout settings; patch application uses the same text.
    return text_digest(path.read_text(encoding="utf-8"))


def frozen_inputs() -> dict[str, str]:
    return {name: file_digest(HERE / name) for name in FROZEN_INPUTS}


def locked_inputs() -> dict[str, str]:
    expected = read_json(HERE / "inputs.lock.json")
    if expected != frozen_inputs():
        raise ValueError("source differs from the locked task inputs")
    return expected


def check_contract(config: dict) -> None:
    arms = {"baseline", "checklist"}
    schedule = config["schedule"]
    seeds = {seed for _, seed in schedule}
    if len(schedule) != 6 or len(seeds) != 3 or {
        (arm, seed) for arm, seed in schedule
    } != {(arm, seed) for arm in arms for seed in seeds}:
        raise ValueError("expected six unique slots on three paired seeds")
    if set(config["editable_files"]) != {
        "anachron/inspect/scorer.py", "anachron/inspect/tools.py",
    } or len(config["editable_files"]) != 2:
        raise ValueError("invalid editable scope")
    for key, maximum in (
        ("max_turns", 10), ("attempt_timeout_s", 240), ("request_timeout_s", 120),
        ("grade_timeout_s", 45), ("num_ctx", 16384), ("num_predict", 1300),
    ):
        value = config[key]
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(f"invalid trial budget: {key}")


def git(args: list[str], *, cwd: Path, data: bytes | None = None) -> bytes:
    result = subprocess.run(
        ["git", *args], cwd=cwd, input=data, capture_output=True, timeout=30, check=False
    )
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", errors="replace").strip())
    return result.stdout


def export_base(base: Path, config: dict) -> None:
    archive = git(["archive", "--format=tar", config["base_commit"], "anachron"], cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as source:
        source.extractall(base, filter="data")


def make_patch(base: dict[str, str], candidate: dict[str, str]) -> str:
    if candidate.keys() != base.keys():
        raise ValueError("agent returned files outside the allowed set")
    return "".join(
        file_patch(path, old, candidate[path]) for path, old in base.items()
    )


def file_patch(path: str, old: str, new: str) -> str:
    # Emit a normal LF-terminated patch even if an edit dropped the last newline.
    if new and not new.endswith("\n"):
        new += "\n"
    return "".join(
        unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


def apply_patch(workspace: Path, patch: str, allowed: list[str]) -> None:
    data = patch.encode("utf-8")
    if len(data) > 128_000:
        raise ValueError("patch exceeds the byte limit")
    entries = git(["apply", "--numstat", "-z", "-"], cwd=workspace, data=data)
    paths = set()
    for entry in entries.rstrip(b"\0").split(b"\0"):
        fields = entry.split(b"\t", 2)
        if len(fields) != 3 or not all(field.isdigit() for field in fields[:2]):
            raise ValueError("patch must only contain text changes to allowed files")
        path = fields[2].decode("utf-8")
        if path not in allowed or path in paths:
            raise ValueError("patch changes an unexpected or duplicate path")
        paths.add(path)
    git(["apply", "--whitespace=nowarn", "-"], cwd=workspace, data=data)
    for path in paths:
        source = workspace / path
        if source.is_symlink() or not source.is_file():
            raise ValueError("patch must leave regular source files in place")
        source.read_text(encoding="utf-8")


def evaluate(base: Path, patch: str, config: dict) -> dict:
    with tempfile.TemporaryDirectory(dir=base.parent) as temp:
        candidate = Path(temp) / "candidate"
        shutil.copytree(base, candidate)
        try:
            if patch:
                apply_patch(candidate, patch, config["editable_files"])
        except (ValueError, UnicodeError) as error:
            return {"status": "invalid_patch", "checks": {}, "detail": str(error)}
        return grade(candidate, image=config["image"], timeout=config["grade_timeout_s"])


def check_edit(base: Path, patch: str, config: dict, remaining: float) -> str:
    deadline = time.monotonic() + min(remaining, 15)
    with tempfile.TemporaryDirectory(dir=base.parent) as temp:
        candidate = Path(temp) / "candidate"
        shutil.copytree(base, candidate)
        try:
            if patch:
                apply_patch(candidate, patch, config["editable_files"])
        except (ValueError, UnicodeError) as error:
            return f"Smoke failed to apply the current edit. {str(error)[:500]}"
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            return "Smoke could not start within the remaining time."
        return smoke_test(candidate, image=config["image"], timeout=timeout)


def verdict(report: dict) -> dict:
    return {"status": report["status"], "checks": report["checks"]}


def controls(base: Path, config: dict) -> dict:
    results = {}
    for name, expected in config["controls"].items():
        patch = "" if name == "original" else (HERE / "controls" / f"{name}.patch").read_text(
            encoding="utf-8"
        )
        result = evaluate(base, patch, config)
        results[name] = verdict(result)
        print(f"control {name}: {result['status']}", flush=True)
        if result["status"] != expected:
            raise RuntimeError(f"control {name} expected {expected}: {result}")
        if name == "anchor-only" and result["checks"]["scorer_multiline_no_false_results"]:
            raise RuntimeError("anchor-only control must miss the multiline case")
    return results


def filename(arm: str, seed: int) -> str:
    return f"{arm}-{seed}.json"


def summarize(records: list[dict]) -> dict:
    arms: dict[str, dict[str, int]] = {}
    pairs: dict[int, dict[str, str]] = {}
    for row in records:
        arm = row["arm"]
        if row["agent"]["status"] == "error" or row["grade"]["status"] == "error":
            outcome = "error"
        else:
            outcome = "pass" if row["grade"]["status"] == "pass" else "fail"
        counts = arms.setdefault(arm, {"scheduled": 0, "pass": 0, "fail": 0, "error": 0})
        counts["scheduled"] += 1
        counts[outcome] += 1
        pairs.setdefault(row["seed"], {})[arm] = outcome
    repeat = {}
    for arm, counts in arms.items():
        n = counts["scheduled"]
        c = counts["pass"]
        if counts["error"] == 0 and n >= 2:
            pairs_total = comb(n, 2)
            repeat[arm] = {
                "pass_at_2": (pairs_total - comb(n - c, 2)) / pairs_total,
                "pass_pow_2": comb(c, 2) / pairs_total,
            }
    return {
        "arms": arms, "pairs": {str(seed): values for seed, values in pairs.items()},
        "repeat": repeat,
    }


def runtime_identity(config: dict) -> dict:
    runtime = verify_runtime(config)
    if runtime["status"] != "ok":
        raise RuntimeError(f"local model admission failed: {runtime.get('reason')}")
    docker = subprocess.run(
        ["docker", "version", "--format", "{{.Server.Version}}"],
        capture_output=True, text=True, timeout=15, check=True,
    ).stdout.strip()
    if docker != config["docker_engine"]:
        raise RuntimeError("Docker engine differs from the frozen trial runtime")
    return {**runtime["observed"], "docker_engine": docker}


def live(base: Path, config: dict, output: Path) -> None:
    inputs = locked_inputs()
    output.mkdir()
    runtime = runtime_identity(config)
    control_results = controls(base, config)
    write_json(output / "freeze.json", {
        "inputs": inputs, "runtime": runtime, "controls": control_results,
    })
    initial = {path: (base / path).read_text(encoding="utf-8") for path in config["editable_files"]}
    task = (HERE / "TASK.md").read_text(encoding="utf-8")
    records = []
    hashes = {}

    def smoke(files: dict[str, str], remaining: float) -> str:
        return check_edit(base, make_patch(initial, files), config, remaining)

    for arm, seed in config["schedule"]:
        if frozen_inputs() != inputs or runtime_identity(config) != runtime:
            raise RuntimeError("frozen code or model runtime changed during trials")
        print(f"starting {arm} seed {seed}", flush=True)
        suffix = config["checklist"] if arm == "checklist" else ""
        files, agent_log = attempt(initial.copy(), task, suffix, config, seed, smoke=smoke)
        patch = make_patch(initial, files)
        result = evaluate(base, patch, config)
        row = {
            "arm": arm, "seed": seed, "agent": agent_log, "patch": patch,
            "patch_sha256": text_digest(patch), "grade": result,
        }
        name = filename(arm, seed)
        write_json(output / name, row)
        hashes[name] = file_digest(output / name)
        records.append(row)
        print(f"{arm} seed {seed}: {agent_log['status']} / {result['status']}", flush=True)
    if frozen_inputs() != inputs or runtime_identity(config) != runtime:
        raise RuntimeError("frozen code or model runtime changed during trials")
    summary = summarize(records)
    write_json(output / "manifest.json", {
        "freeze_sha256": file_digest(output / "freeze.json"),
        "records": hashes, "summary": summary,
    })
    print(json.dumps(summary, sort_keys=True))


def replay(base: Path, config: dict, evidence: Path) -> None:
    manifest = read_json(evidence / "manifest.json")
    freeze = read_json(evidence / "freeze.json")
    if manifest["freeze_sha256"] != file_digest(evidence / "freeze.json"):
        raise ValueError("freeze record hash mismatch")
    if freeze["inputs"] != locked_inputs():
        raise ValueError("frozen input hash mismatch")
    names = {filename(arm, seed) for arm, seed in config["schedule"]}
    if manifest["records"].keys() != names:
        raise ValueError("trial inventory differs from the frozen schedule")
    records = []
    for arm, seed in config["schedule"]:
        name = filename(arm, seed)
        path = evidence / name
        if file_digest(path) != manifest["records"][name]:
            raise ValueError(f"trial record hash mismatch: {name}")
        row = read_json(path)
        if row["arm"] != arm or row["seed"] != seed:
            raise ValueError(f"trial identity mismatch: {name}")
        if text_digest(row["patch"]) != row["patch_sha256"]:
            raise ValueError(f"patch hash mismatch: {name}")
        records.append(row)
    if controls(base, config) != freeze["controls"]:
        raise ValueError("replayed control results differ")
    for row in records:
        name = filename(row["arm"], row["seed"])
        result = evaluate(base, row["patch"], config)
        if verdict(result) != verdict(row["grade"]):
            raise ValueError(f"replayed trial verdict differs: {name}")
        print(f"replayed {name}: {result['status']}", flush=True)
    summary = summarize(records)
    if summary != manifest["summary"]:
        raise ValueError("replayed trial summary differs")
    print(json.dumps(summary, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("validate", "live", "replay"))
    parser.add_argument("--scratch", type=Path, help="existing directory for temporary copies")
    parser.add_argument("--output", type=Path, help="new directory for live trial evidence")
    parser.add_argument("--evidence", type=Path, default=HERE / "smoke-evidence")
    args = parser.parse_args()
    if args.mode == "live" and args.output is None:
        parser.error("live requires --output")
    config = read_json(HERE / "contract.json")
    check_contract(config)
    with tempfile.TemporaryDirectory(dir=args.scratch) as temp:
        base = Path(temp) / "base"
        base.mkdir()
        export_base(base, config)
        if args.mode == "live":
            live(base, config, args.output)
        elif args.mode == "replay":
            replay(base, config, args.evidence)
        else:
            controls(base, config)


if __name__ == "__main__":
    main()
