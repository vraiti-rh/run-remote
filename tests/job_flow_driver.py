"""Runs `run-remote` for tests/test_job_flow.py with the host selection
replaced: the one "host" is this machine, reached through the stand-in ssh
that the test puts on PATH. Everything after host selection is the real code."""
import os
import signal
import sys
from pathlib import Path

# A process started in the background has SIGINT ignored; the tests
# interrupt this one the way Ctrl-C would.
signal.signal(signal.SIGINT, signal.default_int_handler)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "run_remote"))

import localstate  # pylint: disable=wrong-import-position
import main  # pylint: disable=wrong-import-position
import recipes  # pylint: disable=wrong-import-position
import remote_setup  # pylint: disable=wrong-import-position
from aws import poller  # pylint: disable=wrong-import-position

ALIAS = "automanaged-0"

recipes.PROFILE_DIR = Path(os.environ["TEST_PROFILES"])
recipes.SECRETS_DIR = Path(os.environ["TEST_PROFILES"]) / "no-secrets"


def request_instance(_filters, _definition, _root_volume_size, _ports, claim):
    localstate.write_instance_alias(ALIAS, "127.0.0.1", "us-east-1", "fedora", new_host=True)
    if not claim(ALIAS):
        raise RuntimeError(f"{ALIAS} is busy and the test has no other host")
    return ALIAS


poller.request_instance = request_instance
remote_setup.ensure_base_packages = lambda alias, quiet=False: None

sys.argv = ["run-remote", *sys.argv[1:]]
sys.exit(main.main())
