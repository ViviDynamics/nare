"""Spend over all work divided by independently verified tasks."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from benchmarks.runner import report
from benchmarks.runner.grade import parse_stdout
from benchmarks.runner.judge import score
from benchmarks.runner.report import CaseDelta, Comparison, RepRecord
from benchmarks.tests.test_judge import FakeJudge
from nare import Message, Reply


def task(**changes: Any) -> RepRecord:
    return replace(
        RepRecord(
            "task",
            0,
            "pass",
            (),
            None,
            "",
            "done",
            "end_turn",
            1,
            usage={"input": 10, "output": 5},
            cost=0.10,
            retries=0,
        ),
        **changes,
    )


def test_pooled_cost_counts_failed_tasks_and_all_judge_replies() -> None:
    rows = [
        task(judge_attempt_costs=[0.01, 0.02]),
        task(rep=1, cost=0.25, outcome="fail"),
        task(case="hard", cost=0.50, outcome="error", error_cause="sandbox_error"),
        task(case="hard", rep=1, cost=0.12, cost_estimated=True),
    ]
    total = report.verified_cost(rows)
    assert total.attempts == 4 and total.verified == 2
    assert total.known_usd == pytest.approx(1)
    assert total.usd_per_verified == pytest.approx(0.5)
    assert total.tokens_per_verified == 30
    assert total.judge_calls == 2 and total.estimated
    deltas = tuple(
        CaseDelta(row.case, "ok", row, None, None, ()) for row in report.summarize(rows)
    )
    rendered = report.render(Comparison(deltas, 0))
    assert "2/4 verified" in rendered and "~$0.500000" in rendered


def test_missing_cost_and_zero_verified_never_count_as_free() -> None:
    for bad in (
        task(cost=None),
        task(retries=1),
        task(judge_attempt_costs=[0.05, None]),
        task(error_cause="agent_http_error", outcome="error"),
    ):
        t = report.verified_cost([task(), bad])
        assert t.usd_per_verified is None and t.incomplete == 1
        assert t.known_usd >= 0.1
    t = report.verified_cost([task(outcome="fail")])
    assert t.usd_per_verified is None and t.tokens_per_verified is None
    assert t.known_usd == 0.1
    assert report.verified_cost([task(cost=0)]).usd_per_verified == 0


def test_agent_retries_survive_the_result_line() -> None:
    result = parse_stdout(
        json.dumps({"type": "result", "retries": 2, "usage": {"cost": -1}})
    )
    assert result is not None and result.retries == 2 and result.cost is None


async def test_unparseable_paid_judge_replies_still_count() -> None:
    from benchmarks.tests import test_judge

    class Priced(FakeJudge):
        async def turn(
            self, messages: list[Message], tools: list[dict[str, Any]]
        ) -> Reply:
            return replace(await super().turn(messages, tools), cost=0.03)

    t = Priced("bad", '{"met":[true,true],"reasons":["ok","ok"]}')
    _, _, attempts = await score(test_judge.CASE, "diff", "done", transport=t)
    assert [x.cost for x in attempts] == [0.03, 0.03]


@pytest.mark.parametrize("status", ["done", "error"])
async def test_runner_keeps_routing_and_counts_repairs_on_all_outcomes(
    status: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchmarks.runner.__main__ import run_rep
    from benchmarks.runner.sandbox import RunArtifacts
    from benchmarks.tests.test_main import CONFIG, fake_sandbox, sandboxed

    route = {"turn": 2, "route": "primary", "effort": "medium"}
    line = json.dumps(
        {
            "type": "result",
            "status": status,
            "retries": 0,
            "routing": [route],
            "corrections": [{"kind": "domain"}],
            "usage": {"cost": 0.01},
        }
    )
    fake_sandbox(monkeypatch, RunArtifacts(line, "", 0, False, 1.0))
    rep = await run_rep(sandboxed(tmp_path), CONFIG, None, 0, tmp_path / "r" / "s")
    assert rep.routing == [route] and rep.corrections == 1
    assert rep.cost == 0.01 and rep.retries == 0


def test_matrix_keeps_verified_spend_separate_for_each_model() -> None:
    def column(rows: list[RepRecord]) -> Comparison:
        return Comparison(
            tuple(
                CaseDelta(s.case, "ok", s, None, None, ())
                for s in report.summarize(rows)
            ),
            0,
        )

    matrix = report.render_matrix(
        [
            ("small", column([task(), task(case="hard", cost=0.35, outcome="fail")])),
            ("large", column([task(cost=0.4), task(case="hard", cost=0.8)])),
        ],
        "judge",
    )
    assert "small | 1/2 verified, $0.450000 per verified task" in matrix
    assert "large | 2/2 verified, $0.600000 per verified task" in matrix


def test_unclassified_provider_error_has_an_incomplete_receipt() -> None:
    failed = task(outcome="error", status="error", stop_reason=None, cost=0.0)
    total = report.verified_cost([task(), failed])
    assert total.incomplete == 1
    assert total.known_usd == 0.1 and total.usd_per_verified is None


def test_partial_usage_keeps_the_paid_subtotal_and_suppresses_rates() -> None:
    line = parse_stdout(
        json.dumps(
            dict(
                type="result",
                usage=dict(
                    input=50, output=5, cost=None, incomplete=True, known_cost=0.02
                ),
            )
        )
    )
    assert line and line.usage_incomplete and line.known_cost == 0.02
    partial = task(
        cost=line.cost,
        usage_incomplete=line.usage_incomplete,
        known_cost=line.known_cost,
    )
    cost = report.verified_cost([task(), partial])
    assert cost.incomplete == 1 and cost.known_usd == pytest.approx(0.12)
    assert cost.usd_per_verified is None and cost.tokens_per_verified is None
    assert (
        report.pooled_cost([cost, report.verified_cost([task()])]).tokens_per_verified
        is None
    )
