#!/bin/sh
# get_omega_extensions.sh
#
# Copies the optional extensions from the omega branch (extra tools and
# transformations) into the current master checkout, without switching
# branches.
#
# Usage:
#   ./get_omega_extensions.sh                 # all of omega's tools/ and transformations/
#   ./get_omega_extensions.sh tools/x.py ...  # only the listed files or folders
#
# Notes:
#   - --overlay only adds or updates files. Files that exist only on master
#     (e.g. tools/send.py, tools/shell.py) are never deleted.
#   - Fetched files appear as untracked. Nothing is staged or committed.
#   - Running it again refreshes the files from the latest origin/omega.
#     A file that omega later removes stays in place locally.
#   - Requires git >= 2.23 (git restore).

set -e

# Run from the repository root so the paths resolve correctly.
cd "$(git rev-parse --show-toplevel)"

git fetch origin omega

# No arguments: default to both extension folders.
if [ $# -eq 0 ]; then
    set -- tools transformations
fi

git restore --overlay --source=origin/omega --worktree -- "$@"

echo "Omega extensions copied from origin/omega: $*"
