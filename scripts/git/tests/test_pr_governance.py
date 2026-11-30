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


@pytest.mark.parametrize("opening,closing", [
    (chr(96) * 3 + "html", chr(96) * 3),
    ("~~~~html", "~~~~"),
    ("   ~~~ html", "   ~~~~"),
])
def test_literal_comment_markers_in_fenced_examples(opening, closing):
    example = opening + "\n<!--\nRefs: #999\n-->\n<!--\n" + closing + "\n\n"
    assert gov.metadata(pr(example + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"
    # A hidden field cannot satisfy a missing real field.
    with pytest.raises(ValueError, match="missing PR metadata: Refs"):
        gov.metadata(pr(example + BODY.replace("Refs: #345\n", "")))
    with pytest.raises(ValueError, match="unclosed"):
        gov.metadata(pr(opening + "\n<!--\n" + BODY))


def test_inline_literal_comment_marker_does_not_hide_real_metadata():
    assert gov.metadata(pr("Example: " + chr(96) + "<!--" + chr(96) + "\n\n" + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"
    with pytest.raises(ValueError, match="missing PR metadata"):
        gov.metadata(pr("<!--\n" + BODY + "-->\n"))
    with pytest.raises(ValueError, match="unclosed"):
        gov.metadata(pr("<!--\n" + BODY))


@pytest.mark.parametrize("field,original,status", [
    ("Local make check", "NOT_RUN — equivalent CI checkpoint", "NOT_RUN"),
    ("Local make check", "NOT_RUN — equivalent CI checkpoint", "PASS"),
    ("CI evidence", "PENDING — exact candidate run", "PENDING"),
    ("Requirement IDs / ADR / contracts", "N/A — GitHub process only", "N/A"),
    ("Doc impact", "docs/governance/github-ownership.md", "none"),
    ("Risks / rollback", "revert reviewed PR, preserve checks", "N/A"),
    ("Blocked / limitations", "UNKNOWN — owner review pending", "UNKNOWN"),
    ("Blocked / limitations", "UNKNOWN — owner review pending", "BLOCKED"),
])
@pytest.mark.parametrize("placeholder", ["TODO", "TBD", "UNKNOWN", "NONE", "N/A", "FIXME", "...", "**TODO**", "уточнить", "<reason>"])
def test_status_reason_must_not_be_placeholder(field, original, status, placeholder):
    body = BODY.replace(field + ": " + original, field + ": " + status + " — " + placeholder)
    assert body != BODY
    with pytest.raises(ValueError):
        gov.metadata(pr(body))


def test_concrete_status_reasons_and_run_link_still_pass():
    body = BODY.replace("CI evidence: PENDING — exact candidate run",
                        "CI evidence: https://github.com/askarahodov/multi-agent-workflow/actions/runs/123")
    assert gov.metadata(pr(body)) == "METADATA_PRESENT_NOT_VERIFIED"
    body = body.replace("UNKNOWN — owner review pending", "BLOCKED — independent owner assignment not available")
    assert gov.metadata(pr(body)) == "METADATA_PRESENT_NOT_VERIFIED"


@pytest.mark.parametrize("ticks", [1, 2, 4])
def test_multiline_inline_code_keeps_literal_html_and_hidden_fields(ticks):
    mark = chr(96) * ticks
    literal = "Example: " + mark + "<!--\nliteral" + mark + "\n\n"
    assert gov.metadata(pr(literal + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"
    # A standalone run of >=3 ticks starts a fenced block in Markdown.
    # Close inline code after literal text on the same closing line instead.
    hidden = "Example: " + mark + "\n" + BODY + "literal end" + mark + "\n"
    with pytest.raises(ValueError, match="missing PR metadata"):
        gov.metadata(pr(hidden))
    assert gov.metadata(pr(hidden + "\n" + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"
    mixed = "Example: " + mark + "\nRefs: #999\nliteral end" + mark + "\n"
    assert gov.metadata(pr(mixed + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"
    with pytest.raises(ValueError, match="missing PR metadata: Refs"):
        gov.metadata(pr(mixed + BODY.replace("Refs: #345\n", "")))


def test_inline_exact_delimiter_lengths_and_paragraph_boundaries():
    tick = chr(96)
    text = "Example: " + tick * 2 + "<!--\n" + tick + "\n" + tick * 2 + "\n\n"
    assert gov.metadata(pr(text + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"
    # No matching span across a blank paragraph or new fenced block.
    literal = "Unmatched " + tick + "\n\n" + BODY + "\n" + tick + "\n"
    assert gov.metadata(pr(literal)) == "METADATA_PRESENT_NOT_VERIFIED"
    separate = "Unmatched " + tick + "\n~~~\n<!--\n~~~\n\n" + BODY
    assert gov.metadata(pr(separate)) == "METADATA_PRESENT_NOT_VERIFIED"
    escaped_open = "Escaped \\" + tick + "\n<!--\n" + BODY + "-->\n" + tick
    with pytest.raises(ValueError, match="missing PR metadata"):
        gov.metadata(pr(escaped_open))


def test_adjacent_multiline_comments_and_literal_blocks():
    text = "<!-- first\n--> <!-- second\nRefs: #999\n-->\n\n" + BODY
    assert gov.metadata(pr(text)) == "METADATA_PRESENT_NOT_VERIFIED"
    with pytest.raises(ValueError, match="missing PR metadata: Refs"):
        gov.metadata(pr(text.replace("Refs: #345\n", "")))
    assert gov.metadata(pr("    <!-- indented example\n\n" + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"


def test_long_unmatched_backtick_input_has_bounded_index():
    text = ("example " + chr(96) + " text\n\n") * 2000 + BODY
    assert gov.metadata(pr(text)) == "METADATA_PRESENT_NOT_VERIFIED"


@pytest.mark.parametrize("count", [3, 4, 5])
def test_standalone_long_backtick_run_is_block_not_inline_closer(count):
    mark = chr(96) * count
    # A fenced block interrupts the preceding paragraph; it must not be
    # misclassified as a multiline inline-code closer.
    with pytest.raises(ValueError, match="unclosed PR comment or code fence"):
        gov.metadata(pr("Unmatched inline " + mark + "\n" + mark + "\n" + BODY))
    text = "Unmatched inline " + mark + "\n" + mark + "\nRefs: #999\n" + mark + "\n\n"
    assert gov.metadata(pr(text + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"


@pytest.mark.parametrize("prefix", ["## Example: ", "- Example: ", "1. Example: ", "> Example: "])
def test_inline_code_in_block_start_is_literal(prefix):
    mark = chr(96)
    example = prefix + mark + "<!--" + mark + "\n\n"
    assert gov.metadata(pr(example + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"
    # No metadata may be recovered from inline examples or a heading.
    hidden = prefix + mark + "Refs: #999" + mark + "\n\n"
    with pytest.raises(ValueError, match="missing PR metadata: Refs"):
        gov.metadata(pr(hidden + BODY.replace("Refs: #345\n", "")))


def test_heading_delimiters_do_not_pair_with_next_paragraph():
    mark = chr(96)
    text = "## Unmatched " + mark + "\n" + BODY + "literal end" + mark
    assert gov.metadata(pr(text)) == "METADATA_PRESENT_NOT_VERIFIED"


def test_list_multiline_literal_and_separate_paragraph():
    mark = chr(96)
    text = "- Example: " + mark + "<!--\n  literal" + mark + "\n\n"
    assert gov.metadata(pr(text + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"


@pytest.mark.parametrize("prefix", ["> ", ">> ", "> > ", "  > "])
@pytest.mark.parametrize("length", [1, 2, 4])
def test_multiline_inline_inside_explicit_quote(prefix, length):
    mark = chr(96) * length
    text = prefix + "Example: " + mark + "<!--\n" + prefix + "literal" + mark + "\n\n"
    assert gov.metadata(pr(text + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"
    hidden = "\n".join(prefix + line for line in BODY.splitlines()) + "\n\n"
    with pytest.raises(ValueError, match="missing PR metadata"):
        gov.metadata(pr(hidden))
    assert gov.metadata(pr(hidden + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"


@pytest.mark.parametrize("prefix", ["> ", "> > "])
def test_quoted_fence_and_comment_do_not_escape_container(prefix):
    quoted = prefix + "~~~html\n" + prefix + "<!--\n" + prefix + "Refs: #999\n" + prefix + "~~~\n\n"
    assert gov.metadata(pr(quoted + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"
    with pytest.raises(ValueError, match="missing PR metadata: Refs"):
        gov.metadata(pr(quoted + BODY.replace("Refs: #345\n", "")))
    assert gov.metadata(pr(prefix + "<!-- unclosed in quote\n\n" + BODY)) == "METADATA_PRESENT_NOT_VERIFIED"


def test_quote_boundaries_do_not_close_root_literal_blocks():
    mark = chr(96)
    text = "Example: " + mark + "<!--" + mark + "\n\n~~~\n> ~~~\n" + BODY + "~~~\n"
    with pytest.raises(ValueError, match="missing PR metadata"):
        gov.metadata(pr(text))
    text = "<!--\n> -->\n" + BODY
    assert gov.metadata(pr(text)) == "METADATA_PRESENT_NOT_VERIFIED"


def test_quote_blank_and_depth_boundaries_reset_inline_pairs():
    mark = chr(96)
    lines = ["> Example: " + mark, ">", "> literal" + mark, "", "Refs: #345"]
    assert (0, len("> Example: ")) not in gov.inline_closers(lines)
    lines = ["> Example: " + mark, "> > literal" + mark, "", "Refs: #345"]
    assert (0, len("> Example: ")) not in gov.inline_closers(lines)
