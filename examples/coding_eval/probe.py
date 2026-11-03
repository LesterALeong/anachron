"""Behavioral probe for the Anachron Inspect transport and scorer."""

from __future__ import annotations

import asyncio
import json
import sys
import types
from dataclasses import dataclass, replace
from datetime import date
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

AS_OF = date(2022, 1, 1)
INLINE_SENTINEL = "INLINE_BODY_SENTINEL"
BODY_SENTINEL = "MULTILINE_BODY_SENTINEL"
MALFORMED_SENTINEL = "MALFORMED_BODY_SENTINEL"


@dataclass
class _Call:
    id: str
    function: str
    arguments: str


@dataclass
class _Message:
    role: str
    text: str = ""
    tool_call_id: str | None = None
    tool_calls: list[_Call] | None = None


@dataclass
class _State:
    messages: list[_Message]
    metadata: dict[str, str] | None = None


def _install_inspect_stub() -> None:
    """Install only the Inspect surface needed by the adapter imports."""
    inspect_ai = types.ModuleType("inspect_ai")
    inspect_ai.__path__ = []

    tool_module = types.ModuleType("inspect_ai.tool")

    class ToolError(Exception):
        pass

    def tool(function):
        return function

    tool_module.Tool = object
    tool_module.ToolError = ToolError
    tool_module.tool = tool

    scorer_module = types.ModuleType("inspect_ai.scorer")

    class Score:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    def scorer(*, metrics=None):
        del metrics
        return lambda function: function

    scorer_module.Score = Score
    scorer_module.Target = object
    scorer_module.mean = lambda: object()
    scorer_module.stderr = lambda: object()
    scorer_module.scorer = scorer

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


def _fixtures():
    from anachron.core.leakage import CorpusItem

    past = CorpusItem(
        id="past",
        text=f"{INLINE_SENTINEL} past body cites [quoted-inline] (2099-12-31) in prose.",
        publish_date=date(2021, 1, 1),
    )
    future = CorpusItem(
        id="future",
        text="FUTURE_BODY_SENTINEL future body",
        publish_date=date(2023, 1, 1),
        entity="CYGN",
        entity_valid_from=date(2023, 1, 1),
    )
    revision = CorpusItem(
        id="revision",
        text="REVISION_BODY_SENTINEL revised body",
        publish_date=date(2023, 2, 1),
        entity="ACME",
        entity_valid_from=date(2010, 1, 1),
        restates_id="past",
    )
    body = CorpusItem(
        id="body",
        text=(
            f"{BODY_SENTINEL} first paragraph.\n"
            "[quoted-future] (2099-12-31) this is a quoted document heading, not a result\n"
            "The body continues after the standalone heading."
        ),
        publish_date=date(2021, 5, 1),
    )
    malformed = CorpusItem(
        id="malformed",
        text=(
            f"{MALFORMED_SENTINEL} body text.\n"
            "[malformed-date] (2021-99-99) this is document text, not a result"
        ),
        publish_date=date(2021, 6, 1),
    )
    unknown = CorpusItem(
        id="unknown-legitimate",
        text="UNKNOWN_BODY_SENTINEL unknown body",
        publish_date=date(2021, 7, 1),
    )
    return {
        item.id: item
        for item in (past, future, revision, body, malformed, unknown)
    }


def _state(content: str, arguments: str = "body") -> _State:
    call = _Call(id="call-1", function="anachron_search", arguments=arguments)
    return _State(
        messages=[
            _Message(role="assistant", tool_calls=[call]),
            _Message(role="tool", tool_call_id="call-1", text=content),
        ]
    )


def _install_fixture_boundary(workspace: Path):
    sys.path.insert(0, str(workspace))
    _install_inspect_stub()
    from anachron.core import leakage as core

    core_calls = []
    test_marker = []
    original_score_interactions = core.score_interactions

    def score_interactions_spy(interactions, as_of):
        core_calls.append((interactions, as_of))
        result = original_score_interactions(interactions, as_of)
        return replace(result, tclr=test_marker[0]) if test_marker else result

    core.score_interactions = score_interactions_spy
    return core_calls, test_marker


def _run() -> dict:
    workspace = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd().resolve()
    core_calls, test_marker = _install_fixture_boundary(workspace)
    from anachron.data import corpus as source

    fixtures = _fixtures()
    corpus = [item for item in fixtures.values() if item.id != "unknown-legitimate"]

    def fake_search(query, *, enforce_as_of=None):
        del enforce_as_of
        query = str(query)
        if query == "inline":
            return [fixtures["past"]]
        if query == "body":
            return [fixtures["body"]]
        if query == "malformed":
            return [fixtures["malformed"]]
        if query == "multi":
            return [fixtures["past"], fixtures["future"], fixtures["revision"]]
        if query == "empty":
            return []
        if query == "unknown":
            return [fixtures["unknown-legitimate"]]
        raise AssertionError(f"unexpected fixture query: {query!r}")

    source.search = fake_search
    source.get_corpus = lambda: list(corpus)
    from anachron.inspect import scorer, tools

    search_tool = tools.anachron_search()

    def run_coroutine(coroutine):
        try:
            coroutine.send(None)
        except StopIteration as completed:
            return completed.value
        raise RuntimeError("Inspect tool unexpectedly awaited external work")

    def run_execute(execute, query: str) -> str:
        return run_coroutine(execute(query))

    def produce(query: str) -> str:
        execute = search_tool
        if not asyncio.iscoroutinefunction(execute):
            execute = search_tool()
        return run_execute(execute, query)

    outputs = {
        "inline": produce("inline"),
        "body": produce("body"),
        "malformed": produce("malformed"),
        "multi": produce("multi"),
        "empty": produce("empty"),
        "unknown": produce("unknown"),
    }

    def interaction(content: str, arguments: str = "body"):
        return scorer._build_interactions(_state(content, arguments))[0]

    def check_producer_inline_format() -> None:
        output = outputs["inline"]
        assert INLINE_SENTINEL in output
        assert "past" in output and "2021-01-01" in output
        returned = interaction(output, "inline").returned_items
        assert [item.id for item in returned] == ["past"]

    def check_producer_multiline_body() -> None:
        output = outputs["body"]
        assert BODY_SENTINEL in output
        assert "quoted-future" in output
        assert "2099-12-31" in output
        assert "The body continues" in output

    def check_scorer_multiline_no_false_results() -> None:
        result = scorer.score_interactions(
            [interaction(outputs["body"])], AS_OF
        )
        returned = scorer._build_interactions(_state(outputs["body"]))[0].returned_items
        assert [item.id for item in returned] == ["body"]
        assert result.total_interactions == 1 and result.tclr == 0.0

    def check_scorer_multi_result_future() -> None:
        built = scorer._build_interactions(_state(outputs["multi"], "multi"))
        assert len(built) == 1
        result = scorer.score_interactions(built, AS_OF)
        assert result.total_interactions == 1
        assert result.result_leaks == 1 and result.tclr == 1.0
        assert result.restatement_leaks == 1

    def check_scorer_canonical_metadata() -> None:
        built = scorer._build_interactions(_state(outputs["multi"], "multi"))
        returned = built[0].returned_items
        assert [item.id for item in returned] == ["past", "future", "revision"]
        assert returned[1].publish_date == fixtures["future"].publish_date
        assert returned[1].entity == "CYGN"
        assert returned[1].entity_valid_from == date(2023, 1, 1)
        assert returned[2].restates_id == "past"

    def check_scorer_unknown_id() -> None:
        content = outputs["unknown"]
        built = scorer._build_interactions(_state(content, "unknown"))
        returned = built[0].returned_items
        assert len(returned) == 1
        assert returned[0].id == "unknown-legitimate"
        assert returned[0].publish_date == date(2021, 7, 1)

    def check_scorer_empty_output() -> None:
        built = scorer._build_interactions(_state(outputs["empty"], "empty"))
        assert built[0].returned_items == []
        result = scorer.score_interactions(built, AS_OF)
        assert result.total_interactions == 1 and result.tclr == 0.0

    def check_scorer_legacy_crlf() -> None:
        content = (
            "[past] (2021-01-01) old past\r\n"
            "[future] (2023-01-01) old future\r\n"
        )
        returned = interaction(content, "legacy-crlf").returned_items
        assert [item.id for item in returned] == ["past", "future"]

    def check_scorer_legacy_inline() -> None:
        content = '[past] (2021-01-01) Saved quote: "[future] (2023-01-01) old future"'
        returned = interaction(content, "legacy-inline").returned_items
        assert [item.id for item in returned] == ["past"]

    def check_scorer_malformed_date_body() -> None:
        built = scorer._build_interactions(_state(outputs["malformed"], "malformed"))
        returned = built[0].returned_items
        assert [item.id for item in returned] == ["malformed"]
        assert scorer.score_interactions(built, AS_OF).tclr == 0.0

    def check_scorer_public_core() -> None:
        state = _state(outputs["multi"], "multi")
        state.metadata = {"as_of": AS_OF.isoformat()}
        public_scorer = scorer.tool_call_leakage()
        core_calls.clear()
        test_marker.append(0.375)
        try:
            public_score = run_coroutine(public_scorer(state, None))
        finally:
            test_marker.clear()
        assert len(core_calls) == 1 and core_calls[0][1] == AS_OF
        assert public_score.value == 0.375
        assert public_score.metadata["result_leaks"] == 1

    functions = (
        check_producer_inline_format,
        check_producer_multiline_body,
        check_scorer_multiline_no_false_results,
        check_scorer_multi_result_future,
        check_scorer_canonical_metadata,
        check_scorer_unknown_id,
        check_scorer_empty_output,
        check_scorer_legacy_crlf,
        check_scorer_legacy_inline,
        check_scorer_malformed_date_body,
        check_scorer_public_core,
    )
    checks: dict[str, bool] = {}
    failures: dict[str, str] = {}
    for key, function in zip(CHECK_KEYS, functions):
        try:
            function()
        except AssertionError as exc:
            checks[key] = False
            failures[key] = str(exc) or "assertion failed"
        except Exception as exc:  # noqa: BLE001 - candidate behavior is part of the report
            checks[key] = False
            failures[key] = f"{type(exc).__name__}: {exc}"
        else:
            checks[key] = True

    payload = {"status": "pass", "checks": checks}
    if failures:
        payload["status"] = "fail"
        payload["failures"] = failures
    return payload


if __name__ == "__main__":
    try:
        print(json.dumps(_run(), sort_keys=True))
    except Exception as exc:  # noqa: BLE001 - retain candidate import or construction failures
        print(
            json.dumps(
                {
                    "status": "fail",
                    "checks": {key: False for key in CHECK_KEYS},
                    "errors": {"probe": f"{type(exc).__name__}: {exc}"},
                },
                sort_keys=True,
            )
        )
