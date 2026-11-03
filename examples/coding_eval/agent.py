"""Local coding agent using native function calls and in-memory line edits."""

from __future__ import annotations

import base64
import json
import math
import time
from collections.abc import Callable, Mapping
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import (
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)

_ENDPOINT = "http://127.0.0.1:11434"
_CONFIG_KEYS = (
    "ollama_version",
    "model",
    "model_digest",
    "max_turns",
    "num_ctx",
    "num_predict",
    "temperature",
    "request_timeout_s",
    "attempt_timeout_s",
)
_MAX_FILE_BYTES = 512 * 1024
_MAX_ACTION_BYTES = 128 * 1024
_MAX_FEEDBACK_BYTES = 256 * 1024
_MAX_REQUEST_BYTES = 2 * 1024 * 1024
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_ERROR_BYTES = 4096

_SYSTEM_PROMPT = (
    "You are a constrained coding agent. Work only on the supplied task and "
    "named in-memory files. Use the native functions read_file, replace_lines, "
    "smoke_test, and finish. After editing, you can use smoke_test to check "
    "syntax, imports, and one ordinary score. "
    "Read files before editing when needed. replace_lines uses "
    "one-based inclusive line numbers. Do not invent paths or external state. "
    "Call exactly one function per turn. Finish only after proposing the edit."
)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, new_url):
        raise RuntimeError(f"redirect refused: HTTP {code}")


def _preserve(raw: bytes) -> dict[str, str]:
    try:
        return {"encoding": "utf-8", "data": raw.decode("utf-8")}
    except UnicodeDecodeError:
        return {"encoding": "base64", "data": base64.b64encode(raw).decode("ascii")}


def _clip(value: str, limit: int) -> str:
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    suffix = "\n[truncated]"
    return raw[: max(0, limit - len(suffix.encode()))].decode("utf-8", "ignore") + suffix


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _config_error(config: dict) -> str | None:
    if not isinstance(config, Mapping):
        return "config_not_mapping"
    missing = [key for key in _CONFIG_KEYS if key not in config]
    if missing:
        return "missing_config:" + ",".join(missing)
    if any(not isinstance(config[key], str) or not config[key] for key in ("ollama_version", "model", "model_digest")):
        return "invalid_runtime_identity"
    if type(config["max_turns"]) is not int or config["max_turns"] < 0:
        return "invalid_max_turns"
    if type(config["num_ctx"]) is not int or config["num_ctx"] <= 0:
        return "invalid_num_ctx"
    if type(config["num_predict"]) is not int or config["num_predict"] <= 0:
        return "invalid_num_predict"
    if (
        isinstance(config["temperature"], bool)
        or not isinstance(config["temperature"], (int, float))
        or not math.isfinite(float(config["temperature"]))
        or config["temperature"] < 0
    ):
        return "invalid_temperature"
    if (
        isinstance(config["request_timeout_s"], bool)
        or not isinstance(config["request_timeout_s"], (int, float))
        or not math.isfinite(float(config["request_timeout_s"]))
        or config["request_timeout_s"] <= 0
    ):
        return "invalid_request_timeout_s"
    return None


def _request(path: str, method: str, body: bytes | None, timeout_s: float) -> tuple[int, bytes, dict[str, str]]:
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = Request(_ENDPOINT + path, data=body, headers=headers, method=method)
    opener = build_opener(ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(request, timeout=timeout_s) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES:
                return int(response.status), raw[:_MAX_RESPONSE_BYTES], {"error": "response_too_large"}
            return int(response.status), raw, {}
    except HTTPError as error:
        raw = error.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raw = raw[:_MAX_RESPONSE_BYTES]
            return int(error.code), raw, {"error": "response_too_large"}
        return int(error.code), raw, {"error": f"http_{error.code}"}


def _json_object(raw: bytes) -> tuple[dict[str, Any] | None, str | None]:
    if not raw:
        return None, "no_output"
    try:
        value = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return None, "invalid_utf8_response"
    except json.JSONDecodeError:
        return None, "malformed_json_response"
    return (value, None) if isinstance(value, dict) else (None, "response_not_object")


def _error(reason: str, **extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"status": "error", "reason": reason, "terminal_reason": reason}
    result.update(extra)
    return result


def verify_runtime(config: dict) -> dict:
    """Admit only the selected, already-running loopback Ollama identity."""
    invalid = _config_error(config)
    if invalid is not None:
        return _error("invalid_config", detail=invalid, endpoint=_ENDPOINT)
    timeout = float(config["request_timeout_s"])
    requests: list[dict[str, Any]] = []
    version = ""
    model = ""
    digest = ""
    for path in ("/api/version", "/api/tags"):
        try:
            code, raw, transport = _request(path, "GET", None, timeout)
        except (OSError, RuntimeError, URLError, TimeoutError) as error:
            return _error(
                "transport_error",
                detail=_clip(f"{type(error).__name__}: {error}", _MAX_ERROR_BYTES),
                requests=requests,
            )
        requests.append({"path": path, "method": "GET", "status_code": code, "transport": transport})
        if code < 200 or code >= 300:
            return _error("api_error", detail=transport.get("error", f"http_{code}"), requests=requests)
        if transport.get("error") == "response_too_large":
            return _error("response_too_large", requests=requests)
        document, parse_error = _json_object(raw)
        if parse_error is not None:
            return _error(parse_error, requests=requests)
        if path == "/api/version":
            if document.get("version") != config["ollama_version"]:
                return _error("ollama_version_mismatch", requests=requests)
            version = document["version"]
            continue
        entries = document.get("models")
        if not isinstance(entries, list):
            return _error("model_inventory_invalid", requests=requests)
        matches = [entry for entry in entries if isinstance(entry, dict) and entry.get("name") == config["model"]]
        if len(matches) != 1:
            return _error("model_missing_or_duplicate", requests=requests)
        digest = matches[0].get("digest", "")
        if not isinstance(digest, str) or digest.removeprefix("sha256:") != config["model_digest"]:
            return _error("model_digest_mismatch", requests=requests)
        model = config["model"]
    return {
        "status": "ok",
        "reason": "runtime_verified",
        "endpoint": _ENDPOINT,
        "requests": requests,
        "observed": {"ollama_version": version, "model": model, "model_digest": digest},
    }


def _tool_definitions(paths: list[str]) -> list[dict[str, Any]]:
    path_schema = {"type": "string", "enum": paths}
    return [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read one allowlisted in-memory file with line numbers.",
                "parameters": {
                    "type": "object",
                    "properties": {"path": path_schema},
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "replace_lines",
                "description": "Replace one inclusive range of lines in one allowlisted file.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": path_schema,
                        "start": {"type": "integer", "minimum": 1},
                        "end": {"type": "integer", "minimum": 1},
                        "text": {"type": "string"},
                    },
                    "required": ["path", "start", "end", "text"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "finish",
                "description": "Finish after the complete proposed edit is ready.",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "smoke_test",
                "description": "Check the current in-memory proposal with the scoped smoke callback.",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
        },
    ]


def _numbered(content: str) -> str:
    lines = content.splitlines(keepends=True)
    return "\n".join(f"{index:04d}: {line.rstrip(chr(13) + chr(10))}" for index, line in enumerate(lines, 1))


def _arguments(value: Any) -> tuple[dict[str, Any] | None, str | None]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None, "arguments_not_json"
    if not isinstance(value, dict):
        return None, "arguments_not_object"
    return value, None


def _tool_result(
    action: dict[str, Any],
    files: dict[str, str],
    smoke: Callable[[dict[str, str], float], str] | None,
    remaining_seconds: float,
) -> tuple[str, bool, str | None]:
    name = action.get("name")
    args, error = _arguments(action.get("arguments", {}))
    if error is not None:
        return f"INVALID_TOOL_CALL: {error}", False, error
    if name == "finish":
        if args:
            return "INVALID_TOOL_CALL: finish takes no arguments", False, "finish_arguments"
        return "", True, None
    if name == "smoke_test":
        if args:
            return "INVALID_TOOL_CALL: smoke_test takes no arguments", False, "smoke_test_arguments"
        if smoke is None:
            return "SMOKE_TEST rejected: callback unavailable", False, "smoke_test_unavailable"
        try:
            result = smoke(dict(files), max(0.0, remaining_seconds))
        except (OSError, RuntimeError, TypeError, ValueError):
            return "SMOKE_TEST rejected: callback failed", False, "smoke_test_failed"
        if not isinstance(result, str):
            return "SMOKE_TEST rejected: callback returned non-text", False, "smoke_test_result_invalid"
        return _clip("SMOKE_TEST: " + result, _MAX_FEEDBACK_BYTES), False, None
    if name == "read_file":
        if set(args) != {"path"} or not isinstance(args["path"], str):
            return "INVALID_TOOL_CALL: read_file requires only path", False, "read_arguments"
        path = args["path"]
        if path not in files:
            return "READ_FILE rejected: unknown file key", False, "unknown_file"
        return _clip(f"READ_FILE {path}\n{_numbered(files[path])}\nEND READ_FILE", _MAX_FEEDBACK_BYTES), False, None
    if name != "replace_lines":
        return "INVALID_TOOL_CALL: unknown function", False, "unknown_function"
    if set(args) != {"path", "start", "end", "text"}:
        return "INVALID_TOOL_CALL: replace_lines requires path,start,end,text", False, "replace_arguments"
    if not isinstance(args["path"], str) or type(args["start"]) is not int or type(args["end"]) is not int or not isinstance(args["text"], str):
        return "INVALID_TOOL_CALL: replace_lines fields have invalid types", False, "replace_types"
    path, start, end, text = args["path"], args["start"], args["end"], args["text"]
    if path not in files:
        return "REPLACE_LINES rejected: unknown file key", False, "unknown_file"
    if start < 1 or end < start:
        return "REPLACE_LINES rejected: invalid line range", False, "line_range"
    if len(text.encode("utf-8")) > _MAX_ACTION_BYTES:
        return "REPLACE_LINES rejected: replacement text too large", False, "text_too_large"
    content = files[path]
    lines = content.splitlines(keepends=True)
    if end > len(lines):
        return "REPLACE_LINES rejected: line range outside file", False, "line_range"
    if text and not text.endswith("\n"):
        text += "\n"
    replacement = "".join(lines[: start - 1]) + text + "".join(lines[end:])
    if len(replacement.encode("utf-8")) > _MAX_FILE_BYTES:
        return "REPLACE_LINES rejected: resulting file too large", False, "file_too_large"
    files[path] = replacement
    return f"REPLACE_LINES {path}:{start}-{end}: applied", False, None


def attempt(
    base_files: dict[str, str],
    task: str,
    arm_suffix: str,
    config: dict,
    seed: int,
    *,
    smoke: Callable[[dict[str, str], float], str] | None = None,
) -> tuple[dict[str, str], dict]:
    """Run a fresh bounded native-tool session without executing proposed code."""
    if not isinstance(base_files, Mapping) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in base_files.items()):
        return {}, _error("base_files_invalid")
    files = dict(base_files)
    if any(len(value.encode("utf-8")) > _MAX_FILE_BYTES for value in files.values()):
        return files, _error("base_file_too_large")
    if not isinstance(task, str) or not isinstance(arm_suffix, str) or type(seed) is not int:
        return files, _error("attempt_arguments_invalid")
    invalid = _config_error(config)
    if invalid is not None:
        return files, _error("invalid_config", detail=invalid)
    suffix = "\n" + arm_suffix if arm_suffix else ""
    paths = sorted(files)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _SYSTEM_PROMPT + suffix},
        {"role": "user", "content": json.dumps({"task": task, "files": paths}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))},
    ]
    turns: list[dict[str, Any]] = []
    evidence: dict[str, Any] = {
        "schema_version": 1,
        "status": "budget",
        "terminal_reason": "max_turns_exhausted",
        "seed": seed,
        "endpoint": _ENDPOINT,
        "model": config["model"],
        "arm_suffix": arm_suffix,
        "turns": turns,
    }
    deadline = time.monotonic() + config["attempt_timeout_s"]
    for number in range(1, config["max_turns"] + 1):
        request_payload = {
            "model": config["model"],
            "messages": messages,
            "stream": False,
            "think": False,
            "tools": _tool_definitions(paths),
            "options": {
                "temperature": config["temperature"],
                "num_ctx": config["num_ctx"],
                "num_predict": config["num_predict"],
                "seed": seed,
            },
        }
        request_bytes = _json_bytes(request_payload)
        turn: dict[str, Any] = {"turn": number, "request": _preserve(request_bytes)}
        if len(request_bytes) > _MAX_REQUEST_BYTES or time.monotonic() >= deadline:
            turn["terminal_reason"] = "request_too_large" if len(request_bytes) > _MAX_REQUEST_BYTES else "deadline_exhausted"
            turns.append(turn)
            evidence["status"] = "error"
            evidence["terminal_reason"] = turn["terminal_reason"]
            break
        try:
            code, response_bytes, transport = _request(
                "/api/chat", "POST", request_bytes, min(float(config["request_timeout_s"]), max(0.01, deadline - time.monotonic()))
            )
        except (OSError, RuntimeError, URLError, TimeoutError) as error:
            turn.update({"terminal_reason": "transport_error", "error": _clip(f"{type(error).__name__}: {error}", _MAX_ERROR_BYTES)})
            turns.append(turn)
            evidence["status"] = "error"
            evidence["terminal_reason"] = "transport_error"
            break
        turn["response"] = _preserve(response_bytes)
        if time.monotonic() >= deadline:
            turn["terminal_reason"] = "deadline_exhausted"
            evidence["terminal_reason"] = turn["terminal_reason"]
            turns.append(turn)
            break
        if transport:
            turn["transport"] = transport
        if code < 200 or code >= 300:
            turn["terminal_reason"] = transport.get("error", f"http_{code}")
            turns.append(turn)
            evidence["status"] = "error"
            evidence["terminal_reason"] = turn["terminal_reason"]
            break
        if transport.get("error") == "response_too_large":
            turn["terminal_reason"] = "response_too_large"
            turns.append(turn)
            evidence["status"] = "error"
            evidence["terminal_reason"] = "response_too_large"
            break
        document, parse_error = _json_object(response_bytes)
        if parse_error is not None:
            turn["terminal_reason"] = parse_error
            turns.append(turn)
            evidence["status"] = "error"
            evidence["terminal_reason"] = parse_error
            break
        if "error" in document:
            reason = "api_error:" + _clip(str(document["error"]), _MAX_ERROR_BYTES)
            turn["terminal_reason"] = reason
            turns.append(turn)
            evidence["status"] = "error"
            evidence["terminal_reason"] = reason
            break
        if document.get("done") is not True:
            turn["terminal_reason"] = "incomplete_response"
            turns.append(turn)
            evidence["status"] = "error"
            evidence["terminal_reason"] = "incomplete_response"
            break
        message = document.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            turn["terminal_reason"] = "assistant_message_invalid"
            turns.append(turn)
            evidence["status"] = "error"
            evidence["terminal_reason"] = "assistant_message_invalid"
            break
        tool_calls = message.get("tool_calls")
        messages.append(message)
        if not isinstance(tool_calls, list) or len(tool_calls) != 1:
            feedback = "INVALID_TOOL_CALL: exactly one native function call is required"
            turn.update({"feedback": feedback, "terminal_reason": "invalid_tool_call"})
            messages.append({"role": "user", "content": feedback})
            turns.append(turn)
            continue
        call = tool_calls[0]
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict) or not isinstance(function.get("name"), str):
            feedback = "INVALID_TOOL_CALL: function envelope is invalid"
            turn.update({"feedback": feedback, "terminal_reason": "invalid_tool_call"})
            messages.append({"role": "user", "content": feedback})
            turns.append(turn)
            continue
        action = {"name": function["name"], "arguments": function.get("arguments", {})}
        feedback, finished, action_error = _tool_result(
            action,
            files,
            smoke,
            max(0.0, deadline - time.monotonic()),
        )
        turn["action"] = action
        if finished:
            turn["terminal_reason"] = "model_finished"
            turns.append(turn)
            evidence["status"] = "finished"
            evidence["terminal_reason"] = "model_finished"
            break
        turn["feedback"] = feedback
        if action_error is not None:
            turn["terminal_reason"] = "invalid_tool_call" if feedback.startswith("INVALID_TOOL_CALL") else "tool_rejected"
        tool_name = action["name"]
        tool_message = {"role": "tool", "tool_name": tool_name, "content": feedback}
        messages.append(tool_message)
        turns.append(turn)
    evidence["files"] = dict(files)
    evidence["turn_count"] = len(turns)
    return files, evidence

