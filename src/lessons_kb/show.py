"""Answers as plain lines, the same for the command and the MCP tool."""

from __future__ import annotations

from .text import one_line

NO_INDEX = "note: there is no usable index yet (`kb build` makes one), so only rules were checked, not reviews or git history."
EMPTY_DIFF = "the diff was empty, so nothing was checked"


def ask_lines(out: dict) -> list:
    lines = []
    if out["abstained"]:
        lines.append("Nothing relevant found. The index has no record that shares enough words with the question."
                     + ("" if out["repo"] else " Only the global index was searched; name a project to include its git history."))
    for number, hit in enumerate(out["hits"], 1):
        who = f" by {hit['author']}" if hit["author"] else ""
        verdict = f" [{hit['verdict']}]" if hit["verdict"] else ""
        lines += [f"{number}. ({hit['kind']}{who}{verdict}) {hit['title']}", f"   {hit['excerpt']}"]
        if hit["citation"]:
            lines.append(f"   {hit['citation']}")
    return lines


def closed_lines(out: dict) -> list:
    lines = []
    for item in out["closed"]:
        number = f"#{item['pr_number']}" if item["pr_number"] else "PR"
        about = ", ".join(part for part in (item["source"], item["closed_date"][:10]) if part)
        lines.append(f"{number} ({about}) {item['title']}\n   {item['reason']}"
                     + (f"\n   Instead: {item['instead']}" if item["instead"] else ""))
    return lines or ["None recorded."]


def match_lines(out: dict, limit: int) -> list:
    lines = [f"{f['location']} {f['id']} ({f['severity']}): {f['title']}\n   {f['check']}\n   {f['citation']}"
             for f in out["findings"][:limit]]
    if len(out["findings"]) > limit:
        lines.append(f"... and {len(out['findings']) - limit} more; `kb match -n {len(out['findings'])}` shows all.")
    return lines or ["Nothing in the knowledge base matches this change."]


def pre_edit_lines(out: dict) -> list:
    """The pre-edit answer as short lines, the same for the command, the MCP tool and the hooks."""
    lines = []
    if out.get("closed_antipatterns_omitted"):
        more, names = out["closed_antipatterns_omitted"], ", ".join(out["closed_antipatterns_omitted_ids"])
        lines.append(f"+{more} more closed pull request{'s' * (more != 1)} omitted. Omitted: {one_line(names, 200)}")
    for item in out.get("closed_antipatterns", []):
        lines.append(f"Do not repeat #{item.get('pr_number')}: {item['title']}. {item['reason']} "
                     f"Instead: {item.get('replacement_ref', '')}")
    if out.get("rules_omitted"):        # before the rules, so a hook that runs out of room still says it
        more, names = out["rules_omitted"], ", ".join(out["rules_omitted_ids"])
        lines.append(f"+{more} more rule{'s' * (more != 1)} omitted, the most severe follow. Omitted: {one_line(names, 200)}")
    for item in out.get("rules", []):
        lines.append(f"Check: {item['title']}. {item.get('check', '')} {item.get('citation', '')}".rstrip())
    for item in out.get("recent_findings", []):
        on = f"#{item['pr_number']}" if item["pr_number"] else "a pull request"
        by = f" by {item['author']}" if item["author"] else ""
        lines.append(f"Recent review on {on}{by} {item['verdict']}: {item['excerpt']} {item['citation']}".rstrip())
    for item in out.get("history", []):
        line = f"History of {item['path']}: {item['commits']} commits in {item['days']} days"
        if item["reverts"]:
            line += f", {item['reverts']} reverted"
        if item["followups"]:
            line += f", {item['followups']} follow-up fixes"
        if item["changes_with"]:
            line += f". Usually changes together with {item['changes_with']}"
        lines.append(line + ".")
    return lines
