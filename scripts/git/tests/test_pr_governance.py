"""GitHub governance metadata and squash-subject regression (#345)."""
from pathlib import Path
import copy
import importlib.util
import json
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/git/check-pr-governance.py"
CHECKER = ROOT / "scripts/git/gitflow-hooks/check_commits.py"
spec = importlib.util.spec_from_file_location("governance", SCRIPT)
assert spec and spec.loader
gov = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gov)

BODY = """Refs: #345
Requirement IDs / ADR / contracts: N/A — GitHub process only
Local make check: NOT_RUN — equivalent CI checkpoint
CI evidence: PENDING — exact candidate run
Doc impact: docs/governance/github-ownership.md
Risks / rollback: revert reviewed PR, preserve checks
Blocked / limitations: UNKNOWN — owner review pending
"""


def pr(body=BODY):
    return {"draft": False, "body": body, "user": {"login": "contributor", "type": "User", "id": 12},
            "head": {"sha": "a" * 40, "repo": {"full_name": gov.REPO, "id": 99}},
            "base": {"sha": "b" * 40, "repo": {"full_name": gov.REPO, "id": 99}}}


def test_actual_templates_and_sample_metadata():
    gov.check_templates(ROOT)
    assert gov.metadata(pr()) == "METADATA_PRESENT_NOT_VERIFIED"


@pytest.mark.parametrize("body", [
    BODY.replace("Refs: #345", "Refs: #345 #346"),
    BODY.replace("Refs: #345", "Refs: #"),
    BODY.replace("CI evidence: PENDING — exact candidate run", "CI evidence: PASS"),
    BODY.replace("Local make check: NOT_RUN — equivalent CI checkpoint", "Local make check: NOT_RUN"),
    BODY.replace("Local make check: NOT_RUN — equivalent CI checkpoint", "Local make check: FAIL — test failed"),
    BODY.replace("Doc impact: docs/governance/github-ownership.md", "Doc impact: none"),
    BODY.replace("Risks / rollback: revert reviewed PR, preserve checks", "Risks / rollback: <plan>"),
    BODY.replace("Refs: #345", "> Refs: #345"),
    BODY.replace("Refs: #345", "<!--\nRefs: #345\n-->"),
    BODY.replace("Refs: #345", "~~~\nRefs: #345\n~~~"),
    BODY + "\nRefs: #346",
    BODY.replace("Blocked / limitations: UNKNOWN — owner review pending", "Blocked / limitations: UNKNOWN"),
])
def test_invalid_or_hidden_ready_metadata_fails(body):
    with pytest.raises(ValueError):
        gov.metadata(pr(body))


def test_draft_and_authenticated_bot_scope():
    d = pr(""); d["draft"] = True
    assert gov.metadata(d) == "DRAFT_METADATA_PENDING"
    bot = pr("")
    bot["user"] = {"login": "dependabot[bot]", "type": "Bot", "id": 42}
    assert gov.metadata(bot) == "BOT_TEMPLATE_NOT_APPLICABLE"
    fake = copy.deepcopy(bot); fake["user"]["type"] = "User"
    with pytest.raises(ValueError):
        gov.metadata(fake)
    fork = copy.deepcopy(bot); fork["head"]["repo"]["id"] = 100
    with pytest.raises(ValueError):
        gov.metadata(fork)
    bad = pr(); bad["head"]["sha"] = "short"
    with pytest.raises(ValueError):
        gov.metadata(bad)


def test_real_event_cli_does_not_grant_authority(tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": pr()}))
    run = subprocess.run([sys.executable, str(SCRIPT), "--repo", str(ROOT), "--event", str(event)],
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    report = json.loads(run.stdout)
    assert report["metadata"] == "METADATA_PRESENT_NOT_VERIFIED"
    assert report["evidence_verified"] is False and report["merge_authorized"] is False
    event.write_text(json.dumps({"pull_request": pr("invalid")}))
    run = subprocess.run([sys.executable, str(SCRIPT), "--repo", str(ROOT), "--event", str(event)],
                         capture_output=True, text=True)
    assert run.returncode == 1


@pytest.mark.parametrize("subject,valid", [
    ("feat(governance): реестр рисков и анализ влияния RFC (#363)", False),
    ("feat(quality-gates): add agent evaluation benchmark (#364)", True),
    ("feat(contracts): enforce versioned schema evolution (#365)", True),
    ("fix(governance): x\ninjected", False),
    ("fix(governance): a" + "x" * 72, False),
    ("fix: missing scope", False),
    ("fix(governance): $(touch /tmp/never-executed)", False),
    ("fix(governance): add checks $(not-evaluated)", True),
])
def test_exact_subject_cli(subject, valid):
    proc = subprocess.run([sys.executable, str(CHECKER), "--repo", str(ROOT),
                           "--subject", subject], capture_output=True, text=True)
    assert (proc.returncode == 0) is valid, proc.stderr


def test_workflow_uses_trusted_base_and_event_as_data():
    workflow = (ROOT / ".github/workflows/gitflow-policy.yml").read_text()
    assert 'runpy.run_path(str(base / "scripts/git/gitflow-hooks/check_commits.py"))' in workflow
    assert 'json.load(f)["pull_request"]["title"]' in workflow
    assert "github.event.pull_request.title }}" not in workflow
    assert "GF-04: PR title is not a valid default squash subject" in workflow
    quality = (ROOT / ".github/workflows/quality-gate.yml").read_text()
    assert "scripts/git/check-pr-governance.py --event" in quality
