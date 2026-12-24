"""A fixed, independently scored panel. No live credentials in these tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2
import pytest

from benchmarks.runner.__main__ import main


def serve(monkeypatch: pytest.MonkeyPatch, answers: list[str]) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def answer(req: httpx2.Request) -> httpx2.Response:
        if req.method == "GET":
            return httpx2.Response(404)
        payload = json.loads(req.content)
        seen.append(payload)
        delta = {"content": json.dumps({"answer": answers.pop(0)})}
        frames = [
            {"choices": [{"index": 0, "delta": delta, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 5}},
        ]
        body = (
            "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
            + "data: [DONE]\n\n"
        )
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=body.encode()
        )

    original = httpx2.AsyncClient

    def client(*a: Any, **kw: Any) -> httpx2.AsyncClient:
        return original(*a, **kw, transport=httpx2.MockTransport(answer))

    monkeypatch.setattr(httpx2, "AsyncClient", client)
    monkeypatch.setenv("OPENAI_API_KEY", "test-only-key")
    monkeypatch.setenv("NARE_BASE_URL", "https://api.invalid/v1")
    monkeypatch.setenv("NARE_BENCH_GLM_MODEL", "private-route")
    return seen


def test_weekly_invocation_is_idempotent_and_grades_wrong_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = serve(monkeypatch, ["wrong"] * 3)
    args = [
        "economics",
        "--models",
        "glm",
        "--case",
        "extract",
        "--weekly",
        "--reps",
        "1",
        "--out",
        str(tmp_path),
    ]
    assert main(args) == 0
    assert main(args) == 0
    assert [p["reasoning_effort"] for p in seen] == ["low", "medium", "high"]
    [summary] = tmp_path.glob("*/summary.json")
    stats = json.loads(summary.read_text())["models"]["glm"]
    assert stats["verified"] == 0 and stats["attempts"] == 1 and stats["tokens"] == 75
    assert stats["usd_per_verified"] is None
    [trials] = tmp_path.glob("*/trials.jsonl")
    row = json.loads(trials.read_text())
    assert row["outcome"] == "fail" and row["turns"] == 3
    for file in [trials, summary]:
        assert "private-route" not in file.read_text()
        assert "test-only-key" not in file.read_text()


def test_panel_checks_all_models_before_spending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = serve(monkeypatch, [])
    monkeypatch.delenv("NARE_BENCH_SOL_MODEL", raising=False)
    assert main(["economics", "--models", "glm", "sol", "--out", str(tmp_path)]) == 2
    assert not seen and not list(tmp_path.iterdir())


def test_dry_run_enumerates_every_family_without_a_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert main(["economics", "--dry-run", "--out", str(tmp_path)]) == 0
    plan = capsys.readouterr().out.lower()
    assert all(x in plan for x in ("glm", "deepseek", "sonnet", "terra", "sol"))
    assert not list(tmp_path.iterdir())


def test_panel_does_not_trust_a_claim_that_files_were_edited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = serve(monkeypatch, ["done"] * 3)
    assert (
        main(
            [
                "economics",
                "--models",
                "glm",
                "--case",
                "patch",
                "--reps",
                "1",
                "--out",
                str(tmp_path),
            ]
        )
        == 0
    )
    assert len(seen) == 3
    [trials] = tmp_path.glob("*/trials.jsonl")
    assert json.loads(trials.read_text())["outcome"] == "fail"


def test_five_slots_rotate_on_matched_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchmarks.runner.panel import MODELS, task

    answers = [task("extract", rep).answer for rep in (1, 2) for _ in MODELS]
    seen = serve(monkeypatch, answers)
    for slot in MODELS:
        monkeypatch.setenv(f"NARE_BENCH_{slot.upper()}_MODEL", slot)
    assert (
        main(["economics", "--case", "extract", "--reps", "2", "--out", str(tmp_path)])
        == 0
    )
    assert [q["model"] for q in seen] == [*MODELS, *MODELS[1:], MODELS[0]]
    [trials] = tmp_path.glob("*/trials.jsonl")
    rows = [json.loads(line) for line in trials.read_text().splitlines()]
    assert len(rows) == 10 and all(r["outcome"] == "pass" for r in rows)
    for rep in (1, 2):
        assert len({r["case_hash"] for r in rows if r["rep"] == rep}) == 1
    [report] = tmp_path.glob("*/summary.json")
    assert all(
        x["verified"] == 2 for x in json.loads(report.read_text())["models"].values()
    )


def test_incomplete_week_cannot_be_billed_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    seen = serve(monkeypatch, [])
    partial = tmp_path / datetime.now(UTC).strftime("%G-W%V")
    partial.mkdir()
    (partial / "trials.jsonl").write_text("reserved\n")
    assert (
        main(["economics", "--weekly", "--models", "glm", "--out", str(tmp_path)]) == 2
    )
    assert not seen and (partial / "trials.jsonl").read_text() == "reserved\n"


def test_additional_cases_have_distinct_inputs_and_independent_answers() -> None:
    from benchmarks.runner.panel import CASES, task

    assert len(CASES) == 6
    # The slowest chain changes after the first build.
    assert [task("schedule", i).answer for i in (1, 2, 3)] == [
        "27|boot>lib>api>test>ship",
        "28|boot>assets>pkg>smoke>ship",
        "30|boot>assets>pkg>smoke>ship",
    ]
    assert [task("settle", i).answer for i in (1, 2, 3)] == ["3905", "3943", "3982"]
    for i in (1, 2, 3):
        prefs = task("preferences", i)
        assert list(prefs.edits) == ["user.ini"]
        assert prefs.edits["user.ini"] == (
            "[personal]\ncolor=blue\nalerts=off\nsize=12\n"
            f"[work]\ncolor=slate\nalerts=off\nsize={14 + i}\n"
            "[archive]\nsize=inherit\n"
        )
