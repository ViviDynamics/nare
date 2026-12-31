"""The answer validator: a documented subset, and a refusal outside it."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from nare.schema import (
    SUPPORTED,
    DuplicateKeyError,
    UnsupportedSchema,
    extract_json,
    loads_unique,
    validate,
)

PERSON = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
    "required": ["name"],
}


def test_a_matching_object_has_no_errors() -> None:
    assert validate({"name": "ada", "age": 36}, PERSON) == []


def test_a_missing_required_property_is_named() -> None:
    assert validate({"age": 36}, PERSON) == ["missing required property: name"]


def test_a_wrong_type_is_named_with_its_path() -> None:
    assert validate({"name": 7}, PERSON) == ["name: expected string, got integer"]


def test_an_integer_is_not_satisfied_by_a_float() -> None:
    assert validate({"name": "ada", "age": 1.5}, PERSON) == [
        "age: expected integer, got number"
    ]


def test_a_boolean_is_not_an_integer() -> None:
    assert validate({"name": "ada", "age": True}, PERSON) == [
        "age: expected integer, got boolean"
    ]


def test_every_error_is_reported_not_just_the_first() -> None:
    errors = validate({"age": "old"}, PERSON)

    assert len(errors) == 2


def test_enum_membership_is_checked() -> None:
    schema = {"type": "string", "enum": ["pass", "fail"]}

    assert validate("maybe", schema) == [
        "expected one of ['pass', 'fail'], got 'maybe'"
    ]


def test_array_items_are_checked_by_index() -> None:
    schema = {"type": "array", "items": {"type": "string"}}

    assert validate(["a", 2], schema) == ["[1]: expected string, got integer"]


def test_nested_objects_report_a_dotted_path() -> None:
    schema = {
        "type": "object",
        "properties": {"inner": PERSON},
        "required": ["inner"],
    }

    assert validate({"inner": {"age": 1}}, schema) == [
        "inner: missing required property: name"
    ]


def test_additional_properties_false_refuses_extras() -> None:
    schema = dict(PERSON, additionalProperties=False)

    assert validate({"name": "ada", "extra": 1}, schema) == [
        "unexpected property: extra"
    ]


def test_an_unsupported_keyword_is_refused_rather_than_ignored() -> None:
    with pytest.raises(UnsupportedSchema, match="'not'"):
        validate({}, {"not": {"type": "string"}})


def test_an_unsupported_keyword_nested_in_properties_is_also_refused() -> None:
    schema = {"type": "object", "properties": {"a": {"format": "date"}}}

    with pytest.raises(UnsupportedSchema, match="'format' at a"):
        validate({}, schema)


def test_plain_json_is_extracted() -> None:
    assert extract_json('{"a": 1}') == {"a": 1}


def test_a_fenced_block_is_extracted() -> None:
    text = 'Here is the answer:\n\n```json\n{"a": 1}\n```\n'

    assert extract_json(text) == {"a": 1}


def test_a_fenced_block_without_a_language_is_extracted() -> None:
    assert extract_json('```\n{"a": 1}\n```') == {"a": 1}


def test_text_carrying_no_json_raises() -> None:
    with pytest.raises(ValueError, match="no JSON"):
        extract_json("I could not do it, sorry.")


def test_a_document_followed_by_prose_is_extracted() -> None:
    assert extract_json('{"a": 1}\n\nNote: fixed the env.') == {"a": 1}


def test_a_document_after_prose_is_extracted() -> None:
    assert extract_json('Here it is: {"a": 1}') == {"a": 1}


def test_an_array_document_inside_prose_is_extracted() -> None:
    assert extract_json("The list: [1, 2]. Done.") == [1, 2]


def test_prose_with_braces_that_are_not_json_is_tolerated() -> None:
    text = '{"a": 1}\nNote: values in {braces} were left as they were.'

    assert extract_json(text) == {"a": 1}


def test_placeholders_in_prose_before_the_only_document_are_skipped() -> None:
    text = 'Copy {source} into {destination} [see note].\n{"result": {"items": [1]}}'

    assert extract_json(text) == {"result": {"items": [1]}}
    assert extract_json("Using {path}: [1, 2]") == [1, 2]
    assert extract_json('See [note: a, b] above. {"ok": true}') == {"ok": True}
    assert extract_json('A literal { opens an object.\n{"ok": true}') == {"ok": True}


@pytest.mark.parametrize(
    "text",
    [
        '{"a": [1, 2 3], "b": {"c": 1}}',
        'Using {path}: {"a": bad, "b": {"c": 1}}',
        '{"a": {"c": 1} "b": [2]}',
        '[1 2, {"c": 1}]',
        '{unquoted: {"c": 1}}',
        "['broken', [1]]",
        '{"broken": "\\q", "b": {}}',
        '{"a": \n```json\n{"child": true}\n```\n}',
        '{"a": "unfinished\n```json\n{"child": true}\n```',
        'Using {path}: {"a": 1 2, "b": \n```\n[3]\n```}',
    ],
)
def test_syntax_errors_cannot_promote_an_inner_document(text: str) -> None:
    with pytest.raises(ValueError, match="not valid JSON"):
        extract_json(text)


@pytest.mark.parametrize(
    "text",
    [
        'Use {path}: {"x": 1} then [2]',
        '```json\n{"x": 1}\n```\n```json\n{"x": 2}\n```',
        '{"x": 1}\n```json\n{"x": 2}\n```',
        '```json\n{"x": 1}\n```\n{"x": 2}',
    ],
)
def test_wrappers_do_not_choose_between_documents(text: str) -> None:
    with pytest.raises(ValueError, match="two JSON documents"):
        extract_json(text)


def test_nested_documents_are_one_document() -> None:
    assert extract_json('Result: {"a": {"b": [1]}} ok') == {"a": {"b": [1]}}


@pytest.mark.parametrize(
    ("text", "closer", "where"),
    [
        ('labels": ["fruit", "other"]}', "}", "line 1, column 28"),
        (' ["fruit", "other"] \r\n  }', "}", "line 2, column 3"),
        ('{"name": "ada"}]', "]", "line 1, column 16"),
        ('answer": {"name": "ada"}\n} More text.', "}", "line 2, column 1"),
        ('value": [1], "note": "a } inside a string"\n}', "}", "line 2, column 1"),
        ('{"name": "ada"}, null, 3\n]', "]", "line 2, column 1"),
        ('names": ["ada"],\n}', "}", "line 2, column 1"),
    ],
)
def test_a_value_inside_a_document_missing_its_start_is_refused(
    text: str, closer: str, where: str
) -> None:
    with pytest.raises(ValueError) as caught:
        extract_json(text)

    assert f"unmatched {closer!r} at {where}" in str(caught.value)
    assert "resend the whole answer" in str(caught.value)


def test_closers_in_strings_or_prose_do_not_disqualify_an_answer() -> None:
    assert extract_json('Result: ["}"], with ] in the note.') == ["}"]
    assert extract_json('Result: {"a": "]"}, 2 items were skipped.') == {"a": "]"}
    assert extract_json('Result: [1], "}" means close.') == [1]


def test_a_cut_off_fragment_cannot_supply_a_partial_answer() -> None:
    with pytest.raises(ValueError, match="unmatched"):
        extract_json('names": ["ada"]}', cut_off=True)


def test_two_documents_are_refused_naming_both_positions() -> None:
    with pytest.raises(ValueError, match="two JSON documents") as caught:
        extract_json('{"a": 1} {"a": 2}')

    assert "characters 0 and 9" in str(caught.value)


def test_a_document_after_prose_brackets_that_decode_is_two_documents() -> None:
    with pytest.raises(ValueError, match="two JSON documents"):
        extract_json('As in [1]: {"a": 1}')


def test_a_truncated_document_is_refused_as_incomplete() -> None:
    with pytest.raises(ValueError) as caught:
        extract_json('{"a": ', cut_off=True)

    assert str(caught.value) == (
        "the JSON document starting at character 0 is incomplete: "
        "the answer ends before it closes"
    )


def test_a_truncated_string_is_refused_as_incomplete() -> None:
    with pytest.raises(ValueError, match="incomplete"):
        extract_json('Here: {"a": "unterminated', cut_off=True)


# A finished answer whose document stays open. The real case: a model ended its
# turn normally with one closing brace missing, was told the document was
# "incomplete", read that as a cut, and resent the same document every time.
UNCLOSED = (
    "{\n"
    '  "summary": "ok",\n'
    '  "changes": {\n'
    '    "add": ["a", "b"],\n'
    '    "remove": {"pkg": "x"\n'
)


def test_only_the_final_closers_can_be_inferred_after_a_complete_value() -> None:
    assert extract_json(UNCLOSED) == {
        "summary": "ok",
        "changes": {"add": ["a", "b"], "remove": {"pkg": "x"}},
    }
    assert extract_json('Result: {"findings": [{"a": 1}, {"b": 2}]') == {
        "findings": [{"a": 1}, {"b": 2}]
    }
    assert extract_json('{"findings": [{"a": 1}, {"lines": [1, 2') == {
        "findings": [{"a": 1}, {"lines": [1, 2]}]
    }
    assert extract_json('{"note": "a } and a [", "k\\"ey": {"v": "{"') == {
        "note": "a } and a [",
        'k"ey': {"v": "{"},
    }


NESTED = '{"answer": {"items": [{"id": "a"'


@pytest.mark.parametrize(
    ("prefix", "ending"),
    [
        ("", "}]}"),
        ("", "}]}}}"),
        ("", "}]},}"),
        ("", "}}}"),
        ("Use {root}.\n```json\n", "}]}\n```"),
        ("", "}]}}}</result>"),
        ("", "}]}\n</answer>"),
        ("", "} ] } ,\n}  "),
    ],
)
def test_settle_only_a_finished_documents_final_closers(
    prefix: str, ending: str
) -> None:
    text = prefix + NESTED + ending
    assert extract_json(text) == {"answer": {"items": [{"id": "a"}]}}
    with pytest.raises(ValueError):
        extract_json(text, cut_off=True)


@pytest.mark.parametrize(
    "text",
    [
        '{"a":',
        '{"a"',
        '{"a": 1,',
        '{"a": {},',
        '{"a": tr',
        '{"a": 1e',
        '{"a": "open',
        '{"a": "open }]}',
        '{"a": "open\\',
        '{"a": [',
        '{"a": {',
        "[",
        "{",
        '{"a": 1,}',
        '{"a": [1,]}',
        '{"a": [1],,}',
        '{"a": [1]}} prose',
        '{"a": [1, 2 3], "b": {"c": 1}',
        '{"a": [1], "b": 2, "c": }',
        '{"a": 1} {"b": 2',
        '{"a": 1}\n```json\n{"b": 2\n```',
        'outer": {"inner": 1}}',
        'outer": {"inner": 1',
    ],
)
def test_final_closers_cannot_invent_a_value_or_hide_damage(text: str) -> None:
    with pytest.raises(ValueError):
        extract_json(text)


def test_a_recovered_document_still_refuses_duplicate_keys() -> None:
    with pytest.raises(DuplicateKeyError, match=r"items\[0\]: duplicate key: id"):
        extract_json('Use {path}. {"items": [{"id": 1, "id": 2}]')


def test_an_unclosed_document_in_a_finished_answer_names_the_open_container() -> None:
    with pytest.raises(ValueError) as caught:
        extract_json(UNCLOSED + ",")

    message = str(caught.value)
    assert message == (
        "the answer is complete but its JSON document, starting at character 0, "
        "leaves 3 objects or arrays open, so this is not truncation: the "
        "innermost is the object at changes.remove, opened at line 5, "
        "column 15. Fix the brackets and resend the whole answer"
    )
    assert "incomplete" not in message
    assert "ends before" not in message


def test_the_same_document_cut_off_keeps_the_incomplete_message() -> None:
    with pytest.raises(ValueError) as caught:
        extract_json(UNCLOSED, cut_off=True)

    assert "is incomplete: the answer ends before it closes" in str(caught.value)
    assert "changes" not in str(caught.value)


def test_a_closing_fence_cannot_hide_an_output_limit() -> None:
    with pytest.raises(ValueError, match="incomplete"):
        extract_json('```json\n{"items": [1, 2]\n```', cut_off=True)


def test_one_open_container_is_named_by_its_kind_and_where_it_opened() -> None:
    with pytest.raises(ValueError) as caught:
        extract_json('Result: {"findings": [{"a": 1}, {"b": 2}],')

    assert str(caught.value) == (
        "the answer is complete but its JSON document, starting at character 8, "
        "leaves an object open, so this is not truncation: the top-level "
        "object, opened at line 1, column 9, never closes. Fix the brackets and "
        "resend the whole answer"
    )


def test_an_open_array_is_named_by_its_index_path() -> None:
    with pytest.raises(ValueError, match=r"the array at findings\[1\]\.lines,"):
        extract_json('{"findings": [{"a": 1}, {"lines": [1, 2,')


def test_a_key_with_escapes_and_brackets_in_strings_do_not_mislead_the_path() -> None:
    text = '{"note": "a } and a [", "k\\"ey": {"v": "{",'

    with pytest.raises(ValueError) as caught:
        extract_json(text)

    assert 'the object at k"ey, opened at line 1, column 34' in str(caught.value)


def test_an_unclosed_string_in_a_finished_answer_names_where_it_opened() -> None:
    with pytest.raises(ValueError) as caught:
        extract_json('Here: {"a": 1,\n "b": "unterminated')

    message = str(caught.value)
    assert "leaves a string open, so this is not truncation" in message
    assert "the string opened at line 2, column 7 never closes" in message
    assert "Fix the quotes and resend the whole answer" in message


def test_a_second_incomplete_document_after_one_is_refused() -> None:
    with pytest.raises(ValueError, match="text after the JSON document"):
        extract_json('{"a": 1}\n{"a": 2, "b"')


def test_a_trailing_comma_after_a_scalar_is_not_repaired() -> None:
    with pytest.raises(ValueError, match="not valid JSON") as caught:
        extract_json('Here: {"a": 1,} done')

    assert "character 6" in str(caught.value)


def test_a_fenced_block_still_wins_over_prose_around_it() -> None:
    text = 'Pick [1]:\n```json\n{"a": 1}\n```\nThat is all.'

    assert extract_json(text) == {"a": 1}


def test_a_type_that_is_not_a_string_is_refused() -> None:
    with pytest.raises(UnsupportedSchema, match="type"):
        validate(True, {"type": ["string", "number"]})


def test_required_that_is_not_a_list_is_refused() -> None:
    with pytest.raises(UnsupportedSchema, match="required"):
        validate({}, {"type": "object", "required": "name"})


def test_an_enum_that_is_not_a_list_is_refused() -> None:
    with pytest.raises(UnsupportedSchema, match="enum"):
        validate("val", {"enum": "valid"})


def test_items_that_are_not_a_schema_are_refused() -> None:
    with pytest.raises(UnsupportedSchema, match="items"):
        validate([1], {"type": "array", "items": "string"})


@pytest.mark.parametrize("value", ["string", 1, None, ["a"]])
def test_additional_properties_that_is_not_a_boolean_or_schema_is_refused(
    value: object,
) -> None:
    with pytest.raises(UnsupportedSchema, match="additionalProperties"):
        validate({}, {"type": "object", "additionalProperties": value})


MAP = {"type": "object", "additionalProperties": {"type": "string"}}


def test_a_schema_valued_additional_properties_checks_every_map_value() -> None:
    assert validate({"HOME": "/h", "SHELL": "sh"}, MAP) == []
    assert validate({}, MAP) == []


def test_a_map_value_of_the_wrong_type_names_its_path() -> None:
    schema = {"type": "object", "properties": {"env": MAP}}

    assert validate({"env": {"HOME": 1, "USER": "u", "N": None}}, schema) == [
        "env.HOME: expected string, got integer",
        "env.N: expected string, got null",
    ]


def test_named_properties_are_not_checked_against_additional_properties() -> None:
    schema = {
        "type": "object",
        "properties": {"count": {"type": "integer"}},
        "additionalProperties": {"type": "string"},
    }

    assert validate({"count": 3, "x": "y"}, schema) == []
    assert validate({"count": 3, "x": 4}, schema) == ["x: expected string, got integer"]


def test_a_map_of_arrays_checks_each_item_by_path() -> None:
    schema = {
        "type": "object",
        "additionalProperties": {"type": "array", "items": {"type": "string"}},
    }

    assert validate({"a": ["b", 2]}, schema) == ["a[1]: expected string, got integer"]


def test_a_map_value_ref_resolves_like_any_local_reference() -> None:
    schema = {
        "$defs": {"Item": {"type": "object", "required": ["id"]}},
        "type": "object",
        "additionalProperties": {"$ref": "#/$defs/Item"},
    }

    assert validate({"a": {"id": 1}}, schema) == []
    assert validate({"a": {}}, schema) == ["a: missing required property: id"]


def test_a_recursive_map_through_a_ref_validates_and_terminates() -> None:
    schema = {
        "$defs": {
            "Tree": {"type": "object", "additionalProperties": {"$ref": "#/$defs/Tree"}}
        },
        "$ref": "#/$defs/Tree",
    }

    assert validate({"a": {"b": {}}}, schema) == []
    assert validate({"a": {"b": 1}}, schema) == ["a.b: expected object, got integer"]


def test_a_map_value_schema_is_checked_for_unsupported_keywords() -> None:
    schema = {"type": "object", "additionalProperties": {"format": "date"}}

    with pytest.raises(UnsupportedSchema, match="'format' at additionalProperties"):
        validate({}, schema)


def test_a_dangling_ref_in_a_map_value_schema_is_refused() -> None:
    schema = {"type": "object", "additionalProperties": {"$ref": "#/$defs/Nope"}}

    with pytest.raises(UnsupportedSchema, match="does not point at a schema"):
        validate({}, schema)


def test_properties_that_are_not_a_mapping_are_refused() -> None:
    with pytest.raises(UnsupportedSchema, match="properties"):
        validate({}, {"type": "object", "properties": "name"})


def test_a_refused_schema_shape_names_where_it_is() -> None:
    schema = {"type": "object", "properties": {"a": {"type": ["string"]}}}

    with pytest.raises(UnsupportedSchema, match="at a"):
        validate({}, schema)


# Bounds (#123). A generated schema carries them, and dropping them would let an
# out-of-range answer through as validated.

REPORT = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "minLength": 1, "maxLength": 5},
        "code": {"type": "string", "pattern": "^[A-Z]+-[0-9]+$"},
        "tags": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 2,
            "uniqueItems": True,
        },
        "score": {"type": "number", "minimum": 0, "maximum": 1},
        "count": {"type": "integer", "exclusiveMinimum": 0, "exclusiveMaximum": 10},
    },
}


def test_values_inside_every_bound_pass() -> None:
    value = {"title": "ok", "code": "AB-1", "tags": ["a"], "score": 1, "count": 9}

    assert validate(value, REPORT) == []


def test_max_length_fails_with_the_path() -> None:
    assert validate({"title": "toolong"}, REPORT) == [
        "title: expected at most 5 characters, got 7"
    ]


def test_min_length_fails_with_the_path() -> None:
    assert validate({"title": ""}, REPORT) == [
        "title: expected at least 1 characters, got 0"
    ]


def test_length_counts_characters_not_bytes() -> None:
    assert validate({"title": "ééééé"}, REPORT) == []


def test_pattern_is_searched_and_fails_with_the_path() -> None:
    assert validate({"code": "ab-1"}, REPORT) == [
        "code: expected a string matching '^[A-Z]+-[0-9]+$', got 'ab-1'"
    ]


def test_pattern_is_unanchored_like_json_schema() -> None:
    assert validate("xx42yy", {"type": "string", "pattern": "[0-9]+"}) == []


def test_max_items_fails_with_the_path() -> None:
    assert validate({"tags": ["a", "b", "c"]}, REPORT) == [
        "tags: expected at most 2 items, got 3"
    ]


def test_min_items_fails_with_the_path() -> None:
    assert validate({"tags": []}, REPORT) == ["tags: expected at least 1 items, got 0"]


def test_unique_items_names_the_repeat() -> None:
    assert validate({"tags": ["a", "a"]}, REPORT) == [
        "tags: expected unique items, [1] repeats [0]"
    ]


def test_unique_items_uses_json_equality() -> None:
    schema = {"type": "array", "uniqueItems": True}

    assert validate([1, True], schema) == []
    assert validate([1, 1.0], schema) == ["expected unique items, [1] repeats [0]"]
    assert validate([{"a": [1]}, {"a": [1]}], schema) == [
        "expected unique items, [1] repeats [0]"
    ]


def test_number_bounds_fail_with_the_path() -> None:
    assert validate({"score": 1.5, "count": 0}, REPORT) == [
        "score: expected a number <= 1, got 1.5",
        "count: expected a number > 0, got 0",
    ]
    assert validate({"score": -1, "count": 10}, REPORT) == [
        "score: expected a number >= 0, got -1",
        "count: expected a number < 10, got 10",
    ]


def test_a_bound_only_applies_to_its_own_type() -> None:
    schema = {"maxLength": 1, "maxItems": 1, "maximum": 1}

    assert validate(5, {"maxLength": 1, "maxItems": 1}) == []
    assert validate("long", {"maxItems": 1, "maximum": 1}) == []
    assert validate([1, 2], {"maxLength": 1, "maximum": 1}) == []
    assert validate(True, schema) == []


@pytest.mark.parametrize(
    "schema",
    [
        {"maxLength": -1},
        {"minLength": 1.5},
        {"maxItems": True},
        {"minItems": "1"},
        {"uniqueItems": "yes"},
        {"minimum": "0"},
        {"maximum": False},
        {"exclusiveMinimum": True},
        {"exclusiveMaximum": None},
        {"pattern": 5},
        {"pattern": "("},
    ],
)
def test_a_bound_with_a_shape_nare_cannot_enforce_is_refused(
    schema: dict[str, object],
) -> None:
    keyword = next(iter(schema))

    with pytest.raises(UnsupportedSchema, match=f"'{keyword}' must be"):
        validate("x", schema)


def test_const_fails_with_the_path() -> None:
    schema = {"type": "object", "properties": {"kind": {"const": "finding"}}}

    assert validate({"kind": "finding"}, schema) == []
    assert validate({"kind": "note"}, schema) == [
        "kind: expected 'finding', got 'note'"
    ]


def test_const_uses_json_equality() -> None:
    assert validate(1.0, {"const": 1}) == []
    assert validate(True, {"const": 1}) == ["expected 1, got True"]
    assert validate({"a": [1, 2]}, {"const": {"a": [1, 2]}}) == []


def test_enum_uses_json_equality() -> None:
    assert validate(True, {"enum": [1, 2]}) == ["expected one of [1, 2], got True"]
    assert validate(2.0, {"enum": [1, 2]}) == []


def test_default_is_an_annotation_and_never_applied() -> None:
    schema = {
        "type": "object",
        "properties": {"line": {"type": "integer", "default": "not an integer"}},
        "required": ["line"],
    }
    value: dict[str, object] = {}

    assert validate(value, schema) == ["missing required property: line"]
    assert value == {}


OPTIONAL_LINE = {
    "type": "object",
    "properties": {
        "line": {"anyOf": [{"type": "integer", "minimum": 1}, {"type": "null"}]}
    },
}


def test_any_of_passes_when_one_alternative_matches() -> None:
    assert validate({"line": 3}, OPTIONAL_LINE) == []
    assert validate({"line": None}, OPTIONAL_LINE) == []


def test_any_of_reports_every_alternative_under_the_path() -> None:
    assert validate({"line": 0}, OPTIONAL_LINE) == [
        "line: matches no anyOf alternative "
        "(anyOf[0]: line: expected a number >= 1, got 0; "
        "anyOf[1]: line: expected null, got integer)"
    ]


def test_one_of_needs_exactly_one_match() -> None:
    schema = {"oneOf": [{"type": "integer"}, {"type": "number", "maximum": 10}]}

    assert validate(11, schema) == []
    assert validate(1.5, schema) == []
    assert validate(3, schema) == [
        "matches oneOf alternatives 0 and 1, expected exactly one"
    ]
    assert validate("x", schema) == [
        "matches no oneOf alternative "
        "(oneOf[0]: expected integer, got string; "
        "oneOf[1]: expected number, got string)"
    ]


def test_all_of_reports_each_failing_part() -> None:
    schema = {
        "type": "object",
        "properties": {
            "name": {"allOf": [{"type": "string"}, {"minLength": 2, "maxLength": 3}]}
        },
    }

    assert validate({"name": "ab"}, schema) == []
    assert validate({"name": "abcd"}, schema) == [
        "name: expected at most 3 characters, got 4"
    ]


def test_composition_is_checked_for_unsupported_keywords_too() -> None:
    schema = {"anyOf": [{"type": "string"}, {"format": "date"}]}

    with pytest.raises(UnsupportedSchema, match=r"'format' at anyOf\[1\]"):
        validate("x", schema)


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf", "allOf"])
@pytest.mark.parametrize("value", [[], {"type": "string"}, ["string"]])
def test_composition_that_is_not_a_list_of_schemas_is_refused(
    keyword: str, value: object
) -> None:
    with pytest.raises(UnsupportedSchema, match=f"'{keyword}' must be"):
        validate("x", {keyword: value})


NAMED = {
    "type": "object",
    "properties": {
        "short": {"$ref": "#/$defs/Short"},
        "legacy": {"$ref": "#/definitions/Legacy"},
        "slashed": {"$ref": "#/$defs/a~1b"},
    },
    "$defs": {"Short": {"type": "string", "maxLength": 2}, "a/b": {"const": 1}},
    "definitions": {"Legacy": {"type": "integer"}},
}


def test_a_local_ref_resolves_and_reports_the_value_path() -> None:
    assert validate({"short": "ab", "legacy": 1, "slashed": 1}, NAMED) == []
    assert validate({"short": "abc", "legacy": "1", "slashed": 2}, NAMED) == [
        "short: expected at most 2 characters, got 3",
        "legacy: expected integer, got string",
        "slashed: expected 1, got 2",
    ]


def test_a_ref_to_any_local_pointer_resolves() -> None:
    schema = {
        "type": "object",
        "properties": {
            "a": {"type": "string", "maxLength": 1},
            "b": {"$ref": "#/properties/a"},
            "c": {"type": "array", "items": {"anyOf": [{"$ref": "#/properties/a"}]}},
        },
    }

    assert validate({"a": "x", "b": "y", "c": ["z"]}, schema) == []
    assert validate({"b": "yy"}, schema) == ["b: expected at most 1 characters, got 2"]


def test_keywords_beside_a_ref_still_apply() -> None:
    schema = {"$defs": {"S": {"type": "string"}}, "$ref": "#/$defs/S", "maxLength": 1}

    assert validate("ab", schema) == ["expected at most 1 characters, got 2"]
    assert validate(1, schema) == ["expected string, got integer"]


TREE = {
    "type": "object",
    "properties": {
        "value": {"type": "integer"},
        "children": {"type": "array", "items": {"$ref": "#"}},
    },
    "required": ["value"],
}


def test_a_recursive_ref_to_the_root_validates_and_terminates() -> None:
    tree = {"value": 1, "children": [{"value": 2, "children": [{"value": "x"}]}]}

    assert validate(tree, TREE) == [
        "children[0].children[0].value: expected integer, got string"
    ]


def test_a_recursive_ref_through_defs_validates_and_terminates() -> None:
    schema = {
        "$ref": "#/$defs/Node",
        "$defs": {
            "Node": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "next": {"anyOf": [{"$ref": "#/$defs/Node"}, {"type": "null"}]},
                },
                "required": ["name", "next"],
            }
        },
    }
    chain: dict[str, object] = {"name": "c", "next": None}
    for name in "ba":
        chain = {"name": name, "next": chain}

    assert validate(chain, schema) == []
    assert validate({"name": "a", "next": {"name": 1, "next": None}}, schema) == [
        "next: matches no anyOf alternative "
        "(anyOf[0]: next.name: expected string, got integer; "
        "anyOf[1]: next: expected null, got object)"
    ]


@pytest.mark.parametrize(
    "ref",
    ["other.json#/$defs/A", "https://example.com/s.json", "/abs/path#/x"],
)
def test_a_remote_ref_is_refused_as_unsupported(ref: str) -> None:
    with pytest.raises(UnsupportedSchema, match="remote"):
        validate({}, {"type": "object", "properties": {"a": {"$ref": ref}}})


@pytest.mark.parametrize(
    "ref", ["#/$defs/Missing", "#/$defs/S/enum", "#anchor", "#/$defs/S/x/0"]
)
def test_a_ref_that_does_not_point_at_a_schema_is_refused(ref: str) -> None:
    schema = {"$defs": {"S": {"enum": ["a"]}}, "$ref": ref}

    with pytest.raises(UnsupportedSchema, match=r"\$ref"):
        validate("a", schema)


def test_a_ref_that_is_not_a_string_is_refused() -> None:
    with pytest.raises(UnsupportedSchema, match=r"'\$ref' must be"):
        validate("a", {"$ref": {"type": "string"}})


@pytest.mark.parametrize("keyword", ["$defs", "definitions"])
def test_defs_must_hold_schemas_and_are_checked(keyword: str) -> None:
    with pytest.raises(UnsupportedSchema, match=re.escape(f"'{keyword}' must be")):
        validate("a", {keyword: ["S"]})
    with pytest.raises(UnsupportedSchema, match="'format'"):
        validate("a", {keyword: {"S": {"format": "date"}}})


@pytest.mark.parametrize(
    "schema",
    [
        {"$ref": "#"},
        {"$ref": "#/$defs/A", "$defs": {"A": {"$ref": "#/$defs/A"}}},
        {
            "$ref": "#/$defs/A",
            "$defs": {
                "A": {"anyOf": [{"type": "string"}, {"$ref": "#/$defs/B"}]},
                "B": {"allOf": [{"$ref": "#/$defs/A"}]},
            },
        },
    ],
)
def test_a_ref_cycle_that_never_reaches_a_value_is_refused(
    schema: dict[str, object],
) -> None:
    with pytest.raises(UnsupportedSchema, match="cycle"):
        validate(1, schema)


def test_the_contract_lists_every_supported_keyword() -> None:
    contract = Path(__file__).parents[1] / "docs" / "contract.md"
    text = contract.read_text(encoding="utf-8")
    section = text.split("## Answer schemas", 1)[1].split("\n## ", 1)[0]

    assert {k for k in SUPPORTED if f"`{k}`" not in section} == set()


def test_a_repeated_key_is_refused_naming_the_key() -> None:
    with pytest.raises(DuplicateKeyError, match="duplicate key: a") as caught:
        extract_json('{"a": 1, "a": 2}')

    assert str(caught.value) == "duplicate key: a"


@pytest.mark.parametrize(
    "text",
    [
        '```json\n{"a": 1, "a": 2}\n```',
        'Here is the answer: {"a": 1, "a": 2} and that is all.',
        '{"a": 1, "a": 2}\n\nNote: done.',
    ],
    ids=["fenced", "embedded-in-prose", "followed-by-prose"],
)
def test_a_repeated_key_is_refused_on_every_route(text: str) -> None:
    with pytest.raises(DuplicateKeyError, match="duplicate key: a"):
        extract_json(text)


def test_a_repeated_key_several_levels_down_names_its_path() -> None:
    text = '{"findings": [{"id": "x", "scope": {"file": "a.py", "file": "b.py"}}]}'

    with pytest.raises(DuplicateKeyError) as caught:
        extract_json(text)

    assert str(caught.value) == "findings[0].scope: duplicate key: file"


def test_every_repeat_is_reported_once_per_object() -> None:
    with pytest.raises(DuplicateKeyError) as caught:
        extract_json('{"a": 1, "b": 1, "a": 2, "b": 2, "a": 3}')

    assert str(caught.value) == "duplicate key: a; duplicate key: b"
    assert caught.value.found == [((), "a"), ((), "b")]


def test_a_repeat_in_an_array_item_is_refused_by_position() -> None:
    with pytest.raises(DuplicateKeyError, match=r"^\[1\]: duplicate key: k$"):
        extract_json('[{"k": 1}, {"k": 1, "k": 2}]')


def test_a_key_repeated_in_different_objects_is_not_a_repeat() -> None:
    assert extract_json('{"a": {"x": 1}, "b": {"x": 2}}') == {
        "a": {"x": 1},
        "b": {"x": 2},
    }


def test_loads_unique_returns_the_plain_value_when_nothing_repeats() -> None:
    assert loads_unique('{"a": [1, {"b": true}]}') == {"a": [1, {"b": True}]}


def test_loads_unique_refuses_a_repeat_and_keeps_json_errors_as_value_errors() -> None:
    with pytest.raises(DuplicateKeyError, match="duplicate key: a"):
        loads_unique('{"a": 1, "a": 2}')
    with pytest.raises(ValueError):
        loads_unique("{oops")


@pytest.mark.parametrize(
    ("value", "schema", "code", "location"),
    [
        ({"age": 36}, PERSON, "missing", ()),
        ({"name": 7}, PERSON, "type", ("name",)),
        ("maybe", {"type": "string", "enum": ["pass", "fail"]}, "enum", ()),
        ("x", {"const": "y"}, "const", ()),
        ("abcd", {"type": "string", "maxLength": 3}, "max_length", ()),
        ("a", {"type": "string", "minLength": 3}, "min_length", ()),
        ("abc", {"type": "string", "pattern": "^z"}, "pattern", ()),
        ([1, 2, 3], {"type": "array", "maxItems": 2}, "max_items", ()),
        ([1], {"type": "array", "minItems": 2}, "min_items", ()),
        ([1, 1], {"type": "array", "uniqueItems": True}, "unique_items", ()),
        (1, {"type": "integer", "minimum": 2}, "minimum", ()),
        (9, {"type": "integer", "maximum": 2}, "maximum", ()),
        (1, {"type": "integer", "exclusiveMinimum": 1}, "exclusive_minimum", ()),
        (1, {"type": "integer", "exclusiveMaximum": 1}, "exclusive_maximum", ()),
        (1, {"anyOf": [{"type": "string"}, {"type": "boolean"}]}, "any_of", ()),
        (1, {"oneOf": [{"type": "integer"}, {"type": "number"}]}, "one_of", ()),
    ],
)
def test_each_error_carries_the_code_of_the_rule_it_broke(
    value: object, schema: dict[str, object], code: str, location: tuple[object, ...]
) -> None:
    errors = validate(value, schema)

    assert errors
    assert any(e.code == code and tuple(e.location) == location for e in errors)


def test_an_error_is_still_its_string_message() -> None:
    (error,) = validate({"age": 36}, PERSON)

    assert isinstance(error, str)
    assert error == "missing required property: name"


def test_a_nested_error_locates_itself_by_keys_and_indexes() -> None:
    schema = {
        "type": "object",
        "properties": {
            "findings": {
                "type": "array",
                "items": {"type": "object", "properties": {"id": {"type": "string"}}},
            }
        },
    }

    (error,) = validate({"findings": [{"id": "a"}, {"id": 3}]}, schema)

    assert error.code == "type"
    assert error.location == ("findings", 1, "id")
    assert error == "findings[1].id: expected string, got integer"


STRICT: dict[str, object] = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "scope": {"type": "string"}},
    "additionalProperties": False,
}


def test_an_unexpected_property_names_the_key_and_says_to_remove_it() -> None:
    (error,) = validate({"id": "x", "note": "kept beside the decision"}, STRICT)

    assert error.code == "unexpected_property"
    assert error == "unexpected property: note"
    assert error.guidance is not None
    assert '"note"' in error.guidance
    assert "remove" in error.guidance
    assert "rather than renaming it" in error.guidance


def test_the_removal_guidance_lists_the_keys_the_schema_names() -> None:
    (error,) = validate({"id": "x", "note": "n"}, STRICT)

    assert error.guidance is not None
    assert "id, scope" in error.guidance


def test_errors_without_guidance_say_so() -> None:
    (error,) = validate({"age": 36}, PERSON)

    assert error.guidance is None


def test_an_error_serializes_as_the_event_shape() -> None:
    (error,) = validate({"id": "x", "note": "n"}, STRICT)

    assert error.to_dict() == {
        "code": "unexpected_property",
        "location": [],
        "message": "unexpected property: note",
        "guidance": error.guidance,
    }


def test_a_check_error_has_the_same_shape_as_a_validator_error() -> None:
    from nare.schema import SchemaError

    error = SchemaError(
        "scope_citations_invalid", ("findings", 0), "cites an unknown scope"
    )

    assert error == "findings[0]: cites an unknown scope"
    assert error.to_dict()["location"] == ["findings", 0]


def test_an_error_survives_a_deep_copy_with_its_code_and_guidance() -> None:
    import copy

    (error,) = validate({"id": "x", "note": "n"}, STRICT)

    copied = copy.deepcopy(error)

    assert copied == error
    assert copied.code == "unexpected_property"
    assert copied.location == ()
    assert copied.guidance == error.guidance
