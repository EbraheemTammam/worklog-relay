import argparse
import collections
import copy
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import scheduler
import summary
from integrations import Jira, authorize, deliver_chat, unique

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / ".local"
# Repository of the selected project; set by App. Git commands run here.
REPO = None
# Minutes to wait before each retry of a failed delivery.
RETRY_MINUTES = (5, 15, 30, 60)
DAY_FORMAT = "%d-%m-%Y"
# Hidden Jira issue property recording which commits each report wrote to Work Done.
PROPERTY = "worklog-relay"
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
DEFAULT_WORKDAYS = ("sunday", "monday", "tuesday", "wednesday", "thursday")


def lock(handle):
    """Exclusive lock on the shared lock file (fcntl on Linux and WSL, msvcrt on Windows)."""
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                return
            except OSError:
                time.sleep(0.5)
    import fcntl

    fcntl.flock(handle, fcntl.LOCK_EX)


def unlock(handle):
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(handle, fcntl.LOCK_UN)


def strip_comments(text):
    """Remove // and /* */ comments outside JSON strings, so settings files can be annotated."""
    out, i, n = [], 0, len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i : j + 1])
            i = j + 1
        elif text.startswith("//", i):
            i = text.find("\n", i)
            i = n if i < 0 else i
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def read_settings(path):
    """Read a settings file: TOML (.toml) or JSON with optional comments (.json).

    Errors name the file, so a typo points straight at the line to fix.
    """
    if path.suffix == ".toml":
        try:
            import tomllib
        except ModuleNotFoundError:  # Python 3.9 and 3.10
            try:
                import tomli as tomllib
            except ModuleNotFoundError:
                raise ValueError(
                    f"{path}: reading TOML needs Python 3.11+ or: python3 -m pip install tomli"
                ) from None
        try:
            return tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as e:
            raise ValueError(f"{path}: invalid TOML: {e}") from None
    try:
        return json.loads(strip_comments(path.read_text()))
    except json.JSONDecodeError as e:
        raise ValueError(f"{path}: invalid JSON at line {e.lineno}, column {e.colno}: {e.msg}") from None


SETTINGS_SUFFIXES = (".toml", ".json")


def settings_file(base):
    """`base`.toml if present, else `base`.json (the older format), else None."""
    for suffix in SETTINGS_SUFFIXES:
        path = base.with_name(base.name + suffix)
        if path.exists():
            return path
    return None


def read(path):
    return json.loads(path.read_text())


def write(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        json.dump(value, tmp, ensure_ascii=False, indent=2)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
    if os.name == "nt":
        return  # Windows cannot open a directory to flush it.
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def git(*args, check=True):
    result = subprocess.run(
        ["git", *args],
        cwd=REPO or os.getcwd(),
        check=False,
        text=True,
        capture_output=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if check and result.returncode:
        raise ValueError(result.stderr.strip() or f"Git failed: {args[0]}")
    return result.stdout.strip() if check else result.returncode


def refs():
    return git("for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()


def heading_level(node):
    """Heading level of an ADF node, or None when it is not a heading."""
    if node.get("type") != "heading":
        return None
    return node.get("attrs", {}).get("level")


def node_text(node):
    return "".join(
        t.get("text", "") for t in node.get("content", []) if isinstance(t, dict)
    ).strip()


heading_text = node_text


def section_end(nodes, start, level):
    """Index of the first heading after `start` at `level` or higher."""
    return next(
        (
            i
            for i in range(start + 1, len(nodes))
            if heading_level(nodes[i]) is not None and heading_level(nodes[i]) <= level
        ),
        len(nodes),
    )


def is_work_done(node):
    """A level-2 "Work Done" heading (template) or a "Work Done:" paragraph (hand-written)."""
    if heading_level(node) == 2:
        return node_text(node) == "Work Done"
    return node.get("type") == "paragraph" and node_text(node).rstrip(":").strip() == "Work Done"


def work_section(doc):
    """Content range of the Work Done section, including its date groups.

    The section ends at the next heading of level 1 or 2, or at the end of the description.
    """
    nodes = doc["content"]
    start = unique(
        [i for i, n in enumerate(nodes) if is_work_done(n)], "Work Done heading"
    )
    return start + 1, section_end(nodes, start, 2)


def day_timestamp(day):
    """Jira date-node timestamp: UTC midnight of `day`, in milliseconds."""
    moment = datetime.datetime.strptime(day, DAY_FORMAT).replace(
        tzinfo=datetime.timezone.utc
    )
    return str(int(moment.timestamp()) * 1000)


def node_day(node):
    """The DD-MM-YYYY date a Work Done group line stands for, or None.

    Recognizes a paragraph holding only a Jira date chip, and a level-3 date heading.
    """
    if heading_level(node) == 3:
        text = node_text(node)
        try:
            datetime.datetime.strptime(text, DAY_FORMAT)
        except ValueError:
            return None
        return text
    if node.get("type") != "paragraph":
        return None
    parts = [
        p
        for p in node.get("content", [])
        if not (p.get("type") == "text" and not p.get("text", "").strip())
        and p.get("type") != "hardBreak"
    ]
    if len(parts) != 1 or parts[0].get("type") != "date":
        return None
    try:
        ms = int(parts[0]["attrs"]["timestamp"])
    except (KeyError, TypeError, ValueError):
        return None
    moment = datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc)
    return moment.strftime(DAY_FORMAT)


def links(node):
    if isinstance(node, dict):
        if node.get("type") == "link":
            yield node["attrs"]["href"]
        for child in node.values():
            yield from links(child)
    elif isinstance(node, list):
        for child in node:
            yield from links(child)


def section_links(doc):
    a, b = work_section(doc)
    return list(links(doc["content"][a:b]))


def append_bullets(doc, commits, day):
    """Add one bullet per commit to the Work Done group for `day`.

    A missing group is added at the end of Work Done as a Jira date chip followed
    by a bullet list, matching the hand-written format. The caller leaves out
    commits that were already reported (see the issue property).
    """
    items = [
        {"type": "listItem", "content": [{"type": "paragraph", "content": bullet(commit)}]}
        for commit in commits
    ]
    if not items:
        return False
    nodes = doc["content"]
    start, end = work_section(doc)
    dated = [i for i in range(start, end) if node_day(nodes[i]) == day]
    if dated:
        at = next(
            (i for i in range(dated[-1] + 1, end) if node_day(nodes[i])), end
        )
        last = at - 1
        while last > dated[-1] and is_blank(nodes[last]):
            last -= 1
        if last > dated[-1] and nodes[last].get("type") == "bulletList":
            nodes[last]["content"].extend(items)
        else:
            nodes.insert(last + 1, {"type": "bulletList", "content": items})
    else:
        while end > start and is_blank(nodes[end - 1]):
            end -= 1
        nodes[end:end] = [
            {
                "type": "paragraph",
                "content": [
                    {"type": "date", "attrs": {"timestamp": day_timestamp(day)}}
                ],
            },
            {"type": "bulletList", "content": items},
        ]
    return True


def bullet(commit):
    """The commit description as plain text. Commits are linked in the Chat message."""
    return [{"type": "text", "text": commit["summary"]}]


def item_text(item):
    return "".join(
        t.get("text", "")
        for p in item.get("content", [])
        for t in p.get("content", [])
        if isinstance(t, dict)
    ).strip()


def day_texts(doc, day):
    """Bullet texts under the date line for `day` in Work Done."""
    nodes = doc["content"]
    start, end = work_section(doc)
    current, out = None, []
    for n in nodes[start:end]:
        current = node_day(n) or current
        if current == day and n.get("type") == "bulletList":
            out += [item_text(li) for li in n["content"]]
    return out


def remove_bullets(doc, urls=frozenset(), day=None, texts=()):
    """Remove Work Done bullets that link to any of `urls` (the older linked format),
    and, under the date line for `day`, one plain bullet per entry of `texts`,
    newest first.

    A date line is removed too, but only when every list under it was emptied here.
    """
    nodes = doc["content"]
    start, end = work_section(doc)
    section = list(nodes[start:end])
    wanted = list(texts)
    doomed = set()
    current, places = None, []
    for i, n in enumerate(section):
        current = node_day(n) or current
        if current == day and n.get("type") == "bulletList":
            places += [(i, k) for k in range(len(n["content"]))]
    for i, k in reversed(places):
        text = item_text(section[i]["content"][k])
        if text in wanted:
            wanted.remove(text)
            doomed.add((i, k))
    emptied = set()
    removed = 0
    for i, n in enumerate(section):
        if n.get("type") == "bulletList":
            items = [
                li
                for k, li in enumerate(n["content"])
                if (i, k) not in doomed and not urls & set(links(li))
            ]
            removed += len(n["content"]) - len(items)
            if items:
                section[i] = {**n, "content": items}
            elif len(items) < len(n["content"]):
                emptied.add(i)
    if not removed:
        return False
    drop = set(emptied)
    for i, n in enumerate(section):
        if not node_day(n):
            continue
        group = []
        for j in range(i + 1, len(section)):
            if node_day(section[j]):
                break
            if not is_blank(section[j]):
                group.append(j)
        if group and all(j in emptied for j in group):
            drop.add(i)
    nodes[start:end] = [n for i, n in enumerate(section) if i not in drop]
    return True


def commit_sha(commit):
    return commit.get("sha") or commit["url"].rstrip("/").rsplit("/", 1)[-1]


def is_blank(node):
    return node.get("type") == "paragraph" and not node.get("content")


def render(day, rows):
    """Chat message: the date, then per task its link, commit URL bullets and progress.

    A blank line follows the date and separates tasks; lines within a task have none.
    """
    tasks_text = []
    for r in rows:
        lines = ["task url: " + r["url"]]
        if r["commits"]:
            lines.append("commits:")
            # "- " starts a bulleted list item in Google Chat syntax.
            lines += [f"- {c['url']}" for c in r["commits"]]
        lines.append(f"progress: {r['percent']}%")
        tasks_text.append("\n".join(lines))
    return "\n\n".join([day, *tasks_text])


def eligible(issue, me):
    fields = issue["fields"]
    return (fields.get("assignee") or {}).get("accountId") == me and fields["status"][
        "statusCategory"
    ]["key"] != "done"


def project_names():
    folder = ROOT / "projects"
    if not folder.is_dir():
        return []
    return sorted({p.stem for suffix in SETTINGS_SUFFIXES for p in folder.glob("*" + suffix)})


def detect_project():
    """The project whose `repo` contains the current directory, or None."""
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    here = Path(top).resolve()
    matches = [
        name
        for name in project_names()
        if Path(read_settings(settings_file(ROOT / "projects" / name)).get("repo", "")).expanduser().resolve() == here
    ]
    return matches[0] if len(matches) == 1 else None


def summary_plan(setting, agent=None, model=None, timeout=None, effort=None):
    """Resolve the [summary] settings and prepare's overrides into
    (agents to try, models per agent, seconds per attempt, reasoning effort), or None when
    summaries are off.

    `agent` is the main agent: auto (the default) tries every installed preset in order;
    `fallback` lists agents tried after it fails. `model` applies to the main agent and
    `<agent>_model` to any agent. --agent on the command line uses only that agent."""
    choices = set(summary.AGENTS) | {"auto"}
    if agent is None:
        if setting.get("enabled", True) is False:
            return None
        agent = setting.get("agent")
        fallback = setting.get("fallback", [])
        if agent is None and "agents" in setting:  # the earlier list form: first, then the rest
            legacy = setting["agents"]
            if not isinstance(legacy, list) or not legacy or any(a not in choices for a in legacy):
                raise ValueError("[summary] agents must list agents from: auto, " + ", ".join(summary.AGENTS) + ".")
            agent, fallback = legacy[0], legacy[1:]
        agent = agent or "auto"
        if not isinstance(fallback, list) or any(a not in choices for a in fallback):
            raise ValueError("[summary] fallback must list agents from: auto, " + ", ".join(summary.AGENTS) + ".")
        model = model or setting.get("model")
    else:
        fallback = []
    if agent == "none":
        return None
    if agent not in choices:
        raise ValueError(f"Unknown summary agent {agent!r}; use auto, none or one of: " + ", ".join(summary.AGENTS) + ".")
    agents = [agent] + [a for a in fallback if a != agent]
    models = {}
    for name in summary.AGENTS:
        value = setting.get(name + "_model")
        if value is not None:
            if not isinstance(value, str) or not value:
                raise ValueError(f"[summary] {name}_model must be a model name.")
            models[name] = value
    if model:
        if not isinstance(model, str):
            raise ValueError("[summary] model must be a model name.")
        if agent == "auto":
            raise ValueError("A summary model needs a specific agent: set [summary] agent, or pass --agent.")
        models[agent] = model
    if timeout is None:
        timeout = setting.get("timeout", summary.DEFAULT_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not summary.MIN_TIMEOUT <= timeout <= summary.MAX_TIMEOUT:
        raise ValueError(
            f"The summary timeout must be a whole number of seconds from {summary.MIN_TIMEOUT} to {summary.MAX_TIMEOUT}."
        )
    if effort is None:
        effort = setting.get("effort", summary.DEFAULT_EFFORT)
    if effort not in summary.EFFORTS:
        raise ValueError("The summary effort must be one of: " + ", ".join(summary.EFFORTS) + ".")
    command = setting.get("command")
    if command is not None and (
        not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command)
    ):
        raise ValueError('[summary] command must be a list such as ["my-agent", "--quiet"].')
    if "command" in agents and not command:
        raise ValueError('The command agent needs [summary] command, such as ["my-agent", "--quiet"].')
    return agents, models, timeout, effort


def load_config(name):
    """defaults.toml merged with projects/NAME.toml (nested settings merged one level deep).

    The older .json files are still read when no .toml file exists.
    """
    path = settings_file(ROOT / "projects" / name) if re.fullmatch(r"[\w.-]+", name) else None
    if path is None:
        known = ", ".join(project_names()) or "none"
        raise ValueError(f"Unknown project {name}. Configured projects: {known}.")
    defaults = settings_file(ROOT / "defaults")
    c = read_settings(defaults) if defaults else {}
    for key, value in read_settings(path).items():
        if isinstance(value, dict) and isinstance(c.get(key), dict):
            c[key] = {**c[key], **value}
        else:
            c[key] = value
    c["name"] = name
    c.setdefault("chat_enabled", False)
    try:
        ZoneInfo(c.get("timezone", "UTC"))
    except ZoneInfoNotFoundError:
        raise ValueError(
            f"Unknown timezone {c.get('timezone')}. On Windows run: python -m pip install tzdata"
        ) from None
    c.setdefault("timezone", "UTC")
    c.setdefault("workdays", list(DEFAULT_WORKDAYS))
    lines = c.get("summary", {}).get("max_lines", summary.DEFAULT_MAX_LINES)
    if isinstance(lines, bool) or not isinstance(lines, int) or not 1 <= lines <= 50:
        raise ValueError(f"{path.name} or defaults: [summary] max_lines must be a whole number from 1 to 50.")
    try:
        summary_plan(c.get("summary", {}))
    except ValueError as e:
        raise ValueError(f"{path.name} or defaults: {e}") from None
    try:
        workday_numbers(c["workdays"])
    except ValueError as e:
        raise ValueError(f"{path.name} or defaults: {e}") from None
    if not c.get("repo"):
        raise ValueError(f"Set repo in {path.name} to the repository path.")
    c["repo"] = str(Path(c["repo"]).expanduser().resolve())
    if not (Path(c["repo"]) / ".git").exists():
        raise ValueError(f"{path.name}: {c['repo']} is not a Git repository.")
    return c


class App:
    def __init__(self, project, lock=None):
        global REPO
        self.lock = lock
        self.c = load_config(project)
        REPO = self.c["repo"]
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", self.c["project"]):
            raise ValueError("Invalid Jira project key")
        self.jira = Jira(self.c, read(LOCAL / "jira.json"))
        self.path = LOCAL / f"state-{project}.json"
        self.s = (
            read(self.path)
            if self.path.exists()
            else {"branches": {}, "reports": {}, "latest": {}}
        )

    def save(self):
        write(self.path, self.s)

    def prompt_percent(self, prompt):
        if self.lock is None:
            return input(prompt).strip()
        # Waiting for terminal input must not prevent a due report from sending.
        before = self.path.read_bytes() if self.path.exists() else None
        unlock(self.lock)
        try:
            value = input(prompt).strip()
        finally:
            lock(self.lock)
        after = self.path.read_bytes() if self.path.exists() else None
        if before != after:
            raise ValueError(
                "Report state changed during input. Run prepare again for the latest state."
            )
        return value

    def create(self, args):
        c = self.c
        pending = self.s.get("creation")
        if not pending:
            if (
                args.adopt
                or args.resume
                or not args.title
                or args.type not in c["issue_types"]
            ):
                raise ValueError(
                    "Supply --title and a configured --type to start a new task."
                )
            if not re.fullmatch(r"[a-z][a-z0-9-]*", args.type):
                raise ValueError("Invalid work type")
            base = self.creation_base()
            fields = self.jira.creation_fields(
                c, args.type, args.title, read(ROOT / "templates/issue.json")
            )
            pending = self.s["creation"] = {
                "title": args.title,
                "type": args.type,
                "base": base,
            }
            self.save()
            try:
                created = self.submit_issue(fields)
            except (RuntimeError, ValueError) as e:
                # A definite rejection created nothing, so the attempt can be forgotten.
                if isinstance(e, ValueError) or re.search(r"HTTP (400|401|403|404|422):", str(e)):
                    del self.s["creation"]
                    self.save()
                raise
            pending["key"] = created["key"]
            self.save()
        elif not (args.adopt or args.resume):
            raise ValueError(
                f"Creation pending for {pending['title']}. Use --resume or --adopt KEY."
            )
        if args.adopt:
            if pending.get("key") and args.adopt != pending["key"]:
                raise ValueError("Already associated with " + pending["key"])
            issue = self.jira.api(
                "/rest/api/3/issue/"
                + checked_key(args.adopt, c)
                + "?fields=summary,project"
            )
            if (
                issue["fields"]["summary"] != pending["title"]
                or issue["fields"]["project"]["key"] != c["project"]
            ):
                raise ValueError("Pending creation and Jira issue differ")
            pending["key"] = issue["key"]
            self.save()
        if "key" not in pending:
            raise ValueError(
                "Verify creation in Jira, then use --adopt KEY. If absent, use --clear-attempt."
            )
        key = pending["key"]
        slug = (
            re.sub("[^a-z0-9]+", "-", pending["title"].lower()).strip("-")[:70]
            or "task"
        )
        branch = f"{pending['type']}/{key}-{slug}"
        if branch not in refs():
            git("branch", branch, pending["base"])
        elif git("rev-parse", "refs/heads/" + branch) != pending["base"]:
            raise ValueError(f"Existing branch {branch} differs from pending baseline")
        self.s["branches"][key] = {"ref": branch, "sha": pending["base"]}
        del self.s["creation"]
        self.save()
        print(f"{c['jira_site']}/browse/{key}\nBranch: {branch}")

    def creation_base(self):
        """Commit new task branches start from: the freshly fetched remote base branch,
        so a stale local copy doesn't make the branch start behind (and later pull
        colleagues' commits into the reported range). Falls back to the local branch."""
        c = self.c
        branch, remote = c["base_branch"], c["remote"]
        if git("fetch", "--quiet", remote, branch, check=False):
            print(f"Warning: could not fetch {remote}/{branch}; using the local {branch}.", file=sys.stderr)
        for ref in ("refs/remotes/" + remote + "/" + branch, "refs/heads/" + branch):
            if git("rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False) == 0:
                return git("rev-parse", ref + "^{commit}")
        raise ValueError(f"Base branch {branch} exists neither on {remote} nor locally. Check base_branch.")

    def summarize(self, rows, args):
        """Give each row the Work Done lines to write: a plain-language summary by a local
        coding agent CLI when one is set up, otherwise one line per commit message."""
        setting = self.c.get("summary", {})
        if getattr(args, "no_summary", False):
            return
        plan = summary_plan(
            setting, getattr(args, "agent", None), getattr(args, "model", None),
            getattr(args, "agent_timeout", None), getattr(args, "effort", None),
        )
        if plan is None:
            return
        agents, models, timeout, effort = plan
        max_lines = setting.get("max_lines", summary.DEFAULT_MAX_LINES)
        failed = set()  # an agent that failed once isn't asked again in this run
        for row in rows:
            if not row["commits"]:
                continue
            messages = [c["summary"] for c in row["commits"]]
            while True:
                used = []
                started = time.monotonic()
                try:
                    lines = summary.summarize(
                        row["title"], messages, max_lines=max_lines, agents=agents, models=models,
                        timeout=timeout, command=setting.get("command"), failed=failed, effort=effort,
                        notify=lambda agent, key=row["key"]: (used.append(agent), print(
                            f"{key}: writing the summary with {agent} (up to {timeout}s; Ctrl+C skips)...",
                            flush=True,
                        )),
                    )
                except summary.NotConfigured:
                    return  # no coding agent installed: keep the commit messages, quietly
                except RuntimeError as e:
                    print(f"{row['key']}: no summary ({e}); using the commit messages for every task.")
                    return
                except KeyboardInterrupt:
                    print("\nSummary skipped; using the commit messages for the remaining tasks.")
                    return
                took = f" ({used[-1]}, {time.monotonic() - started:.0f}s)" if used else ""
                print(f"\n{row['key']} summary for Work Done{took}:\n" + "\n".join("  • " + line for line in lines))
                if getattr(args, "yes", False):
                    row["lines"] = lines
                    break
                answer = self.prompt_percent(
                    "Use it? [Y]es, [r]egenerate, [c]ommit messages instead: "
                ).lower()
                if answer in ("", "y", "yes"):
                    row["lines"] = lines
                    break
                if answer in ("c", "commit", "commits"):
                    break

    def submit_issue(self, fields):
        """Create the issue. Some projects keep Reporter off the create screen; Jira then
        makes the API token's account the Reporter, which is fine when that is the
        configured Reporter, so retry without the field."""
        try:
            return self.jira.api("/rest/api/3/issue", {"fields": fields})
        except RuntimeError as e:
            if not re.search(r"HTTP 400:.*\"reporter\":\s*\"[^\"]*cannot be set", str(e)):
                raise
        reporter = fields.pop("reporter")["accountId"]
        if reporter != self.jira.api("/rest/api/3/myself")["accountId"]:
            raise ValueError(
                f"Jira project {self.c['project']} doesn't allow setting Reporter, so issues are "
                "reported by the account in .local/jira.json. Use the Reporter's own API token, "
                "or ask a Jira admin to add Reporter to the create screen."
            )
        return self.jira.api("/rest/api/3/issue", {"fields": fields})

    def overdue(self):
        return [
            r
            for r in self.s["reports"].values()
            if r["status"] in ("queued", "sending", "closing")
            and time.time() > r["due"] + 300
        ]

    def prepare(self, args):
        for r in self.overdue():
            print(
                f"Warning: report {r['id']} was due at {self.when(r)} and is not sent"
                + (f" ({r['error']})" if r.get("error") else "")
                + ". Run task-report deliver.",
                file=sys.stderr,
            )
        for r in self.s["reports"].values():
            if r["status"] == "writing":
                print("Resuming Jira writes for", r["id"])
                return self.schedule(r)
        if args.max_commits is not None and args.max_commits < 1:
            raise ValueError("--max-commits must be positive")
        if getattr(args, "model", None) and not getattr(args, "agent", None) and (
            self.c.get("summary", {}).get("agent", "auto") == "auto"
        ):
            raise ValueError("--model needs --agent, or a specific [summary] agent in the settings.")
        summary_plan(self.c.get("summary", {}), getattr(args, "agent", None), getattr(args, "model", None),
                     getattr(args, "agent_timeout", None), getattr(args, "effort", None))
        delay = delay_minutes(
            args.delay if getattr(args, "delay", None) is not None
            else self.c.get("delay_minutes", 30)
        )
        specified = {}
        for value in args.progress:
            key, p = value.split("=", 1)
            specified[checked_key(key, self.c)] = percent(p)
        c = self.c
        chat = bool(c.get("chat_enabled"))
        if chat and (
            not re.fullmatch(r"spaces/[\w-]+", c.get("chat_space", ""))
            or "REPLACE_ME" in c["chat_space"]
        ):
            raise ValueError("Configure chat_space first, or set chat_enabled to false.")
        branches = refs()
        rows = []
        remote = c["remote"]
        git("fetch", "--prune", remote)
        remote_tips = git(
            "for-each-ref", "--format=%(objectname)", "refs/remotes/" + remote + "/"
        ).splitlines()
        base_refs = [
            ref
            for ref in ("refs/remotes/" + remote + "/" + c["base_branch"], "refs/heads/" + c["base_branch"])
            if git("rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False) == 0
        ]
        for hit in self.jira.assigned(c["project"]):
            key = hit["key"]
            if specified and key not in specified:
                continue
            binding = self.s["branches"].get(key)
            if not binding:
                pattern = r"(?<![A-Za-z0-9])" + re.escape(key) + r"(?![A-Za-z0-9])"
                matches = [b for b in branches if re.search(pattern, b)]
                if not matches:
                    continue
                if len(matches) > 1:
                    raise ValueError(
                        f"{key}: multiple branches: {', '.join(matches)}. Use bind KEY BRANCH."
                    )
                branch = matches[0]
                binding = {"ref": branch}
            branch = binding["ref"]
            if branch not in branches:
                raise ValueError(f"{key}: branch {branch} is missing. Use bind.")
            head = git("rev-parse", "refs/heads/" + branch)
            prefix = c["bitbucket_repo"].rstrip("/") + "/commits/"
            record = self.jira.get_property(hit["id"], PROPERTY) or {}
            recorded = [sha for e in record.get("reports", []) for sha in e.get("commits", [])]
            if "sha" not in binding:
                # First report on this machine: start after the last commit already
                # reported, from the issue property or, for older reports, Work Done links.
                doc = self.jira.issue(key)["fields"]["description"]
                urls = section_links(doc) if doc else []
                shas = [
                    u[len(prefix) :]
                    for u in urls
                    if u.startswith(prefix)
                    and re.fullmatch("[0-9a-f]{40}", u[len(prefix) :])
                ] + recorded
                reached = [
                    sha for sha in shas
                    if git("merge-base", "--is-ancestor", sha, head, check=False) == 0
                ]
                binding["sha"] = reached[-1] if reached else head
                binding["reported"] = bool(shas)
                self.s["branches"][key] = binding
                self.save()
            recorded = set(recorded)
            base = binding["sha"]
            if git("merge-base", "--is-ancestor", base, head, check=False):
                raise ValueError(
                    f"{key}: saved boundary is outside branch history. Reconcile the branch before reporting."
                )
            commits = []
            # Commits that came in by merging or rebasing onto the base branch are other
            # people's work: their subjects needn't follow the convention.
            own = set(git("rev-list", base + ".." + head, "--not", *base_refs).splitlines()) if base_refs else None
            # Off-convention commits that name another issue, and not this one, belong to
            # another task (for example a branch this one was built on).
            issue = re.compile(r"(?<![A-Za-z0-9])" + re.escape(c["project"]) + r"-\d+(?![0-9])")
            foreign = other = 0
            for line in git(
                "log",
                "--reverse",
                "--topo-order",
                "--no-merges",
                "--format=%H %s",
                base + ".." + head,
            ).splitlines():
                sha, _, subject = line.partition(" ")
                match = re.fullmatch(
                    r"\[([^\]]+)\]\[([^\]]+)\]\[([^\]]+)\]\s+(.+)", subject
                )
                if not match:
                    if own is not None and sha not in own:
                        foreign += 1
                        continue
                    keys = set(issue.findall(subject))
                    if keys and key not in keys:
                        other += 1
                        continue
                    raise ValueError(
                        f"{key}: reconcile malformed commit {sha}: {subject}"
                    )
                if match[1] != key:
                    continue
                if not any(
                    git("merge-base", "--is-ancestor", sha, tip, check=False) == 0
                    for tip in remote_tips
                ):
                    raise ValueError(f"{key}: push commit {sha} before reporting.")
                if sha in recorded:
                    continue  # already reported, from another machine or before an undo
                commits.append({"url": prefix + sha, "summary": match[4], "sha": sha})
            if foreign:
                print(f"{key}: skipped {foreign} commit(s) from {c['base_branch']} that aren't task commits.")
            if other:
                print(f"{key}: skipped {other} commit(s) that name other issues.")
            if not commits and not binding.get("reported"):
                print(f"{key}: baseline recorded; waiting for a task commit.")
                continue
            value = specified.get(key)
            if value is None:
                raw = self.prompt_percent(
                    f"{key} {hit['fields']['summary']} ({len(commits)} new commits), progress 0–100 [skip]: "
                )
                if not raw:
                    continue
                value = percent(raw)
            if not commits and value == binding.get("percent"):
                continue
            if args.max_commits and len(commits) > args.max_commits:
                if value == 100:
                    raise ValueError(f"{key}: reserve 100% for the final batch.")
                commits = commits[: args.max_commits]
                head = commits[-1]["sha"]
            rows.append(
                {
                    "key": key,
                    "id": hit["id"],
                    "title": hit["fields"]["summary"],
                    "head": head,
                    "commits": commits,
                    "percent": value,
                    "url": c["jira_site"].rstrip("/") + "/browse/" + key,
                    # Restored by `undo`.
                    "before": {
                        "sha": base,
                        "percent": binding.get("percent"),
                        "reported": binding.get("reported"),
                        "latest": self.s["latest"].get(key),
                    },
                }
            )
        if specified:
            missing = set(specified) - {row["key"] for row in rows}
            if missing:
                print("Skipped (ineligible or unchanged):", ", ".join(sorted(missing)))
        if not rows:
            print("No updates to schedule.")
            return
        self.summarize(rows, args)
        day = report_day(getattr(args, "date", None), c["timezone"], c["workdays"])
        msg = render(day, rows)
        size = len(msg.encode("utf-8"))
        if chat and size > 32000:
            raise ValueError(
                f"Report is {size} bytes (limit 32,000). Select fewer issues or use --max-commits."
            )
        r = {
            "id": str(uuid.uuid4()),
            "rows": rows,
            "text": msg,
            "space": c["chat_space"] if chat else None,
            "chat": chat,
            "status": "writing",
            "delay": delay,
            "day": day,
        }
        self.s["reports"][r["id"]] = r
        self.save()
        self.schedule(r)

    def schedule(self, r):
        me = self.jira.api("/rest/api/3/myself")["accountId"]
        for row in r["rows"]:
            key = row["key"]
            issue = self.jira.issue(row["id"])
            if not eligible(issue, me):
                raise ValueError(
                    f"{key} is no longer eligible. Cancel {r['id']} and prepare again."
                )
            if row["commits"]:
                self.write_work_done(
                    r, row, issue,
                    r.get("day") or report_day(None, self.c["timezone"], self.c["workdays"]),
                )
        chat = r.get("chat", True)
        if chat:
            r.update(status="queued", due=time.time() + 60 * r.get("delay", 30))
        else:
            # No message to wait for: close 100% tasks right away.
            r.update(status="closing", due=time.time())
        for row in r["rows"]:
            self.s["branches"][row["key"]].update(
                sha=row["head"], percent=row["percent"], reported=True
            )
            self.s["latest"][row["key"]] = r["id"]
        self.save()
        if not chat:
            print(f"{r['id']}: Jira updated (Google Chat is disabled).")
            try:
                self.deliver_report(r)
            except (OSError, RuntimeError, ValueError, KeyError) as e:
                self.retry(r, e)
                raise
            self.tidy()
            return
        print(
            f"{r['id']} scheduled for {self.when(r)} in {r['space']}\n{r['text']}"
        )
        self.wake(r)
        self.tidy()

    def write_work_done(self, r, row, issue, day):
        """Append this report's commits to Work Done and record them in the issue property.

        The property entry is saved first as unwritten, then the description, then the
        entry is marked written, so a rerun after a failure neither loses nor repeats
        bullets.
        """
        key = row["key"]
        doc = copy.deepcopy(issue["fields"]["description"])
        if not doc:
            raise ValueError(f"{key}: missing description; restore Work Done and retry.")
        record = self.jira.get_property(row["id"], PROPERTY) or {"version": 1, "reports": []}
        entry = next((e for e in record["reports"] if e["id"] == r["id"]), None)
        if entry and entry.get("written"):
            return
        done = {sha for e in record["reports"] if e["id"] != r["id"] for sha in e.get("commits", [])}
        done |= set(section_links(doc))  # older reports linked each commit in Work Done
        commits = [
            c for c in row["commits"]
            if commit_sha(c) not in done and c["url"] not in done
        ]
        # A summary replaces the per-commit lines when every commit is still new.
        lines = row.get("lines") if commits and len(commits) == len(row["commits"]) else None
        lines = lines or [c["summary"] for c in commits]
        if entry is None:
            entry = {"id": r["id"], "day": day, "commits": [commit_sha(c) for c in commits],
                     "lines": lines, "written": False}
            record["reports"].append(entry)
            self.jira.set_property(row["id"], PROPERTY, record)
        elif collections.Counter(entry.get("lines", lines)) <= collections.Counter(day_texts(doc, day)):
            lines = []  # an earlier attempt already wrote them
        else:
            lines = entry.get("lines", lines)
        if append_bullets(doc, [{"summary": line} for line in lines], day):
            self.jira.api("/rest/api/3/issue/" + row["id"], {"fields": {"description": doc}}, "PUT")
        entry["written"] = True
        self.jira.set_property(row["id"], PROPERTY, record)

    def when(self, r):
        zone = ZoneInfo(self.c["timezone"])
        return datetime.datetime.fromtimestamp(r["due"], zone).strftime("%Y-%m-%d %H:%M")

    def wake(self, r):
        """Register the one-time wake-up that sends this report when it is due."""
        try:
            scheduler.schedule(r["id"], r["due"], self.c, ROOT)
        except scheduler.NotScheduled:
            print(f"No scheduler configured: run task-report deliver after {self.when(r)}.")
            return
        except (RuntimeError, ValueError, OSError) as e:
            print(
                f"Warning: {e}\nThe report is queued but nothing will send it. "
                f"Retry with task-report schedule {r['id']}, "
                f"or run task-report deliver after {self.when(r)}.",
                file=sys.stderr,
            )
            return
        r["wake"] = True
        self.save()

    def tidy(self):
        """Delete the wake-ups of reports that are finished, cancelled or undone."""
        done = [
            r
            for r in self.s["reports"].values()
            if r.get("wake") and r["status"] in ("sent", "done", "cancelled", "undone")
        ]
        try:
            scheduler.unschedule([r["id"] for r in done], self.c)
        except (RuntimeError, ValueError, OSError):
            return
        for r in done:
            r["wake"] = False
        if done:
            self.save()

    def undo(self, r, confirm=True):
        """Reverse a report: stop its delivery, remove its Work Done bullets and restore the boundary."""
        later = [row["key"] for row in r["rows"] if self.s["latest"].get(row["key"]) != r["id"]]
        if later:
            raise ValueError(
                f"A later report exists for {', '.join(later)}. Undo that one first."
            )
        if r["status"] == "undone":
            raise ValueError(f"Report {r['id']} is already undone.")
        unsent = r["status"] in ("writing", "queued", "sending")
        summary = ", ".join(
            f"{row['key']} ({len(row['commits'])} commits, {row['percent']}%)" for row in r["rows"]
        )
        print(f"Undo report {r['id']} [{r['status']}]: {summary}")
        if not r.get("chat", True):
            print("- no Chat message (Google Chat is disabled)")
        else:
            print("- " + ("cancel the Chat message" if unsent else "the Chat message was already sent; delete it in Chat yourself"))
        print("- remove this report's commit bullets from Work Done in Jira")
        print("- restore the reporting start so these commits are reported again")
        if confirm and input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing changed.")
            return
        if unsent:
            r["status"] = "cancelled"
            self.save()
        for row in r["rows"]:
            if row["commits"]:
                record = self.jira.get_property(row["id"], PROPERTY) or {"reports": []}
                entry = next((e for e in record["reports"] if e["id"] == r["id"]), None)
                issue = self.jira.issue(row["id"])
                doc = copy.deepcopy(issue["fields"]["description"])
                if entry:
                    shas = set(entry["commits"])
                    texts = entry.get("lines") or [c["summary"] for c in row["commits"] if commit_sha(c) in shas]
                    changed = doc and remove_bullets(doc, day=entry["day"], texts=texts)
                else:  # reports from before the issue property: bullets link their commits
                    changed = doc and remove_bullets(doc, {c["url"] for c in row["commits"]})
                if changed:
                    self.jira.api(
                        "/rest/api/3/issue/" + row["id"],
                        {"fields": {"description": doc}},
                        "PUT",
                    )
                if entry:
                    record["reports"].remove(entry)
                    self.jira.set_property(row["id"], PROPERTY, record)
            before = row.get("before")
            if before is None:
                # Reports prepared before `undo` existed: start at the first commit's parent.
                first = row["commits"][0]["url"].rstrip("/").rsplit("/", 1)[-1] if row["commits"] else row["head"]
                before = {"sha": git("rev-parse", first + "^") if row["commits"] else row["head"]}
            binding = self.s["branches"].setdefault(row["key"], {})
            binding["sha"] = before["sha"]
            for field in ("percent", "reported"):
                if before.get(field) is None:
                    binding.pop(field, None)
                else:
                    binding[field] = before[field]
            if before.get("latest"):
                self.s["latest"][row["key"]] = before["latest"]
            else:
                self.s["latest"].pop(row["key"], None)
            if row.get("closed") and row["percent"] == 100:
                print(f"{row['key']} was moved to Done; reopen it in Jira if needed.")
        r["status"] = "undone"
        self.save()
        self.tidy()
        print(f"Undone {r['id']}. Run prepare to report again.")

    def retry(self, r, error):
        """Record a failed delivery and register the next attempt.

        Task Scheduler cannot retry by exit code (conhost --headless always reports 0),
        so each failure schedules its own follow-up wake-up on every backend.
        """
        r["error"] = " ".join(str(error).split())[:600]
        attempt = r.get("attempts", 0) + 1
        r["attempts"] = attempt
        self.save()
        if attempt > len(RETRY_MINUTES):
            return
        try:
            scheduler.schedule(
                r["id"],
                time.time() + 60 * RETRY_MINUTES[attempt - 1],
                self.c,
                ROOT,
                attempt,
            )
        except (scheduler.NotScheduled, RuntimeError, ValueError, OSError):
            return
        r["wake"] = True
        self.save()

    def deliver(self):
        failures = []
        for r in self.s["reports"].values():
            if (
                r["status"] not in ("queued", "sending", "closing")
                or time.time() < r["due"]
            ):
                continue
            try:
                self.deliver_report(r)
            except (OSError, RuntimeError, ValueError, KeyError) as e:
                failures.append(f"{r['id']}: {e}")
                self.retry(r, e)
        if failures:
            raise RuntimeError("\n".join(failures))

    def deliver_report(self, r):
        """Send the Chat message (when enabled), then close 100% tasks this report controls."""
        chat = r.get("chat", True)
        if chat and r["status"] in ("queued", "sending"):
            r["status"] = "sending"
            self.save()
            r["message"] = deliver_chat(
                read(LOCAL / "google.json")["installed"],
                read(LOCAL / "oauth.json")["refresh_token"],
                r,
            )
            r["status"] = "closing"
            self.save()
        for row in r["rows"]:
            if (
                row["percent"] != 100
                or self.s["latest"].get(row["key"]) != r["id"]
                or row.get("closed")
            ):
                continue
            me = self.jira.api("/rest/api/3/myself")["accountId"]
            issue = self.jira.issue(row["id"])
            if eligible(issue, me):
                path = "/rest/api/3/issue/" + row["id"] + "/transitions"
                transitions = self.jira.api(path)["transitions"]
                target = unique(
                    [
                        t["id"]
                        for t in transitions
                        if t["to"]["name"] == self.c["done_status"]
                        and t["to"]["statusCategory"]["key"] == "done"
                    ],
                    "Done transition",
                )
                self.jira.api(path, {"transition": {"id": target}})
            row["closed"] = True
            self.save()
        r["status"] = "sent" if chat else "done"
        r.pop("error", None)
        self.save()


def checked_key(key, c):
    if not re.fullmatch(re.escape(c["project"]) + r"-\d+", key):
        raise ValueError("Invalid issue key: " + key)
    return key


def workday_numbers(names):
    """Weekday numbers (Monday = 0) for a list of day names; three-letter names work too."""
    if isinstance(names, str) or not isinstance(names, (list, tuple)) or not names:
        raise ValueError('workdays must be a list of day names, for example ["monday", "friday"]')
    days = set()
    for name in names:
        key = str(name).strip().lower()
        match = [i for i, day in enumerate(WEEKDAYS) if key in (day, day[:3])]
        if not match:
            raise ValueError(f"Unknown day in workdays: {name!r}")
        days.add(match[0])
    return days


def report_day(override, timezone, workdays=DEFAULT_WORKDAYS, today=None):
    """Date shown in the Chat message and the Work Done heading.

    The last workday before today, unless overridden. With the default Sunday-Thursday week,
    a report prepared on Sunday, Friday or Saturday is dated Thursday.
    """
    if override:
        try:
            return datetime.datetime.strptime(override, DAY_FORMAT).strftime(DAY_FORMAT)
        except ValueError:
            raise ValueError("--date must be DD-MM-YYYY, for example 02-12-2026") from None
    days = workday_numbers(workdays)
    day = today or datetime.datetime.now(ZoneInfo(timezone)).date()
    while True:
        day -= datetime.timedelta(days=1)
        if day.weekday() in days:
            return day.strftime(DAY_FORMAT)


def delay_minutes(value):
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        raise ValueError("Delay must be a whole number of minutes") from None
    if not 0 <= minutes <= 1440:
        raise ValueError("Delay must be 0 through 1440 minutes")
    return minutes


def percent(value):
    p = int(value)
    if not 0 <= p <= 100:
        raise ValueError("Progress must be 0 through 100")
    return p


def show(app, label=False):
    late = {r["id"] for r in app.overdue()}
    for r in app.s["reports"].values():
        when = app.when(r) if r.get("due") else "-"
        note = " OVERDUE" if r["id"] in late else ""
        if r.get("error") and r["status"] not in ("sent", "cancelled"):
            note += f" (last error: {r['error']})"
        prefix = f"[{app.c['name']}] " if label else ""
        print(prefix + r["id"], r["status"], when, (r.get("space") or "no chat") + note)


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--project",
        help="Project name in projects/ (default: the project whose repo you are in)",
    )
    parser = argparse.ArgumentParser(prog="task-report")
    sub = parser.add_subparsers(dest="cmd", required=True)
    add_parser = sub.add_parser
    sub.add_parser = lambda *args, **kw: add_parser(*args, parents=[common], **kw)
    create = sub.add_parser("create")
    for arg in ("title", "type", "adopt"):
        create.add_argument("--" + arg)
    create.add_argument("--resume", action="store_true")
    create.add_argument("--clear-attempt", action="store_true")
    prepare = sub.add_parser("prepare")
    prepare.add_argument(
        "--max-commits",
        type=int,
        help="Report at most this many oldest commits per issue",
    )
    prepare.add_argument(
        "--progress", action="append", default=[], metavar="KEY=PERCENT"
    )
    prepare.add_argument(
        "--date",
        metavar="DD-MM-YYYY",
        help="Date for the Chat message and Work Done heading (default: the previous workday)",
    )
    prepare.add_argument(
        "--delay",
        type=int,
        metavar="MINUTES",
        help="Minutes before the Chat message is sent (default: delay_minutes in the settings, else 30)",
    )
    prepare.add_argument(
        "--no-summary",
        action="store_true",
        help="Write one Work Done line per commit message, without a summary",
    )
    prepare.add_argument(
        "--yes",
        action="store_true",
        help="Accept the Work Done summary without asking",
    )
    prepare.add_argument(
        "--agent",
        choices=("auto",) + summary.AGENTS + ("none",),
        help="Agent that writes the Work Done summary this time, without fallback "
        "(default: [summary] agent in the settings, else auto)",
    )
    prepare.add_argument("--model", help="Model for that agent (default: the agent's own)")
    prepare.add_argument(
        "--effort",
        choices=summary.EFFORTS,
        help=f"Reasoning effort for the summary (default: [summary] effort, else {summary.DEFAULT_EFFORT}; "
        "default keeps the agent's own)",
    )
    prepare.add_argument(
        "--agent-timeout",
        type=int,
        metavar="SECONDS",
        help=f"Seconds to wait for each summary (default: [summary] timeout, else {summary.DEFAULT_TIMEOUT})",
    )
    undo = sub.add_parser("undo", help="Reverse the most recent report (or REPORT_ID)")
    undo.add_argument("id", nargs="?")
    undo.add_argument("--yes", action="store_true", help="Skip the confirmation")
    for cmd in ("cancel", "preview", "schedule"):
        sub.add_parser(cmd).add_argument("id")
    for cmd in ("list", "deliver", "authorize"):
        sub.add_parser(cmd)
    bind = sub.add_parser("bind")
    bind.add_argument("key")
    bind.add_argument("branch")
    bind.add_argument(
        "--from",
        dest="since",
        metavar="COMMIT",
        help="Report commits after this one (default: the branch tip at the first report)",
    )
    a = parser.parse_args()
    os.umask(0o077)
    LOCAL.mkdir(exist_ok=True, mode=0o700)
    with (LOCAL / "lock").open("a+") as handle:
        lock(handle)
        if a.cmd == "authorize":
            write(
                LOCAL / "oauth.json",
                {"refresh_token": authorize(read(LOCAL / "google.json")["installed"])},
            )
            print("Google authorization saved.")
            return
        name = a.project or detect_project()
        if a.cmd in ("deliver", "list") and not a.project:
            # Delivery always covers every project; list does outside a project repo.
            names = project_names() if a.cmd == "deliver" or not name else [name]
            failures = []
            for each in names:
                try:
                    app = App(each, handle)
                    if a.cmd == "deliver":
                        app.deliver()
                    else:
                        show(app, label=len(names) > 1)
                except (OSError, ValueError, KeyError, RuntimeError) as e:
                    failures.append(f"{each}: {e}")
            if failures:
                raise RuntimeError("\n".join(failures))
            return
        if not name:
            raise ValueError(
                "Run inside a configured project repository or pass --project NAME. "
                f"Configured projects: {', '.join(project_names()) or 'none'}."
            )
        app = App(name, handle)
        if a.cmd == "create":
            if a.clear_attempt:
                if app.s.get("creation", {}).get("key"):
                    raise ValueError("Issue already exists; use --resume.")
                app.s.pop("creation", None)
                app.save()
            else:
                app.create(a)
        elif a.cmd == "bind":
            key = checked_key(a.key, app.c)
            if a.branch not in refs():
                raise ValueError("Select an existing local branch.")
            binding = app.s["branches"].setdefault(key, {})
            binding["ref"] = a.branch
            if a.since:
                sha = git("rev-parse", "--verify", a.since + "^{commit}")
                if git("merge-base", "--is-ancestor", sha, "refs/heads/" + a.branch, check=False):
                    raise ValueError(f"{a.since} is not in the history of {a.branch}.")
                binding["sha"] = sha
                binding.pop("reported", None)
                count = git("rev-list", "--count", sha + "..refs/heads/" + a.branch)
                print(f"{key}: the next report starts after {sha[:8]} ({count} commits on {a.branch}).")
            app.save()
        elif a.cmd == "prepare":
            app.prepare(a)
        elif a.cmd == "deliver":
            app.deliver()
        elif a.cmd == "undo":
            if a.id:
                r = app.s["reports"].get(a.id)
                if r is None:
                    raise ValueError(f"Unknown report {a.id}. See task-report list.")
            else:
                # Cancelled reports count too: their Jira bullets were already written.
                active = [r for r in app.s["reports"].values() if r["status"] != "undone"]
                if not active:
                    raise ValueError("No report to undo.")
                r = active[-1]
            app.undo(r, confirm=not a.yes)
        elif a.cmd == "list":
            show(app)
        else:
            r = app.s["reports"].get(a.id)
            if r is None:
                raise ValueError(f"Unknown report {a.id}. See task-report list.")
            if a.cmd == "preview":
                print(r["status"], r["space"], r["text"], sep="\n")
            elif a.cmd == "schedule":
                if r["status"] not in ("queued", "sending", "closing"):
                    raise ValueError("Only an unsent report can be scheduled.")
                app.wake(r)
                if r.get("wake"):
                    print(f"{r['id']} will send at {app.when(r)}.")
            else:
                if r["status"] not in ("writing", "queued", "sending"):
                    raise ValueError("Report cannot be cancelled at this stage.")
                was = r["status"]
                r["status"] = "cancelled"
                app.save()
                print("Cancelled", r["id"])
                if was == "sending":
                    print(
                        "A send was attempted. If the message appears in Chat, delete it there."
                    )
                app.tidy()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, EOFError) as err:
        sys.exit(str(err))
