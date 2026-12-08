"""Tests that confirm run-remote behaves as spec/spec.md says. They need no
AWS access and cost nothing: AWS is mocked, and ssh is replaced by a
stand-in that runs "remote" commands on this machine.

Run them from the repository root with an interpreter that has run-remote's
dependencies:

    ~/.local/venv/bin/python -m unittest discover -s tests -v
"""
