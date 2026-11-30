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
PLACEHOLDER = re.compile(r"^(?:<[^>]*>|TODO|TBD|N/A|UNKNOWN|NONE|[-–—]+|\#)\s*$", re.I)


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
    # Ignore quoted, indented, code-fenced and HTML-comment content. Do not
    # let a template example or hidden block satisfy visible metadata fields.
    values = {}
    fenced = None
    comment = False
    for line in body.splitlines():
        if comment:
            if "-->" in line:
                comment = False
            continue
        if "<!--" in line:
            comment = "-->" not in line.split("<!--", 1)[1]
            continue
        fence = re.match(r"^\s{0,3}(" + chr(96) + r"{3,}|~{3,})(.*)$", line)
        if fence:
            marker = fence[1]
            if fenced is None:
                fenced = marker
            elif marker[0] == fenced[0] and len(marker) >= len(fenced) and not fence[2].strip():
                fenced = None
            continue
        if fenced is not None:
            continue
        for key in FIELDS:
            prefix = key + ":"
            if line.startswith(prefix):
                if key in values:
                    raise ValueError("duplicate PR metadata: " + key)
                value = line[len(prefix):].strip()
                if not value or PLACEHOLDER.fullmatch(value) or "<" in value or ">" in value:
                    raise ValueError("unfilled PR metadata: " + key)
                values[key] = value
    if comment or fenced:
        raise ValueError("unclosed PR comment or code fence")
    if set(values) != set(FIELDS):
        raise ValueError("missing PR metadata: " + ", ".join(k for k in FIELDS if k not in values))
    if not re.fullmatch(r"#[1-9]\d*", values["Refs"]):
        raise ValueError("Refs must name exactly one original Issue")
    local = re.fullmatch(r"(PASS|NOT_RUN|FAIL)\s+—\s+(\S.*)", values["Local make check"])
    if not local or local[1] == "FAIL":
        raise ValueError("ready PR requires PASS or justified NOT_RUN; local FAIL remains blocked")
    ci = values["CI evidence"]
    if not (re.fullmatch(r"PENDING\s+—\s+\S.*", ci) or CI_URL.fullmatch(ci)):
        raise ValueError("CI evidence must be pending with reason or a repository Actions run URL")
    for field in ("Requirement IDs / ADR / contracts", "Risks / rollback", "Blocked / limitations", "Doc impact"):
        val = values[field]
        if re.match(r"^(?:N/A|none|UNKNOWN|BLOCKED)\b", val, re.I) and not re.fullmatch(
                r"(?:N/A|none|UNKNOWN|BLOCKED)\s+—\s+\S.*", val, re.I):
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
