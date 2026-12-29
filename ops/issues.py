#!/usr/bin/env python3
"""Unified 4D GitHub Issue workflow, auto-enveloped create, CP1-CP4 evidence tx, and schedule gate CLI."""
from __future__ import annotations
import argparse, json, os, re, signal, subprocess, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
fcntl: Any = __import__("fcntl") if os.name != "nt" else None
pwd: Any = __import__("pwd") if os.name != "nt" else None
REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir) if (pwd is not None and hasattr(os, "getuid")) else Path.home()
HUB_SCRIPTS = REAL_HOME / "Projects/.agents/skills/code-review/scripts"
if HUB_SCRIPTS.is_dir() and str(HUB_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(HUB_SCRIPTS))
try:
    import issue_burnin as _ib, issue_compose as _ic, issue_tx as _itx
except ImportError:
    _ib, _ic, _itx = None, None, None
OPS_DIR = Path(__file__).resolve().parent; REPO_ROOT, CFG = OPS_DIR.parent, json.loads((OPS_DIR / "issues.json").read_text(encoding="utf-8"))
REPO, AREAS, IDEA_CFG, LABEL_SPECS = str(CFG["repo"]), tuple(CFG["areas"]), dict(CFG.get("idea") or {}), tuple(tuple(x) for x in CFG.get("label_specs", ()))
PRIORITIES, TYPES, STATUSES = ("P0", "P1", "P2", "P3"), ("type:bug", "type:feature", "type:improvement", "type:task"), ("status:ready", "status:in-progress", "status:triage", "status:needs-decision", "status:observing", "status:pending-signoff", "status:blocked")
PRIORITY_RANK, STALE_LOCK_HOURS = {name: idx for idx, name in enumerate(PRIORITIES)}, 24.0
SECTIONS = (("status:ready", "READY 可即刻领单 (schedule 绿灯)"), ("status:in-progress", "IN-PROGRESS 开发中互斥锁"), ("status:triage", "TRIAGE 待分诊取证"), ("status:needs-decision", "DECISION 待拍板分岔"), ("status:observing", "OBSERVING 运行态 72h 实机观察 (到期自动收口)"), ("status:pending-signoff", "PENDING-SIGNOFF 待人工 UI/UX 或真机签收"), ("status:blocked", "BLOCKED 外部上游挂起与自然窗口取证"))
DECISION_RE = re.compile(r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?(\*\*D\d+\b[^*\n]*\*\*|D\d+\b[^:：\n]*)(.*)$")
UPSTREAM_RE = re.compile(r"(?:https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+)|(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+))")
UPSTREAM_SECTION_RE = re.compile(r"(?ms)^#{2,3}\s*(?:上游依赖|阻塞依赖|外部依赖|Upstream(?:\s+Dependencies)?|Blocked\s+By)\s*\n(.*?)(?=^#{2,3}\s|\Z)", re.I)
UPSTREAM_LINE_RE = re.compile(r"^\s*(?:[-*]\s*(?:\[\s*\]\s*)?)?(?:depends\s+on|blocked\s+by|上游阻塞|上游依赖|依赖工单)\s*[:：]?", re.I)
UNCHECKED_BOX_RE, FORM_PRIO_RE, FORM_AREA_SEC_RE = re.compile(r"^\s*[-*]\s*\[\s\]\s+(.+)$"), re.compile(r"###\s*初始优先级\s+([\s\S]*?)(?=\n###\s|\Z)"), re.compile(r"###\s*所属模块域\s+([\s\S]*?)(?=\n###\s|\Z)")
FORM_AREA_TOKEN_RE = re.compile(rf"\b(area:(?:{'|'.join(re.escape(a.removeprefix('area:')) for a in AREAS)}))\b")
EMPTY_SEC_RE = re.compile(r"\n*#{2,3}\s+[^\n]+\n+\s*(?:_No response_|\*No response\*)\s*(?=\n+#{2,3}\s|\Z)", re.I)
def gh_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "XDG_CONFIG_HOME"}; env["GH_PROMPT_DISABLED"] = "1"
    if pwd is not None and hasattr(os, "getuid"):
        rh = str(REAL_HOME); env.update({"HOME": rh, "GH_CONFIG_DIR": os.environ.get("GH_CONFIG_DIR") or f"{rh}/.config/gh", "PATH": f"/opt/homebrew/bin:/usr/local/bin:{env.get('PATH', '/usr/bin:/bin')}"})
    return env
def kill_proc_tree(proc: subprocess.Popen[str]) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False); proc.kill()
    else:
        try: os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError: pass
    proc.wait()
def run_gh(args: list[str], timeout: int = 30, input_text: str | None = None) -> str:
    kw: dict = {"env": gh_env(), "stdin": (subprocess.PIPE if input_text is not None else subprocess.DEVNULL), "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True}
    kw.update({"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)} if os.name == "nt" else {"start_new_session": True})
    proc = subprocess.Popen(["gh", *args], **kw)
    try: out, _ = proc.communicate(input=input_text, timeout=timeout)
    except subprocess.TimeoutExpired: kill_proc_tree(proc); raise
    if proc.returncode != 0: raise RuntimeError(f"gh {' '.join(args)} failed ({proc.returncode}): {out.strip()}")
    return out.strip()
def split_dimensions(names: list[str]) -> dict[str, list[str]]:
    known = (*PRIORITIES, *TYPES, *AREAS, *STATUSES)
    return {"priority": [x for x in names if x in PRIORITIES], "type": [x for x in names if x in TYPES], "area": [x for x in names if x in AREAS], "status": [x for x in names if x in STATUSES], "unknown": [x for x in names if x not in known]}
def validate_open_issue(issue: dict) -> list[str]:
    d = split_dimensions([lbl["name"] for lbl in issue["labels"]])
    return [f"{k}={d[k]}" for k in ("priority", "type", "status") if len(d[k]) != 1] + (["missing area:*"] if not d["area"] else []) + ([f"unknown={d['unknown']}"] if d["unknown"] else [])
def extract_decisions(body: str) -> list[str]:
    raw = [f"{m.group(1).strip('* ')}: {m.group(2).strip().lstrip('：:').strip()}".rstrip(": ") for ln in (body or "").splitlines() if (m := DECISION_RE.match(ln))]; return [s[:140] + ("..." if len(s) > 140 else "") for s in raw]
def collect_line_upstreams(stripped: str, seen: list[tuple[str, int]]) -> None:
    for match in UPSTREAM_RE.finditer(stripped):
        pair = (match.group(1) or match.group(3), int(match.group(2) or match.group(4)))
        if pair[0] != REPO and pair not in seen: seen.append(pair)
def extract_upstreams(body: str) -> tuple[list[tuple[str, int]], bool]:
    text = body or ""; seen: list[tuple[str, int]] = []
    for line in [ln for sec in UPSTREAM_SECTION_RE.finditer(text) for ln in sec.group(1).splitlines()] + [ln for ln in text.splitlines() if UPSTREAM_LINE_RE.match(ln)]:
        if not ((s := line.strip()).startswith(">") or s.startswith("- [x]") or "已关闭" in s): collect_line_upstreams(s, seen)
    return seen, any((b := UNCHECKED_BOX_RE.match(ln)) and not UPSTREAM_RE.search(b.group(1)) for ln in text.splitlines())
def sort_key(issue: dict) -> tuple[int, int]:
    return (min((PRIORITY_RANK[l["name"]] for l in issue["labels"] if l["name"] in PRIORITY_RANK), default=99), issue["number"])
def has_label(issue: dict, name: str) -> bool: return any(lbl["name"] == name for lbl in issue["labels"])
def fetch_open_issues() -> list[dict]:
    pages = json.loads(run_gh(["api", "--paginate", "--slurp", f"repos/{REPO}/issues?state=open&per_page=100"]))
    return sorted([{"number": x["number"], "title": x["title"], "labels": x["labels"], "body": x.get("body") or "", "url": x["html_url"], "updatedAt": x["updated_at"]} for page in pages for x in page if "pull_request" not in x and "[Push Review 台账]" not in (x.get("title") or "")], key=sort_key)
def normalize_prefixed(val: str, prefix: str, allowed: tuple[str, ...]) -> str:
    full = val if val.startswith(f"{prefix}:") else f"{prefix}:{val}"
    if full not in allowed: raise SystemExit(f"Invalid {prefix}: {val} (allowed: {', '.join(allowed)}; run `python3 ops/issues.py schema`)")
    return full
def normalize_areas(val: str) -> tuple[str, ...]: return tuple(normalize_prefixed(x.strip(), "area", AREAS) for x in val.split(",") if x.strip())
def live_issue_labels(num: int) -> set[str]: return {lbl["name"] for lbl in json.loads(run_gh(["issue", "view", str(num), "--repo", REPO, "--json", "labels"]))["labels"]}
def apply_atomic_labels(num: int, priority: str = "", issue_type: str = "", status: str = "", areas: tuple[str, ...] = ()) -> list[str]:
    if priority and priority not in PRIORITIES: raise SystemExit(f"Invalid priority: {priority} (allowed: {', '.join(PRIORITIES)})")
    cur = live_issue_labels(num)
    tgt = ((cur - set(PRIORITIES)) | {priority}) if priority else set(cur)
    tgt = ((tgt - set(TYPES)) | {normalize_prefixed(issue_type, "type", TYPES)}) if issue_type else tgt
    tgt = ((tgt - set(STATUSES)) | {normalize_prefixed(status, "status", STATUSES)}) if status else tgt
    tgt = ((tgt - set(AREAS)) | set(areas)) if areas else tgt
    add, rem = sorted(tgt - cur), sorted(cur - tgt)
    if add or rem: run_gh(["issue", "edit", str(num), "--repo", REPO, *[x for l in add for x in ("--add-label", l)], *[x for l in rem for x in ("--remove-label", l)]])
    return sorted(tgt)
def try_claim_ready_issue(num: int) -> bool:
    lock_path = Path(tempfile.gettempdir()) / f"ops-issues-{REPO.replace('/', '-')}.lock"
    with lock_path.open("a", encoding="utf-8") as lh:
        if fcntl is not None: fcntl.flock(lh, fcntl.LOCK_EX)
        cur = live_issue_labels(num)
        if "status:ready" not in cur or "status:in-progress" in cur: return False
        stale = sorted((cur & set(STATUSES)) - {"status:in-progress"})
        run_gh(["issue", "edit", str(num), "--repo", REPO, "--add-label", "status:in-progress", *[x for s in stale for x in ("--remove-label", s)]])
        return (live_issue_labels(num) & set(STATUSES)) == {"status:in-progress"}
def parse_csv_set(raw: str, prefix: str = "", upper: bool = False) -> set[str]:
    toks = [(t.strip().upper() if upper else t.strip().lower()) for t in raw.split(",") if t.strip()]; return {(t if not prefix or t.startswith(prefix) else f"{prefix}{t}") for t in toks}
def match_issue_filters(i: dict, prios: set[str], statuses: set[str], types: set[str], areas: set[str], origin: str, q_lc: str) -> bool:
    names, p_names, is_pr_rev = {l["name"].lower() for l in i["labels"]}, {l["name"].upper() for l in i["labels"]}, i["title"].lstrip().startswith("[Push Review")
    if (prios and not (p_names & prios)) or (statuses and not (names & statuses)) or (types and not (names & types)) or (areas and not (names & areas)): return False
    if (origin == "manual" and is_pr_rev) or (origin == "push-review" and not is_pr_rev): return False
    return (not q_lc) or (q_lc in f"#{i['number']} {' '.join(names)} {i['title']}".lower())
def cmd_init_labels(_args: argparse.Namespace) -> None:
    for name, color, desc in LABEL_SPECS: run_gh(["label", "create", name, "--repo", REPO, "--color", color, "--description", desc, "--force"])
    print(f"已同步 {len(LABEL_SPECS)} 个四维正交标签至 {REPO}。")
def cmd_schema(args: argparse.Namespace) -> None:
    if _ic is None: return print(json.dumps({"repo": REPO, "areas": AREAS, "priorities": PRIORITIES, "types": TYPES, "statuses": STATUSES}, ensure_ascii=False, indent=2))
    try: sc = _ic.build_repo_schema(REPO_ROOT, CFG, args.type)
    except ValueError as exc: raise SystemExit(str(exc)) from exc
    print(json.dumps(sc, ensure_ascii=False, indent=2) if args.json else _ic.format_schema_markdown(sc))
def print_bucket(st: str, hdr: str, bucket: list[dict]) -> None:
    print(f"\n[{hdr}] ({len(bucket)})")
    for i in bucket:
        d = split_dimensions([l["name"] for l in i["labels"]])
        print(f"  #{i['number']:<3} [{(d['priority'] or ['P?'])[0]}][{(d['type'] or ['?'])[0].removeprefix('type:')}][{','.join(a.removeprefix('area:') for a in d['area'])}] {i['title']}")
        for dl in (extract_decisions(i["body"]) if st == "status:needs-decision" else ()): print(f"       -> {dl}")
def cmd_board(args: argparse.Namespace) -> None:
    all_open = fetch_open_issues(); bad = {i["number"]: v for i in all_open if (v := validate_open_issue(i))}
    prios, sts, tps, ars = parse_csv_set(args.priority, upper=True), parse_csv_set(args.status, "status:"), parse_csv_set(args.issue_type, "type:"), parse_csv_set(args.area, "area:")
    issues = [i for i in all_open if match_issue_filters(i, prios, sts, tps, ars, args.origin, args.search.strip().lower())]
    issues = issues[:args.limit] if args.limit > 0 else issues
    if args.json: return print(json.dumps({"repo": REPO, "issues": issues, "violations": bad}, ensure_ascii=False, indent=2))
    print(f"{REPO} Open Issues: {len(issues)}/{len(all_open)} | 4D Schema Audit: {'PASS' if not bad else f'WARN ({bad})'}")
    for st, hdr in SECTIONS:
        if bucket := [i for i in issues if has_label(i, st)]: print_bucket(st, hdr, bucket)
def cmd_decisions(_args: argparse.Namespace) -> None:
    for i in [x for x in fetch_open_issues() if has_label(x, "status:needs-decision")]:
        print(f"#{i['number']} {i['title']} ({i['url']})")
        for dl in extract_decisions(i["body"]): print(f"  - {dl}")
def cmd_decide(args: argparse.Namespace) -> None:
    fs = normalize_prefixed(args.status, "status", STATUSES); cmt = f"[static-only] {args.comment}" if args.static_only and "[static-only]" not in args.comment else args.comment
    if _itx is not None: _itx.cli_enforce_gate(REPO_ROOT, REPO, run_gh, args.number, target_status=fs, extra_comment=cmt, static_only=args.static_only)
    run_gh(["issue", "comment", str(args.number), "--repo", REPO, "--body", cmt]); print(f"已更新 #{args.number} -> {apply_atomic_labels(args.number, status=fs)}")
def cmd_idea(args: argparse.Namespace) -> None:
    raw, scope = args.text.strip(), str(IDEA_CFG.get("scope") or REPO.split("/", 1)[-1])
    area_csv = ",".join(normalize_areas(args.area)) if args.area else str(IDEA_CFG.get("area") or AREAS[0])
    body = f"### 所属模块域\n{area_csv}\n\n### 核销清单与解锁条件\n- [ ] {IDEA_CFG.get('prompt') or '分诊原始闪念并收敛可执行方案：'}\n\n{raw}\n"
    print(run_gh(["issue", "create", "--repo", REPO, "--title", f"idea({scope}): {raw.splitlines()[0][:72]}", "--label", f"{args.priority},type:task,{area_csv},status:triage", "--body", body]))
def cmd_next(args: argparse.Namespace) -> None:
    ready = [i for i in fetch_open_issues() if has_label(i, "status:ready") and sort_key(i)[0] <= PRIORITY_RANK[args.max_priority]]
    if not ready: return print("当前无满足条件的 status:ready 工单。")
    if not args.claim: return print(run_gh(["issue", "view", str(ready[0]["number"]), "--repo", REPO, "--comments"]))
    for cand in ready:
        if try_claim_ready_issue(cand["number"]):
            return print(f"已认领 #{cand['number']} 并切换互斥门禁 -> status:in-progress\n{run_gh(['issue', 'view', str(cand['number']), '--repo', REPO, '--comments'])}")
    print("当前无满足条件的 status:ready 工单（候选工单已被并发认领）。")
def write_cleaned_body(num: int, cleaned: str) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as tf: tf.write(cleaned + "\n"); tmp_p = Path(tf.name)
    try: run_gh(["issue", "edit", str(num), "--repo", REPO, "--body-file", str(tmp_p)])
    finally: tmp_p.unlink(missing_ok=True)
def sync_single_form_issue(i: dict, apply_changes: bool) -> None:
    d, body = split_dimensions([l["name"] for l in i["labels"]]), i["body"] or ""
    pm, am = FORM_PRIO_RE.search(body), FORM_AREA_SEC_RE.search(body)
    ph = re.search(r"\b(P[0-3])\b", pm.group(1)) if pm else None
    prio, areas = (ph.group(1) if (ph and not d["priority"]) else ""), (tuple(dict.fromkeys(FORM_AREA_TOKEN_RE.findall(am.group(1)))) if (am and not d["area"]) else ())
    cleaned = EMPTY_SEC_RE.sub("", body).strip()
    if (prio or areas or (cleaned and cleaned != body.strip())) and apply_changes:
        if prio or areas: print(f"Form Sync #{i['number']} -> {apply_atomic_labels(i['number'], priority=prio, areas=areas)}")
        if cleaned and cleaned != body.strip(): write_cleaned_body(i["number"], cleaned)
def check_stale_locks(issues: list[dict], apply_fix: bool) -> None:
    in_prog = [i for i in issues if has_label(i, "status:in-progress")]
    prs = json.loads(run_gh(["pr", "list", "--repo", REPO, "--state", "open", "--limit", "50", "--json", "number,title,body,headRefName"])) if in_prog else []
    for issue in in_prog:
        hrs = (datetime.now(timezone.utc) - datetime.fromisoformat(issue["updatedAt"].replace("Z", "+00:00"))).total_seconds() / 3600.0
        pat = re.compile(rf"(?:#|issue[-_/]?){issue['number']}\b", re.I)
        if not (any(pat.search(f"{p['title']} {p['headRefName']} {p.get('body') or ''}") for p in prs) or hrs < STALE_LOCK_HOURS):
            print(f"Stale Lock #{issue['number']}: idle={hrs:.1f}h -> {apply_atomic_labels(issue['number'], status='status:ready') if apply_fix else 'dry-run'}")
def check_blocked_issue(issue: dict, apply_unlock: bool) -> None:
    refs, has_local_pending = extract_upstreams(issue["body"])
    if not refs: return print(f"Blocked #{issue['number']}: 外部条件或实机触发等待中 ({issue['title']})")
    states = [(s, n, json.loads(run_gh(["api", f"repos/{s}/issues/{n}"]))["state"]) for s, n in refs]
    summary = ", ".join(f"{s}#{n}={st}" for s, n, st in states); print(f"Blocked #{issue['number']}: 上游状态 [{summary}]")
    if not has_local_pending and apply_unlock and all(st == "closed" for _, _, st in states):
        apply_atomic_labels(issue["number"], status="status:ready")
        run_gh(["issue", "comment", str(issue["number"]), "--repo", REPO, "--body", f"巡检检测到显式声明的上游阻塞工单已全部关闭（{summary}），门禁自动切换为 `status:ready`。"])
def cmd_patrol(args: argparse.Namespace) -> None:
    issues = fetch_open_issues()
    for i in issues:
        sync_single_form_issue(i, args.apply)
        if _ic is not None and has_label(i, "type:bug") and not any(has_label(i, s) for s in ("status:triage", "status:observing", "status:pending-signoff")) and not _ic.has_runtime_evidence(i["body"], i["number"]):
            print(f"Pending Evidence #{i['number']}: 待补实机日志或 `python3 ops/issues.py attach {i['number']} <文件>` ({i['title']})")
    check_stale_locks(issues, args.apply)
    if _ib is not None: _ib.patrol_repo_observing(REPO, issues, run_gh, apply_changes=args.apply, hours=getattr(args, "burnin_hours", 72.0))
    for i in [x for x in issues if has_label(x, "status:blocked")]: check_blocked_issue(i, args.apply)
def cmd_set(args: argparse.Namespace) -> None:
    fs = normalize_prefixed(args.status, "status", STATUSES) if args.status else ""
    if _itx is not None and _itx.cli_enforce_gate(REPO_ROOT, REPO, run_gh, args.number, target_type=args.type, target_status=fs, static_only=args.static_only):
        run_gh(["issue", "comment", str(args.number), "--repo", REPO, "--body", "[static-only] 纯静态代码缺陷豁免实机运行证据门禁。"])
    print(f"#{args.number} -> {apply_atomic_labels(args.number, priority=args.priority, issue_type=args.type, status=fs, areas=normalize_areas(args.area) if args.area else ())}")
def cmd_create(args: argparse.Namespace) -> None:
    if _itx is not None: return print(_itx.cli_create(REPO_ROOT, CFG, args))
    ft, fs, fa = normalize_prefixed(args.type or "task", "type", TYPES), normalize_prefixed(args.status or "triage", "status", STATUSES), normalize_areas(args.area or AREAS[0])
    body = sys.stdin.read() if args.body_file == "-" else (Path(args.body_file).read_text(encoding="utf-8") if args.body_file else (args.body or args.note))
    print(run_gh(["issue", "create", "--repo", REPO, "--title", args.title, "--label", ",".join([args.priority or "P2", ft, *fa, fs]), "--body", body]))
def cmd_attach(args: argparse.Namespace) -> None:
    if _itx is None: raise SystemExit("当前环境未挂载 code-review/scripts/issue_tx.py。")
    print(_itx.cli_attach(REPO_ROOT, REPO, args))
def cmd_resume(args: argparse.Namespace) -> None:
    if _itx is None: raise SystemExit("当前环境未挂载 code-review/scripts/issue_tx.py。")
    res = _itx.drain_pending_issue_txs(force=True); print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else f"待续传工单事务处理完成: completed={res['completed']}/{res['processed']}, remaining={res['remaining']}")
    if not res["ok"]: raise SystemExit(1)
def cmd_close(args: argparse.Namespace) -> None:
    cmt = f"[static-only] {args.comment}".strip() if args.static_only and "[static-only]" not in (args.comment or "") else args.comment
    if args.reason == "completed" and _itx is not None: _itx.cli_enforce_gate(REPO_ROOT, REPO, run_gh, args.number, extra_comment=cmt, static_only=args.static_only, closing_completed=True)
    stale = sorted(live_issue_labels(args.number) & set(STATUSES))
    out = run_gh(["issue", "close", str(args.number), "--repo", REPO, "--reason", args.reason, *(["--comment", cmt] if cmt else [])])
    if stale: run_gh(["issue", "edit", str(args.number), "--repo", REPO, *[x for s in stale for x in ("--remove-label", s)]])
    print(out)
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__); sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-labels", help="初始化或同步本仓四维正交标签").set_defaults(func=cmd_init_labels)
    sc = sub.add_parser("schema", help="离线输出本仓模块域白名单与工单模板骨架"); sc.add_argument("--type", default=""); sc.add_argument("--json", action="store_true"); sc.set_defaults(func=cmd_schema)
    b = sub.add_parser("board", help="四维门禁总览、分类筛选与结构自检")
    for flg, dst in (("--status", "status"), ("--priority", "priority"), ("--type", "issue_type"), ("--area", "area"), ("--search", "search")):
        b.add_argument(*((["-q", flg] if flg == "--search" else [flg])), dest=dst, default="")
    b.add_argument("--origin", default="all", choices=("all", "manual", "push-review")); b.add_argument("--limit", type=int, default=0); b.add_argument("--json", action="store_true"); b.set_defaults(func=cmd_board)
    sub.add_parser("decisions", help="汇总全部待人工拍板的 D1..Dn 事项").set_defaults(func=cmd_decisions)
    dc = sub.add_parser("decide", help="写入拍板评论并切换门禁状态"); dc.add_argument("number", type=int); dc.add_argument("--comment", required=True); dc.add_argument("--status", default="ready"); dc.add_argument("--static-only", action="store_true"); dc.set_defaults(func=cmd_decide)
    id_p = sub.add_parser("idea", help="1 秒快速写入单句闪念入池"); id_p.add_argument("text"); id_p.add_argument("--area", default=""); id_p.add_argument("--priority", default="P3", choices=PRIORITIES); id_p.set_defaults(func=cmd_idea)
    nx = sub.add_parser("next", help="读取或原子认领最高优先级 status:ready 工单"); nx.add_argument("--claim", action="store_true"); nx.add_argument("--max-priority", default="P3", choices=PRIORITIES); nx.set_defaults(func=cmd_next)
    pt = sub.add_parser("patrol", help="表单同步、死锁回收、缺证提示、72h观察期收口与上游解锁巡检"); pt.add_argument("--apply", action="store_true"); pt.add_argument("--burnin-hours", type=float, default=72.0); pt.set_defaults(func=cmd_patrol)
    st = sub.add_parser("set", help="原子更新工单四维标签"); st.add_argument("number", type=int); st.add_argument("--priority", default="", choices=("", *PRIORITIES)); st.add_argument("--type", default=""); st.add_argument("--status", default=""); st.add_argument("--area", default=""); st.add_argument("--static-only", action="store_true"); st.set_defaults(func=cmd_set)
    cr = sub.add_parser("create", help="自动套壳、推断四维标签并执行 CP1-CP4 建单留证事务"); cr.add_argument("--spec", default=""); cr.add_argument("--title", default=""); cr.add_argument("--priority", default="", choices=("", *PRIORITIES)); cr.add_argument("--type", default=""); cr.add_argument("--area", default=""); cr.add_argument("--status", default="")
    for flg in ("--body", "--body-file", "--note", "--note-file", "--plan", "--plan-file", "--files"): cr.add_argument(flg, default="")
    cr.add_argument("--evidence", nargs="*", default=[]); cr.add_argument("--redact", action="store_true"); cr.add_argument("--static-only", action="store_true"); cr.set_defaults(func=cmd_create)
    at = sub.add_parser("attach", help="向既有工单增量追证实机日志与图片并刷新正文证据表"); at.add_argument("number", type=int); at.add_argument("files", nargs="+"); at.add_argument("--note", default=""); at.add_argument("--redact", action="store_true"); at.set_defaults(func=cmd_attach)
    rs = sub.add_parser("resume", help="断点续传本地挂起的建单与留证检查点事务"); rs.add_argument("--json", action="store_true"); rs.set_defaults(func=cmd_resume)
    cl = sub.add_parser("close", help="校验完备度、剥离活跃门禁并规范关单"); cl.add_argument("number", type=int); cl.add_argument("--reason", default="completed", choices=("completed", "not planned")); cl.add_argument("--comment", default=""); cl.add_argument("--static-only", action="store_true"); cl.set_defaults(func=cmd_close)
    return p
if __name__ == "__main__": a = build_parser().parse_args(); a.func(a)
