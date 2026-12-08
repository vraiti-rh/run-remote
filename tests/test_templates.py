"""Profiles, includes and templates (spec §4.2, §4.3, §4.5)."""
import tempfile
import unittest
from pathlib import Path

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "run_remote"))

import models  # pylint: disable=wrong-import-position
import recipes  # pylint: disable=wrong-import-position
import templates  # pylint: disable=wrong-import-position

PROFILES = {
    "base": """
parameters:
  threads: {type: integer, minimum: 1, default: 8}
  theories: {type: array, items: {type: string}}
  tag: {type: string, default: x}
venv: {python: '3', packages: [one]}
instanceFilters:
- instanceTypes: [m7i.large]
command: [base-cmd]
ports: [!param threads]
env:
  MSG: "run ~{tag} with ~{threads} threads, literal ~~{keep}, brace ~{a,b} ~{2}"
sync:
  data: [rsync]
""",
    "child": """
include:
- recipe: base
  with: {theories: [A, B]}
parameters:
  extra: {type: boolean, default: true}
venv: {packages: [two]}
command: [child, "~{extra}"]
instanceFilters:
- instanceTypes: [m6i.large]
""",
    "plain": """
instanceFilters: [{instanceTypes: [m7i.large]}]
venv: {python: '3'}
command: [echo, "~{notause} {{.Names}}"]
""",
    "plain-tag": """
instanceFilters: [{instanceTypes: [m7i.large]}]
venv: {python: '3'}
command: !param nothing
""",
    "other-threads": """
parameters:
  threads: {type: integer, default: 2}
""",
    "clash": """
include: [base, other-threads]
command: [x]
""",
    "clash-redeclared": """
include: [base, other-threads]
parameters:
  threads: {type: integer, default: 3}
  theories: {type: array, default: []}
command: [x]
""",
    "undeclared-use": """
parameters:
  a: {type: string, default: v}
instanceFilters: [{instanceTypes: [m7i.large]}]
venv: {python: '3'}
command: [echo, "~{b}"]
""",
    "list-in-string": """
parameters:
  items: {type: array, default: [1]}
instanceFilters: [{instanceTypes: [m7i.large]}]
venv: {python: '3'}
command: [echo, "x ~{items}"]
""",
    "bad-default": """
parameters:
  n: {type: integer, default: nope}
command: [x]
""",
    "bad-keyword": """
parameters:
  n: {type: integer, format: int32}
command: [x]
""",
    "with-unknown": """
include:
- recipe: base
  with: {nope: 1}
command: [x]
""",
    "with-bad-value": """
include:
- recipe: base
  with: {threads: 0}
command: [x]
""",
    "loop-a": "include: loop-b\n",
    "loop-b": "include: loop-a\n",
    "no-filters": """
venv: {python: '3'}
command: [x]
""",
    "with-host": """
host: somewhere
venv: {python: '3'}
command: [x]
""",
}


class Templates(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        for name, text in PROFILES.items():
            Path(cls.tmp.name, f"{name}.yaml").write_text(text, encoding="utf-8")
        cls.saved = recipes.PROFILE_DIR
        recipes.PROFILE_DIR = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        recipes.PROFILE_DIR = cls.saved
        cls.tmp.cleanup()

    def assertFails(self, text, function):
        with self.assertRaises((ValueError, RuntimeError)) as caught:
            function()
        self.assertIn(text, str(caught.exception))

    # --- §4.5 --------------------------------------------------------------

    def test_defaults_and_with(self):
        profile = recipes.load_profile("child")
        self.assertEqual(profile["ports"], [8])                      # !param supplies a whole, typed value
        self.assertEqual(profile["command"], ["child", "true"])      # a boolean as its YAML text
        self.assertEqual(
            profile["env"]["MSG"], "run x with 8 threads, literal ~{keep}, brace ~{a,b} ~{2}"
        )
        self.assertNotIn("parameters", profile)
        self.assertNotIn("include", profile)

    def test_args_override_defaults(self):
        profile = recipes.load_profile("child", {"threads": 2, "tag": "T", "extra": False})
        self.assertEqual(profile["ports"], [2])
        self.assertEqual(profile["command"], ["child", "false"])
        self.assertTrue(profile["env"]["MSG"].startswith("run T with 2 threads"))

    def test_a_fixed_parameter_is_removed(self):
        self.assertFails("'theories' is not a parameter", lambda: recipes.load_profile("child", {"theories": ["Z"]}))
        self.assertNotIn("theories", recipes.load_template("child")["parameters"])

    def test_argument_errors(self):
        self.assertFails("is not of type integer", lambda: recipes.load_profile("child", {"threads": "x"}))
        self.assertFails("below the minimum", lambda: recipes.load_profile("child", {"threads": 0}))
        self.assertFails("'nope' is not a parameter", lambda: recipes.load_profile("child", {"nope": 1}))
        self.assertFails("has no default", lambda: recipes.load_profile("base"))

    def test_a_profile_that_is_not_a_template(self):
        self.assertEqual(recipes.load_profile("plain")["command"], ["echo", "~{notause} {{.Names}}"])
        self.assertFails("declares no parameters", lambda: recipes.load_profile("plain", {"a": 1}))
        self.assertFails("not declared", lambda: recipes.load_profile("plain-tag"))

    def test_use_of_an_undeclared_name(self):
        self.assertFails("`~{b}` uses a parameter that is not declared", lambda: recipes.load_profile("undeclared-use"))

    def test_a_sequence_inside_a_string(self):
        self.assertFails("cannot be inserted", lambda: recipes.load_profile("list-in-string"))

    def test_declarations(self):
        self.assertFails("its default", lambda: recipes.load_profile("bad-default"))
        self.assertFails("unsupported schema keyword", lambda: recipes.load_profile("bad-keyword"))

    def test_two_includes_declaring_one_parameter(self):
        self.assertFails("two includes declare the parameter 'threads' differently", lambda: recipes.load_profile("clash"))
        self.assertEqual(recipes.load_template("clash-redeclared")["parameters"]["threads"]["default"], 3)

    def test_with_is_checked_like_arguments(self):
        self.assertFails("is not a parameter of 'base'", lambda: recipes.load_profile("with-unknown"))
        self.assertFails("below the minimum", lambda: recipes.load_profile("with-bad-value"))

    def test_args_value(self):
        self.assertEqual(recipes.parse_args_value("{threads: 4, theories: [A]}"), {"threads": 4, "theories": ["A"]})
        self.assertFails("YAML map", lambda: recipes.parse_args_value("[1]"))

    def test_get_keeps_parameters_and_uses(self):
        text = templates.dump(recipes.load_template("child"))
        self.assertIn("!param", text)
        self.assertIn("~{tag}", text)
        self.assertIn("~~{keep}", text)

    # --- §4.3 --------------------------------------------------------------

    def test_lists_concatenate_included_first(self):
        self.assertEqual(recipes.load_profile("child")["venv"]["packages"], ["one", "two"])

    def test_command_and_filters_are_replaced(self):
        profile = recipes.load_profile("child")
        self.assertEqual(profile["command"], ["child", "true"])
        self.assertEqual(profile["instanceFilters"], [{"instanceTypes": ["m6i.large"]}])

    def test_circular_include(self):
        self.assertFails("circular include", lambda: recipes.load_profile("loop-a"))

    # --- §4.2 --------------------------------------------------------------

    def test_validation(self):
        validated = models.Profile.model_validate(recipes.load_profile("child"))
        self.assertEqual(validated.ports, [8])
        self.assertFails("instanceFilters", lambda: models.Profile.model_validate(recipes.load_profile("no-filters")))
        # `host` is not a key any more: it does not stand in for instanceFilters.
        self.assertFails("instanceFilters", lambda: models.Profile.model_validate(recipes.load_profile("with-host")))


if __name__ == "__main__":
    unittest.main()
