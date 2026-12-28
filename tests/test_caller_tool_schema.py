"""A caller tool's arguments are checked against its whole input schema, before
approval, and a schema nare cannot enforce is refused at registration.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from nare import Policy, Tool
from nare.caller_tools import as_external
from nare.tool_outcomes import ToolOutcome
from nare.tools import dispatch
from nare.transport import ToolCall

TEXT = {"type": "string"}
NULLABLE = {"anyOf": [{"type": "string"}, {"type": "null"}]}


def obj(**schema: Any) -> dict[str, Any]:
    return {"type": "object", **schema}


async def call(
    schema: dict[str, Any], args: dict[str, Any], *, error: str | None = None
) -> tuple[dict[str, Any] | None, str]:
    """The arguments the tool ran with, or None, and the text of the result. A
    refused call must reach neither approval nor the tool."""
    asked: list[dict[str, Any]] = []
    ran: list[dict[str, Any]] = []
    outcomes: list[ToolOutcome] = []

    def approve(_: str, args: dict[str, Any]) -> bool:
        asked.append(args)
        return True

    def record(args: dict[str, Any]) -> str:
        ran.append(args)
        return "ran"

    before = copy.deepcopy(schema)
    tool = as_external(Tool("chart", "Draw a chart.", schema, record))
    result = await dispatch(
        ToolCall("c1", "chart", args, error=error),
        Policy(tools=frozenset({"chart"}), external={"chart": tool}),
        approve,
        on_outcome=outcomes.append,
    )
    assert schema == before
    if result["is_error"]:
        assert asked == ran == []
        assert [o.kind for o in outcomes] == ["invalid_arguments"]
        return None, result["content"]
    assert asked == [args]
    return ran[0], result["content"]


EITHER = [{"required": ["a"]}, {"required": ["b"]}]
AB = {"a": TEXT, "b": TEXT}
REF_TOP = obj(
    **{"$ref": "#/$defs/Args"},
    **{"$defs": {"Args": obj(properties={"a": TEXT}, required=["a"])}},
)
REF_PROPERTY = obj(
    properties={"color": {"$ref": "#/$defs/Color"}},
    **{"$defs": {"Color": {"enum": ["red", "blue"]}}},
)
WHOLE = obj(properties=AB, enum=[{"a": "x"}, {"a": "y", "b": "z"}])
MAP = obj(properties={"a": TEXT}, additionalProperties={"type": "integer"})
BRANCHES = obj(
    oneOf=[
        obj(properties={"kind": {"const": "url"}, "url": TEXT}, required=["kind"]),
        obj(properties={"kind": {"const": "file"}, "path": TEXT}, required=["kind"]),
    ]
)
NESTED = obj(
    properties={
        "axis": obj(
            properties={"ticks": {"type": "integer", "minimum": 1, "maximum": 9}},
            additionalProperties=False,
        ),
        "points": {"type": "array", "items": {"type": "number"}, "maxItems": 2},
    }
)
TREE = obj(
    properties={"root": {"$ref": "#/$defs/Node"}},
    **{
        "$defs": {
            "Node": obj(
                properties={
                    "name": TEXT,
                    "children": {"type": "array", "items": {"$ref": "#/$defs/Node"}},
                },
                required=["name"],
            )
        }
    },
)


@pytest.mark.parametrize(
    ("schema", "args", "message"),
    [
        (obj(properties=AB, oneOf=EITHER), {}, "matches no oneOf"),
        (obj(properties=AB, oneOf=EITHER), {"a": "1", "b": "2"}, "exactly one"),
        (obj(properties=AB, anyOf=EITHER), {}, "matches no anyOf"),
        (obj(properties=AB, allOf=EITHER), {"a": "1"}, "missing required parameter b"),
        (REF_TOP, {}, "missing required parameter a"),
        (REF_TOP, {"a": 1}, "a: expected string, got integer"),
        (REF_TOP, {"a": "x", "z": 1}, "unknown parameter z; chart takes a"),
        (REF_PROPERTY, {"color": "green"}, "color: expected one of"),
        (WHOLE, {"a": "z"}, "expected one of"),
        (MAP, {"extra": "x"}, "extra: expected integer, got string"),
        (obj(const={"a": "x"}), {"a": "y"}, "expected {'a': 'x'}"),
        (NESTED, {"axis": {"ticks": 0}}, "axis.ticks: expected a number >= 1"),
        (NESTED, {"axis": {"tick": 1}}, "axis: unexpected property: tick"),
        (NESTED, {"axis": {"ticks": None}}, "axis.ticks: expected integer, got null"),
        (NESTED, {"points": [1, 2, 3]}, "points: expected at most 2 items"),
        (
            TREE,
            {"root": {"name": "a", "children": [{}]}},
            "root.children[0]: missing required property: name",
        ),
    ],
)
async def test_a_call_that_breaks_the_schema_is_refused_before_approval(
    schema: dict[str, Any], args: dict[str, Any], message: str
) -> None:
    ran, text = await call(schema, args)

    assert ran is None
    assert message in text


@pytest.mark.parametrize(
    ("schema", "args"),
    [
        (obj(properties=AB, oneOf=EITHER), {"b": "2"}),
        (obj(properties=AB, anyOf=EITHER), {"a": "1", "b": "2"}),
        (obj(properties=AB, allOf=EITHER), {"a": "1", "b": "2"}),
        (REF_TOP, {"a": "x"}),
        (REF_PROPERTY, {"color": "red"}),
        (WHOLE, {"a": "y", "b": "z"}),
        (obj(const={"a": "x"}), {"a": "x"}),
        (MAP, {"a": "x", "extra": 3}),
        (obj(additionalProperties=True), {"extra": [1]}),
        (BRANCHES, {"kind": "file", "path": "p"}),
        (NESTED, {"axis": {"ticks": 9}, "points": [1, 2.5]}),
        (TREE, {"root": {"name": "a", "children": [{"name": "b"}]}}),
    ],
)
async def test_a_call_that_meets_the_schema_runs(
    schema: dict[str, Any], args: dict[str, Any]
) -> None:
    ran, _ = await call(schema, args)

    assert ran == args


@pytest.mark.parametrize("schema", [obj(properties=AB), BRANCHES])
async def test_a_schema_silent_on_additional_properties_refuses_them(
    schema: dict[str, Any],
) -> None:
    ran, text = await call(schema, {"kind": "url", "z": 1})

    assert ran is None
    assert "unknown parameter z; chart takes " in text


async def test_a_parameter_of_an_alternative_the_call_does_not_match_is_refused() -> (
    None
):
    # Only the file alternative describes path, so nothing checked its value.
    ran, text = await call(BRANCHES, {"kind": "url", "path": 1})

    assert ran is None
    assert text == "chart: unknown parameter path; chart takes kind, url"


async def test_a_closed_schema_reports_each_mistake_once() -> None:
    schema = obj(properties={"a": TEXT}, required=["a"], additionalProperties=False)

    _, text = await call(schema, {"z": 1})

    assert text == (
        "chart: missing required parameter a; unknown parameter z; chart takes a"
    )


async def test_a_closed_part_of_the_schema_still_refuses_a_known_parameter() -> None:
    closed = {"properties": {"a": TEXT}, "additionalProperties": False}

    ran, text = await call(obj(properties=AB, allOf=[closed]), {"b": "x"})

    assert ran is None
    assert text == "chart: unexpected property: b"


@pytest.mark.parametrize(
    ("schema", "args", "expected"),
    [
        (obj(properties=AB), {"a": "x", "b": None}, {"a": "x"}),
        (obj(properties={"a": NULLABLE}), {"a": None}, {"a": None}),
        (
            obj(
                properties={"a": {"$ref": "#/$defs/N"}},
                **{"$defs": {"N": NULLABLE}},
            ),
            {"a": None},
            {"a": None},
        ),
        (REF_PROPERTY, {"color": None}, {}),
        # A model that sends every parameter still picks one alternative.
        (obj(properties=AB, oneOf=EITHER), {"a": "x", "b": None}, {"a": "x"}),
        (BRANCHES, {"kind": "url", "url": None, "path": None}, {"kind": "url"}),
        # The property's type beats a part that says nothing about null.
        (
            obj(properties=AB, allOf=[{"properties": {"a": {"minLength": 1}}}]),
            {"a": None},
            {},
        ),
        (MAP, {"extra": None}, {}),
        (obj(additionalProperties=NULLABLE), {"extra": None}, {"extra": None}),
        (obj(properties=AB), {"z": None}, {}),
    ],
)
async def test_an_optional_null_is_absent_unless_the_property_accepts_null(
    schema: dict[str, Any], args: dict[str, Any], expected: dict[str, Any]
) -> None:
    ran, _ = await call(schema, args)

    assert ran == expected


async def test_a_null_for_a_parameter_a_reference_requires_is_an_error() -> None:
    ran, text = await call(REF_TOP, {"a": None})

    assert ran is None
    assert text == "chart: a: expected string, got null"


@pytest.mark.parametrize(
    "extra",
    [
        {"required": [["a"]]},
        {"required": [1]},
        {"properties": {"a": {"$ref": "#/$defs/Missing"}}},
        {"properties": {"a": {"$ref": "https://example.com/a.json"}}},
        {"not": {"required": ["a"]}},
        {"if": {"required": ["a"]}, "then": {"required": ["b"]}},
        {"minProperties": 1},
        {"patternProperties": {"^x": TEXT}},
        {"dependentRequired": {"a": ["b"]}},
    ],
)
def test_a_schema_nare_cannot_enforce_is_refused_at_registration(
    extra: dict[str, Any],
) -> None:
    with pytest.raises(ValueError, match="tool chart input_schema"):
        Tool("chart", "Draw a chart.", obj(**extra), lambda args: "ran")


async def test_arguments_that_repeat_a_key_never_reach_a_caller_tool() -> None:
    from nare.transport.openai import OpenAITransport

    function = {"name": "chart", "arguments": '{"a": "x", "a": "y"}'}
    message = {"tool_calls": [{"id": "c1", "function": function}]}
    reply = {"choices": [{"message": message, "finish_reason": "tool_calls"}]}
    [repeated] = OpenAITransport(model="m", api_key="test")._reply(reply).tool_calls

    ran, text = await call(obj(properties=AB), repeated.args, error=repeated.error)

    assert ran is None
    assert "duplicate key: a" in text
