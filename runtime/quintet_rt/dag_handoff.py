"""Worker handoffs and prompts for native and runtime stages."""
import os
import shlex
import textwrap

from . import notify, worktrees


def _upstream_records(doc, stream):
    recs = []
    for kind in ("depends", "read_depends"):
        edge = "depends" if kind == "depends" else "read_depends"
        for up_id in stream[kind]:
            up = doc["streams"][up_id]
            ref = up.get("ref") or (
                ("%s@%s" % (up["branch"], doc["base"]["sha"])) if up.get("branch") else doc["base"]["ref"]
            )
            dstat = ""
            if up.get("head") and up["head"] != doc["base"]["sha"]:
                dstat = worktrees.diff_stat(doc["repo"], doc["base"]["sha"], up["head"])
            recs.append({
                "id": up_id,
                "edge": edge,
                "ref": ref,
                "verdict": up.get("evidence_status"),
                "diff_stat": dstat,
                "result_text": up.get("result_text"),
            })
    return recs


def build_handoff(doc, stream_id, stage):
    base_ref = doc["base"]["ref"]
    if stage == "combined":
        integration = doc.get("integration")
        if not integration or integration["status"] not in ("prepared", "PASS") or not integration["input_refs"]:
            raise ValueError("prepare the integration checkout with task land first")
        inputs = []
        for sid in doc["order"]:
            ref = integration["input_refs"][sid]
            _, head = worktrees.parse_branch_ref(ref)
            s = doc["streams"][sid]
            inputs.append({
                "id": sid,
                "edge": "join",
                "ref": ref,
                "verdict": s["evidence_status"] if s["ref"] == ref else None,
                "diff_stat": worktrees.diff_stat(doc["repo"], doc["base"]["sha"], head),
                "result_text": s["result_text"] if s["ref"] == ref else None,
            })
        return notify.build_handoff_brief(
            "integration", base_ref, owned=(), read_paths=(),
            upstream_records=inputs,
            base_brief=(doc.get("combined_brief", "") + "\n\n") +
                       "Run the separate combined checks in %s and report commands and results. "
                       "Use BASE %s and the listed input refs in your verdict."
                       % (integration["worktree"], doc["base"]["sha"]),
            stage="combined", integration_ref=integration["ref"],
            checkout="%s (%s)" % (integration["worktree"], integration["branch"]),
        )
    if stream_id not in doc["streams"]:
        raise ValueError("unknown stream %r in task %s" % (stream_id, doc["tid"]))
    s = doc["streams"][stream_id]
    ups = _upstream_records(doc, s)
    if stage == "vera":
        reviewed_ref = s["ref"]
        _, head = worktrees.parse_branch_ref(reviewed_ref)
        self_rec = [{
            "id": stream_id,
            "edge": "review_target",
            "ref": reviewed_ref or "pending Felix ownership check",
            "diff_stat": worktrees.diff_stat(doc["repo"], doc["base"]["sha"], head) if head else "",
            "result_text": s.get("result_text"),
        }]
        active = s.get("active_session") or {}
        checkout = active.get("review_worktree") or s["worktree"]
        branch = s["branch"] if checkout == s["worktree"] else "detached"
        if checkout != s["worktree"] and active.get("review_candidate"):
            branch += " at " + active["review_candidate"]
        base_brief = (s.get("vera_brief") or s["brief"]) + (
            "\n\nRun the acceptance checks in %s and report commands and results. "
            "Use the reviewed stream REF and bare BASE %s in your verdict." % (checkout, doc["base"]["sha"]))
        ownership = s.get("ownership_evidence") or {}
        base_sha = doc["base"]["sha"]
        if ownership.get("ref") == reviewed_ref and ownership.get("base") == base_sha and ownership.get("checks"):
            base_brief += ("\n\n### Mechanical Ownership Evidence\n"
                           "Observed by the runtime for REF %s and BASE %s. Use these results for the ownership review."
                           % (reviewed_ref, base_sha))
            for check in ownership["checks"]:
                transcript = "%s\nExit status %d\n%s" % (shlex.join(check["argv"]), check["rc"], check["summary"])
                base_brief += "\n\n" + textwrap.indent(transcript, "    ")
        else:
            base_brief += "\n\nRuntime ownership evidence is unavailable for the reviewed REF and BASE."
        return notify.build_handoff_brief(
            stream_id, base_ref, owned=s["write"], read_paths=s["read"],
            upstream_records=self_rec + ups, base_brief=base_brief, stage="vera",
            checkout="%s (%s)" % (checkout, branch),
        )
    base_brief = s.get("brief") or ""
    if s.get("last_error"):
        base_brief = (base_brief + "\n\n### Prior Failure to Repair\n" + s["last_error"]).strip()
    return notify.build_handoff_brief(
        stream_id, base_ref, owned=s["write"], read_paths=s["read"],
        upstream_records=ups, base_brief=base_brief, stage="felix",
        checkout="%s (%s)" % (s["worktree"], s["branch"]),
    )


def native_handoffs(doc):
    handoffs = []
    for sid in doc["order"]:
        s = doc["streams"][sid]
        act = s.get("active_session")
        if not act or act["session_id"] or act.get("dispatch_pending"):
            continue
        stage = act["stage"]
        handoffs.append({
            "stream": sid, "stage": stage, "worktree": act["review_worktree"] or s["worktree"],
            "branch": s["branch"], "ref": s["ref"], "base": doc["base"]["sha"], "owned": s["write"],
            "attempt": act["attempt"], "verified_against": s["pending_verified_against"],
            "brief": build_handoff(doc, sid, stage),
        })
    return handoffs


def supervisor_prompt(root, role, access, stream, owned, brief):
    prof = os.path.join(root, "agents", role + ".md")
    with open(prof, encoding="utf-8") as f:
        profile = f.read().strip()
    rule = ("write access, limited to the owned paths: " + (", ".join(owned) or "(none declared)")
            if access == "write" else "read-only: you must not modify any file")
    return ("# Quintet worker session\nRole: %s\nAccess: %s\nStream: %s\n"
            "You are a worker: do not delegate, spawn subagents, or run quintet-rt.\n\n"
            "## Role profile\n%s\n\n## Brief\n%s\n" % (role, rule, stream or "-", profile, brief))
