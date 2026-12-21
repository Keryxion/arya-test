"""Exercise the real shell entry point without installing or running live tests."""
import os
from pathlib import Path
import subprocess

import pytest


@pytest.mark.parametrize('stale', [False, True])
@pytest.mark.parametrize('pipeline', [None, 'https://ci.invalid/pipeline/42'])
def test_early_pytest_failure_posts_current_incomplete_result(tmp_path, stale, pipeline):
    result, posted = run_ci(tmp_path, status=4, summary=None, stale=stale, pipeline=pipeline)
    assert result.returncode == 4
    assert '❌' in posted and 'status `4`' in posted
    assert 'incomplete' in posted.lower()
    assert 'old-green' not in posted
    if pipeline:
        assert f'[Full log]({pipeline})' in posted
    else:
        assert '[Full log]' not in posted


@pytest.mark.parametrize("stage", ["Package", "Chromium"])
def test_setup_failure_replaces_stale_summary_and_stops_before_pytest(tmp_path, stage):
    result, posted = run_ci(tmp_path, status=0, summary="should not run", stale=True, setup_failure=stage)
    assert not (tmp_path / "reports/junit.xml").exists()
    assert result.returncode == 17
    assert f"{stage} installation exited with status `17`" in posted
    assert "incomplete" in posted and "old-green" not in posted


def test_completed_summary_and_original_failure_survive_post_error(tmp_path):
    result, posted = run_ci(tmp_path, status=1, summary='current failing result', post_status=9)
    assert result.returncode == 1
    assert posted == 'current failing result'
    assert 'Report not posted (exit 9)' in result.stdout


def test_success_keeps_current_summary(tmp_path):
    result, posted = run_ci(tmp_path, status=0, summary='current passing result', stale=True)
    assert result.returncode == 0
    assert posted == 'current passing result'


def test_missing_key_fails_before_python_or_report_changes(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'ci/run.sh'
    reports = tmp_path / 'reports'
    reports.mkdir()
    summary = reports / 'summary.md'
    summary.write_text('untouched previous report')
    fake = tmp_path / 'python'
    fake.write_text('#!/bin/sh\ntouch python-was-called\nexit 99\n')
    fake.chmod(0o755)
    env = dict(os.environ, PATH=str(tmp_path) + os.pathsep + os.environ['PATH'])
    env.pop('ARYA_API_KEY', None)
    result = subprocess.run(['sh', str(script)], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert 'Set the Penny API key through Crow secrets' in result.stderr
    assert not (tmp_path / 'python-was-called').exists()
    assert summary.read_text() == 'untouched previous report'


def run_ci(tmp_path, *, status, summary, stale=False, post_status=0, pipeline=None, setup_failure=""):
    script = Path(__file__).resolve().parents[1] / 'ci/run.sh'
    reports = tmp_path / 'reports'
    reports.mkdir()
    if stale:
        (reports / "junit.xml").write_text("<testsuite/>")
        (reports / 'summary.md').write_text('✅ old-green')
    if summary is not None:
        (tmp_path / 'current.md').write_text(summary)
    fake = tmp_path / 'python'
    fake.write_text('''#!/bin/sh
if [ "$1 $2" = "-m pip" ]; then [ "$FAIL_SETUP" = Package ] && exit 17; exit 0; fi
if [ "$1 $2" = "-m playwright" ]; then [ "$FAIL_SETUP" = Chromium ] && exit 17; exit 0; fi
if [ "$1 $2" = "-m pytest" ]; then
  if [ -f current.md ]; then cp current.md reports/summary.md; fi
  exit "$PYTEST_STATUS"
fi
if [ "$1" = "ci/post-report.py" ]; then
  cp reports/summary.md posted.md
  exit "$POST_STATUS"
fi
exit 99
''')
    fake.chmod(0o755)
    env = dict(os.environ, PATH=str(tmp_path) + os.pathsep + os.environ['PATH'],
               ARYA_API_KEY='offline-placeholder', PYTEST_STATUS=str(status), POST_STATUS=str(post_status), FAIL_SETUP=setup_failure)
    env.pop('CI_PIPELINE_URL', None)
    if pipeline:
        env['CI_PIPELINE_URL'] = pipeline
    result = subprocess.run(['sh', str(script)], cwd=tmp_path, env=env, capture_output=True, text=True)
    posted = tmp_path / 'posted.md'
    return result, posted.read_text() if posted.exists() else ''
