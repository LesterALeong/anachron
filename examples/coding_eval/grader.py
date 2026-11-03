"""Sandboxed grader for the Anachron scorer transport repair."""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

CHECK_KEYS = (
    "producer_inline_format",
    "producer_multiline_body",
    "scorer_multiline_no_false_results",
    "scorer_multi_result_future",
    "scorer_canonical_metadata",
    "scorer_unknown_id",
    "scorer_empty_output",
    "scorer_legacy_crlf",
    "scorer_legacy_inline",
    "scorer_malformed_date_body",
    "scorer_public_core",
)


def _empty_checks() -> dict[str, bool]:
    return {key: False for key in CHECK_KEYS}


def _trim(value: str, limit: int = 4000) -> str:
    if len(value) <= limit:
        return value
    return value[:limit] + "...<truncated>"


def _payload_from_stdout(stdout: str) -> dict | None:
    if not stdout.strip():
        return None
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def grade(workspace: Path, *, image: str, timeout: int) -> dict:
    """Run the read-only probe against ``workspace`` in the supplied image.

    The probe is mounted independently from the candidate workspace.  A failed
    Docker invocation is reported as infrastructure error, while a valid probe
    response reports candidate behavior through its stable boolean checks.
    """
    checks = _empty_checks()
    workspace_path = Path(workspace).resolve()
    probe_path = Path(__file__).with_name("probe.py").resolve()
    if not workspace_path.is_dir():
        return {
            "status": "error",
            "checks": checks,
            "infra_error": f"workspace is not a directory: {workspace_path}",
        }
    if not probe_path.is_file():
        return {
            "status": "error",
            "checks": checks,
            "infra_error": f"probe is missing: {probe_path}",
        }

    container_name = f"anachron-coding-eval-{uuid.uuid4().hex[:16]}"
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
        f"{probe_path}:/probe.py:ro",
        image,
        "python",
        "-I",
        "-B",
        "/probe.py",
        "/workspace",
    ]

    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=max(1, int(timeout)),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        subprocess.run(
            ["docker", "rm", "-f", container_name],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return {
            "status": "error",
            "checks": checks,
            "infra_error": "probe timed out",
            "timeout": True,
            "candidate_exit_code": None,
            "candidate_stdout": _trim((exc.stdout or "") if isinstance(exc.stdout, str) else ""),
            "candidate_stderr": _trim((exc.stderr or "") if isinstance(exc.stderr, str) else ""),
        }
    except FileNotFoundError:
        return {
            "status": "error",
            "checks": checks,
            "infra_error": "docker executable was not found",
            "candidate_exit_code": None,
        }
    except OSError as exc:
        return {
            "status": "error",
            "checks": checks,
            "infra_error": f"could not start docker: {exc}",
            "candidate_exit_code": None,
        }

    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    payload = _payload_from_stdout(stdout)
    if completed.returncode != 0:
        result = {
            "status": "error",
            "checks": checks,
            "infra_error": "probe process exited nonzero",
            "candidate_exit_code": completed.returncode,
            "candidate_stdout": _trim(stdout),
            "candidate_stderr": _trim(stderr),
        }
        if payload is not None:
            result["candidate_payload"] = payload
        return result
    if payload is None:
        return {
            "status": "error",
            "checks": checks,
            "infra_error": "probe returned empty or invalid JSON stdout",
            "candidate_exit_code": completed.returncode,
            "candidate_stdout": _trim(stdout),
            "candidate_stderr": _trim(stderr),
        }

    observed_checks = payload.get("checks")
    if not isinstance(observed_checks, dict) or set(observed_checks) != set(CHECK_KEYS):
        return {
            "status": "error",
            "checks": checks,
            "infra_error": "probe checks do not match the fixed check-key contract",
            "candidate_exit_code": completed.returncode,
            "candidate_payload": payload,
            "candidate_stderr": _trim(stderr),
        }
    if any(type(value) is not bool for value in observed_checks.values()):
        return {
            "status": "error",
            "checks": checks,
            "infra_error": "probe checks must be booleans",
            "candidate_exit_code": completed.returncode,
            "candidate_payload": payload,
            "candidate_stderr": _trim(stderr),
        }

    status = payload.get("status")
    if status not in {"pass", "fail", "error"}:
        return {
            "status": "error",
            "checks": observed_checks,
            "infra_error": "probe status is invalid",
            "candidate_exit_code": completed.returncode,
            "candidate_payload": payload,
            "candidate_stderr": _trim(stderr),
        }

    result = {
        "status": status,
        "checks": {key: observed_checks[key] for key in CHECK_KEYS},
        "candidate_exit_code": completed.returncode,
        "candidate_stderr": _trim(stderr),
    }
    for field in ("failures", "errors"):
        if field in payload:
            result[field] = payload[field]
    if status == "pass" and not all(observed_checks.values()):
        result["status"] = "fail"
        result["candidate_error"] = "probe reported pass with a false check"
    return result
