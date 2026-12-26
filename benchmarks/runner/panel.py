"""Small, repeatable tasks with local verifiers and no shell or model judge."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2

from benchmarks.runner.report import RepRecord, verified_cost
from nare import Policy, __version__, new_session, run
from nare.cli import DEFAULT_SYSTEM
from nare.transport.openai import OpenAITransport

MODELS = ("glm", "deepseek", "sonnet", "terra", "sol")
CASES = ("extract", "lookup", "reconcile", "patch", "ledger", "migration")
ADDITIONAL = ("schedule", "settle", "preferences")
SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Task:
    prompt: str
    answer: str
    files: dict[str, str] = field(default_factory=dict)
    edits: dict[str, str] = field(default_factory=dict)


def task(case: str, rep: int) -> Task:
    """All arms get the same data for the same repetition."""
    code = hashlib.sha256(f"sample-{rep}".encode()).hexdigest()[:12]
    if case == "extract":
        return Task(
            f"Return the active ID from this record in answer. "
            f"old=zz, active={code}, next=yy.",
            code,
        )
    if case == "lookup":
        return Task(
            "Read settings.ini. Return the value of region in answer.",
            f"zone-{rep}",
            {"settings.ini": f"backup=test\nregion=zone-{rep}\n"},
        )
    if case == "reconcile":
        return Task(
            "Compare sales.txt and refunds.txt. Each line is cents. "
            "Return net sales as an integer string in answer.",
            str(159 + rep),
            {"sales.txt": f"140\n{50 + rep}\n", "refunds.txt": "20\n11\n"},
        )
    if case == "patch":
        return Task(
            f"Edit settings.ini. Change only the retries value to {rep + 3}. "
            "Preserve formatting. Return done in answer.",
            "done",
            {"settings.ini": "[client]\nretries=1\nwait=9\n"},
            {"settings.ini": f"[client]\nretries={rep + 3}\nwait=9\n"},
        )
    if case == "ledger":
        return Task(
            "Read stock.txt, shipments.txt and returns.txt. "
            "Starting with stock, subtract shipped items and add returns. "
            "Ignore void rows. Return remaining units as an integer "
            "string in answer.",
            str(72 + rep),
            {
                "stock.txt": f"{100 + rep}\n",
                "shipments.txt": "sent 40\nvoid 15\nsent 3\n",
                "returns.txt": "back 11\nback 4\nvoid 1\n",
            },
        )
    if case == "migration":
        return Task(
            f"Migrate the live service from port 3000 to {4000 + rep} in "
            "server.ini and client.ini. Preserve the backup and all "
            "other text. Return done in answer.",
            "done",
            {
                "server.ini": "port=3000\nbackup=3000\n",
                "client.ini": "service=localhost:3000\nname=api\n",
            },
            {
                "server.ini": f"port={4000 + rep}\nbackup=3000\n",
                "client.ini": f"service=localhost:{4000 + rep}\nname=api\n",
            },
        )
    if case == "schedule":
        # The test chain takes 25 minutes. The smoke chain starts after
        # boot, assets and pkg (4 + 12 + 6 minutes) and can overtake it.
        smoke = 2 * rep
        finish = max(25, 22 + smoke) + 2
        chain = "lib>api>test" if 25 > 22 + smoke else "assets>pkg>smoke"
        return Task(
            "Calculate the earliest finish of ship using build.csv and "
            "release.csv as one graph. Jobs start at minute 0 or when "
            "all listed dependencies finish (+ means AND). Unlimited parallelism. "
            "In answer return total minutes, a pipe and the critical path "
            "with no spaces, e.g. 12|a>b>c.",
            f"{finish}|boot>{chain}>ship",
            {
                "build.csv": (
                    "job,minutes,after\nboot,4,\nlib,7,boot\nlint,10,boot\n"
                    "api,9,lib\nui,4,lib\nassets,12,boot\n"
                ),
                "release.csv": (
                    "job,minutes,after\npkg,6,ui+assets\ntest,5,api+lint\n"
                    f"smoke,{smoke},pkg+lint\nship,2,test+smoke\n"
                ),
            },
        )
    if case == "settle":
        charge = 1691 + 40 * rep
        net = sum(n - 3 * n // 100 - 9 for n in (charge, 991, 2106)) - 423 - 330
        return Task(
            "Calculate net cents from events.csv using fees.txt. Keep the "
            "highest numeric version per id before applying any rule. "
            "Return the signed integer as a string in answer.",
            str(net),
            {
                "events.csv": (
                    f"id,version,status,cents\nK2,10,paid,{charge}\n"
                    "K1,2,void,990\nK3,4,refund,423\nK2,2,paid,2700\n"
                    "K4,3,paid,991\nK1,1,paid,990\nK6,8,refund,330\n"
                    "K5,2,paid,2106\nK3,3,paid,670\nK6,7,paid,330\n"
                ),
                "fees.txt": (
                    "void contributes zero. Subtract refunds in full. For "
                    "each paid entry add its cents less a fee of 9 cents "
                    "plus 3 percent of that entry rounded down to whole cents.\n"
                ),
            },
        )
    if case == "preferences":
        return Task(
            "Migrate only the personal and work sections of user.ini. "
            "Replace each inherit with the same section and key from legacy.ini. "
            "If that key is missing or says default, use the global value "
            "in defaults.ini. Preserve explicit settings, other sections and "
            "formatting. Return done in answer.",
            "done",
            {
                "user.ini": (
                    "[personal]\ncolor=inherit\nalerts=off\nsize=12\n"
                    "[work]\ncolor=inherit\nalerts=inherit\nsize=inherit\n"
                    "[archive]\nsize=inherit\n"
                ),
                "legacy.ini": (
                    "[work]\nalerts=off\ncolor=default\n"
                    "[personal]\nalerts=on\ncolor=blue\nsize=17\n"
                ),
                "defaults.ini": f"color=slate\nalerts=on\nsize={14 + rep}\n",
            },
            {
                "user.ini": (
                    "[personal]\ncolor=blue\nalerts=off\nsize=12\n"
                    f"[work]\ncolor=slate\nalerts=off\nsize={14 + rep}\n"
                    "[archive]\nsize=inherit\n"
                )
            },
        )
    if case == "review":
        return Task(
            "Return pending in answer. When the verifier requests a new "
            "value, return its exact value in answer.",
            code,
        )
    raise ValueError("unknown case")


async def trial(
    case: str,
    rep: int,
    slot: str,
    transport: OpenAITransport,
    *,
    adaptive: bool,
    escalation: OpenAITransport | None = None,
) -> RepRecord:
    example = task(case, rep)
    session = new_session(example.prompt)
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for path, text in example.files.items():
            (root / path).write_text(text, encoding="utf-8")
        tools = {"read"} if example.files else set()
        if example.edits:
            tools.add("edit")
        checks = 0

        def verify(answer: Any) -> list[str]:
            nonlocal checks
            checks += 1
            if case == "review" and checks <= 2:
                # A separate drill, never part of the ordinary task panel.
                wanted = "waiting" if checks == 1 else example.answer
                return [f"Revision requested. Return {wanted} in answer."]
            if answer != {"answer": example.answer}:
                return ["The answer field is incorrect. Recheck the task."]
            expected = example.files | example.edits
            return [
                f"Incorrect contents in {name}"
                for name, text in expected.items()
                if (root / name).read_bytes() != text.encode()
            ]

        options: dict[str, Any] = {}
        if adaptive:
            options["adaptive_effort"] = True
        if escalation is not None:
            options["escalation"] = escalation
        error = None
        try:
            async with asyncio.timeout(180):
                async for _ in run(
                    session,
                    transport=transport,
                    policy=Policy(root=root, tools=frozenset(tools)),
                    schema=SCHEMA,
                    verify=verify,
                    require_read=tuple(example.files) if not example.edits else (),
                    max_turns=8,
                    max_tool_calls=8,
                    max_corrections=2,
                    max_cutoffs=1,
                    budget_tokens=32768,
                    **options,
                ):
                    pass
        except TimeoutError:
            error = "timeout"
        if session.failure:
            error = "agent_http_error"
        verified = (
            session.status == "done" and session.verification.get("status") == "passed"
        )
        usage = session.usage
        return RepRecord(
            case=case,
            rep=rep,
            model=slot,
            provider="openai",
            checks=(),
            judge_met=None,
            judge_why="",
            status=session.status,
            stop_reason=session.stop_reason,
            turns=session.turns,
            usage={
                k: getattr(usage, k)
                for k in ("input", "output", "cache_read", "cache_write")
            },
            duration_s=round(time.monotonic() - started, 3),
            cost=usage.cost,
            cost_estimated=usage.estimated,
            usage_incomplete=usage.incomplete,
            known_cost=usage.known_cost,
            retries=session.retries,
            judge_attempt_costs=[],
            error_cause=error,
            case_hash=hashlib.sha256(
                json.dumps(asdict(example), sort_keys=True).encode()
            ).hexdigest(),
            outcome="error" if error else "pass" if verified else "fail",
            nare_version=__version__,
            routing=getattr(session, "routing", []),
            corrections=len(session.schema_correction_log),
        )


def arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--models", choices=MODELS, nargs="+", default=MODELS)
    parser.add_argument(
        "--effort", choices=("low", "medium", "high", "adaptive"), default="adaptive"
    )
    parser.add_argument("--escalate-to", choices=MODELS)
    parser.add_argument(
        "--case", choices=(*CASES, *ADDITIONAL, "review"), action="append"
    )
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument(
        "--out", type=Path, default=Path.home() / ".local/state/nare/economics"
    )
    parser.add_argument(
        "--weekly",
        action="store_true",
        help="reserve one run per output directory and UTC week",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the plan without keys, network requests or files",
    )


def summary(rows: list[RepRecord]) -> dict[str, Any]:
    costs = verified_cost(rows)
    return {
        **asdict(costs),
        "usd_per_verified": costs.usd_per_verified,
        "tokens_per_verified": costs.tokens_per_verified,
        "seconds": round(sum(r.duration_s for r in rows), 3),
        "corrections": sum(r.corrections for r in rows),
        "escalations": sum(
            any(e["route"] == "escalated" for e in r.routing) for r in rows
        ),
    }


async def measure(
    args: argparse.Namespace,
    cases: tuple[str, ...],
    models: dict[str, str],
    output: Path,
) -> None:
    records: dict[str, list[RepRecord]] = {m: [] for m in args.models}
    adaptive = args.effort == "adaptive"
    with (output / "trials.jsonl").open("x", encoding="utf-8") as log:
        async with httpx2.AsyncClient(timeout=65) as client:
            transports = {
                slot: OpenAITransport(
                    model=model,
                    base_url=os.environ["NARE_BASE_URL"],
                    system=DEFAULT_SYSTEM,
                    max_tokens=2048,
                    streaming=True,
                    effort=None if adaptive else args.effort,
                    request_timeout=65,
                    http_client=client,
                )
                for slot, model in models.items()
            }
            # Rotate the first slot to share warm caches and time-of-day effects.
            for rep in range(1, args.reps + 1):
                for i, case in enumerate(cases):
                    start = (i + rep - 1) % len(args.models)
                    for slot in (*args.models[start:], *args.models[:start]):
                        row = await trial(
                            case,
                            rep,
                            slot,
                            transports[slot],
                            adaptive=adaptive,
                            escalation=transports.get(args.escalate_to),
                        )
                        log.write(json.dumps(asdict(row)) + "\n")
                        log.flush()
                        records[slot].append(row)
    results = {}
    for slot, rows in records.items():
        results[slot] = summary(rows)
        print(slot, verified_cost(rows).render())
    report = {
        "version": __version__,
        "effort": args.effort,
        "escalate_to": args.escalate_to,
        "cases": cases,
        "reps": args.reps,
        "models": results,
    }
    (output / "summary.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )


def execute(args: argparse.Namespace) -> int:
    cases = tuple(args.case or CASES)
    if (
        args.reps < 1
        or len(set(cases)) != len(cases)
        or len(set(args.models)) != len(args.models)
    ):
        print(
            "Supply distinct cases and models and a positive --reps.", file=sys.stderr
        )
        return 2
    if "review" in cases and len(cases) > 1:
        print("Run the controlled review drill separately.", file=sys.stderr)
        return 2
    slots = list(args.models)
    if args.escalate_to is not None:
        slots.append(args.escalate_to)
    print(
        f"{len(args.models) * len(cases) * args.reps} trials for "
        f"{', '.join(args.models)} with {args.effort} effort"
    )
    if args.dry_run:
        return 0
    keys = {slot: f"NARE_BENCH_{slot.upper()}_MODEL" for slot in slots}
    missing = [
        k
        for k in ("OPENAI_API_KEY", "NARE_BASE_URL", *keys.values())
        if not os.getenv(k, "").strip()
    ]
    if missing:
        print("Missing " + ", ".join(missing), file=sys.stderr)
        return 2
    models = {slot: os.environ[k].strip() for slot, k in keys.items()}
    if len(set(models.values())) != len(slots):
        print(
            "Select distinct model routes for the panel and escalation.",
            file=sys.stderr,
        )
        return 2
    now = datetime.now(UTC)
    dest: Path = args.out / now.strftime(
        "%G-W%V" if args.weekly else "%Y%m%dT%H%M%S.%fZ"
    )
    try:
        dest.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        if args.weekly and (dest / "summary.json").is_file():
            print("This week's comparison is already complete.")
            return 0
        print(
            "Run already reserved. Check its partial results before retrying.",
            file=sys.stderr,
        )
        return 2
    asyncio.run(measure(args, cases, models, dest))
    print(dest / "summary.json")
    return 0
