"""AMI definitions (spec §8.4) and the build of an image (§8.6.4): loading a
definition from a bare name or a path, its build-id, and the reboot
convention of build.sh, against a mocked ssh."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "run_remote"))

from aws import build, definition  # pylint: disable=wrong-import-position

CONFIG = """from:
  owner: "125523088429"
  name: Fedora-Cloud-Base-AmazonEC2.x86_64-45-1.4
  user: fedora
rootVolumeSize: 30
maxReboots: 2
"""


def make_definition(root: Path, *, config=CONFIG, build_id="echo id-123", files=("build.sh", "build-id.sh")):
    path = root / "isabelle"
    path.mkdir()
    if "build.sh" in files:
        (path / "build.sh").write_text("true\n", encoding="utf-8")
    if "build-id.sh" in files:
        (path / "build-id.sh").write_text(build_id + "\n", encoding="utf-8")
    (path / "config.yaml").write_text(config, encoding="utf-8")
    return path


class Loading(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.root = Path(self.tmp.name)
        self.cwd = os.getcwd()
        os.chdir(self.root)

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def test_a_path_is_relative_to_the_current_directory(self):
        make_definition(self.root)
        d = definition.load("./isabelle")
        self.assertEqual(d.path, (self.root / "isabelle").resolve())
        self.assertEqual((d.owner, d.user, d.root_volume_size, d.max_reboots), ("125523088429", "fedora", 30, 2))
        self.assertEqual(d.build_id, "id-123")
        self.assertIsNone(d.shipped_name)

    def test_a_bare_name_is_a_shipped_definition(self):
        d = definition.load("rhel-10-cuda")
        self.assertEqual(d.path, definition.SHIPPED_DIR / "rhel-10-cuda")
        self.assertEqual(d.shipped_name, "rhel-10-cuda")
        self.assertEqual((d.user, d.root_volume_size, d.max_reboots), ("ec2-user", 200, 1))
        self.assertEqual(len(d.build_id), 64)

    def test_max_reboots_defaults_to_zero(self):
        make_definition(self.root, config=CONFIG.replace("maxReboots: 2\n", ""))
        self.assertEqual(definition.load("./isabelle").max_reboots, 0)

    def test_a_missing_file_is_an_error(self):
        make_definition(self.root, files=("build-id.sh",))
        with self.assertRaisesRegex(RuntimeError, "has no build.sh"):
            definition.load("./isabelle")

    def test_an_unknown_name_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "no AMI definition"):
            definition.load("no-such-image")

    def test_build_id_must_be_one_line(self):
        make_definition(self.root, build_id="echo a; echo b")
        with self.assertRaisesRegex(RuntimeError, "one line"):
            definition.load("./isabelle")

    def test_a_failing_build_id_is_an_error(self):
        make_definition(self.root, build_id="exit 3")
        with self.assertRaisesRegex(RuntimeError, "exit 3"):
            definition.load("./isabelle")

    def test_build_id_runs_in_the_definitions_directory(self):
        make_definition(self.root, build_id="sha256sum config.yaml | cut -d' ' -f1")
        os.chdir("/")
        d = definition.load(str(self.root / "isabelle"))
        self.assertEqual(len(d.build_id), 64)

    def test_an_unknown_config_key_is_an_error(self):
        make_definition(self.root, config=CONFIG + "colour: blue\n")
        with self.assertRaisesRegex(RuntimeError, "unknown key"):
            definition.load("./isabelle")


class RebootConvention(unittest.TestCase):
    """build.sh exits 0 when done, 100 to ask for a reboot, anything else
    to fail; /tmp/run-remote-next-args gives the next run's arguments."""

    def run_build(self, exits, next_args, max_reboots=2):
        calls = []
        exits = list(exits)
        next_args = list(next_args)

        class Result:  # pylint: disable=too-few-public-methods
            def __init__(self, code):
                self.returncode = code

        def ssh_run(_alias, command, **_kwargs):
            if "build.sh" in command:
                calls.append(command.split("build.sh", 1)[1].strip() or "()")
                return Result(exits.pop(0))
            if command.startswith("rm -f"):
                calls.append("clear")
            return Result(0)

        d = definition.Definition(
            ami="./x", path=Path("/x"), owner="1", name="n", user="u", root_volume_size=30,
            max_reboots=max_reboots, build_id="id",
        )
        with mock.patch.object(build.sshw, "run", ssh_run), \
                mock.patch.object(build.sshw, "read_remote_file", lambda *a, **k: next_args.pop(0)), \
                mock.patch.object(build, "_copy_definition", lambda *a, **k: None), \
                mock.patch.object(build, "_reboot", lambda alias: calls.append("reboot")), \
                mock.patch("builtins.print", lambda *a, **k: None):
            try:
                build.run_build("automanaged-0", d)
                outcome = "ok"
            except RuntimeError as error:
                outcome = str(error)
        return outcome, calls

    def test_one_reboot_with_arguments(self):
        outcome, calls = self.run_build([100, 0], ["2 'two words'"])
        self.assertEqual(outcome, "ok")
        self.assertEqual(calls, ["clear", "()", "reboot", "clear", "2 'two words'"])

    def test_no_file_means_no_arguments(self):
        outcome, calls = self.run_build([100, 0], [""])
        self.assertEqual(outcome, "ok")
        self.assertEqual(calls[-1], "()")

    def test_a_reboot_beyond_the_bound_fails(self):
        outcome, calls = self.run_build([100, 100, 100], ["", ""], max_reboots=2)
        self.assertIn("beyond maxReboots (2)", outcome)
        self.assertEqual(calls.count("reboot"), 2)

    def test_the_default_bound_allows_no_reboot(self):
        outcome, calls = self.run_build([100], [], max_reboots=0)
        self.assertIn("beyond maxReboots (0)", outcome)
        self.assertNotIn("reboot", calls)

    def test_any_other_code_fails(self):
        outcome, _calls = self.run_build([1], [])
        self.assertIn("exit 1", outcome)


class CopyingFollowsLinks(unittest.TestCase):
    def test_a_linked_file_is_copied_as_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "shared.py").write_text("print(1)\n", encoding="utf-8")
            (root / "def").mkdir()
            (root / "def" / "shared.py").symlink_to(root / "shared.py")
            out = root / "out"
            out.mkdir()
            import subprocess  # pylint: disable=import-outside-toplevel
            with subprocess.Popen(["tar", "-chf", "-", "-C", str(root / "def"), "."], stdout=subprocess.PIPE) as tar:
                subprocess.run(["tar", "-xf", "-", "-C", str(out)], stdin=tar.stdout, check=True)
            self.assertFalse((out / "shared.py").is_symlink())
            self.assertEqual((out / "shared.py").read_text(encoding="utf-8"), "print(1)\n")


if __name__ == "__main__":
    unittest.main()
