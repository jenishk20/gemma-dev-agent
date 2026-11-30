"""Turn public SWE-smith runs (SWE-bench/SWE-smith-trajectories, split "tool", MIT) into fine-tuning examples
in exactly the format of training/build_sft.py, i.e. as if our agent had made them on Kaggle.

SWE-smith runs were made by SWE-agent (Claude 3.7 Sonnet) with two tools, `bash` and `str_replace_editor`,
in /testbed. Each step becomes one of our tools, with a result shaped like our tool's result:
  bash                          -> run_command   {"status","stdout","stderr","exit_code"}
  str_replace_editor view file  -> read_file     (150-line cap, no line numbers, total_lines, is_truncated)
  str_replace_editor view dir   -> run_command   find <dir> -maxdepth 2
  str_replace_editor create     -> write_file
  str_replace_editor str_replace-> edit_file     (diff of the replaced lines)
  submit                        -> submit_patch  (the run is cut at the first submit)
Runs with `insert` / `undo_edit` are skipped. /testbed becomes /workspace. The model's text before each
action becomes its thinking (reasoning_content), as in our own runs.

The system prompt, task message and tool list are copied from one of our real examples (--like), so the
model sees what it sees on Kaggle; the task message gets this run's repo, issue text and an 8-minute clock.

Kept: resolved runs with at most --max-calls tool calls, from repos not in our 29 test tasks' repos,
at most --per-repo per repo.

    python training/build_sft_swesmith.py --parquet $GDA_ROOT/data/swesmith/tool-*.parquet \
        --like $GDA_ROOT/data/sft/e4b_from31b_v1.jsonl --out $GDA_ROOT/data/sft/swesmith_v1.jsonl
"""
import argparse
import ast
import difflib
import json
import random
import re
import uuid
from collections import Counter, defaultdict
from pathlib import Path

EXCLUDE_REPOS = ("fastapi", "httpx", "requests", "rich")   # the repos of our test tasks
STDOUT_CAP = 5000                                           # "Command output limit: 5000 characters"
VIEW_LINES, VIEW_CHARS = 150, 10000                         # read_file limits


class Skip(Exception):
    pass


def parse(v):
    """Fields come as lists/dicts, JSON text, or Python-repr text."""
    if v is None or isinstance(v, (list, dict)):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        try:
            return ast.literal_eval(v)
        except (ValueError, SyntaxError):
            return v


def text_of(content):
    content = parse(content)
    if isinstance(content, list):
        return "".join(c.get("text", "") for c in content if isinstance(c, dict))
    return content or ""


def ws(s):
    return s.replace("/testbed", "/workspace")


def rel(path):
    p = path.replace("/testbed/", "").replace("/testbed", ".")
    return p or "."


def call(name, args):
    return {"type": "function", "id": f"call-{uuid.uuid4()}", "function": {"name": name, "arguments": json.dumps(args)}}


def ok(**kw):
    return json.dumps({"status": "ok", **kw})


def observation(text):
    text = re.sub(r"^OBSERVATION:\n?", "", text.replace("\r\n", "\n").replace("\r", "\n"))
    return "" if text.startswith("Your command ran successfully and did not produce any output") else text


def cap(s, n=STDOUT_CAP):
    return s if len(s) <= n else s[:n] + "\n... [output truncated]"


def convert_step(name, args, obs, patch):
    """One SWE-agent action + its observation -> (our tool call, our tool result text)."""
    if name == "bash":
        return call("run_command", {"command": ws(args["command"])}), \
            ok(stdout=cap(ws(obs)), stderr="", exit_code=0)
    if name == "submit":
        files = len(set(re.findall(r"^diff --git a/(\S+)", patch or "", re.M)))
        return call("submit_patch", {}), ok(patch_size=len(patch or ""), files_changed=max(files, 1))
    if name != "str_replace_editor":
        raise Skip(f"tool {name}")
    cmd, path = args.get("command"), rel(args.get("path", ""))
    if cmd == "view":
        if obs.startswith("Here's the files and directories"):
            listing = "\n".join(ws(l).strip() for l in obs.splitlines()[1:] if l.strip())
            return call("run_command", {"command": f"find {path} -maxdepth 2 -not -path '*/.*' | sort"}), \
                ok(stdout=cap(listing), stderr="", exit_code=0)
        m = re.match(r"Here's the result of running `cat -n` on [^\n]*:\n", obs)
        big = re.match(r"<NOTE>This file is too large.*?</NOTE>\n", obs, re.S)    # outline of a big file
        body = obs[m.end():] if m else obs[big.end():] if big else None
        rows = [re.match(r"^\s*(\d+)[\t ]?(.*)$", l) for l in (body or "").splitlines()]
        rows = [(int(r.group(1)), r.group(2)) for r in rows if r]
        rng = args.get("view_range")
        if not rows:                                   # e.g. an invalid view_range: our tool reports an error
            a = {"filepath": path, **({"start_line": int(rng[0]), "end_line": int(rng[1])} if rng else {})}
            return call("read_file", a), json.dumps({"status": "error", "message": cap(ws(obs), 500)})
        start = rows[0][0]
        total = rows[-1][0] if not rng or rng[1] == -1 else None
        kept = rows[:VIEW_LINES]
        content = "\n".join(t for _, t in kept)[:VIEW_CHARS]
        a = {"filepath": path}
        if rng:
            a["start_line"] = int(rng[0])
            if int(rng[1]) != -1:
                a["end_line"] = int(rng[1])
        res = {"filepath": path, "content": ws(content), "start_line": start, "end_line": kept[-1][0],
               "total_lines": total or kept[-1][0], "is_truncated": bool(big) or len(rows) > len(kept)}
        return call("read_file", a), ok(**res)
    if cmd == "create":
        content = ws(args.get("file_text") or "")
        return call("write_file", {"filepath": path, "content": content}), ok(filepath=path, size=len(content))
    if cmd == "str_replace":
        old, new = ws(args.get("old_str") or ""), ws(args.get("new_str") or "")
        if "has been edited" not in obs:
            return call("edit_file", {"filepath": path, "old_string": old, "new_string": new}), \
                json.dumps({"status": "error", "message": cap(ws(obs), 500)})
        diff = "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{path}", f"b/{path}"))
        return call("edit_file", {"filepath": path, "old_string": old, "new_string": new}), \
            ok(filepath=path, occurrences=1, strategy="exact", diff=diff, is_truncated=False)
    raise Skip(f"editor {cmd}")


def tree(paths):
    """A 'Workspace Layout' tree (3 levels) from the paths the run touched."""
    out = set()
    for p in paths:
        parts = [x for x in p.split("/") if x and x != "."]
        for i in range(1, min(len(parts), 3) + 1):
            out.add("./" + "/".join(parts[:i]))
    return "\n".join(sorted(out))


def build(row, template, max_calls):
    msgs = parse(row["messages"])
    user = next((text_of(m["content"]) for m in msgs if m.get("role") == "user"), "")
    m = re.search(r"<pr_description>\n?(.*?)\n?</pr_description>", user, re.S)
    if not m:
        raise Skip("no issue text")
    issue = ws(m.group(1).strip())
    repo = row["instance_id"].split(".")[0].replace("__", "/")

    conv, paths, n_calls, pending = [], set(), 0, None
    for msg in msgs:
        role = msg.get("role")
        if role == "assistant":
            tcs = parse(msg.get("tool_calls")) or []
            if len(tcs) != 1:
                raise Skip("not exactly one tool call")
            fn = tcs[0]["function"]
            args = parse(fn.get("arguments")) or {}
            thought = ws((msg.get("thought") or text_of(msg.get("content")) or "").strip())
            pending = (fn["name"], args, thought)
            if fn["name"] == "submit":
                edited = [json.loads(c["tool_calls"][0]["function"]["arguments"]) for c in conv
                          if c["role"] == "assistant" and c["tool_calls"][0]["function"]["name"] == "edit_file"]
                files = len({e["filepath"] for e in edited}) or 1
                size = sum(len(e["old_string"]) + len(e["new_string"]) for e in edited) + 200 * files
                tc = call("submit_patch", {})
                conv += [{"role": "assistant", "tool_calls": [tc], **({"reasoning_content": thought} if thought else {})},
                         {"role": "tool", "content": ok(patch_size=size, files_changed=files), "tool_call_id": tc["id"]},
                         {"role": "assistant", "content": "I fixed the issue in the library source, verified it, "
                                                          "and submitted the patch."}]
                break
        elif role == "tool" and pending:
            name, args, thought = pending
            pending = None
            tc, res = convert_step(name, args, observation(text_of(msg.get("content"))), row.get("patch"))
            n_calls += 1
            if args.get("path") and args.get("command") != "create":   # files the run made are not in the tree
                paths.add(rel(args["path"]))
            conv += [{"role": "assistant", "tool_calls": [tc], **({"reasoning_content": thought} if thought else {})},
                     {"role": "tool", "content": res, "tool_call_id": tc["id"]}]
    else:
        raise Skip("never submitted")
    if n_calls > max_calls:
        raise Skip("too many calls")
    if not any(json.loads(c["tool_calls"][0]["function"]["arguments"]).get("old_string") is not None
               or c["tool_calls"][0]["function"]["name"] == "write_file"
               for c in conv if c["role"] == "assistant"):
        raise Skip("no edit")

    system, head, budget, tail = template
    user_msg = (head.replace("{REPO}", repo) + issue + "\n\n" + budget + tail.replace("{TREE}", tree(paths)))
    return {"instance_id": row["instance_id"], "run": "swesmith", "repo": repo, "n_calls": n_calls,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user_msg}] + conv}


def load_template(like):
    e = json.loads(open(like).readline())
    system, user = e["messages"][0]["content"], e["messages"][1]["content"]
    repo = e["repo"]
    i, j = user.index("Problem Statement:\n") + len("Problem Statement:\n"), user.index("## Task Budget")
    head = user[:i].replace(repo, "{REPO}")
    budget_and_rest = user[j:]
    budget_and_rest = re.sub(r"Time allowance: [\d.]+ minutes", "Time allowance: 8.0 minutes", budget_and_rest)
    k = budget_and_rest.index("```\n", budget_and_rest.index("## Workspace Layout")) + 4
    tail_end = budget_and_rest.index("\n```", k)
    template = (system, head, budget_and_rest[:k], "{TREE}" + budget_and_rest[tail_end:])
    return (template[0], template[1], template[2], template[3]), e["tools"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--parquet", nargs="+", required=True)
    ap.add_argument("--like", required=True, help="one of our SFT files: system prompt, task message, tools")
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-calls", type=int, default=26)
    ap.add_argument("--per-repo", type=int, default=15)
    ap.add_argument("--max-examples", type=int, default=1500)
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    import pyarrow.parquet as pq

    template, tools = load_template(args.like)
    stats, by_repo = Counter(), defaultdict(list)
    for f in args.parquet:
        t = pq.read_table(f, columns=["messages", "instance_id", "resolved", "patch"])
        for row in t.to_pylist():
            stats["runs"] += 1
            if not row.get("resolved"):
                stats["skip: not resolved"] += 1
                continue
            repo = row["instance_id"].split(".")[0].replace("__", "/")
            if any(x == repo.split("/")[-1].lower() for x in EXCLUDE_REPOS):
                stats["skip: test-task repo"] += 1
                continue
            try:
                ex = build(row, template, args.max_calls)
            except Skip as s:
                stats[f"skip: {s}"] += 1
                continue
            except Exception as e:  # malformed row
                stats[f"skip: error {type(e).__name__}"] += 1
                continue
            ex["tools"] = tools
            by_repo[repo].append(ex)
            stats["usable"] += 1

    rnd = random.Random(args.seed)
    picked = []
    for repo in sorted(by_repo):
        rnd.shuffle(by_repo[repo])
        picked += by_repo[repo][:args.per_repo]
    rnd.shuffle(picked)
    picked = picked[:args.max_examples]
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w") as fh:
        for e in picked:
            fh.write(json.dumps(e) + "\n")
    calls = sorted(e["n_calls"] for e in picked)
    print(dict(stats))
    print(f"{len(picked)} examples from {len({e['repo'] for e in picked})} repos -> {out}")
    if calls:
        print(f"tool calls per example: min {calls[0]}, median {calls[len(calls) // 2]}, max {calls[-1]}")
    print("tools used:", Counter(c["tool_calls"][0]["function"]["name"] for e in picked
                                 for c in e["messages"] if c.get("tool_calls")))


if __name__ == "__main__":
    main()
