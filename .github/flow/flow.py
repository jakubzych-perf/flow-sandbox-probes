"""The flow's checks and Action for this repo, one subcommand per job: ci.yml's pr-metadata runs `flow.py metadata`.

The workflows run it on GitHub's Ubuntu runners, with nothing installed: Python 3.12 or later, standard library
only. It reaches GitHub only through gh, which takes GH_TOKEN and GH_REPO from the workflow's env, and reads
.github/flow.yml only through yq.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Any

SUBJECT_LIMIT = 120  # characters (desk release-subject-length)
RELEASE_OR_HOTFIX = ("release/", "hotfix/")
TABLE_HEADER = ["Order", "PR", "Issue", "Description"]  # open.md, "The epic's body"
CELL_BREAK = re.compile(r"(?<!\\)\|")  # a | that isn't escaped as \|
NOLINK_MARKER = "<!-- flow: no linked issue -->"
NOLINK_WAIT = 120  # seconds: the agent links a PR seconds after gh pr create (action-design.md, call 5)
NOLINK_EVERY = 10  # seconds
LOOKUP = """query($url: URI!) {
  resource(url: $url) {
    ... on Issue {
      id
      number
      state
      title
      issueType { name }
      parent { number }
      assignees(first: 10) { nodes { login } }
      repository { nameWithOwner }
    }
  }
}"""
ADD_SUB_ISSUE = """mutation($epic: ID!, $issue: ID!) {
  addSubIssue(input: {issueId: $epic, subIssueId: $issue}) { clientMutationId }
}"""
# shortcut: an epic's first 100 sub-issues, each with its first 100 labels; page subIssues if a release outgrows it
SUB_ISSUES = """query($url: URI!) {
  resource(url: $url) {
    ... on Issue {
      subIssues(first: 100) {
        nodes { number state repository { nameWithOwner } labels(first: 100) { nodes { name } } }
      }
    }
  }
}"""


def run(argv: list[str], input: str | None = None) -> str:
    """argv's stdout. gh and yq go through here, and only here."""
    p = subprocess.run(argv, input=input, capture_output=True, text=True, check=False)
    if p.returncode:
        raise RuntimeError(f"{shlex.join(argv)} exited {p.returncode}: {p.stderr.strip()}")
    return p.stdout


def gh(*args: str, input: str | None = None) -> str:
    return run(["gh", *args], input=input)


def gh_json(*args: str) -> Any:
    return json.loads(gh(*args))


def graphql(query: str, **variables) -> dict:
    """The query's data."""
    args = ["api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        # -f sends a string as it is; -F turns true, false, null and integers into JSON.
        # shortcut: lists and objects reach GraphQL as strings, which it rejects;
        # add gh's -F key[]=value form when a caller needs one.
        args += ["-f", f"{k}={v}"] if isinstance(v, str) else ["-F", f"{k}={json.dumps(v)}"]
    out = json.loads(gh(*args))
    if out.get("errors"):
        raise RuntimeError(f"graphql: {out['errors']}")
    return out["data"]


def load_config(path: str = ".github/flow.yml") -> dict:
    return json.loads(run(["yq", "-o=json", path]))


def labels_for(cfg: dict, issue_type: str | None) -> list[str]:
    """The PR labels an issue type takes: type_labels maps a type to one label or to a list."""
    labels = cfg["type_labels"].get(issue_type, [])
    return labels if isinstance(labels, list) else [labels]


def issue_line(body: str) -> int | None:
    """The issue a PR names: `Issue: #N` in its first line (pr.md's template), else on a line of its own."""
    m = (re.search(r"Issue: #(\d+)", body.split("\n", 1)[0])
         or re.search(r"^\s*Issue: #(\d+)\.?\s*$", body, re.MULTILINE))
    return int(m[1]) if m else None


def lookup(number: int) -> dict | None:
    """Issue number as {number, state, type, repo, parent, title, assignees, id}, or None if GH_REPO has no issue
    or has a PR by that number. repo is the issue's own repository: a caller refuses one that isn't GH_REPO."""
    r = graphql(LOOKUP, url=f"/{os.environ['GH_REPO']}/issues/{number}")["resource"]
    if not r:  # null for a number that doesn't exist; a PR matches no field: {}
        return None
    return {"number": r["number"], "state": r["state"], "type": (r["issueType"] or {}).get("name"),
            "repo": r["repository"]["nameWithOwner"], "parent": (r["parent"] or {}).get("number"),
            "title": r["title"], "assignees": [a["login"] for a in r["assignees"]["nodes"]], "id": r["id"]}


def metadata(pr: dict, cfg: dict) -> list[str]:
    """pr-metadata's failures for the event's pull_request object, one message each; [] passes (action-design.md,
    "The checks"). Its commits lie between the event's base and head SHAs; its labels and body are read as they are
    when the check runs."""
    repo = os.environ["GH_REPO"]
    # the PR's own commit list stops at 250; compare pages through all (gh's --paginate sends per_page)
    pages = gh_json("api", f"repos/{repo}/compare/{pr['base']['sha']}...{pr['head']['sha']}", "--paginate", "--slurp")
    commits = [c for page in pages for c in page["commits"]]
    out = []
    if len(commits) < pr["commits"]:  # no check passes on a part that didn't run
        out.append(f"The check read {len(commits)} of the PR's {pr['commits']} commits, so the rest went unchecked. "
                   "Re-run the job.")
    for c in commits:
        sha, subject = c["sha"][:7], c["commit"]["message"].split("\n", 1)[0]
        if len(c["parents"]) > 1:
            out.append(f"Commit {sha} is a merge commit. Rebase the branch onto its base instead of merging.")
        if len(subject) > SUBJECT_LIMIT:
            out.append(f"Commit {sha}'s subject has {len(subject)} characters. The limit is {SUBJECT_LIMIT}.")

    base, head = pr["base"]["ref"], pr["head"]["ref"]
    # not the event's labels and body: gh pr create adds its labels in a second mutation (gh 2.106.1, api/queries_pr.go,
    # CreatePullRequest), so the opened event's can be none. Read now, every run of a PR judges the same state
    now = gh_json("pr", "view", str(pr["number"]), "--json", "labels,body")
    labels = [label["name"] for label in now["labels"]]
    if base == "main" and head.startswith(RELEASE_OR_HOTFIX):
        # its Issue: line, if any, is ignored (desk release-k8)
        want = cfg["main_labels"]["release" if head.startswith("release/") else "hotfix"]
        if labels != [want]:
            out.append(f"A PR into main from {head} takes exactly one label, {want}. "
                       f"This one has {', '.join(labels) or 'none'}.")
    elif base == "main" or base.startswith(RELEASE_OR_HOTFIX):
        types = cfg["type_labels"]
        every = [label for t in types for label in labels_for(cfg, t)]
        found = [label for label in labels if label in every]
        n = issue_line(now["body"])
        issue = lookup(n) if n is not None else None
        want = []  # the labels #n's type takes, once #n is an open issue of this repo
        if n is None:
            out.append("The PR's body has no `Issue: #N` line. "
                       "Name the issue on the body's first line, as the PR template does.")
        elif not issue or issue["repo"] != repo:
            out.append(f"#{n} is not an issue of this repo. Name this repo's issue on the `Issue:` line.")
        elif issue["state"] != "OPEN":
            out.append(f"#{n} is closed. Name an open issue on the `Issue:` line, or reopen #{n}.")
        elif not (want := labels_for(cfg, issue["type"])):
            out.append(f"#{n}'s type is {issue['type'] or 'not set'}. Only {', '.join(types)} issues get PRs.")
        pick = want or every
        choice = pick[0] if len(pick) == 1 else f"one of {', '.join(pick)}"
        if not found:
            out.append(f"The PR has no type label. Add {choice}.")
        elif len(found) > 1:
            out.append(f"The PR has {len(found)} type labels: {', '.join(found)}. It takes exactly one: {choice}.")
        elif want and found[0] not in want:
            out.append(f"{found[0]} doesn't fit #{n}, whose type is {issue['type']}. Use {choice} instead.")
    return out


def branch_epic(branch: str, state: str = "open") -> int | None:
    """The branch's epic, in state (gh's open, closed or all): the Epic titled "Release candidate <v>" for
    release/<v>, or "Hotfix <v>" for hotfix/<v>. None for any other branch, or if there's no such Epic."""
    if not (m := re.fullmatch(r"(release|hotfix)/(.+)", branch)):
        return None
    title = f"{'Release candidate' if m[1] == 'release' else 'Hotfix'} {m[2]}"
    # a list, not --search, whose index lags behind a new epic; --type would search too (gh's issueList)
    # shortcut: the 1000 newest issues in state, so an older epic is missed: shipped's fallback, which lists all (its
    # first path is closingIssuesReferences), or a repo with 1000 open issues newer than its epic. Page further if it
    # bites.
    found = gh_json("issue", "list", "--state", state, "--limit", "1000", "--json", "number,title,issueType")
    # two would be a duplicate, which the audit reports; the Action writes the older
    return min((i["number"] for i in found if i["title"] == title and (i["issueType"] or {}).get("name") == "Epic"),
               default=None)


def _cells(line: str) -> list[str]:
    return [c.strip() for c in CELL_BREAK.split(line.strip())[1:-1]]


def _table(body: str) -> tuple[list[str], range]:
    """body's lines, split at \\n only so that joining them gives body back, and the indexes of its table's rows:
    the lines after the header and its |---| line, up to the first that isn't a row."""
    lines = body.split("\n")
    start = next((i + 2 for i, line in enumerate(lines) if _cells(line) == TABLE_HEADER), len(lines))
    end = start
    while end < len(lines) and lines[end].lstrip().startswith("|"):
        end += 1
    return lines, range(start, end)


def table_rows(body: str) -> list[tuple[str, str, str, str]]:
    """The epic's table as (order, PR, issue, description) cells, as written (github.md, "The epic's table")."""
    lines, rows = _table(body)
    return [tuple(_cells(lines[i])) for i in rows]


def set_pr_cell(body: str, issue: int, pr: int) -> str:
    """body with #issue's row's PR cell set to #pr, every other byte as it was. body as it is if there's no such
    row, or its cell already reads #pr."""
    lines, rows = _table(body)
    for i in rows:
        parts = CELL_BREAK.split(lines[i])  # before the first |, order, PR, issue, description, after the last
        if len(parts) > 3 and parts[3].strip() == f"#{issue}" and parts[2].strip() != f"#{pr}":
            parts[2] = f" #{pr} "
            lines[i] = "|".join(parts)
    return "\n".join(lines)


def add_row(body: str, pr: int, issue: int, title: str) -> str:
    """body with a row for #issue after its table's last row, every other byte as it was: numbered one past that row,
    its PR cell #pr, its description the title with | escaped as \\|. body as it is if it has no table, or #issue
    already has a row."""
    lines, rows = _table(body)
    if TABLE_HEADER not in map(_cells, lines) or any(_cells(lines[i])[2:3] == [f"#{issue}"] for i in rows):
        return body
    last = lines[rows.stop - 1]  # the last row, or an empty table's |---| line
    order = int(_cells(last)[0]) + 1 if rows else 1
    eol = "\r" if last.endswith("\r") else ""  # the new line ends as the table's do: \r\n in a CRLF body
    description = title.replace("|", r"\|")
    lines.insert(rows.stop, f"| {order} | #{pr} | #{issue} | {description} |{eol}")
    return "\n".join(lines)


def write_body(n: int, body: str) -> None:
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete_on_close=False) as f:
        f.write(body)
        f.close()
        gh("issue", "edit", str(n), "--body-file", f.name)


def opened(pr: dict, cfg: dict) -> None:
    """flow.yml's opened job, for the event's pull_request object (action-design.md, "Opened or edited into
    release/** or hotfix/**"): a PR with no assignee gets its issue's (K12), and the issue's row in the branch's
    epic's table gets #<P> (K13). The issue is the Issue: line's, else the first issue of this repo the PR links."""
    p, repo = pr["number"], os.environ["GH_REPO"]
    n = issue_line(pr["body"] or "")
    if n is None:
        links = gh_json("pr", "view", str(p), "--json", "closingIssuesReferences")["closingIssuesReferences"]
        # another repo's link names its own #n, not this repo's
        n = next((i["number"] for i in links
                  if f"{i['repository']['owner']['login']}/{i['repository']['name']}" == repo), None)
    if n is None:
        return
    # not the event's, which has none: gh pr create assigns the PR after making it, as with metadata's labels
    if (not gh_json("pr", "view", str(p), "--json", "assignees")["assignees"]
            and (issue := lookup(n)) and issue["repo"] == repo and issue["assignees"]):
        gh("pr", "edit", str(p), "--add-assignee", ",".join(issue["assignees"]))
    if (epic := branch_epic(pr["base"]["ref"])) is None:
        print(f"::notice::{pr['base']['ref']} has no open epic, so no table row gets #{p}.")
        return
    body = gh_json("issue", "view", str(epic), "--json", "body")["body"]
    if (new := set_pr_cell(body, n, p)) != body:
        write_body(epic, new)


def nolink(pr: dict) -> None:
    """flow.yml's no-link job (K14): if the PR still links no issue after NOLINK_WAIT seconds, it gets a comment
    saying so, once: a comment carrying NOLINK_MARKER means it has one."""
    p = str(pr["number"])
    for k in range(NOLINK_WAIT // NOLINK_EVERY + 1):  # reads at 0, NOLINK_EVERY, …, NOLINK_WAIT seconds
        if k:
            time.sleep(NOLINK_EVERY)
        if gh_json("pr", "view", p, "--json", "closingIssuesReferences")["closingIssuesReferences"]:
            return
    pages = gh_json("api", f"repos/{os.environ['GH_REPO']}/issues/{p}/comments", "--paginate", "--slurp")
    if any(NOLINK_MARKER in c["body"] for page in pages for c in page):
        return
    gh("pr", "comment", p, "--body", f"{NOLINK_MARKER}\nThis PR has no linked issue. Link the issue on its `Issue:` "
                                     "line from the Development sidebar, or as the flow skill's `phases/pr.md` "
                                     "step 6 does.")


def refusals(issues: list[dict | None], numbers: list[int], epic: int | None) -> list[str]:
    """Why the merge job mustn't act, one line each: the branch has no open epic, or one of issues, lookup's answers
    for numbers, isn't an open non-Epic issue of this repo, in the epic or in none. [] lets it act."""
    repo = os.environ["GH_REPO"]
    out = ["The base branch has no open epic."] if epic is None else []
    for i, n in zip(issues, numbers, strict=True):
        if not i:
            out.append(f"#{n} is not an issue of this repo.")
        elif i["repo"] != repo:  # named as owner/name#n, so GitHub links that repo's issue, not this one's #n
            out.append(f"{i['repo']}#{i['number']} is not an issue of this repo.")
        elif i["state"] != "OPEN":
            out.append(f"#{n} is closed.")
        elif i["type"] == "Epic":
            out.append(f"#{n} is an Epic.")
        elif i["parent"] not in (None, epic):
            out.append(f"#{n} is a sub-issue of #{i['parent']}, not of the branch's epic.")
    return out


def merged(pr: dict, cfg: dict) -> None:
    """flow.yml's merged job, for the event's pull_request object (action-design.md, "Merged into release/** or
    hotfix/**"). The PR's issues are its Issue: line's, then its linked ones. Each is closed as completed (K15); one
    with no parent becomes the branch's epic's last sub-issue, with rc_label, and gets a row at the table's bottom
    (K16). All or nothing (the design's call 1): if refusals finds any, the PR gets one comment and nothing else
    changes (K17)."""
    p, repo, base = pr["number"], os.environ["GH_REPO"], pr["base"]["ref"]
    named = [(repo, n)] if (n := issue_line(pr["body"] or "")) is not None else []
    links = gh_json("pr", "view", str(p), "--json", "closingIssuesReferences")["closingIssuesReferences"]
    keys = list(dict.fromkeys(named + [(f"{i['repository']['owner']['login']}/{i['repository']['name']}",
                                        i["number"]) for i in links]))
    # another repo's link names its own #n: refused from its repository, never looked up by number here
    issues = [lookup(n) if r == repo else {"number": n, "repo": r} for r, n in keys]
    epic = branch_epic(base)
    if why := refusals(issues, [n for _, n in keys], epic):
        gh("pr", "comment", str(p), "--body",
           f"The flow Action changed nothing for this merge into `{base}`. It acts on all of a PR's issues or on "
           "none, and:\n" + "".join(f"- {w}\n" for w in why) + "\nFix these, then close the issues and update the "
           "epic as the flow skill's `phases/merged.md` step 4 does without the Action.")
        return
    if adopt := [i for i in issues if i["parent"] is None]:
        body = gh_json("issue", "view", str(epic), "--json", "body")["body"]
        new = body
        for i in adopt:
            new = add_row(new, p, i["number"], i["title"])
        epic_id = lookup(epic)["id"]
        for i in adopt:
            graphql(ADD_SUB_ISSUE, epic=epic_id, issue=i["id"])
            # rule 2 derives rc_label from the sub-issues, as it does the table (action-plan.md, My call 1)
            gh("issue", "edit", str(i["number"]), "--add-label", cfg["rc_label"])
        if new != body:
            write_body(epic, new)
    for i in issues:
        gh("issue", "close", str(i["number"]), "--reason", "completed")


def shipped(pr: dict, cfg: dict) -> None:
    """flow.yml's shipped job, for the event's pull_request object (action-design.md, "Merged into main from
    release/* or hotfix/*"): rc_label comes off the shipped epic's closed sub-issues, and its open ones, the carried
    issues, keep it (K18). The epic is the first Epic of this repo the PR links (ship 3's Closes #<epic>), else the
    head branch's epic by title, open or closed: a PR that doesn't link its epic leaves it open."""
    p, repo, head, rc = pr["number"], os.environ["GH_REPO"], pr["head"]["ref"], cfg["rc_label"]
    links = gh_json("pr", "view", str(p), "--json", "closingIssuesReferences")["closingIssuesReferences"]
    # another repo's link names its own #n, not this repo's
    ours = (i["number"] for i in links if f"{i['repository']['owner']['login']}/{i['repository']['name']}" == repo)
    epic = next((n for n in ours if (lookup(n) or {}).get("type") == "Epic"), None)
    if epic is None and (epic := branch_epic(head, state="all")) is None:
        print(f"::notice::The PR links no Epic, and {head} has no epic, so no issue loses {rc}.")
        return
    for s in graphql(SUB_ISSUES, url=f"/{repo}/issues/{epic}")["resource"]["subIssues"]["nodes"]:
        # gh issue edit <n> would edit this repo's #n, not another repo's sub-issue
        if s["state"] == "CLOSED" and s["repository"]["nameWithOwner"] == repo and rc in (
                label["name"] for label in s["labels"]["nodes"]):
            gh("issue", "edit", str(s["number"]), "--remove-label", rc)


def main(argv: list[str]) -> int:
    """Run the subcommand on the event GitHub wrote to GITHUB_EVENT_PATH."""
    with open(os.environ["GITHUB_EVENT_PATH"]) as f:
        pr = json.load(f)["pull_request"]
    match argv:
        case ["metadata"]:
            failures = metadata(pr, load_config())
            for m in failures:
                print(f"::error::{m}")
            return 1 if failures else 0
        case ["opened"]:
            opened(pr, load_config())
            return 0
        case ["nolink"]:
            nolink(pr)
            return 0
        case ["merged"]:
            merged(pr, load_config())
            return 0
        case ["shipped"]:
            shipped(pr, load_config())
            return 0
    print("usage: flow.py metadata|opened|nolink|merged|shipped", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
