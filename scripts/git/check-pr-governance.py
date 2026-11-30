#!/usr/bin/env python3
"""Validate GitHub contribution templates and PR metadata, not approval or evidence.

No network, write token, mutation or evaluation of PR-provided text.
Actual CI/approval/provenance gates remain separate and authoritative.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
FIELDS = ("Refs", "Requirement IDs / ADR / contracts", "Local make check",
          "CI evidence", "Doc impact", "Risks / rollback", "Blocked / limitations")
ISSUE_TEMPLATES = {
    "feature.md": ("## Цель и требование", "## Область работ", "## Критерии приёмки",
                   "## План проверок и документации", "## Доступы и бюджет"),
    "bug.md": ("## Наблюдаемое поведение", "## Воспроизведение",
               "## Влияние и критерии исправления", "## Ограничения"),
    "rfc.md": ("## Контекст и цель", "## Варианты и решение для согласования",
               "## Влияние", "## Миграция и проверки", "## Необходимое согласование"),
    "security-reporting.md": ("Не описывайте уязвимость публично",
                              "Private Vulnerability Reporting", "закрытый канал"),
}
PR_HEADINGS = ("## Задача и цель", "## Изменения и границы", "## Проверки",
               "## Риски, миграция и rollback", "## Приёмка", "## GitFlow и WIP")
SHA = re.compile(r"[0-9a-f]{40}")
REPO = "askarahodov/multi-agent-workflow"
CI_URL = re.compile(r"https://github\.com/askarahodov/multi-agent-workflow/actions/runs/[1-9]\d*(?:/job/[1-9]\d*)?")
# Text only; links/labels are not verified receipts.
PLACEHOLDER = re.compile(
    r"^(?:<[^>]*>|TODO|TBD|N/A|UNKNOWN|NONE|PENDING|BLOCKED|NOT_RUN|PASS|FAIL|"
    r"FIXME|TBA|заполнить|уточнить|неизвестно|позже|[-–—?.]+|\#)[\s.!?]*$", re.I)


def meaningful(value: str) -> bool:
    # Formatting a placeholder does not make it a concrete explanation.
    value = value.strip().strip("*_\x60").strip()
    return bool(value and not PLACEHOLDER.fullmatch(value) and "<" not in value and ">" not in value)


def read_regular(root: Path, relative: str) -> str:
    path = root / relative
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("missing or unsafe template: " + relative)
    return path.read_text(encoding="utf-8")


def check_templates(root: Path) -> None:
    for name, required in ISSUE_TEMPLATES.items():
        text = read_regular(root, ".github/ISSUE_TEMPLATE/" + name)
        match = re.match(r"\A---\n(.*?)\n---\n", text, re.S)
        if not match or any(len(re.findall(r"(?m)^" + key + r":\s*\S.*$", match[1])) != 1
                            for key in ("name", "about", "title")):
            raise ValueError("invalid GitHub issue template metadata: " + name)
        if any(fragment not in text for fragment in required):
            raise ValueError("missing required issue template section: " + name)
    pr = read_regular(root, ".github/PULL_REQUEST_TEMPLATE.md")
    if any(pr.count(heading) != 1 for heading in PR_HEADINGS):
        raise ValueError("missing or duplicate PR template section")
    for field in FIELDS:
        if len(re.findall(r"(?m)^" + re.escape(field) + r":", pr)) != 1:
            raise ValueError("missing or duplicate PR metadata field: " + field)
    for path, required in {
        ".github/CONTRIBUTING.md": ("AGENT_GITFLOW_RULES.md", "DoR", "DoD", "--subject", "SECURITY.md"),
        ".github/SECURITY.md": ("Private Vulnerability Reporting", "закрытый канал", "Не размещайте"),
    }.items():
        text = read_regular(root, path)
        if any(fragment not in text for fragment in required):
            raise ValueError("missing contribution/security instruction: " + path)


def is_dependabot(pr: dict) -> bool:
    user = pr.get("user") or {}
    head_repo = (pr.get("head") or {}).get("repo") or {}
    base_repo = (pr.get("base") or {}).get("repo") or {}
    return (user.get("login") == "dependabot[bot]" and user.get("type") == "Bot"
            and type(user.get("id")) is int and user["id"] > 0
            and head_repo.get("full_name") == base_repo.get("full_name") == REPO
            and head_repo.get("id") == base_repo.get("id")
            and type(head_repo.get("id")) is int and head_repo["id"] > 0)


# The field grammar is intentionally plain source lines, not a renderer.
# Index maximal backtick runs once per paragraph to recognize multi-line code
# spans without quadratic lookahead or treating an unmatched run as an opener.
FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
TICKS = re.compile(r"\x60+")
BLOCK_START = re.compile(r"^ {0,3}(?:#{1,6}(?:[ \t]|$)|>|(?:[-+*]|\d{1,9}[.)])[ \t]+|(?:[-*_][ \t]*){3,}$)")


def opening_fence(line):
    match = FENCE.match(line)
    return match if match and (match[1][0] != chr(96) or chr(96) not in match[2]) else None


QUOTE_PREFIX = re.compile(r" {0,3}>[ \t]?")


def quote_content(line):
    """Return the explicit quote depth and content, preserving source offsets."""
    depth = offset = 0
    while (match := QUOTE_PREFIX.match(line, offset)) is not None:
        offset = match.end()
        depth += 1
    return depth, offset, line[offset:]


def inline_closers(lines):
    """Map each maximal run to the next equal-length run in the same block."""
    following = {}
    pairs = {}
    next_depth = None
    for row in range(len(lines) - 1, -1, -1):
        depth, offset, line = quote_content(lines[row])
        if depth != next_depth:
            following.clear()
        next_depth = depth
        if not line.strip() or opening_fence(line):
            following.clear()
            continue
        # Consecutive lines with the same quote depth form one container.
        # Strip its markers only for lexical analysis, not field extraction.
        # Headings are single-line; new list items interrupt a paragraph.
        starts_block = BLOCK_START.match(line) is not None
        heading = re.match(r"^ {0,3}#{1,6}(?:[ \t]|$)", line)
        if heading:
            following.clear()
        for match in reversed(list(TICKS.finditer(line))):
            count = len(match[0])
            if count in following:
                pairs[(row, offset + match.start())] = following[count]
            following[count] = (row, offset + match.end())
        if starts_block:
            following.clear()
    return pairs


def escaped(line, column):
    start = column
    while start and line[start - 1] == "\\":
        start -= 1
    return (column - start) % 2 == 1


def plain_lines(body):
    """Yield complete, unadorned field lines outside literal/hidden blocks.

    Deliberately not a complete GFM renderer or evidence authenticity check.
    Block/inline examples cannot contribute fields. A field mixed with inline
    markup is not accepted; write its actual value as a separate plain line.
    """
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    closers = inline_closers(lines)
    fenced = None
    comment = False
    inline_end = None
    scope = 0
    for row, line in enumerate(lines):
        depth, offset, content = quote_content(line)
        # A top-level literal block contains its lines verbatim, including
        # apparent quote markers. Inside an explicit quote, literal state
        # belongs to that container, never to the following top-level block.
        root_literal = scope == 0 and (fenced is not None or comment or inline_end is not None)
        if not root_literal and scope != depth:
            if scope:
                fenced = None
                comment = False
                inline_end = None
            scope = depth
        if root_literal:
            offset, content = 0, line
        i = offset
        marked = scope > 0
        if fenced is not None:
            fence = FENCE.match(content)
            if (fence and fence[1][0] == fenced[0] and len(fence[1]) >= len(fenced)
                    and not fence[2].strip()):
                fenced = None
            continue
        if inline_end is not None:
            if row < inline_end[0]:
                continue
            i = inline_end[1]
            inline_end = None
            marked = True
        if comment:
            end = line.find("-->", i)
            if end < 0:
                continue
            i = end + 3
            comment = False
            marked = True
        if i == offset and not comment and inline_end is None:
            fence = opening_fence(content)
            if fence:
                fenced = fence[1]
                continue
            if content.startswith(("    ", "\t")):
                continue
        while i < len(line):
            if line.startswith("<!--", i) and not escaped(line, i):
                marked = True
                end = line.find("-->", i + 4)
                if end < 0:
                    comment = True
                    break
                i = end + 3
                continue
            if line[i] == chr(96):
                run = TICKS.match(line, i)
                closing = closers.get((row, i))
                if not escaped(line, i) and closing is not None:
                    marked = True
                    if closing[0] != row:
                        inline_end = closing
                        break
                    i = closing[1]
                    continue
                i = run.end()
                continue
            i += 1
        if not marked and not comment and inline_end is None:
            yield line
    if scope == 0 and (comment or fenced):
        raise ValueError("unclosed PR comment or code fence")


def metadata(pr: dict) -> str:
    if not isinstance(pr, dict) or type(pr.get("draft")) is not bool:
        raise ValueError("missing GitHub PR metadata")
    if not SHA.fullmatch(str((pr.get("head") or {}).get("sha", ""))):
        raise ValueError("missing candidate SHA")
    if not SHA.fullmatch(str((pr.get("base") or {}).get("sha", ""))):
        raise ValueError("missing base SHA")
    if is_dependabot(pr):
        return "BOT_TEMPLATE_NOT_APPLICABLE"
    if pr["draft"]:
        return "DRAFT_METADATA_PENDING"
    body = pr.get("body")
    if not isinstance(body, str) or len(body) > 100_000:
        raise ValueError("missing or oversized PR body")
    values = {}
    for line in plain_lines(body):
        for key in FIELDS:
            prefix = key + ":"
            if line.startswith(prefix):
                if key in values:
                    raise ValueError("duplicate PR metadata: " + key)
                value = line[len(prefix):].strip()
                if not meaningful(value):
                    raise ValueError("unfilled PR metadata: " + key)
                values[key] = value
    if set(values) != set(FIELDS):
        raise ValueError("missing PR metadata: " + ", ".join(k for k in FIELDS if k not in values))
    if not re.fullmatch(r"#[1-9]\d*", values["Refs"]):
        raise ValueError("Refs must name exactly one original Issue")
    local = re.fullmatch(r"(PASS|NOT_RUN|FAIL)\s+—\s+(\S.*)", values["Local make check"])
    if not local or local[1] == "FAIL" or not meaningful(local[2]):
        raise ValueError("ready PR requires PASS or justified NOT_RUN; local FAIL remains blocked")
    ci = values["CI evidence"]
    pending = re.fullmatch(r"PENDING\s+—\s+(\S.*)", ci)
    if not (CI_URL.fullmatch(ci) or pending and meaningful(pending[1])):
        raise ValueError("CI evidence must be pending with reason or a repository Actions run URL")
    for field in ("Requirement IDs / ADR / contracts", "Risks / rollback", "Blocked / limitations", "Doc impact"):
        val = values[field]
        if re.match(r"^(?:N/A|none|UNKNOWN|BLOCKED)\b", val, re.I):
            reason = re.fullmatch(r"(?:N/A|none|UNKNOWN|BLOCKED)\s+—\s+(\S.*)", val, re.I)
            if not reason or not meaningful(reason[1]):
                raise ValueError("explicit reason required: " + field)
    return "METADATA_PRESENT_NOT_VERIFIED"


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--event", type=Path)
    args = parser.parse_args(argv)
    try:
        check_templates(args.repo.resolve())
        state = "TEMPLATES_VALID"
        if args.event is not None:
            event = json.loads(args.event.read_text(encoding="utf-8"))
            if not isinstance(event, dict) or "pull_request" not in event:
                raise ValueError("expected GitHub pull_request event")
            state = metadata(event["pull_request"])
        print(json.dumps({"templates": "PASS", "metadata": state,
                          "evidence_verified": False, "merge_authorized": False}))
        return 0
    except (ValueError, OSError, KeyError, TypeError) as exc:
        # Error messages are fixed; never log raw user body or secrets.
        print("PR governance metadata/template validation failed: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
