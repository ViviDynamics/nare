"""A live diagnostic needs evidence for each feature, including the tool result."""

import json
from typing import Any

import pytest

from fake_provider import StreamingStructuredProvider, text_reply, tool_reply
from nare.cli import main
from nare.session import Message
from nare.transport import Reply


class Probe(StreamingStructuredProvider):
    async def turn(
        self, messages: list[Message], tools: list[dict[str, Any]], **kw: Any
    ) -> Reply:
        if kw.get("response_schema"):
            return text_reply('{"ok":true}')
        if tools and len(messages) == 1:
            return tool_reply("lookup", {"key": "sample"})
        if len(messages) > 1:
            return text_reply(
                messages[-1].content[0]["content"] if not self.bad else "invented"
            )
        return text_reply("OK")

    bad = False


@pytest.mark.parametrize("bad", [False, True])
def test_doctor_verifies_result_after_resume(
    capsys: pytest.CaptureFixture[str], bad: bool
) -> None:
    probe = Probe([])
    probe.bad = bad
    code = main(["doctor", "--json", "--model", "example"], transport=probe)
    report = json.loads(capsys.readouterr().out)["models"][0]
    assert code == int(bad)
    assert report["checks"] == {
        "streaming": "pass",
        "structured": "pass",
        "tools": "pass",
        "continuation": "fail" if bad else "pass",
    }


def test_doctor_does_not_leak_errors_or_stop_at_one_model(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("private endpoint secret")

    monkeypatch.setattr("nare.transport.make_transport", fail)
    assert (
        main(
            [
                "doctor",
                "--json",
                "--provider",
                "vanik-staging",
                "-m",
                "first",
                "-m",
                "second",
            ]
        )
        == 1
    )
    out, err = capsys.readouterr()
    assert "private endpoint" not in out + err
    assert [r["model"] for r in json.loads(out)["models"]] == ["first", "second"]


def test_doctor_infers_only_known_providers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("NARE_PROVIDER", raising=False)
    monkeypatch.delenv("NARE_BASE_URL", raising=False)
    assert (
        main(
            ["doctor", "-m", "vanik-staging/test", "-m", "org/test", "--json"],
            transport=Probe([]),
        )
        == 0
    )
    items = json.loads(capsys.readouterr().out)["models"]
    assert [(x["provider"], x["model"]) for x in items] == [
        ("vanik-staging", "test"),
        ("anthropic", "org/test"),
    ]


@pytest.mark.parametrize(
    "flag,value", [("--timeout", "nan"), ("--timeout", "0"), ("--max-tokens", "0")]
)
def test_doctor_rejects_invalid_limits(flag: str, value: str) -> None:
    assert main(["doctor", flag, value], transport=Probe([])) == 2
