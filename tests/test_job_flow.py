"""A whole job, from start to the removal of its record (spec §5, §6.3,
§7.5 to §7.7), with `--list` and `--attach`.

No host is provisioned. A stand-in for `ssh` runs each "remote" command on
this machine with a home directory of its own, and a stand-in for `uv`
uses the interpreter that runs the tests. Host selection is replaced (see
job_flow_driver.py); everything after it is the real code, rsync and the
worker included.

The job record, the logs and the toolset have fixed paths under /tmp on a
host, so these tests use those paths on this machine. They are skipped if
any of them already exists.
"""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HOST_PATHS = [Path("/tmp/run-remote-job"), Path("/tmp/logs"), Path("/tmp/run-remote-toolset")]
DRIVER = Path(__file__).resolve().parent / "job_flow_driver.py"
JOB = "automanaged-0:testprof"

FAKE_SSH = """#!/usr/bin/env bash
# Stand-in for ssh: runs the remote command on this machine, with a
# separate home directory for the "host".
while [[ $# -gt 0 ]]; do
  case "$1" in
    -F|-o|-l|-i) shift 2 ;;
    -tt|-t|-q) shift ;;
    *) break ;;
  esac
done
shift   # the alias
export HOME="$FAKE_REMOTE_HOME"
exec bash -c "$*"
"""

FAKE_UV = """#!/usr/bin/env bash
# Stand-in for uv: `uv run` and `uv venv`, with the tests' interpreter.
case "$1" in
  run) shift; exec "{python}" "$@" ;;
  venv) exec "{python}" -m venv "$2" ;;
  *) echo "stand-in uv: unsupported: $*" >&2; exit 1 ;;
esac
"""

PROFILE = """
parameters:
  secs: {type: integer, default: 0}
  word: {type: string}
instanceFilters:
- instanceTypes: [m7i.large]
venv:
  python: '3'
command:
- bash
- -c
- "echo start ~{word}; echo data: $(ls data); echo pkg: $(ls pkg); sleep ~{secs}; echo done; exit 3"
sync:
  data: [rsync]
  pkg: [rsync, "site-package-overlay:repo/pkg"]
"""

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def wait_until(condition, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.2)
    return False


@unittest.skipIf(any(path.exists() for path in HOST_PATHS), "a path these tests use under /tmp already exists")
@unittest.skipUnless(all(shutil.which(tool) for tool in ("rsync", "git", "ssh-keygen")), "needs rsync, git and ssh-keygen")
class JobFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="run-remote-test-"))
        (cls.root / "bin").mkdir()
        for name, text in (("ssh", FAKE_SSH), ("uv", FAKE_UV.replace("{python}", sys.executable))):
            script = cls.root / "bin" / name
            script.write_text(text, encoding="utf-8")
            script.chmod(0o755)
        key_dir = cls.root / "local-home" / ".local" / "run-remote"
        key_dir.mkdir(parents=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key_dir / "id_ed25519")], check=True)
        (cls.root / "remote-home").mkdir()
        (cls.root / "profiles").mkdir()
        (cls.root / "profiles" / "testprof.yaml").write_text(PROFILE, encoding="utf-8")

        # The project directory: a plain directory, and a directory inside a
        # Git repository with a committed, an untracked and an ignored file.
        cls.work = cls.root / "work"
        (cls.work / "data").mkdir(parents=True)
        (cls.work / "data" / "file.txt").write_text("d\n", encoding="utf-8")
        repo = cls.work / "repo"
        (repo / "pkg").mkdir(parents=True)
        (repo / "pkg" / "committed.py").write_text("\n", encoding="utf-8")
        (repo / "README").write_text("top\n", encoding="utf-8")
        (repo / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
        git = lambda *args: subprocess.run(  # noqa: E731
            ["git", "-C", str(repo), *args], check=True, capture_output=True, env={**os.environ, **GIT_ENV}
        )
        git("init", "-q", "-b", "main")
        git("add", "-A")
        git("commit", "-q", "-m", "init")
        (repo / "pkg" / "untracked.py").write_text("\n", encoding="utf-8")
        (repo / "pkg" / "build.ignored").write_text("\n", encoding="utf-8")

        cls.env = {
            **os.environ, **GIT_ENV,
            "HOME": str(cls.root / "local-home"),
            "FAKE_REMOTE_HOME": str(cls.root / "remote-home"),
            "TEST_PROFILES": str(cls.root / "profiles"),
            "PATH": f"{cls.root / 'bin'}:{os.environ['PATH']}",
        }

    @classmethod
    def tearDownClass(cls):
        for path in HOST_PATHS:
            shutil.rmtree(path, ignore_errors=True)
        shutil.rmtree(cls.root, ignore_errors=True)

    def tearDown(self):
        shutil.rmtree(HOST_PATHS[0], ignore_errors=True)

    # --- helpers -------------------------------------------------------------

    def run_remote(self, *args):
        """Runs to the end. Returns (exit code, output)."""
        result = subprocess.run(
            [sys.executable, str(DRIVER), *args], cwd=self.work, env=self.env, capture_output=True, text=True,
            timeout=120, check=False,
        )
        return result.returncode, result.stdout + result.stderr

    def start_in_background(self, name, *args):
        """Starts a run in a session of its own, so that it can be
        interrupted like a foreground command. Returns (process, output file)."""
        output = self.root / f"{name}.out"
        handle = output.open("w", encoding="utf-8")
        self.addCleanup(handle.close)
        process = subprocess.Popen(  # pylint: disable=consider-using-with
            [sys.executable, str(DRIVER), *args], cwd=self.work, env=self.env, stdout=handle, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.addCleanup(lambda: process.poll() is None and os.killpg(process.pid, signal.SIGKILL))
        return process, output

    def wait_for_text(self, output, text):
        self.assertTrue(wait_until(lambda: text in output.read_text(encoding="utf-8")), f"never printed {text!r}")

    def interrupt(self, process):
        os.killpg(process.pid, signal.SIGINT)
        return process.wait(timeout=30)

    # --- tests ---------------------------------------------------------------

    def test_a_job_runs_to_the_end(self):
        code, output = self.run_remote("-q", "--args", "{word: hi}", "testprof")
        self.assertEqual(code, 3, output)                      # the job's own exit code
        self.assertIn("start hi", output)                      # the argument reached the command
        self.assertIn("done", output)
        self.assertIn("data: file.txt", output)                # a plain directory, as it is
        # A directory inside a repository: its committed files. The untracked
        # one was auto-committed first; the ignored one is not sent.
        self.assertIn("pkg: committed.py untracked.py", output)
        self.assertFalse(HOST_PATHS[0].exists())               # the record is removed
        self.assertTrue(list((self.work / "run-remote" / "tmp" / "logs").glob("rrr-*.log")))
        branch = subprocess.run(
            ["git", "-C", str(self.work / "repo"), "branch", "--show-current"], capture_output=True, text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(branch, "AUTOCOMMIT/main")

    def test_interrupt_then_list_then_attach(self):
        process, output = self.start_in_background("two", "-q", "--args", "{word: two, secs: 8}", "testprof")
        self.wait_for_text(output, "start two")

        # A job has at most one local side attached.
        code, text = self.run_remote("--attach", JOB)
        self.assertEqual(code, 1)
        self.assertIn("already attached", text)

        self.assertEqual(self.interrupt(process), 130)
        self.assertIn(f"run-remote --attach {JOB}", output.read_text(encoding="utf-8"))

        code, text = self.run_remote("--list")
        self.assertEqual((code, text.strip()), (0, JOB))

        code, text = self.run_remote("--attach", "automanaged-0:other")
        self.assertEqual(code, 1)
        self.assertIn("holds no job of profile 'other'", text)
        code, text = self.run_remote("--attach", "nope")
        self.assertEqual(code, 1)

        code, text = self.run_remote("-q", "--attach", JOB)
        self.assertEqual(code, 3, text)
        self.assertIn("start two", text)                       # the whole log, from the start
        self.assertIn("done", text)

        code, text = self.run_remote("--list")
        self.assertEqual((code, text.strip()), (0, ""))
        self.assertFalse(HOST_PATHS[0].exists())

    def test_attach_to_a_job_that_ended_unattended(self):
        process, output = self.start_in_background("five", "-q", "--args", "{word: five, secs: 2}", "testprof")
        self.wait_for_text(output, "start five")
        self.assertEqual(self.interrupt(process), 130)
        exit_file = HOST_PATHS[0] / "exit_code"
        self.assertTrue(wait_until(exit_file.is_file), "the job never ended")
        self.assertEqual(exit_file.read_text(encoding="utf-8"), "3")

        code, text = self.run_remote("-q", "--attach", JOB)
        self.assertEqual(code, 3, text)
        self.assertIn("start five", text)
        self.assertIn("done", text)
        self.assertFalse(HOST_PATHS[0].exists())

    def test_a_busy_host_is_not_taken(self):
        process, output = self.start_in_background("three", "-q", "--args", "{word: three, secs: 5}", "testprof")
        self.wait_for_text(output, "start three")
        code, text = self.run_remote("-q", "--args", "{word: four}", "testprof")
        self.assertEqual(code, 1)
        self.assertIn("is busy", text)
        self.assertEqual(process.wait(timeout=60), 3)          # the first job is undisturbed

    def test_a_run_that_fails_before_the_job_starts_leaves_no_record(self):
        # `data` is missing from the project directory of this run.
        result = subprocess.run(
            [sys.executable, str(DRIVER), "-q", "--args", "{word: x}", "testprof"], cwd=self.root, env=self.env,
            capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse(HOST_PATHS[0].exists())


if __name__ == "__main__":
    unittest.main()
