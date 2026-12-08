#!/usr/bin/env bash
# The build-id of this definition: everything the build depends on.
set -euo pipefail
cat build.sh config.yaml | sha256sum | cut -d' ' -f1
