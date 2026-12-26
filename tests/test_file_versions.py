"""A read certifies the bytes observed then. Only a reread can refresh it."""

import json
from pathlib import Path
from typing import Any

import pytest

from fake_provider import (
    FakeProvider,
    StreamingProvider,
    calls_reply,
    text_reply,
    tool_reply,
)
from nare.loop import run
from nare.session import Session, dumps, loads, new_session, reopen
from nare.tools import Policy


async def drive(
    s: Session, provider: FakeProvider, policy: Policy, **kwargs: Any
) -> None:
    async for _ in run(s, transport=provider, policy=policy, **kwargs):
        pass


@pytest.mark.parametrize("provider", [FakeProvider, StreamingProvider])
@pytest.mark.parametrize("method", ["write", "edit"])
async def test_change_during_approval_requires_reread(
    tmp_path: Path, method: str, provider: type[FakeProvider]
) -> None:
    path = tmp_path / "app"
    path.write_text("a\nb")
    alias = tmp_path / "alias"
    alias.symlink_to(path)
    writes = 0

    def approve(tool: str, args: dict[str, Any]) -> bool:
        nonlocal writes
        if tool == method:
            writes += 1
            if writes == 1:
                path.write_text("a\nexternal")
        return True

    args = {"content": "A\nb"} if method == "write" else {"old": "a", "new": "A"}
    p = provider(
        [
            tool_reply("read", {"path": "alias", "limit": 1}),
            tool_reply(method, {"path": "app", **args}),
            tool_reply("read", {"path": "app"}),
            calls_reply(
                ("edit", {"path": "alias", "old": "a\n", "new": "c\n"}),
                ("edit", {"path": "app", "old": "c\n", "new": "d\n"}),
            ),
            text_reply("ok"),
        ]
    )
    s = new_session("update")
    await drive(s, p, Policy(root=tmp_path), approve=approve)
    assert "changed since" in dumps(s)
    assert path.read_text() == "d\nexternal"
    assert s.status == "done"


async def test_known_deletion_resume_and_independent_session(tmp_path: Path) -> None:
    path = tmp_path / "app"
    policy = Policy(root=tmp_path)
    write = tool_reply("write", {"path": "app", "content": "mine"})
    s = new_session("create")
    await drive(s, FakeProvider([write, text_reply("ok")]), policy)
    path.unlink()
    s = loads(dumps(s))
    reopen(s, "change it")
    await drive(s, FakeProvider([write, text_reply("ok")]), policy)
    assert not path.exists()
    assert "changed since" in dumps(s)
    path.write_text("new")
    await drive(new_session("replace"), FakeProvider([write, text_reply("ok")]), policy)
    assert path.read_text() == "mine"
    path.write_text("again")
    reopen(s, "overwrite")
    await drive(
        s,
        FakeProvider([write, text_reply("ok")]),
        Policy(root=tmp_path, stale_check=False),
    )
    assert path.read_text() == "mine"


@pytest.mark.parametrize("kind", ["named", "count", "cited", "mapped"])
async def test_old_read_cannot_certify_new_content(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "app"
    path.write_text("old")
    answer = text_reply('{"source":"app"}')
    s = new_session("read and change")
    options: dict[str, Any] = {"schema": {"type": "object"}}
    if kind == "count":
        options["require_reads"] = 1
    elif kind == "named":
        options["require_read"] = ["app"]
    else:
        options["require_cited_reads"] = ["/source"]
        if kind == "mapped":
            options["cited_read_map"] = {"app": ["other", "app"]}
    p = FakeProvider(
        [
            tool_reply("read", {"path": "app"}),
            tool_reply("write", {"path": "app", "content": "new"}),
            answer,
            tool_reply("read", {"path": "app"}),
            answer,
        ]
    )
    await drive(s, p, Policy(root=tmp_path), **options)
    assert s.status == "done"
    assert len(p.calls) == 5
    assert "changed since" in json.dumps(p.calls[3][0][-1].content)
    assert len(s.schema_correction_log) == 1


async def test_verifier_changing_evidence_requires_a_new_answer(tmp_path: Path) -> None:
    path = tmp_path / "app"
    path.write_text("first")
    read = tool_reply("read", {"path": "app"})
    s = new_session("report")
    seen = []

    def verify(answer: str) -> None:
        seen.append(answer)
        path.write_text("second")

    p = FakeProvider([read, text_reply("first"), read, text_reply("second")])
    await drive(s, p, Policy(root=tmp_path), require_read=["app"], verify=verify)
    assert s.status == "done" and seen == ["first", "second"]
    assert s.verification["status"] == "passed"


async def test_replaced_citation_exhausts_budget_and_never_reads_outside(
    tmp_path: Path,
) -> None:
    root = tmp_path / "work"
    root.mkdir()
    path = root / "file"
    path.write_text("old")
    other = tmp_path / "private"
    other.write_text("do not disclose")
    read = tool_reply("read", {"path": "file"})
    s = new_session("read")
    await drive(s, FakeProvider([read, text_reply("ok")]), Policy(root=root))
    path.unlink()
    path.symlink_to(other)
    reopen(s, "cite")
    candidate = text_reply('{"source":"file"}')
    await drive(
        s,
        FakeProvider([candidate, candidate]),
        Policy(root=root),
        schema={"type": "object"},
        require_cited_reads=["/source"],
        max_corrections=1,
    )
    assert s.stop_reason == "reads_required" and s.output is None
    assert "do not disclose" not in dumps(s)


@pytest.mark.parametrize("provider", [FakeProvider, StreamingProvider])
@pytest.mark.parametrize("page", [{"limit": 0}, {"offset": 99}, {"offset": 1}])
async def test_partial_reread_cannot_clear_a_concurrent_change(
    tmp_path: Path, page: dict[str, int], provider: type[FakeProvider]
) -> None:
    f = tmp_path / "app"
    f.write_text("owner=A\nflag=0\n")
    (tmp_path / "alias").symlink_to(f)
    s = new_session("enable flag")
    policy = Policy(root=tmp_path)
    read = tool_reply("read", {"path": "app"})
    await drive(s, provider([read, text_reply("ok")]), policy)
    f.write_text("owner=B\nflag=0\n")
    reopen(s, "continue")
    await drive(
        s,
        provider([tool_reply("read", {"path": "alias", **page}), text_reply("ok")]),
        policy,
    )
    s = loads(dumps(s))
    reopen(s, "apply")
    write = tool_reply("write", {"path": "app", "content": "owner=A\nflag=1\n"})
    await drive(s, provider([write, text_reply("ok")]), policy)
    assert f.read_text() == "owner=B\nflag=0\n"
    assert "read" in s.messages[-2].content[0]["content"].lower()
    assert s.messages[-2].content[0]["is_error"]


async def test_disjoint_pages_cover_one_digest_only(tmp_path: Path) -> None:
    f = tmp_path / "app"
    f.write_bytes("é\r\ntwo\nthree".encode())
    s = new_session("rewrite")
    policy = Policy(root=tmp_path)

    def page(n: int) -> Any:
        return tool_reply("read", {"path": "app", "offset": n, "limit": 1})

    write = tool_reply("write", {"path": "app", "content": "result"})
    await drive(s, FakeProvider([page(1), page(2), text_reply("ok")]), policy)
    f.write_bytes("é\r\nnew\nthree".encode())
    reopen(s, "go")
    await drive(
        s, FakeProvider([page(0), page(2), page(2), write, text_reply("ok")]), policy
    )
    assert f.read_bytes() == "é\r\nnew\nthree".encode()
    s = loads(dumps(s))
    reopen(s, "go")
    await drive(s, FakeProvider([page(1), write, text_reply("ok")]), policy)
    assert f.read_text() == "result"


async def test_edit_preserves_unseen_content_and_does_not_grant_replacement(
    tmp_path: Path,
) -> None:
    f = tmp_path / "app"
    f.write_text("first\nsecond")
    s = new_session("change")
    policy = Policy(root=tmp_path)
    write = tool_reply("write", {"path": "app", "content": "first"})
    read = tool_reply("read", {"path": "app", "limit": 1})
    await drive(
        s,
        FakeProvider(
            [
                read,
                tool_reply("edit", {"path": "app", "old": "first", "new": "new"}),
                write,
                text_reply("ok"),
            ]
        ),
        policy,
    )
    assert f.read_text() == "new\nsecond"
    reopen(s, "go")
    await drive(
        s,
        FakeProvider(
            [tool_reply("read", {"path": "app"}), read, write, text_reply("ok")]
        ),
        policy,
    )
    assert f.read_text() == "first"


@pytest.mark.parametrize("args", [{"limit": 0}, {"offset": 8}])
@pytest.mark.parametrize("kind", ["count", "named", "cited", "mapped"])
async def test_empty_page_is_not_read_credit(
    tmp_path: Path, args: dict[str, int], kind: str
) -> None:
    (tmp_path / "app").write_text("hello")
    s = new_session("cite")
    options: dict[str, Any] = {"schema": {"type": "object"}}
    if kind == "named":
        options["require_read"] = ["app"]
    elif kind == "count":
        options["require_reads"] = 1
    else:
        options["require_cited_reads"] = ["/source"]
        if kind == "mapped":
            options["cited_read_map"] = {"app": "app"}
    answer = text_reply('{"source":"app"}')
    p = FakeProvider(
        [
            tool_reply("read", {"path": "app", **args}),
            answer,
            tool_reply("read", {"path": "app"}),
            answer,
        ]
    )
    await drive(s, p, Policy(root=tmp_path), **options)
    assert s.status == "done" and len(p.calls) == 4
    assert s.schema_correction_log[0]["kind"] == "reads"


async def test_empty_file_still_counts_and_can_be_replaced(tmp_path: Path) -> None:
    (tmp_path / "app").touch()
    s = new_session("empty")
    policy = Policy(root=tmp_path)
    await drive(
        s,
        FakeProvider([tool_reply("read", {"path": "app"}), text_reply("ok")]),
        policy,
        require_read=["app"],
    )
    assert s.status == "done"
    reopen(s, "replace")
    await drive(
        s,
        FakeProvider(
            [tool_reply("write", {"path": "app", "content": "new"}), text_reply("ok")]
        ),
        policy,
    )
    assert (tmp_path / "app").read_text() == "new"


async def test_resume_without_coverage_requires_read_before_replacement(
    tmp_path: Path,
) -> None:
    f = tmp_path / "app"
    f.write_text("owner=B\nflag=0\n")
    policy = Policy(root=tmp_path)
    s = new_session("change")
    read = tool_reply("read", {"path": "app", "offset": 1})
    await drive(s, FakeProvider([read, text_reply("ok")]), policy)
    raw = json.loads(dumps(s))
    # Legacy records saved only the target digest and alias binding.
    raw["file_versions"] = {
        k: v
        for k, v in raw["file_versions"].items()
        if ":" not in k or k.startswith("alias:")
    }
    s = loads(json.dumps(raw))
    reopen(s, "apply")
    write = tool_reply("write", {"path": "app", "content": "new"})
    await drive(s, FakeProvider([read, write, text_reply("ok")]), policy)
    assert f.read_text() == "owner=B\nflag=0\n"
    reopen(s, "read all")
    await drive(
        s,
        FakeProvider([tool_reply("read", {"path": "app"}), write, text_reply("ok")]),
        policy,
    )
    assert f.read_text() == "new"
