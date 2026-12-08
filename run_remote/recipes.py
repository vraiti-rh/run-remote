#!/usr/bin/env python3
# PYTHON_ARGCOMPLETE_OK
"""Manages run-remote profiles: YAML files under recipes/recipes/,
selectable via `run-remote <profile>`. Profiles are hand-edited YAML --
`mod` is the only way to create or change one, and just opens $EDITOR on
the file (creating an empty stub first if it doesn't exist yet)."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import argcomplete
import yaml

import templates

# __file__-relative (not Path.home()-anchored) -- recipes.py lives at
# run_remote/recipes.py, and the actual recipe/secret
# files live two levels up, under the sibling run-remote/recipes/ directory.
_RECIPES_ROOT = Path(__file__).resolve().parent.parent / "recipes"
PROFILE_DIR = _RECIPES_ROOT / "recipes"
SECRETS_DIR = _RECIPES_ROOT / "secrets"


def list_profile_names() -> list[str]:
    if not PROFILE_DIR.is_dir():
        return []
    # A profile name may contain "/" (mod/mv make the subdirectories as
    # needed), so this has to recurse and keep the subdirectory prefix, not
    # just the bare filename stem.
    return sorted(
        str(p.relative_to(PROFILE_DIR).with_suffix(""))
        for p in PROFILE_DIR.rglob("*.yaml")
    )


def profile_name_completer(prefix: str, **_kwargs: Any) -> list[str]:
    return [name for name in list_profile_names() if name.startswith(prefix)]


def _set_completer(action: argparse.Action, completer: Callable[..., list[str]]) -> None:
    # argcomplete's documented usage pattern is exactly this attribute
    # assignment -- it monkey-patches argparse.Action at runtime, so
    # argparse's own stubs have no way to know about it statically.
    action.completer = completer  # type: ignore[attr-defined]


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="recipes")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    mod = subparsers.add_parser("mod", help="Create or edit a profile in $EDITOR")
    _set_completer(mod.add_argument("profile_name"), profile_name_completer)

    subparsers.add_parser("ls", help="List profile names")

    show = subparsers.add_parser("get", help="Print a profile's resolved YAML")
    _set_completer(show.add_argument("profile_name"), profile_name_completer)

    delete = subparsers.add_parser("rm", help="Delete a profile")
    _set_completer(delete.add_argument("profile_name"), profile_name_completer)

    move = subparsers.add_parser(
        "mv",
        help="Rename/move a profile (and its secrets, if any); either name may contain "
             "'/' to nest it in a subdirectory",
    )
    _set_completer(move.add_argument("old_name"), profile_name_completer)
    move.add_argument("new_name")

    argcomplete.autocomplete(parser)
    return parser.parse_args(argv)


def profile_path(name: str) -> Path:
    return PROFILE_DIR / f"{name}.yaml"


def secrets_path(name: str) -> Path:
    return SECRETS_DIR / f"{name}.txt"


def _load_profile_yaml(name: str) -> dict[str, Any]:
    path = profile_path(name)
    if not path.is_file():
        print(f"ERROR: profile '{name}' not found at {path}", file=sys.stderr)
        sys.exit(1)
    loaded = templates.load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(loaded, dict):
        raise templates.TemplateError(f"profile '{name}' is not a map")
    return loaded


# Keys whose list an including profile replaces instead of extending.
REPLACED_LISTS = ("command", "commands", "instanceFilters")


def _merge_leaf(existing: Any, incoming: Any) -> Any:
    """existing (the more-specific recipe's own value) always wins; incoming
    (an included recipe's value) only fills in what's missing. Maps merge
    key-by-key, recursively; lists get incoming's items prepended (so an
    include's list entries -- e.g. venv packages, install order matters --
    come before the recipe's own); anything else, or a type mismatch,
    keeps existing as-is."""
    if isinstance(existing, dict) and isinstance(incoming, dict):
        merged = dict(existing)
        for key, value in incoming.items():
            merged[key] = _merge_leaf(merged[key], value) if key in merged else value
        return merged
    if isinstance(existing, list) and isinstance(incoming, list):
        return incoming + existing
    return existing


def _include_entries(raw: Any, name: str) -> list[tuple[str, dict[str, Any]]]:
    """`include` as (profile name, `with` map) pairs. It is one entry or a
    list of entries; an entry is a name, or a map {recipe, with}."""
    if raw is None:
        return []
    entries = raw if isinstance(raw, list) else [raw]
    pairs: list[tuple[str, dict[str, Any]]] = []
    for entry in entries:
        if isinstance(entry, str):
            pairs.append((entry, {}))
        elif isinstance(entry, dict) and isinstance(entry.get("recipe"), str) and set(entry) <= {"recipe", "with"}:
            fixed = entry.get("with") or {}
            if not isinstance(fixed, dict):
                raise templates.TemplateError(f"profile '{name}': `with` of include '{entry['recipe']}' is not a map")
            pairs.append((entry["recipe"], fixed))
        else:
            raise templates.TemplateError(
                f"profile '{name}': an include entry is a profile name or a map with `recipe` and `with`, got {entry!r}"
            )
    return pairs


def _own_parameters(raw: Any, name: str) -> dict[str, dict[str, Any]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise templates.TemplateError(f"profile '{name}': `parameters` is a map from parameter name to schema")
    for param, schema in raw.items():
        where = f"profile '{name}': parameter '{param}'"
        if not isinstance(param, str) or not templates.NAME_RE.fullmatch(param):
            raise templates.TemplateError(f"{where}: a parameter's name starts with a letter and has only letters, digits and underscores")
        templates.check_schema(schema, where)
        if "default" in schema:
            templates.check_value(schema["default"], schema, f"{where}: its default")
    return dict(raw)


def _resolve(name: str, seen: frozenset[str]) -> tuple[dict[str, Any], dict[str, dict[str, Any]], bool]:
    """(profile without `include` and `parameters`, its parameters, whether
    it is a template): includes resolved recursively, with the values their
    `with` maps fix already applied.

    Includes are processed last-listed first, so that, among several
    providing the same not-otherwise-set key, the last-listed one wins
    (each earlier one finds the key already claimed), while list entries
    still end up in the declared include order."""
    raw = _load_profile_yaml(name)
    own = _own_parameters(raw.get("parameters"), name)
    resolved = {key: value for key, value in raw.items() if key not in ("include", "parameters")}
    inherited: dict[str, dict[str, Any]] = {}
    is_template = bool(own)

    for included_name, fixed in reversed(_include_entries(raw.get("include"), name)):
        if included_name in seen:
            raise RuntimeError(f"circular include: '{included_name}'")
        included, parameters, included_is_template = _resolve(included_name, seen | {included_name})
        is_template = is_template or included_is_template
        for param, value in fixed.items():
            what = f"profile '{name}': `with` of include '{included_name}': '{param}'"
            if param not in parameters:
                raise templates.TemplateError(f"{what} is not a parameter of '{included_name}'")
            templates.check_value(value, parameters[param], what)
        if fixed:
            included = templates.apply_values(included, fixed)
            parameters = {param: schema for param, schema in parameters.items() if param not in fixed}
        for key, value in included.items():
            if key not in resolved:
                resolved[key] = value
            elif key not in REPLACED_LISTS:
                resolved[key] = _merge_leaf(resolved[key], value)
        for param, schema in parameters.items():
            if param in inherited and inherited[param] != schema and param not in own:
                raise templates.TemplateError(
                    f"profile '{name}': two includes declare the parameter '{param}' differently; "
                    "redeclare it in this profile"
                )
            inherited.setdefault(param, schema)
    return resolved, {**inherited, **own}, is_template


def load_template(name: str) -> dict[str, Any]:
    """The profile with its includes resolved and no arguments applied:
    its parameters and their uses are still in it."""
    resolved, parameters, _is_template = _resolve(name, frozenset({name}))
    return {**({"parameters": parameters} if parameters else {}), **resolved}


def load_profile(name: str, args: "dict[str, Any] | None" = None) -> dict[str, Any]:
    """The profile with its includes resolved and its arguments applied
    (spec §4.5): the values of `args`, then the defaults."""
    resolved, parameters, is_template = _resolve(name, frozenset({name}))
    args = args or {}
    if args and not is_template:
        raise templates.TemplateError(f"profile '{name}' declares no parameters, but --args was given")
    values: dict[str, Any] = {}
    for param, value in args.items():
        if param not in parameters:
            raise templates.TemplateError(f"--args: '{param}' is not a parameter of profile '{name}'")
        templates.check_value(value, parameters[param], f"--args: '{param}'")
        values[param] = value
    for param, schema in parameters.items():
        if param in values:
            continue
        if "default" not in schema:
            raise templates.TemplateError(f"profile '{name}': parameter '{param}' has no default and --args does not give it")
        values[param] = schema["default"]
    if not is_template:
        templates.reject_params(resolved)
        return resolved
    finished: dict[str, Any] = templates.finish(templates.apply_values(resolved, values))
    return finished


def parse_args_value(text: str) -> dict[str, Any]:
    """The value of --args: a YAML map from parameter names to values."""
    try:
        value = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise templates.TemplateError(f"--args is not YAML: {e}") from e
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise templates.TemplateError("--args is a YAML map from parameter names to values")
    return value


def cmd_mod(args: argparse.Namespace) -> None:
    path = profile_path(args.profile_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.is_file():
        path.write_text("{}\n", encoding="utf-8")
    editor = os.environ.get("EDITOR", "vim")
    subprocess.call([editor, str(path)])


def cmd_ls(_args: argparse.Namespace) -> None:
    for name in list_profile_names():
        print(name)


def cmd_get(args: argparse.Namespace) -> None:
    try:
        profile = load_template(args.profile_name)
    except (templates.TemplateError, RuntimeError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    print(templates.dump(profile), end="")


def cmd_rm(args: argparse.Namespace) -> None:
    path = profile_path(args.profile_name)
    if not path.is_file():
        print(f"ERROR: profile '{args.profile_name}' not found at {path}", file=sys.stderr)
        sys.exit(1)
    path.unlink()
    print(f"Deleted profile '{args.profile_name}' at {path}")


def cmd_mv(args: argparse.Namespace) -> None:
    old_path = profile_path(args.old_name)
    if not old_path.is_file():
        print(f"ERROR: profile '{args.old_name}' not found at {old_path}", file=sys.stderr)
        sys.exit(1)
    new_path = profile_path(args.new_name)
    if new_path.is_file():
        print(f"ERROR: profile '{args.new_name}' already exists at {new_path}", file=sys.stderr)
        sys.exit(1)

    new_path.parent.mkdir(parents=True, exist_ok=True)
    old_path.rename(new_path)
    print(f"Renamed profile '{args.old_name}' to '{args.new_name}' at {new_path}")

    old_secrets = secrets_path(args.old_name)
    if old_secrets.is_file():
        new_secrets = secrets_path(args.new_name)
        new_secrets.parent.mkdir(parents=True, exist_ok=True)
        old_secrets.rename(new_secrets)
        print(f"Moved secrets to {new_secrets}")


def main() -> None:
    args = parse_args(sys.argv[1:])
    handlers: dict[str, Callable[[argparse.Namespace], None]] = {
        "mod": cmd_mod,
        "ls": cmd_ls,
        "get": cmd_get,
        "rm": cmd_rm,
        "mv": cmd_mv,
    }
    handlers[args.subcommand](args)


if __name__ == "__main__":
    main()
