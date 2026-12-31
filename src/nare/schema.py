"""Answer validation: a documented subset of JSON Schema, and a loud refusal
outside it.

nare carries one runtime dependency on purpose, so it is nearly impossible to
conflict with when vendored into another project's container. A real validator
would be the fourth and fifth transitive dependency, so this module implements
the keywords a caller actually constrains an answer with, including what
schema generators emit (local `$ref`, `anyOf`/`oneOf`/`allOf`, `const`,
bounds, a schema-valued `additionalProperties` for a map), and REFUSES any
schema using a keyword it does not implement. docs/contract.md lists them.
Under-validating quietly would hand a caller a "validated" object that nothing
checked, which is the class of dishonesty nare exists to remove.
"""

from __future__ import annotations

import json
import operator
import re
import urllib.parse
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

SUPPORTED = frozenset(
    {
        "type",
        "properties",
        "required",
        "items",
        "enum",
        "additionalProperties",
        "description",
        "title",
        "$schema",
        "default",
        "const",
        "anyOf",
        "oneOf",
        "allOf",
        "$ref",
        "$defs",
        "definitions",
        "minLength",
        "maxLength",
        "pattern",
        "minItems",
        "maxItems",
        "uniqueItems",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
    }
)

_FENCE = re.compile(r"```(?:[a-zA-Z0-9_-]+)?\s*\n(.*?)```", re.DOTALL)


class UnsupportedSchema(Exception):
    """The schema uses a keyword this validator does not implement."""


# A keyword whose VALUE is not the shape this validator implements. Checking
# the name alone let a schema through that _validate then silently skipped:
# `"required": "name"` iterated characters, `"enum": "valid"` tested substrings,
# and `"items": "string"` checked no item at all. A schema nare cannot enforce
# is refused whole, never enforced in part.
_SHAPES: dict[str, tuple[type | tuple[type, ...], str]] = {
    "type": (str, "a type name"),
    "properties": (dict, "an object of property schemas"),
    "required": (list, "a list of property names"),
    "items": (dict, "a schema"),
    "enum": (list, "a list of allowed values"),
    "additionalProperties": ((bool, dict), "true, false or a schema"),
    "uniqueItems": (bool, "true or false"),
    "pattern": (str, "a regular expression"),
    "$ref": (str, "a reference string"),
    "$defs": (dict, "an object of schemas"),
    "definitions": (dict, "an object of schemas"),
}

_COMPOSITIONS = ("anyOf", "oneOf", "allOf")
_DEFINITIONS = ("$defs", "definitions")
_COUNTS = frozenset({"minLength", "maxLength", "minItems", "maxItems"})
_NUMBER_BOUNDS = frozenset(
    {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"}
)


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def check_supported(schema: Any) -> None:
    """Walk the schema and refuse anything this validator cannot enforce: a
    keyword outside SUPPORTED, a supported keyword carrying a shape the
    validator does not implement, a reference that is remote or points at no
    schema, or a reference cycle that would never reach a value.
    """
    refs: dict[str, dict[str, Any]] = {}
    _check(schema, "", schema, refs)
    _refuse_ref_cycles(refs)


def _check(schema: Any, path: str, root: Any, refs: dict[str, dict[str, Any]]) -> None:
    where = f" at {path}" if path else ""
    if not isinstance(schema, dict):
        raise UnsupportedSchema(
            f"schema{where} must be an object, got {_type_of(schema)}"
        )
    for key, value in schema.items():
        if key not in SUPPORTED:
            raise UnsupportedSchema(
                f"schema keyword {key!r}{where} is not supported by nare's validator; "
                f"supported: {', '.join(sorted(SUPPORTED))}"
            )
        shape = _SHAPES.get(key)
        if shape is not None and not isinstance(value, shape[0]):
            raise UnsupportedSchema(
                f"schema keyword {key!r}{where} must be {shape[1]}, "
                f"got {_type_of(value)}; nare refuses a schema it cannot enforce whole"
            )
        if key == "required" and not all(isinstance(name, str) for name in value):
            raise UnsupportedSchema(
                f"schema keyword {key!r}{where} must be a list of property names, "
                f"got {value!r}; nare refuses a schema it cannot enforce whole"
            )
        if key in _COUNTS and not _is_count(value):
            raise UnsupportedSchema(
                f"schema keyword {key!r}{where} must be a non-negative integer, "
                f"got {value!r}; nare refuses a schema it cannot enforce whole"
            )
        if key in _NUMBER_BOUNDS and not _is_number(value):
            raise UnsupportedSchema(
                f"schema keyword {key!r}{where} must be a number, got {value!r}; "
                "nare refuses a schema it cannot enforce whole"
            )
        if key in _COMPOSITIONS and not (
            isinstance(value, list)
            and value
            and all(isinstance(sub, dict) for sub in value)
        ):
            raise UnsupportedSchema(
                f"schema keyword {key!r}{where} must be a non-empty list of schemas, "
                f"got {_type_of(value)}; nare refuses a schema it cannot enforce whole"
            )
        if key == "pattern":
            try:
                re.compile(value)
            except re.error as exc:
                raise UnsupportedSchema(
                    f"schema keyword {key!r}{where} must be a regular expression "
                    f"Python can compile ({exc}); nare refuses a schema it cannot "
                    "enforce whole"
                ) from None
    for name, sub in schema.get("properties", {}).items():
        _check(sub, f"{path}.{name}" if path else name, root, refs)
    if "items" in schema:
        _check(schema["items"], f"{path}[]" if path else "[]", root, refs)
    if isinstance(schema.get("additionalProperties"), dict):
        label = "additionalProperties"
        _check(
            schema["additionalProperties"],
            f"{path}.{label}" if path else label,
            root,
            refs,
        )
    for keyword in _COMPOSITIONS:
        for index, sub in enumerate(schema.get(keyword, [])):
            label = f"{keyword}[{index}]"
            _check(sub, f"{path}.{label}" if path else label, root, refs)
    for keyword in _DEFINITIONS:
        for name, sub in schema.get(keyword, {}).items():
            _check(sub, f"{keyword}.{name}", root, refs)
    ref = schema.get("$ref")
    if ref is not None and ref not in refs:
        # Recorded before the walk so a recursive reference checks once.
        refs[ref] = target = _resolve(ref, root, where)
        _check(target, ref, root, refs)


def _resolve(ref: str, root: Any, where: str = "") -> dict[str, Any]:
    """A local JSON pointer into the root schema. Anything else is refused:
    fetching a remote schema would be network access nare never does, and a
    reference to nothing could only be skipped.
    """
    if not ref.startswith("#"):
        raise UnsupportedSchema(
            f"schema keyword '$ref'{where} is {ref!r}, a remote reference; nare "
            "resolves only local references starting with '#'"
        )
    target = root
    pointer = urllib.parse.unquote(ref[1:])
    if pointer and not pointer.startswith("/"):
        target = None
    else:
        for token in pointer.split("/")[1:]:
            key = token.replace("~1", "/").replace("~0", "~")
            if isinstance(target, dict) and key in target:
                target = target[key]
            elif isinstance(target, list) and key.isdigit() and int(key) < len(target):
                target = target[int(key)]
            else:
                target = None
                break
    if not isinstance(target, dict):
        raise UnsupportedSchema(
            f"schema keyword '$ref'{where} is {ref!r}, which does not point at a "
            "schema in this document"
        )
    return target


def _same_position_refs(schema: dict[str, Any]) -> list[str]:
    """References applied to the same value as this schema, without first
    descending into a property or an item.
    """
    found = [schema["$ref"]] if "$ref" in schema else []
    for keyword in _COMPOSITIONS:
        for sub in schema.get(keyword, []):
            found += _same_position_refs(sub)
    return found


def _refuse_ref_cycles(refs: dict[str, dict[str, Any]]) -> None:
    """A recursive reference is fine while each round trip descends into the
    value, because the value is finite. One that returns to itself at the same
    value would recurse forever, so it is refused before any run starts.
    """
    done: set[str] = set()

    def visit(ref: str, chain: list[str]) -> None:
        if ref in chain:
            loop = " -> ".join([*chain[chain.index(ref) :], ref])
            raise UnsupportedSchema(
                f"schema has a '$ref' cycle that never reaches a nested value ({loop})"
            )
        if ref in done:
            return
        for nxt in _same_position_refs(refs[ref]):
            visit(nxt, [*chain, ref])
        done.add(ref)

    for ref in refs:
        visit(ref, [])


def _type_of(value: Any) -> str:
    # bool before int: in Python True is an int, and a caller asking for an
    # integer that receives true has not received an integer.
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    if value is None:
        return "null"
    return type(value).__name__


def _matches(actual: str, expected: str) -> bool:
    if expected == "number":
        return actual in {"number", "integer"}
    return actual == expected


def _at(path: str, message: str) -> str:
    return f"{path}: {message}" if path else message


Location = tuple[str | int, ...]


class SchemaError(str):
    """One complaint about an answer.

    The value is the message the validator has always produced, "path: message",
    so a caller that compares or prints an error sees no change. The fields are
    what a caller and the event stream read:

    - `code`: the rule broken, such as `missing`, `unexpected_property`, `type`
      or `enum`. A check supplies its own.
    - `location`: the keys and indexes from the answer's root, as a tuple.
    - `guidance`: what the model should do about it, or None.
    """

    code: str
    location: Location
    guidance: str | None

    def __new__(
        cls,
        code: str,
        location: Location,
        message: str,
        guidance: str | None = None,
    ) -> SchemaError:
        self = super().__new__(cls, _at(_render(tuple(location)), message))
        self.code = code
        self.location = tuple(location)
        self.guidance = guidance
        return self

    def __reduce__(self) -> tuple[Any, ...]:
        # A session is deep-copied before it is saved, and str's default reduce
        # would rebuild an error from its text alone and lose its code.
        return (
            _schema_error_from_state,
            (self.code, self.location, str(self), self.guidance),
        )

    def to_dict(self) -> dict[str, Any]:
        """The error as an event detail: a JSON object with the same four keys
        for every error, whichever code it has."""
        return {
            "code": self.code,
            "location": list(self.location),
            "message": str(self),
            "guidance": self.guidance,
        }


def _schema_error_from_state(
    code: str, location: Location, text: str, guidance: str | None
) -> SchemaError:
    error = str.__new__(SchemaError, text)
    error.code = code
    error.location = tuple(location)
    error.guidance = guidance
    return error


def _unexpected_guidance(name: str, properties: dict[str, Any]) -> str:
    allowed = ", ".join(sorted(properties)) or "none"
    return (
        f'remove the key "{name}" rather than renaming it: the schema does not '
        f"name it. Send only the keys the schema names: {allowed}."
    )


def _validate(
    value: Any, schema: dict[str, Any], location: Location, root: Any
) -> list[SchemaError]:
    errors: list[SchemaError] = []
    if "$ref" in schema:
        errors += _validate(value, _resolve(schema["$ref"], root), location, root)
    expected = schema.get("type")
    actual = _type_of(value)
    if isinstance(expected, str) and not _matches(actual, expected):
        return [
            *errors,
            SchemaError("type", location, f"expected {expected}, got {actual}"),
        ]

    if "enum" in schema and _canonical(value) not in {
        _canonical(option) for option in schema["enum"]
    }:
        errors.append(
            SchemaError(
                "enum",
                location,
                f"expected one of {schema['enum']!r}, got {value!r}",
            )
        )
    if "const" in schema and _canonical(value) != _canonical(schema["const"]):
        errors.append(
            SchemaError(
                "const", location, f"expected {schema['const']!r}, got {value!r}"
            )
        )

    errors += _composition(value, schema, location, root)

    if actual == "string":
        errors += _string_bounds(value, schema, location)
    if actual in {"integer", "number"}:
        errors += _number_bounds(value, schema, location)
    if actual == "array":
        errors += _array_bounds(value, schema, location)

    if actual == "object":
        properties = schema.get("properties") or {}
        for name in schema.get("required") or []:
            if name not in value:
                errors.append(
                    SchemaError(
                        "missing", location, f"missing required property: {name}"
                    )
                )
        additional = schema.get("additionalProperties")
        for name in value:
            if name in properties:
                continue
            if additional is False:
                errors.append(
                    SchemaError(
                        "unexpected_property",
                        location,
                        f"unexpected property: {name}",
                        _unexpected_guidance(name, properties),
                    )
                )
            elif isinstance(additional, dict):
                # A map: every property the schema does not name is a value
                # of the map, checked against the one value schema.
                errors += _validate(value[name], additional, (*location, name), root)
        for name, sub in properties.items():
            if name in value:
                errors += _validate(value[name], sub, (*location, name), root)

    if actual == "array" and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            errors += _validate(item, schema["items"], (*location, index), root)

    return errors


def _composition(
    value: Any, schema: dict[str, Any], location: Location, root: Any
) -> list[SchemaError]:
    errors: list[SchemaError] = []
    for sub in schema.get("allOf", []):
        errors += _validate(value, sub, location, root)
    for keyword in ("anyOf", "oneOf"):
        if keyword not in schema:
            continue
        outcomes = [_validate(value, sub, location, root) for sub in schema[keyword]]
        matched = [index for index, found in enumerate(outcomes) if not found]
        code = "any_of" if keyword == "anyOf" else "one_of"
        if not matched:
            detail = "; ".join(
                f"{keyword}[{index}]: {'; '.join(found)}"
                for index, found in enumerate(outcomes)
            )
            errors.append(
                SchemaError(
                    code, location, f"matches no {keyword} alternative ({detail})"
                )
            )
        elif keyword == "oneOf" and len(matched) > 1:
            which = ", ".join(str(index) for index in matched[:-1])
            errors.append(
                SchemaError(
                    "one_of",
                    location,
                    f"matches oneOf alternatives {which} and {matched[-1]}, "
                    "expected exactly one",
                )
            )
    return errors


def _string_bounds(
    value: str, schema: dict[str, Any], location: Location
) -> list[SchemaError]:
    errors: list[SchemaError] = []
    # len() counts code points, which is what JSON Schema means by length.
    if "maxLength" in schema and len(value) > schema["maxLength"]:
        errors.append(
            SchemaError(
                "max_length",
                location,
                f"expected at most {schema['maxLength']} characters, got {len(value)}",
            )
        )
    if "minLength" in schema and len(value) < schema["minLength"]:
        errors.append(
            SchemaError(
                "min_length",
                location,
                f"expected at least {schema['minLength']} characters, got {len(value)}",
            )
        )
    if "pattern" in schema and re.search(schema["pattern"], value) is None:
        errors.append(
            SchemaError(
                "pattern",
                location,
                f"expected a string matching {schema['pattern']!r}, got {value!r}",
            )
        )
    return errors


_COMPARISONS = (
    ("minimum", ">=", operator.ge, "minimum"),
    ("maximum", "<=", operator.le, "maximum"),
    ("exclusiveMinimum", ">", operator.gt, "exclusive_minimum"),
    ("exclusiveMaximum", "<", operator.lt, "exclusive_maximum"),
)


def _number_bounds(
    value: float, schema: dict[str, Any], location: Location
) -> list[SchemaError]:
    errors: list[SchemaError] = []
    for keyword, symbol, holds, code in _COMPARISONS:
        if keyword in schema and not holds(value, schema[keyword]):
            errors.append(
                SchemaError(
                    code,
                    location,
                    f"expected a number {symbol} {schema[keyword]}, got {value}",
                )
            )
    return errors


def _array_bounds(
    value: list[Any], schema: dict[str, Any], location: Location
) -> list[SchemaError]:
    errors: list[SchemaError] = []
    if "maxItems" in schema and len(value) > schema["maxItems"]:
        errors.append(
            SchemaError(
                "max_items",
                location,
                f"expected at most {schema['maxItems']} items, got {len(value)}",
            )
        )
    if "minItems" in schema and len(value) < schema["minItems"]:
        errors.append(
            SchemaError(
                "min_items",
                location,
                f"expected at least {schema['minItems']} items, got {len(value)}",
            )
        )
    if schema.get("uniqueItems") is True:
        first: dict[Any, int] = {}
        for index, item in enumerate(value):
            key = _canonical(item)
            if key in first:
                errors.append(
                    SchemaError(
                        "unique_items",
                        location,
                        f"expected unique items, [{index}] repeats [{first[key]}]",
                    )
                )
            else:
                first[key] = index
    return errors


def _canonical(value: Any) -> Any:
    """A hashable form under which two values are equal exactly when JSON calls
    them equal: 1 and 1.0 are the same number, and true is not 1.
    """
    if isinstance(value, bool):
        return ("boolean", value)
    if isinstance(value, (int, float)):
        return ("number", value)
    if isinstance(value, list):
        return ("array", tuple(_canonical(item) for item in value))
    if isinstance(value, dict):
        return (
            "object",
            frozenset((key, _canonical(item)) for key, item in value.items()),
        )
    return (_type_of(value), value)


def validate(value: Any, schema: dict[str, Any]) -> list[SchemaError]:
    """Every error, not just the first: one reprompt carries them all back. Each
    is a SchemaError, which is still the string it always was."""
    check_supported(schema)
    return _validate(value, schema, (), schema)


def accepts(value: Any, schema: dict[str, Any], root: dict[str, Any]) -> bool:
    """Whether `value` satisfies `schema`, a part of the checked schema `root`."""
    return not _validate(value, schema, (), root)


def applied(
    schema: dict[str, Any],
    root: dict[str, Any],
    choose: Callable[[dict[str, Any]], bool],
) -> Iterator[dict[str, Any]]:
    """`schema` and every schema it applies to the same value: through `$ref`,
    `allOf`, and the `anyOf` and `oneOf` alternatives that `choose` keeps.
    """
    yield schema
    parts = [_resolve(schema["$ref"], root)] if "$ref" in schema else []
    parts += schema.get("allOf", [])
    for keyword in ("anyOf", "oneOf"):
        parts += filter(choose, schema.get(keyword, []))
    for part in parts:
        yield from applied(part, root, choose)


def property_schema(schema: dict[str, Any], name: str) -> dict[str, Any] | None:
    """What `schema` itself says a property holds, `{}` for any value, or None
    when it does not describe the property. A schema that lists whole objects
    describes everything in them.
    """
    properties: dict[str, dict[str, Any]] = schema.get("properties", {})
    if name in properties:
        return properties[name]
    additional = schema.get("additionalProperties")
    if isinstance(additional, dict):
        return additional
    return {} if additional or "enum" in schema or "const" in schema else None


class DuplicateKeyError(ValueError):
    """An object repeats a key. json.loads keeps the last value and says
    nothing, so a caller would act on a value the model did not clearly
    intend; nare refuses the document instead. `found` lists every repeat as
    (location, key), where location is the path to the object that repeats it.
    """

    def __init__(self, found: list[tuple[tuple[str | int, ...], str]]) -> None:
        self.found = found
        super().__init__(
            "; ".join(
                _at(_render(location), f"duplicate key: {key}")
                for location, key in found
            )
        )


def _render(location: tuple[str | int, ...]) -> str:
    text = ""
    for part in location:
        if isinstance(part, int):
            text += f"[{part}]"
        else:
            text += f".{part}" if text else part
    return text


class _Pairs(list[tuple[str, Any]]):
    """An object as written: its (key, value) pairs in order, before a repeated
    key is collapsed. json calls the hook for each object, innermost first. A
    list is an array, so the two cannot be confused.
    """


def loads_unique(text: str | bytes) -> Any:
    """json.loads, except that an object repeating a key raises
    DuplicateKeyError instead of keeping the last value. Malformed JSON still
    raises json.JSONDecodeError, a ValueError.
    """
    return _settle(json.loads(text, object_pairs_hook=_Pairs))


def _settle(value: Any) -> Any:
    found: list[tuple[tuple[str | int, ...], str]] = []
    plain = _plain(value, (), found)
    if found:
        raise DuplicateKeyError(found)
    return plain


def _plain(
    value: Any,
    location: tuple[str | int, ...],
    found: list[tuple[tuple[str | int, ...], str]],
) -> Any:
    if isinstance(value, _Pairs):
        plain: dict[str, Any] = {}
        repeated: set[str] = set()
        for key, item in value:
            if key in plain and key not in repeated:
                repeated.add(key)
                found.append((location, key))
            plain[key] = _plain(item, (*location, key), found)
        return plain
    if isinstance(value, list):
        return [
            _plain(item, (*location, index), found) for index, item in enumerate(value)
        ]
    return value


@dataclass(frozen=True)
class JsonDocument:
    """The parsed answer and how it was found, separate from the original text."""

    value: Any
    skipped_prose: bool = False
    settled_closers: bool = False


def extract_json(text: str, *, cut_off: bool = False) -> Any:
    """The answer as data. A model that was asked for JSON often still wraps it
    in a fence or a sentence, and refusing that is pedantry rather than rigour.

    Try the whole reply, a fenced block, then one document surrounded by
    prose. A placeholder like `{path}` can precede the document. Once the
    decoder has read a key or value, an error belongs to that document.
    Never pick between two documents. When no route yields exactly one, the
    error says which of those it was, because it goes back to the model. A
    document that repeats an object key is refused (DuplicateKeyError) rather
    than read with its last value.

    Only a finished reply may have its final closers settled. Supply missing
    brackets after a complete value, ignore surplus closing brackets, or
    remove a comma between closers. Never complete a string, key or value,
    change the interior or merge documents. Set `cut_off` at an output limit
    to forbid settling even if the prefix could be closed.
    """
    return extract_document(text, cut_off=cut_off).value


def extract_document(text: str, *, cut_off: bool = False) -> JsonDocument:
    """Like extract_json, with metadata for the run's progress events."""
    try:
        value = _DECODER.decode(text)
    except ValueError:
        pass
    else:
        return JsonDocument(_settle(value))

    fenced: tuple[re.Match[str], Any] | None = None
    for block in _FENCE.finditer(text):
        try:
            value = _DECODER.decode(block[1])
        except ValueError:
            continue
        if fenced is not None:
            raise _two_documents(fenced[0].start(1), block.start(1))
        fenced = block, value
    if fenced is not None:
        block, value = fenced
        # An explicit fence still disambiguates inline references such as
        # "Pick [1]:". A separate document on either side is ambiguous.
        before = text[: block.start()]
        for opener in _OPENERS.finditer(before):
            if _CITATION.match(before, opener.start()):
                continue
            try:
                _DECODER.raw_decode(before, opener.start())
            except json.JSONDecodeError:
                continue
            raise _two_documents(opener.start(), block.start(1))
        _check_after(text, block.start(1), block.end())
        return JsonDocument(_settle(value))
    return _embedded_document(text, cut_off)


_DECODER = json.JSONDecoder(object_pairs_hook=_Pairs)
_OPENERS = re.compile(r"[{\[]")
_NONSPACE = re.compile(r"\S")
_CITATION = re.compile(r"(?<=\w )\[\d+\]")
_MARKER = re.compile(r"""\{[^{}\[\]"',:]+\}|\[[^{}\[\]"',:]+\]""")
_CLOSING_TAG = re.compile(r"</[\w-]+>\Z")
_CLIPPED_MEMBER = re.compile(r'(?:"\s*:|,)\s*\Z')


def _incomplete(exc: json.JSONDecodeError, text: str) -> bool:
    """The decode ran out of answer rather than meeting a wrong character."""
    return exc.pos >= len(text.rstrip()) or exc.msg.startswith("Unterminated string")


@dataclass
class _Open:
    """An object or array the answer opened: its bracket, where it opened, its
    location in the document, and the key or index being written in it."""

    bracket: str
    position: int
    location: tuple[str | int, ...]
    member: str | int


def _open_at_end(text: str, start: int) -> tuple[list[_Open], int | None]:
    """The objects and arrays still open where the answer ends, outermost
    first, and where the string it ends inside opened, if it does. Only for a
    document the decoder ran out of answer on: everything before the end is
    well formed, so one pass over the brackets, keys and strings is exact.
    """
    stack: list[_Open] = []
    key_next = False
    at = start
    while at < len(text):
        char = text[at]
        if char == '"':
            close = at + 1
            while close < len(text) and text[close] != '"':
                close += 2 if text[close] == "\\" else 1
            if close >= len(text):
                return stack, at
            if key_next:
                stack[-1].member = json.loads(text[at : close + 1])
            at = close + 1
            continue
        if char in "{[":
            location = (*stack[-1].location, stack[-1].member) if stack else ()
            stack.append(_Open(char, at, location, 0 if char == "[" else ""))
            key_next = char == "{"
        elif char in "}]":
            stack.pop()
        elif char == ",":
            top = stack[-1]
            if isinstance(top.member, int):
                top.member += 1
            key_next = top.bracket == "{"
        elif char == ":":
            key_next = False
        at += 1
    return stack, None


def _line_column(text: str, position: int) -> str:
    line = text.count("\n", 0, position) + 1
    column = position - text.rfind("\n", 0, position)
    return f"line {line}, column {column}"


def _unclosed(text: str, start: int) -> str:
    """What a finished answer whose document never closes is told. "Incomplete"
    reads as a cut, and a model told it was cut off resends the same document,
    so this says it was not and names what is open: the innermost object or
    array, by its location and where it opened, or the string the answer ends
    inside."""
    stack, string = _open_at_end(text, start)
    lead = (
        f"the answer is complete but its JSON document, starting at character {start}, "
    )
    if string is not None:
        return lead + (
            "leaves a string open, so this is not truncation: the string opened "
            f"at {_line_column(text, string)} never closes. Fix the quotes and "
            "resend the whole answer"
        )
    innermost = stack[-1]
    kind = "object" if innermost.bracket == "{" else "array"
    name = (
        f"the {kind} at {_render(innermost.location)}"
        if innermost.location
        else f"the top-level {kind}"
    )
    opened = f"{name}, opened at {_line_column(text, innermost.position)}"
    if len(stack) == 1:
        what = (
            f"leaves an {kind} open, so this is not truncation: {opened}, never closes"
        )
    else:
        what = (
            f"leaves {len(stack)} objects or arrays open, so this is not "
            f"truncation: the innermost is {opened}"
        )
    return lead + what + ". Fix the brackets and resend the whole answer"


def _unmatched_closer(text: str, end: int) -> int | None:
    """Look for the end of a missing outer container, stopping at prose.

    A reply that lost its first characters can still contain a perfectly
    valid child, as in ``labels": [1, 2]}``. Other scalar members can follow
    the child. Decode them so a bracket inside a string never counts.
    Another object or array is handled by the second-document check.
    """
    while token := _NONSPACE.search(text, end):
        if token[0] in "}]":
            return token.start()
        if token[0] not in ",:":
            break
        item = _NONSPACE.search(text, token.end())
        if item is None or item[0] in "[{":
            break
        if item[0] in "}]":
            return item.start()
        try:
            _, end = _DECODER.raw_decode(text, item.start())
        except ValueError:
            break
    return None


def _without_wrapper(text: str) -> str:
    """A closing fence or tag may follow the final brackets, but no prose."""
    body = text.rstrip()
    if tag := _CLOSING_TAG.search(body):
        body = body[: tag.start()].rstrip()
    return body.removesuffix("```").rstrip()


def _finish_document(
    text: str, start: int, error: int, skipped_prose: bool
) -> JsonDocument | None:
    """Infer only the suffix the open containers require. The decoder must
    have reached that suffix, and must accept the result from the start."""
    body = _without_wrapper(text[start:])
    core = body.rstrip(" \t\r\n]},")
    if error < start + len(core) or _CLIPPED_MEMBER.search(text, 0, start):
        return None
    tail = "".join(body[len(core) :].split())
    if tail.startswith(",") or tail.endswith(",") or ",," in tail:
        return None
    stack, string = _open_at_end(core, 0)
    if string is not None or not stack:
        return None
    expected = "".join("}" if item.bracket == "{" else "]" for item in reversed(stack))
    # An empty container must already be closed. Never invent a value at
    # an opening bracket. The written closers must occur in stack order,
    # even when a missing bracket belongs before the last one.
    if core.endswith(("{", "[")) and not tail.startswith(expected[0]):
        return None
    remaining = iter(expected)
    if any(c not in remaining for c in tail if c != ","):
        return None
    try:
        value = _DECODER.decode(core + expected)
    except json.JSONDecodeError:
        return None
    return JsonDocument(_settle(value), skipped_prose, settled_closers=True)


def _embedded_document(text: str, cut_off: bool) -> JsonDocument:
    first = _OPENERS.search(text)
    if first is None:
        raise ValueError("no JSON document found in the answer")
    start = first.start()
    while True:
        try:
            value, end = _DECODER.raw_decode(text, start)
            break
        except json.JSONDecodeError as exc:
            if not cut_off and (
                finished := _finish_document(
                    text, start, exc.pos, start != first.start()
                )
            ):
                return finished
            if _incomplete(exc, text):
                if not cut_off:
                    raise ValueError(_unclosed(text, start)) from None
                raise ValueError(
                    f"the JSON document starting at character {start} is incomplete: "
                    "the answer ends before it closes"
                ) from None
            # Only skip a marker rejected at its first token. Searching
            # blindly from exc.pos could return a valid child of broken JSON.
            token = _NONSPACE.search(text, start + 1)
            if (
                token
                and exc.pos == token.start()
                and (marker := _MARKER.match(text, start))
            ):
                following = _OPENERS.search(text, marker.end())
                if following:
                    start = following.start()
                    continue
            raise ValueError(
                f"no JSON document found in the answer: the text at character {start} "
                f"is not valid JSON ({exc.msg} at character {exc.pos})"
            ) from None
    # A repeated root closer can be surplus. A different kind of closer
    # or a preceding member name points to a lost opening instead.
    tail = _without_wrapper(text[end:])
    if (
        not cut_off
        and tail
        and not tail.strip(" \t\r\n," + text[end - 1])
        and not _CLIPPED_MEMBER.search(text, 0, start)
    ):
        return JsonDocument(
            _settle(value), start != first.start(), settled_closers=True
        )
    closer = _unmatched_closer(text, end)
    if closer is not None:
        raise ValueError(
            f"unmatched {text[closer]!r} at {_line_column(text, closer)} after the "
            "JSON value. The start of the document may be missing. Check the "
            "opening brackets and resend the whole answer"
        )
    _check_after(text, start, end)
    return JsonDocument(_settle(value), skipped_prose=start != first.start())


def _two_documents(first: int, second: int) -> ValueError:
    return ValueError(
        f"the answer has two JSON documents, at characters {first} and "
        f"{second}; send exactly one"
    )


def _check_after(text: str, start: int, end: int) -> None:
    # Everything after the document must be prose. A bracket there that
    # decodes is a second document, and one the answer ends inside is a
    # document that was never finished; either way, taking the first would
    # be a guess.
    for opener in _OPENERS.finditer(text, end):
        try:
            _DECODER.raw_decode(text, opener.start())
        except json.JSONDecodeError as exc:
            if _incomplete(exc, text) or exc.pos >= len(_without_wrapper(text)):
                raise ValueError(
                    "the answer has text after the JSON document that starts an "
                    f"incomplete JSON document at character {opener.start()}"
                ) from None
            continue
        raise _two_documents(start, opener.start())
