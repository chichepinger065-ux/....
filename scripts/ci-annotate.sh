#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# ci-annotate.sh TITLE COMMAND...
#
# Runs COMMAND. If it fails, the first rustc errors and the last lines of its output are
# written as GitHub error annotations (::error), so a failure can be read from the check run's
# annotations without the job's log. The exit status is the command's.
set -u
title=$1; shift
log=$(mktemp)
"$@" 2>&1 | tee "$log"
status=${PIPESTATUS[0]}
if [ "$status" -ne 0 ]; then
  enc() { sed -e 's/%/%25/g' -e 's/\r//g' | awk '{printf "%s%%0A", $0}'; }
  errs=$(grep -a -A12 '^error' "$log" | head -n 80 | enc)
  [ -n "$errs" ] && echo "::error title=$title: rustc errors::${errs:0:3500}"
  tail -n 40 "$log" | enc | { read -r t; echo "::error title=$title: end of output::${t:0:3500}"; }
fi
rm -f "$log"
exit "$status"
