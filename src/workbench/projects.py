"""Project-centred views: the home list, one project's timeline, and plain-language run outcomes."""
import os
from pathlib import Path

# Fixed host rationales from review.py, phrased for the person deciding.
_PLAIN = {
    "The host checked the specified file and disproved the reported premise.": "工作台核对了文件，这条意见的前提不成立。",
    "The proposed expectation changes the original rubric.": "这条意见超出了原来的要求，只作参考。",
    "The frozen file fails the exact literal requirement.": "文件中缺少要求里规定的原文。",
    "The reviewer's judgment is grounded in the cited text and original requirement.": "评审意见有原文和要求作依据。",
    "A rationale and exact evidence from this revision are required.": "评审没有给出可以在文件里核对的依据。",
    "A substantive finding must bind to an original rubric item.": "这条意见没有对应到具体要求。",
    "Coverage references an unknown rubric item.": "评审引用了不存在的要求。",
    "Expected exactly one coverage entry for this requirement.": "评审没有对这条要求给出明确结论。",
    "Missing rubric or structured report.": "评审结果不完整。",
    "Need the exact draft quote, issue, expectation, consequence and reasoning.": "这条意见缺少具体的位置、影响或理由。",
    "The alleged absence requires inspection of all selected materials.": "说某内容缺失，但没有查遍相关材料。",
    "The cited source only repeats the disputed quotation.": "引用的依据只是重复了有争议的原文。",
    "The claim lacks matching, grounded gap coverage.": "这条意见缺少对应的依据。",
    "The factual claim needs an independently checkable source quotation.": "这条事实性意见需要可以独立核对的出处。",
    "The proposed literal check does not establish this requirement.": "提出的检查方法证明不了这条要求。",
    "Unknown finding category.": "无法识别的意见类型。",
    "A finding must be an object.": "评审结果格式有误。",
}
_UNDOABLE = {"passed", "accepted", "cancelled", "failed", "unverified"}
_CHANGE = {"added": "新增", "modified": "修改", "deleted": "删除"}


def plain(text):
    text = str(text or "").strip()
    return _PLAIN.get(text, text)


def _finding_text(item):
    kind = item.get("type")
    if kind == "coverage":
        detail = item.get("reason") if item.get("decision") != "met" and item.get("reason") else item.get("rationale")
        return f"「{item.get('requirement', '')}」：{plain(detail)}"
    if kind == "finding":
        text = str(item.get("issue") or "").strip() or plain(item.get("rationale"))
        if item.get("path"):
            text = f"{item['path']}：{text}"
        return text
    if kind == "verification":
        return f"检查命令没有通过：{' '.join(item['command']) if isinstance(item.get('command'), list) else item.get('command', '')}"
    if item.get("path"):
        return f"{item['path']}：{plain(item.get('rationale'))}"
    return plain(item.get("rationale"))


def outcome(run):
    """What the reviewer concluded and what still needs the person, in plain sentences."""
    evaluation = run.get("evaluation") or {}
    reviewer = next((r.get("provider") for r in reversed(run.get("receipts") or []) if r.get("stage") == "review"), None)
    open_items, suggestions, confirmed = [], [], []
    for item in evaluation.get("findings") or []:
        if not isinstance(item, dict):
            continue
        decision = item.get("decision")
        text = _finding_text(item)[:600]
        if decision in ("revise", "unverified", "pending"):
            open_items.append({"text": text, "decision": decision})
        elif decision == "optional":
            suggestions.append(text)
        elif decision == "met" and item.get("type") == "coverage":
            confirmed.append(text)
    return {"action": evaluation.get("action"), "reviewer": reviewer, "open": open_items[:10],
            "suggestions": suggestions[:8], "confirmed": confirmed[:8]}


def _changes(run):
    out = []
    for path in run.get("host_paths", run.get("paths") or []):
        before, after = (run.get("original") or {}).get(path), (run.get("snapshot") or {}).get(path)
        if before == after:
            continue
        change = "added" if before is None else "deleted" if after is None else "modified"
        out.append({"path": path, "change": change, "label": _CHANGE[change], "undoable": True})
    for item in run.get("other_changes") or []:
        out.append({"path": item["path"], "change": item["change"], "label": _CHANGE.get(item["change"], item["change"]),
                    "undoable": False})
    return out


def feed_entry(run):
    entry = {k: run.get(k) for k in ("id", "kind", "intent", "status", "task", "created", "updated", "roles", "round",
                                     "error", "summary", "from_conversation", "time_limit", "undo_blocked",
                                     "team", "team_parent")}
    entry["kind"] = run.get("kind", "review")
    entry["scope"] = run.get("scope", "files")
    entry["stage_role"] = run.get("stage_role") if run["status"] in ("drafting", "revising", "awaiting_review", "discussing") else None
    if entry["kind"] == "conversation":
        turns = run.get("turns") or []
        # Team threads show every message at full length; older conversations keep their short preview.
        shown = turns[-400:] if run.get("team") else turns[-40:]
        limit = 60000 if run.get("team") else 8000
        entry["turns"] = [{"role": t.get("role"), "speaker": t.get("speaker"), "provider": t.get("provider"),
                           "model": t.get("model"), "time": t.get("time"), "action": t.get("action"),
                           "plan": t.get("plan"), "task_id": t.get("task_id"), "text": str(t.get("text", ""))[:limit]}
                          for t in shown]
        entry["turn_count"] = len(turns)
        entry["sessions"] = len((run.get("project_context") or {}).get("sessions") or [])
        entry["pending_plan"] = run.get("pending_plan")
        return entry
    changes = _changes(run)
    entry["changes"] = changes
    entry["outcome"] = outcome(run)
    entry["can_undo"] = (run["status"] in _UNDOABLE and not run.get("undo_blocked")
                         and any(c["undoable"] for c in changes)
                         and (run.get("operation") or {}).get("phase") != "prepared")
    return entry


def same_project(a, b):
    return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(os.path.normpath(str(b)))


def project_list(runs):
    """Group run records by folder, newest activity first."""
    groups = {}
    for run in runs:
        key = os.path.normcase(os.path.normpath(run["project"]))
        group = groups.setdefault(key, {"project": run["project"], "name": Path(run["project"]).name or run["project"],
                                        "updated": "", "count": 0, "active": None, "latest": None})
        group["count"] += 1
        if (run.get("updated") or "") > group["updated"]:
            group["updated"] = run.get("updated") or ""
            group["latest"] = {"task": str(run.get("task") or "").split("\n")[0][:160], "status": run["status"],
                               "kind": run.get("kind", "review")}
        if run["status"] in ("drafting", "revising", "awaiting_review", "discussing", "unverified", "paused",
                             "interrupted", "conflict", "failed") and run.get("kind", "review") != "conversation" \
                or run["status"] == "discussing":
            group["active"] = run["status"]
    return sorted(groups.values(), key=lambda g: g["updated"], reverse=True)
