"""Evidence about writes by the workbench over the published revision chain."""
import re

from . import workspace


REVIEW_HINT = (
    "若有 publication_receipt，它是工作台核对本次任务写入路径和冻结版本的记录。"
    "对于仅限制本任务写入范围的条款，可引用此回执作为理由，evidence 可留空。"
    "它不证明文件内容正确，也不记录外部应用对项目的操作。"
)
_OTHER = re.compile(
    r"(?:本次(?:任务|修改|操作)?\s*)?(?:未|没有|不(?:得|要)?)(?:修改|改动|更改|写入)"
    r"(?:其他(?:任何)?|任何其他|其余(?:任何)?)文件[。.]?|"
    r"(?:do not|must not) (?:modify|change|edit) any other files?[.!]?", re.I)
_OUTSIDE = re.compile(
    r"(?:本次(?:任务)?\s*)?(?:未|没有|不(?:得)?)(?:修改|改动|更改|写入)"
    r"(?:允许修改|授权|可写)范围(?:外|以外|之外)的(?:任何)?文件[。.]?")
_SCOPE_UNCERTAINTY = re.compile(
    r"(?:交付内容(?:已)?符合[^，。；\n]{1,18}，但)?"
    r"(?:(?:修改|改动|写入|变更)范围(?:仍)?(?:缺少|缺乏)(?:可核验的|可验证的|足够的|有效的)?(?:证据|依据|回执)"
    r"|(?:无法|不能)(?:确认|验证|核实|证明)(?:是否(?:还)?修改了其他文件|其他文件(?:是否|未)被?修改))"
    r"[。.]?|(?:cannot (?:confirm|verify) whether other files were (?:changed|modified))[.]?",re.I)


def receipt_for(run):
    op = run.get("operation") or {}
    if (run.get("claude_transport") != "cli" or run.get("undo_blocked") or op.get("phase") != "done"
            or run.get("revision") != workspace.revision(run["snapshot"])):
        return None
    allowed = run.get("paths") or []
    if not allowed or not all(isinstance(p,str) and p in run["snapshot"] for p in allowed):
        return None
    authors = [r for r in run.get("receipts",[]) if r.get("stage") != "review"]
    if not authors or not op.get("id") or authors[-1].get("operation_id") != op["id"]:
        return None
    prior = workspace.revision(run["original"])
    all_changes = set()
    sources = {"codex":"Codex CLI","claude":"Claude Code CLI"}
    for index, author in enumerate(authors):
        changed = author.get("changed_paths")
        if (author.get("stage") != ("draft" if index == 0 else "revise")
                or author.get("host_controlled_publication") is not True
                or author.get("provider") not in sources or author.get("source") != sources[author["provider"]]
                or author.get("baseline_revision") != prior or not isinstance(changed,list)
                or not all(isinstance(p,str) and p in allowed for p in changed)):
            return None
        all_changes.update(changed)
        prior = author.get("revision")
    if prior != run["revision"] or all_changes != set(run.get("host_paths", [])):
        return None
    return {"performed_by":"host", "scope":"workbench_writes", "revision":prior,
            "approved_paths":list(allowed), "host_paths":sorted(all_changes)}


def _scope_only(criterion, receipt):
    text = criterion.strip()
    return (_OUTSIDE.fullmatch(text) is not None
            or (len(receipt["approved_paths"]) == 1 and _OTHER.fullmatch(text) is not None))


def requires_receipt(criterion):
    return bool(_OUTSIDE.fullmatch(criterion.strip()) or _OTHER.fullmatch(criterion.strip()))


def apply(run, result, receipt):
    if not receipt:
        return
    verified = {i for i, requirement in enumerate(run["criteria"]) if _scope_only(requirement, receipt)}
    resolved = False
    rationale = "工作台已核对本次任务各版的实际写入记录，全部位于允许范围内。"
    for row in result["findings"]:
        if type(row.get("criterion")) != int or row["criterion"] not in verified:
            continue
        if (row.get("type") == "coverage" and row.get("status") in ("met","unknown")
                and isinstance(row.get("reason"),str) and row["reason"].strip()):
            row.update(decision="met", rationale=rationale, verification=receipt)
            resolved = True
        elif (row.get("type") == "finding" and row.get("kind")=="uncertain" and row["decision"]=="unverified"
              and row.get("expected")==row.get("requirement") and not row.get("sources")
              and (not row.get("path") or row.get("path") in receipt["approved_paths"])):
            issue = str(row.get("issue") or "")
            if _SCOPE_UNCERTAINTY.fullmatch(issue.strip()):
                row.update(decision="dismissed", rationale=rationale, verification=receipt)
                resolved = True
    if (resolved and result["action"]=="unverified" and not result.get("instructions") and
            all(r.get("decision") in ("met","optional","dismissed") for r in result["findings"])):
        result["action"] = "pass"
