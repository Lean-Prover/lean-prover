#!/bin/sh
# Install the versioned git hooks in .githooks/ (pre-commit).
# Run once per clone: sh scripts/install-hooks.sh
set -e
git config core.hooksPath .githooks
chmod +x .githooks/pre-commit
echo "Installed hooks from .githooks/ (pre-commit)"
