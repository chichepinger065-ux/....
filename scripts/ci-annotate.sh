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
enc() { sed -e 's/%/%25/g' -e 's/\r//g' | awk '{printf "%s%%0A", $0}'; }
"$@" 2>&1 | tee "$log"
status=${PIPESTATUS[0]}
# What ran, on success too: the counts say whether a test filter matched anything.
ran=$(grep -a -E '^(running [0-9]+ tests?|test result:|test .* \.\.\. )' "$log" | head -n 60 | enc)
[ -n "$ran" ] && echo "::notice title=$title: tests::${ran:0:3500}"
if [ "$status" -ne 0 ]; then
  errs=$(grep -a -A12 '^error' "$log" | head -n 80 | enc)
  [ -n "$errs" ] && echo "::error title=$title: rustc errors::${errs:0:3500}"
  tail -n 40 "$log" | enc | { read -r t; echo "::error title=$title: end of output::${t:0:3500}"; }
fi
rm -f "$log"
exit "$status"
