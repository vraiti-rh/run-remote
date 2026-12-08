"""Templates: profiles that declare parameters (spec §4.5).

A parameter is declared with a schema in the vocabulary of JSON Schema and
used in two ways: the YAML tag `!param name` in place of a whole value, and
`~{name}` inside a string. This module holds the tag, the check of a value
against a schema, and the substitution; recipes.py decides which values go
to which profile.
"""
from __future__ import annotations

import json
import re
from typing import Any

import yaml


class TemplateError(ValueError):
    pass


class Param:
    """A `!param name` use that has not been given its value yet."""

    def __init__(self, name: str):
        self.name = name

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Param) and other.name == self.name

    def __hash__(self) -> int:
        return hash(("param", self.name))

    def __repr__(self) -> str:
        return f"!param {self.name}"


NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
# `~~{` is a literal `~{`. Listed first, so that `~~{name}` is never a use.
USE_RE = re.compile(r"~~\{|~\{([A-Za-z][A-Za-z0-9_]*)\}")


class Loader(yaml.SafeLoader):
    pass


def _construct_param(loader: yaml.SafeLoader, node: yaml.Node) -> Param:
    name = loader.construct_scalar(node)  # type: ignore[arg-type]
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise TemplateError(f"!param needs a parameter name, got {name!r}")
    return Param(name)


Loader.add_constructor("!param", _construct_param)


class Dumper(yaml.SafeDumper):
    pass


Dumper.add_representer(Param, lambda dumper, param: dumper.represent_scalar("!param", param.name))


def load(text: str) -> Any:
    return yaml.load(text, Loader=Loader)  # a SafeLoader with one more tag


def dump(value: Any) -> str:
    return yaml.dump(value, Dumper=Dumper, sort_keys=False, default_flow_style=False, allow_unicode=True)


# --- schemas ------------------------------------------------------------------

_TYPES = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
    "null": lambda v: v is None,
}
# The keywords of JSON Schema that are checked. A schema that uses another
# keyword is refused, so that nothing is silently left unchecked.
_SUBSCHEMA_KEYS = ("items", "additionalProperties", "not")
_SUBSCHEMA_LISTS = ("anyOf", "oneOf", "allOf")
_KEYWORDS = {
    "type", "enum", "const", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "pattern", "items", "minItems", "maxItems", "uniqueItems", "properties",
    "required", "additionalProperties", "anyOf", "oneOf", "allOf", "not", "default", "title", "description",
}


def check_schema(schema: Any, where: str) -> None:
    """A parameter's declaration is a schema this module can check."""
    if not isinstance(schema, dict):
        raise TemplateError(f"{where}: a parameter's declaration is a schema (a map), got {schema!r}")
    unknown = sorted(set(schema) - _KEYWORDS)
    if unknown:
        raise TemplateError(f"{where}: unsupported schema keyword(s): {', '.join(map(str, unknown))}")
    types = schema.get("type")
    for name in [types] if isinstance(types, str) else types or []:
        if name not in _TYPES:
            raise TemplateError(f"{where}: unknown type {name!r}")
    for key in _SUBSCHEMA_KEYS:
        if isinstance(schema.get(key), dict):
            check_schema(schema[key], f"{where}.{key}")
    for key in _SUBSCHEMA_LISTS:
        for index, sub in enumerate(schema.get(key, [])):
            check_schema(sub, f"{where}.{key}[{index}]")
    for name, sub in (schema.get("properties") or {}).items():
        check_schema(sub, f"{where}.properties.{name}")


def _fails(value: Any, schema: dict[str, Any]) -> "str | None":
    """Why value does not satisfy schema, or None when it does."""
    # pylint: disable=too-many-return-statements,too-many-branches
    types = schema.get("type")
    if types is not None:
        names = [types] if isinstance(types, str) else list(types)
        if not any(_TYPES[name](value) for name in names):
            return f"is not of type {' or '.join(names)}"
    if "enum" in schema and value not in schema["enum"]:
        return f"is not one of {schema['enum']!r}"
    if "const" in schema and value != schema["const"]:
        return f"is not {schema['const']!r}"
    if _TYPES["number"](value):
        if "minimum" in schema and value < schema["minimum"]:
            return f"is below the minimum {schema['minimum']}"
        if "maximum" in schema and value > schema["maximum"]:
            return f"is above the maximum {schema['maximum']}"
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            return f"is not above {schema['exclusiveMinimum']}"
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            return f"is not below {schema['exclusiveMaximum']}"
        if "multipleOf" in schema and value % schema["multipleOf"] != 0:
            return f"is not a multiple of {schema['multipleOf']}"
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            return f"is shorter than {schema['minLength']}"
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return f"is longer than {schema['maxLength']}"
        if "pattern" in schema and not re.search(schema["pattern"], value):
            return f"does not match {schema['pattern']!r}"
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            return f"has fewer than {schema['minItems']} items"
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            return f"has more than {schema['maxItems']} items"
        if schema.get("uniqueItems") and len({json.dumps(v, sort_keys=True) for v in value}) != len(value):
            return "has repeated items"
        if isinstance(schema.get("items"), dict):
            for index, item in enumerate(value):
                why = _fails(item, schema["items"])
                if why:
                    return f"item {index} {why}"
    if isinstance(value, dict):
        for name in schema.get("required", []):
            if name not in value:
                return f"lacks the key {name!r}"
        properties = schema.get("properties") or {}
        for name, item in value.items():
            if name in properties:
                why = _fails(item, properties[name])
                if why:
                    return f"key {name!r} {why}"
            elif schema.get("additionalProperties") is False:
                return f"has the undeclared key {name!r}"
            elif isinstance(schema.get("additionalProperties"), dict):
                why = _fails(item, schema["additionalProperties"])
                if why:
                    return f"key {name!r} {why}"
    if "allOf" in schema:
        for sub in schema["allOf"]:
            why = _fails(value, sub)
            if why:
                return why
    if "anyOf" in schema and all(_fails(value, sub) for sub in schema["anyOf"]):
        return "satisfies none of anyOf"
    if "oneOf" in schema and sum(1 for sub in schema["oneOf"] if not _fails(value, sub)) != 1:
        return "does not satisfy exactly one of oneOf"
    if "not" in schema and not _fails(value, schema["not"]):
        return "satisfies what `not` excludes"
    return None


def check_value(value: Any, schema: dict[str, Any], what: str) -> None:
    why = _fails(value, schema)
    if why:
        raise TemplateError(f"{what}: {value!r} {why}")


# --- substitution -------------------------------------------------------------


def _as_text(name: str, value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    raise TemplateError(
        f"~{{{name}}} is used inside a string, where its value {value!r} cannot be inserted; use `!param {name}`"
    )


def apply_values(tree: Any, values: dict[str, Any]) -> Any:
    """tree with the uses of the given parameters replaced by their values.
    Uses of other parameters, and `~~{`, are left as they are."""
    if isinstance(tree, Param):
        return values[tree.name] if tree.name in values else tree
    if isinstance(tree, str):
        def replace(match: "re.Match[str]") -> str:
            name = match.group(1)
            if name is None or name not in values:
                return match.group(0)
            return _as_text(name, values[name])

        return USE_RE.sub(replace, tree)
    if isinstance(tree, list):
        return [apply_values(item, values) for item in tree]
    if isinstance(tree, dict):
        return {key: apply_values(value, values) for key, value in tree.items()}
    return tree


def finish(tree: Any) -> Any:
    """The last step for a template: every remaining use names a parameter
    that is not declared, which is an error, and `~~{` becomes `~{`."""
    if isinstance(tree, Param):
        raise TemplateError(f"`!param {tree.name}` uses a parameter that is not declared")
    if isinstance(tree, str):
        def replace(match: "re.Match[str]") -> str:
            if match.group(1) is not None:
                raise TemplateError(f"`~{{{match.group(1)}}}` uses a parameter that is not declared")
            return "~{"

        return USE_RE.sub(replace, tree)
    if isinstance(tree, list):
        return [finish(item) for item in tree]
    if isinstance(tree, dict):
        return {key: finish(value) for key, value in tree.items()}
    return tree


def reject_params(tree: Any) -> None:
    """A profile that is not a template has no uses: its `~{...}` text is
    left alone, but a `!param` tag in it names nothing."""
    if isinstance(tree, Param):
        raise TemplateError(f"`!param {tree.name}` uses a parameter that is not declared")
    if isinstance(tree, list):
        for item in tree:
            reject_params(item)
    if isinstance(tree, dict):
        for value in tree.values():
            reject_params(value)
