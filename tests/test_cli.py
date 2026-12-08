"""The command line (spec §3.1)."""
import unittest

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "run_remote"))

import main  # pylint: disable=wrong-import-position


def parse(argv):
    try:
        parsed = main.parse_args(argv)
    except main.Usage:
        return "usage"
    return {key: value for key, value in parsed.items() if value not in (False, None, [])}


class CommandLine(unittest.TestCase):
    def test_start(self):
        self.assertEqual(parse(["p"]), {"profiles": ["p"]})

    def test_quiet_at_any_position(self):
        self.assertEqual(parse(["-q", "p"]), {"quiet": True, "profiles": ["p"]})
        self.assertEqual(parse(["p", "-q"]), {"quiet": True, "profiles": ["p"]})

    def test_args(self):
        self.assertEqual(parse(["--args", "{a: 1}", "p"]), {"args": "{a: 1}", "profiles": ["p"]})
        self.assertEqual(parse(["p", "--args", "{a: 1}", "-q"]), {"quiet": True, "args": "{a: 1}", "profiles": ["p"]})
        self.assertEqual(parse(["--args"]), "usage")

    def test_list(self):
        self.assertEqual(parse(["--list"]), {"list": True})
        self.assertEqual(parse(["--list", "p"]), "usage")

    def test_attach_takes_exactly_one_id(self):
        self.assertEqual(parse(["--attach", "automanaged-0:p"]), {"attach": ["automanaged-0:p"]})
        self.assertEqual(parse(["--attach"]), "usage")
        self.assertEqual(parse(["--attach", "a", "b"]), "usage")

    def test_exactly_one_profile(self):
        self.assertEqual(parse([]), "usage")
        self.assertEqual(parse(["p", "q"]), "usage")

    def test_no_argument_is_passed_on(self):
        # `--` is not an option any more: it and what follows are extra names.
        self.assertEqual(parse(["p", "--", "x"]), "usage")


if __name__ == "__main__":
    unittest.main()
