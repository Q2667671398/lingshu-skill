import io
p = "scripts/cli.py"
s = io.open(p, encoding="utf-8").read()
OLD = '''            results = recall(query, _fetch_k, include_archive=args.include_archive,
                             mode=args.mode, with_evidence=args.evidence,
                             since=_since, until=_until,
                             project=(getattr(args, "project", "") or "").strip() or None, agent_id=(getattr(args, "agent_id", "") or "").strip() or None)'''
NEW = '''            results = recall(query, _fetch_k, include_archive=args.include_archive,
                             mode=args.mode, with_evidence=args.evidence,
                             since=_since, until=_until,
                             history=bool(getattr(args, "history", False)),
                             project=(getattr(args, "project", "") or "").strip() or None, agent_id=(getattr(args, "agent_id", "") or "").strip() or None)'''
assert OLD in s, "未找到 recall 调用"
s = s.replace(OLD, NEW, 1)
io.open(p, "w", encoding="utf-8", newline="").write(s)
print("已接线")
