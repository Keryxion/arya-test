#!/bin/sh
set -eu
: "${ARYA_API_KEY:?Set the Penny API key through Crow secrets}"
export ARYA_URL="${ARYA_URL:-wss://penny.z13.org/v1/audio/converse}"
rm -f reports/summary.md reports/junit.xml
status=0
stage="Package installation"
python -m pip install --disable-pip-version-check -q . || status=$?
if [ "$status" -eq 0 ]; then
    stage="Chromium installation"
    python -m playwright install --with-deps --only-shell chromium || status=$?
fi
if [ "$status" -eq 0 ]; then
    stage=Pytest
    python -m pytest --junitxml=reports/junit.xml || status=$?
fi
if [ ! -f reports/summary.md ]; then
    mkdir -p reports
    printf '## ❌ Arya live suite: run incomplete\n\n%s exited with status `%s` before generating its summary. No coverage result is available for this invocation.\n' "$stage" "$status" > reports/summary.md
    if [ -n "${CI_PIPELINE_URL:-}" ]; then
        printf '\n[Full log](%s)\n' "$CI_PIPELINE_URL" >> reports/summary.md
    fi
fi
echo; cat reports/summary.md
# The report is a courtesy: failing to post it never changes the result.
python ci/post-report.py || echo "Report not posted (exit $?)"
exit "$status"
