"""Task spec validation and dependency ordering."""
from . import gates, worktrees


def _topo_sort(streams):
    by_id = {s["id"]: s for s in streams}
    visited = {}
    order = []
    for root in streams:
        root_id = root["id"]
        if visited.get(root_id) == "done":
            continue
        path = [root_id]
        visited[root_id] = "active"
        frames = [(root_id, iter(list(by_id[root_id].get("depends") or ())
                                 + list(by_id[root_id].get("read_depends") or ())))]
        while frames:
            sid, deps = frames[-1]
            try:
                up = next(deps)
            except StopIteration:
                frames.pop()
                path.pop()
                visited[sid] = "done"
                order.append(sid)
                continue
            st = visited.get(up)
            if st == "done":
                continue
            if st == "active":
                raise ValueError("dependency cycle: %s -> %s" % (" -> ".join(path), up))
            visited[up] = "active"
            path.append(up)
            frames.append((up, iter(list(by_id[up].get("depends") or ())
                                    + list(by_id[up].get("read_depends") or ()))))
    return order


def validate_spec(spec):
    """Validate task spec dict and return (normalized_streams, topo_order)."""
    raw_streams = spec.get("streams")
    if not isinstance(raw_streams, list) or not raw_streams:
        raise ValueError("task spec must contain a non-empty 'streams' list")

    seen = set()
    streams = []
    for raw in raw_streams:
        if not isinstance(raw, dict):
            raise ValueError("each stream must be an object")
        sid = worktrees.placement_rules.stream_id(raw.get("id"))
        for field in ("worktree", "branch"):
            if field in raw and raw[field] is not None and (not isinstance(raw[field], str) or not raw[field]):
                raise ValueError("stream %s: %s must be a nonempty string" % (sid, field))
        if sid in seen:
            raise ValueError("duplicate stream id %r" % (sid,))
        seen.add(sid)
        for key in ("write", "read", "depends", "read_depends"):
            values = raw.get(key, [])
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                raise ValueError("stream %s: %s must be an array of strings" % (sid, key))
        if raw.get("verify") is not None and not isinstance(raw["verify"], bool):
            raise ValueError("stream %s: verify must be a boolean" % sid)
        write = [gates.normalize_pattern(w) for w in (raw.get("write") or ())]
        if not write:
            raise ValueError("stream %s requires at least one 'write' path pattern" % sid)
        read = [gates.normalize_pattern(r) for r in (raw.get("read") or ())]
        depends = list(raw.get("depends") or ())
        read_depends = list(raw.get("read_depends") or ())
        if read_depends and not read:
            raise ValueError("stream %s: read_depends requires non-empty 'read' paths" % sid)
        overlap_edges = set(depends) & set(read_depends)
        if overlap_edges:
            raise ValueError("stream %s: edges declared as both depends and read_depends: %s" % (sid, sorted(overlap_edges)))
        for key in ("route", "route_vera"):
            if raw.get(key) not in (None, "auto", "runtime", "native"):
                raise ValueError("stream %s: invalid %s" % (sid, key))
        streams.append({
            "id": sid,
            "brief": raw.get("brief") or "",
            "vera_brief": raw.get("vera_brief") or "",
            "write": write,
            "read": read,
            "depends": depends,
            "read_depends": read_depends,
            "route": raw.get("route") or "auto",
            "route_vera": raw.get("route_vera") or "auto",
            "verify": raw.get("verify"),
            "worktree": raw.get("worktree"),
            "branch": raw.get("branch"),
        })

    by_id = {s["id"]: s for s in streams}
    for s in streams:
        for kind in ("depends", "read_depends"):
            for up in s[kind]:
                if up not in by_id:
                    raise ValueError("stream %s: unknown %s target %r" % (s["id"], kind, up))
                if up == s["id"]:
                    raise ValueError("stream %s cannot depend on itself" % s["id"])

    # Disjoint write/write and declared read/write checks matching check-graph.sh.
    for i in range(len(streams)):
        a = streams[i]
        for j in range(i + 1, len(streams)):
            b = streams[j]
            for wa in a["write"]:
                for wb in b["write"]:
                    if gates.patterns_overlap(wa, wb):
                        raise ValueError("write/write overlap between %s (%s) and %s (%s)" % (a["id"], wa, b["id"], wb))
    for s in streams:
        declared = set(s["depends"]) | set(s["read_depends"])
        for writer in streams:
            if writer["id"] == s["id"] or writer["id"] in declared:
                continue
            for rp in s["read"]:
                for wp in writer["write"]:
                    if gates.patterns_overlap(rp, wp):
                        raise ValueError(
                            "read/write overlap without dependency: %s reads %r overlapping %s write %r"
                            % (s["id"], rp, writer["id"], wp)
                        )

    order = _topo_sort(streams)
    return streams, order
