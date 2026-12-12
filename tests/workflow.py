import argparse
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import integrations
import summary
import tasks

REAL_SUMMARIZE = summary.summarize  # setUp replaces it, so tests stay offline


class FakeJira:
    def __init__(self, site):
        self.site = site
        self.issues = {}
        self.transitions = []
        self.properties = {}
        self.reporter = "me"
        self.reporter_on_screen = True

    def creation_fields(self, config, kind, title, template):
        return {
            "summary": title,
            "description": template,
            "assignee": {"accountId": "me"},
            "reporter": {"accountId": self.reporter},
        }

    def api(self, path, body=None, method=None):
        if path.endswith("/myself"):
            return {"accountId": "me"}
        if path.endswith("/transitions"):
            if body:
                self.transitions.append(path)
                return {}
            return {
                "transitions": [
                    {
                        "id": "1",
                        "to": {"name": "Done", "statusCategory": {"key": "done"}},
                    }
                ]
            }
        if path.endswith("/issue") and body:
            if "reporter" in body["fields"] and not self.reporter_on_screen:
                raise RuntimeError(
                    'POST example.atlassian.net: HTTP 400: {"errorMessages":[],"errors":{"reporter":'
                    '"Field \'reporter\' cannot be set. It is not on the appropriate screen, or unknown."}}'
                )
            self.issues["1"] = {
                "key": "PROJ-1",
                "id": "1",
                "fields": {
                    **body["fields"],
                    "status": {"statusCategory": {"key": "new"}},
                },
            }
            return self.issues["1"]
        if method == "PUT":
            self.issues["1"]["fields"].update(body["fields"])
            return {}
        raise AssertionError(path)

    def assigned(self, project):
        return list(self.issues.values())

    def get_property(self, issue, name):
        return copy.deepcopy(self.properties.get((issue, name)))

    def set_property(self, issue, name, value):
        self.properties[(issue, name)] = copy.deepcopy(value)

    def issue(self, key):
        return copy.deepcopy(self.issues["1"])


class Workflow(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext if hasattr(self, "enterContext") else self.managed
        tmp = Path(stack(tempfile.TemporaryDirectory()))
        root = tmp / "checkout"
        root.mkdir()

        def git(*args):
            return subprocess.run(
                ["git", *args], cwd=root, check=True, capture_output=True, text=True
            ).stdout.strip()

        self.git = git
        git("init", "-b", "main")
        git("config", "user.email", "fixture@example.test")
        git("config", "user.name", "Fixture")
        git("commit", "--allow-empty", "-m", "Base")
        git("init", "--bare", str(tmp / "remote.git"))
        git("remote", "add", "origin", str(tmp / "remote.git"))
        git("push", "origin", "main")
        # The tool lives apart from the repository it reports on.
        tool = tmp / "tool"
        local = tool / ".local"
        local.mkdir(parents=True)
        (tool / "templates").mkdir()
        (tool / "projects").mkdir()
        (tool / "templates/issue.json").write_bytes(
            (tasks.ROOT / "templates/issue.json").read_bytes()
        )
        # Tests write JSON settings (still supported) built from the TOML examples.
        tasks.write(tool / "defaults.json", tasks.read_settings(tasks.ROOT / "defaults.example.toml"))
        project = tasks.read_settings(tasks.ROOT / "project.example.toml")
        project.update(repo=str(root), chat_space="spaces/example", chat_enabled=True)
        tasks.write(tool / "projects/test.json", project)
        for name, data in [
            ("jira", {}),
            ("google", {"installed": {}}),
            ("oauth", {"refresh_token": "dummy"}),
        ]:
            tasks.write(local / (name + ".json"), data)
        stack(patch.multiple(tasks, ROOT=tool, LOCAL=local, REPO=None))
        c = tasks.load_config("test")
        self.jira = FakeJira(c["jira_site"])
        stack(patch.object(tasks, "Jira", return_value=self.jira))
        stack(contextlib.redirect_stdout(io.StringIO()))
        self.app = tasks.App("test")
        self.output = stack(
            patch.object(
                tasks, "deliver_chat", return_value="spaces/example/messages/1"
            )
        )
        self.clock = stack(patch.object(tasks.time, "time", return_value=1000))
        self.wakeups = stack(patch.object(tasks.scheduler, "schedule"))
        # Offline: Claude counts as not configured unless a test fakes it.
        stack(patch.object(tasks.summary, "summarize", side_effect=tasks.summary.NotConfigured("offline")))
        self.unwakes = stack(patch.object(tasks.scheduler, "unschedule"))

    def managed(self, manager):
        value = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return value

    def create(self):
        self.app.create(
            argparse.Namespace(title="Test", type="fix", adopt=None, resume=False)
        )
        self.git("switch", "fix/PROJ-1-test")

    def bullets(self):
        """Texts of the bullets in the test issue's Work Done section."""
        doc = self.jira.issue("1")["fields"]["description"]
        a, b = tasks.work_section(doc)
        return [tasks.item_text(li) for n in doc["content"][a:b] if n["type"] == "bulletList" for li in n["content"]]

    def recorded(self):
        record = self.jira.get_property("1", tasks.PROPERTY) or {"reports": []}
        return [sha for e in record["reports"] for sha in e["commits"]]

    def push(self):
        self.git(
            "commit",
            "--allow-empty",
            "-m",
            "[PROJ-1][Test][UPDATE] Preserve human notes",
        )
        self.git("push", "origin", "HEAD")
        return self.git("rev-parse", "HEAD")

    def report(self, p):
        self.app.prepare(
            argparse.Namespace(progress=["PROJ-1=" + str(p)], max_commits=None)
        )
        return list(self.app.s["reports"].values())[-1]

    def test_create(self):
        self.create()
        self.assertEqual(self.git("branch", "--show-current"), "fix/PROJ-1-test")
        self.assertEqual(
            self.jira.issue("1")["fields"]["description"],
            tasks.read(tasks.ROOT / "templates/issue.json"),
        )
        self.assertEqual(
            self.app.s["branches"]["PROJ-1"]["sha"], self.git("rev-parse", "main")
        )

    def test_reporter_not_on_create_screen(self):
        self.jira.reporter_on_screen = False
        self.create()
        fields = self.jira.issues["1"]["fields"]
        self.assertNotIn("reporter", fields)  # Jira makes the token's account the Reporter
        self.assertEqual(fields["assignee"], {"accountId": "me"})
        self.assertNotIn("creation", self.app.s)

    def test_reporter_not_on_create_screen_other_account(self):
        self.jira.reporter_on_screen = False
        self.jira.reporter = "someone-else"
        with self.assertRaisesRegex(ValueError, "doesn't allow setting Reporter"):
            self.create()
        self.assertEqual(self.jira.issues, {})
        self.assertNotIn("creation", self.app.s)

    def test_create_starts_from_remote_base(self):
        # Local main is one commit behind origin/main.
        self.git("commit", "--allow-empty", "-m", "Colleague's work")
        self.git("push", "origin", "main")
        latest = self.git("rev-parse", "HEAD")
        self.git("reset", "--hard", "HEAD~1")
        self.create()
        self.assertEqual(self.git("rev-parse", "HEAD"), latest)
        self.assertEqual(self.app.s["branches"]["PROJ-1"]["sha"], latest)

    def test_create_falls_back_to_local_base(self):
        self.git("remote", "remove", "origin")
        local = self.git("rev-parse", "main")
        self.create()
        self.assertEqual(self.app.s["branches"]["PROJ-1"]["sha"], local)

    def test_merged_base_commits_skipped(self):
        self.create()
        # A colleague's commit on main, outside the convention, merged into the task branch.
        self.git("switch", "main")
        self.git("commit", "--allow-empty", "-m", "PROJ-9 create an empty data source")
        self.git("push", "origin", "main")
        self.git("switch", "fix/PROJ-1-test")
        self.git("merge", "--no-ff", "--no-edit", "main")
        own = self.push()
        self.report(40)
        report = list(self.app.s["reports"].values())[-1]
        self.assertEqual([c["sha"] for c in report["rows"][0]["commits"]], [own])

    def test_other_task_commits_skipped(self):
        self.create()
        # This branch was built on another task's work, whose subject misses a bracket.
        self.git("commit", "--allow-empty", "-m", "[PROJ-2][ADD] specs")
        self.git("push", "origin", "HEAD")
        own = self.push()
        self.report(40)
        report = list(self.app.s["reports"].values())[-1]
        self.assertEqual([c["sha"] for c in report["rows"][0]["commits"]], [own])

    def test_malformed_commit_naming_this_task_stops(self):
        self.create()
        self.git("commit", "--allow-empty", "-m", "[PROJ-1][ADD] specs")
        self.git("push", "origin", "HEAD")
        self.push()
        with self.assertRaisesRegex(ValueError, "reconcile malformed commit"):
            self.report(40)

    def test_malformed_task_commit_stops(self):
        self.create()
        self.git("commit", "--allow-empty", "-m", "fixed the thing")
        self.git("push", "origin", "HEAD")
        self.push()
        with self.assertRaisesRegex(ValueError, "reconcile malformed commit"):
            self.report(40)

    def test_creation_defaults(self):
        client = integrations.Jira(
            self.app.c, {"email": "unit@example.test", "jira_token": "dummy"}
        )
        result = {
            "/rest/api/3/user/search?query=Jane+Doe": [
                {"displayName": "Jane Doe", "accountId": "abc", "active": True}
            ],
            "/rest/api/3/field": [
                {"name": "Sprint", "id": "sprintField"},
                {"name": "Category", "id": "categoryField"},
            ],
            "/rest/agile/1.0/board/42/sprint?state=active,future&startAt=0": {
                "values": [{"name": "Sprint 12", "id": 81}],
                "isLast": True,
            },
        }
        self.app.c["sprint"]["boardId"] = 42
        with patch.object(client, "api", side_effect=result.__getitem__):
            fields = client.creation_fields(self.app.c, "fix", "Example", {})
        self.assertEqual(fields["reporter"], {"accountId": "abc"})
        self.assertEqual(fields["assignee"], fields["reporter"])
        self.assertEqual(fields["sprintField"], 81)
        self.assertEqual(
            fields["categoryField"], {"value": "Backend"}
        )

    def test_partial_write(self):
        self.create()
        self.push()
        original = self.jira.api

        def lost_response(path, body=None, method=None):
            response = original(path, body, method)
            if method == "PUT":
                raise RuntimeError("response lost")
            return response

        with (
            patch.object(self.jira, "api", side_effect=lost_response),
            self.assertRaises(RuntimeError),
        ):
            self.report(75)
        self.app = tasks.App("test")
        report = self.report(75)
        self.assertEqual(report["status"], "queued")
        document = self.jira.issue("1")["fields"]["description"]
        self.assertEqual(self.bullets(), ["Preserve human notes"])  # not written twice
        levels = [n["attrs"]["level"] for n in document["content"] if n["type"] == "heading"]
        self.assertEqual(levels, [2, 2, 2, 2, 2])

    def test_other_machine_uses_issue_property(self):
        """A second install has no local state: the issue property says what was reported."""
        self.create()
        first = self.push()
        self.report(30)
        self.app.s["branches"].clear()  # as on a fresh machine
        self.app.s["reports"].clear()
        self.app.s["latest"].clear()
        self.app.save()
        second = self.push()
        r = self.report(50)
        self.assertEqual([c["sha"] for c in r["rows"][0]["commits"]], [second])
        self.assertEqual(self.recorded(), [first, second])
        self.assertEqual(len(self.bullets()), 2)

    def test_recorded_commits_never_repeat(self):
        """Commits in the issue property are skipped even if the local boundary is older."""
        self.create()
        start = self.app.s["branches"]["PROJ-1"]["sha"]
        self.push()
        self.report(30)
        self.app.s["branches"]["PROJ-1"]["sha"] = start  # e.g. bind --from an older commit
        newer = self.push()
        r = self.report(50)
        self.assertEqual([c["sha"] for c in r["rows"][0]["commits"]], [newer])
        self.assertEqual(len(self.bullets()), 2)

    def summarized(self, *outcomes, answers=("y",), **flags):
        """Prepare a 40% report with the summary agent returning `outcomes` in turn."""
        calls = []

        def fake(title, messages, **kw):
            calls.append(dict(kw, title=title, messages=messages))
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        with patch.object(tasks.summary, "summarize", side_effect=fake), \
                patch("builtins.input", side_effect=list(answers)):
            self.app.prepare(argparse.Namespace(progress=["PROJ-1=40"], max_commits=None, **flags))
        return calls, list(self.app.s["reports"].values())[-1]

    def test_summary_replaces_commit_lines(self):
        self.create()
        self.push()
        self.push()
        calls, r = self.summarized(["Kept your notes safe during updates"])
        (call,) = calls
        self.assertEqual((call["title"], call["messages"]), ("Test", ["Preserve human notes"] * 2))
        self.assertEqual((call["max_lines"], call["agents"], call["models"], call["timeout"], call["effort"]),
                         (10, ["auto"], {}, tasks.summary.DEFAULT_TIMEOUT, "low"))
        self.assertEqual(self.bullets(), ["Kept your notes safe during updates"])
        self.assertEqual(len(self.recorded()), 2)
        self.assertIn("commits:\n- ", r["text"])  # Chat still lists the commit URLs
        self.app.undo(r, confirm=False)
        self.assertEqual(self.bullets(), [])

    def test_summary_regenerate_or_decline(self):
        self.create()
        self.push()
        calls, r = self.summarized(["First try"], ["Second try"], answers=("r", "c"))
        self.assertEqual(len(calls), 2)
        self.assertIs(calls[0]["failed"], calls[1]["failed"])  # one failure memory per run
        self.assertEqual(self.bullets(), ["Preserve human notes"])  # declined: commit messages

    def test_summary_falls_back_to_commit_messages(self):
        self.create()
        self.push()
        # No coding agent installed: the commit messages are used, without asking.
        self.summarized(tasks.summary.NotConfigured("none installed"), answers=())
        self.assertEqual(self.bullets(), ["Preserve human notes"])
        self.push()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.summarized(RuntimeError("claude: Credit balance is too low"), answers=())
        self.assertIn("no summary (claude: Credit balance is too low)", out.getvalue())
        self.assertEqual(self.bullets(), ["Preserve human notes"] * 2)
        self.push()
        with contextlib.redirect_stdout(io.StringIO()):
            self.summarized(KeyboardInterrupt(), answers=())  # Ctrl+C while waiting: skip it
        self.assertEqual(self.bullets(), ["Preserve human notes"] * 3)

    def test_summary_options(self):
        self.create()
        self.push()
        calls, _ = self.summarized(answers=(), no_summary=True)
        self.assertEqual(calls, [])
        self.push()
        self.app.c["summary"] = {"agent": "gemini", "fallback": ["codex"], "model": "m1",
                                 "codex_model": "m2", "timeout": 30}
        calls, _ = self.summarized(["Done"], answers=(), yes=True)  # accepted without asking
        self.assertEqual((calls[0]["agents"], calls[0]["models"], calls[0]["timeout"]),
                         (["gemini", "codex"], {"gemini": "m1", "codex": "m2"}, 30))
        self.assertEqual(self.bullets(), ["Preserve human notes", "Done"])
        # --agent, --model and --agent-timeout override the settings, without fallback.
        self.push()
        calls, _ = self.summarized(["Over"], agent="copilot", model="m3", agent_timeout=15, effort="high")
        self.assertEqual((calls[0]["agents"], calls[0]["models"]["copilot"], calls[0]["timeout"], calls[0]["effort"]),
                         (["copilot"], "m3", 15, "high"))
        self.push()
        calls, _ = self.summarized(answers=(), agent="none")
        self.assertEqual(calls, [])
        self.app.c["summary"] = {"enabled": False}
        self.push()
        calls, _ = self.summarized(answers=())
        self.assertEqual(calls, [])
        self.push()
        calls, _ = self.summarized(["On"], agent="claude")  # --agent turns it on for one run
        self.assertEqual(calls[0]["agents"], ["claude"])
        self.app.c["summary"] = {"agents": ["codex", "claude"]}  # the earlier list form
        self.push()
        calls, _ = self.summarized(["Old"])
        self.assertEqual(calls[0]["agents"], ["codex", "claude"])
        self.app.c["summary"] = {}
        with self.assertRaisesRegex(ValueError, "--model needs --agent"):
            self.summarized(model="m1")
        with self.assertRaisesRegex(ValueError, "timeout"):
            self.summarized(agent="claude", agent_timeout=5)

    def test_summary_settings(self):
        self.create()
        self.push()
        self.app.c["summary"] = {"max_lines": 3}
        calls, _ = self.summarized(["One", "Two"])  # fewer than the maximum is fine
        self.assertEqual(calls[0]["max_lines"], 3)
        self.assertEqual(self.bullets(), ["One", "Two"])
        self.assertIn("at most 3 lines", tasks.summary.SYSTEM.format(max_lines=3))
        bad = [{"max_lines": v} for v in (0, 51, "ten", True)]
        bad += [{"agent": v} for v in ("gpt", 3)]
        bad += [{"fallback": v} for v in ("codex", ["nope"])]
        bad += [{"timeout": v} for v in (5, 601, "60")]
        bad += [{"effort": v} for v in ("extreme", 1)]
        bad += [{"agent": "command"}, {"command": "my-agent"}, {"model": "m"}, {"claude_model": 1}]
        for setting in bad:
            project = tasks.read(tasks.ROOT / "projects/test.json")
            project["summary"] = setting
            tasks.write(tasks.ROOT / "projects/test.json", project)
            with self.assertRaises(ValueError, msg=setting):
                tasks.load_config("test")
        project["summary"] = {"agent": "command", "command": ["my-agent", "-q"], "timeout": 600, "effort": "default"}
        tasks.write(tasks.ROOT / "projects/test.json", project)
        tasks.load_config("test")

    def test_state(self):
        self.create()
        sha = self.push()
        self.app.s["branches"].clear()
        self.app.prepare(argparse.Namespace(progress=["PROJ-1=40"], max_commits=None))
        self.assertEqual(tasks.App("test").s["branches"]["PROJ-1"]["sha"], sha)
        self.assertEqual(self.app.s["reports"], {})

    def test_prepare(self):
        self.create()
        sha = self.push()
        r = self.report(100)
        url = self.app.c["bitbucket_repo"] + "/commits/" + sha
        # Work Done gets plain text; the commit is recorded in the hidden issue property.
        self.assertEqual(self.bullets(), ["Preserve human notes"])
        self.assertEqual(tasks.section_links(self.jira.issue("1")["fields"]["description"]), [])
        self.assertEqual(self.recorded(), [sha])
        self.assertEqual(
            r["text"],
            r["day"] + "\n\ntask url: " + r["rows"][0]["url"]
            + "\ncommits:\n- " + url + "\nprogress: 100%",
        )
        with patch.object(sys, "argv", ["task-report", "cancel", r["id"], "--project", "test"]):
            tasks.main()
        self.app = tasks.App("test")
        self.assertEqual(self.app.s["reports"][r["id"]]["status"], "cancelled")
        r2 = self.report(80)
        self.assertNotIn("commits:", r2["text"])
        self.assertEqual(self.bullets(), ["Preserve human notes"])

    def test_deliver(self):
        self.create()
        self.push()
        first = self.report(100)
        self.clock.return_value = 1050
        self.report(80)
        self.clock.return_value = 2799
        self.app.deliver()
        self.output.assert_not_called()
        self.clock.return_value = 2800
        self.app.deliver()
        self.assertEqual(first["status"], "sent")
        self.assertEqual(self.jira.transitions, [])
        self.clock.return_value = 2850
        self.app.deliver()
        last = self.report(100)
        self.clock.return_value = 4650
        self.output.side_effect = [RuntimeError("lost response"), "message"]
        with self.assertRaises(RuntimeError):
            self.app.deliver()
        self.assertEqual(tasks.App("test").s["reports"][last["id"]]["status"], "sending")
        self.app = tasks.App("test")
        self.app.deliver()
        self.app.deliver()
        self.assertEqual(self.jira.transitions, ["/rest/api/3/issue/1/transitions"])
        self.assertEqual(
            [c.args[2]["id"] for c in self.output.call_args_list[-2:]], [last["id"]] * 2
        )


    def test_wakeup(self):
        self.create()
        self.push()
        first = self.report(40)
        self.assertEqual(self.wakeups.call_args.args[:2], (first["id"], 2800))
        self.assertTrue(first["wake"])

        # Registration failure leaves the report queued and tells the user how to recover.
        self.push()
        self.wakeups.side_effect = RuntimeError("no interop")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            second = self.report(60)
        self.assertEqual(second["status"], "queued")
        self.assertNotIn("wake", second)
        self.assertIn("schedule " + second["id"], err.getvalue())
        self.wakeups.side_effect = None

        # A failed send records the error and registers its own retry task.
        self.clock.return_value = 2800
        self.output.side_effect = RuntimeError("offline")
        with self.assertRaises(RuntimeError):
            self.app.deliver()
        self.assertEqual(first["error"], "offline")
        retries = lambda rid: [c.args for c in self.wakeups.call_args_list if c.args[0] == rid and len(c.args) > 4]
        self.assertEqual([(a[1], a[4]) for a in retries(first["id"])], [(2800 + 300, 1)])
        # The second report never had a task, so its retry task becomes its wake-up.
        self.assertTrue(second["wake"])

        # Retries stop after the configured attempts.
        for _ in tasks.RETRY_MINUTES:
            with self.assertRaises(RuntimeError):
                self.app.deliver()
        self.assertEqual(
            [a[4] for a in retries(first["id"])], list(range(1, len(tasks.RETRY_MINUTES) + 1))
        )
        self.assertEqual(first["attempts"], len(tasks.RETRY_MINUTES) + 1)

        # Overdue reports are flagged before the next prepare.
        self.clock.return_value = 3200
        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch("builtins.input", return_value=""):
            self.app.prepare(argparse.Namespace(progress=[], max_commits=None))
        self.assertIn("was due", err.getvalue())

        # A later success clears the error, and tidy removes the finished report's tasks.
        self.output.side_effect = None
        self.app.deliver()
        self.assertEqual(first["status"], "sent")
        self.assertNotIn("error", first)
        self.app.tidy()
        self.assertIn(first["id"], self.unwakes.call_args.args[0])
        self.assertFalse(first["wake"])


    def test_delay(self):
        self.create()
        self.push()
        self.assertEqual(self.report(10)["due"], 1000 + 30 * 60)
        self.push()
        self.app.c["delay_minutes"] = 5
        self.assertEqual(self.report(20)["due"], 1000 + 5 * 60)
        self.push()
        self.app.prepare(
            argparse.Namespace(progress=["PROJ-1=30"], max_commits=None, delay=0)
        )
        self.assertEqual(list(self.app.s["reports"].values())[-1]["due"], 1000)
        for bad in (-1, 1441):
            with self.assertRaises(ValueError):
                self.app.prepare(
                    argparse.Namespace(progress=["PROJ-1=40"], max_commits=None, delay=bad)
                )


    def test_previous_workday(self):
        day = lambda d, workdays=tasks.DEFAULT_WORKDAYS: tasks.report_day(
            None, "UTC", workdays, tasks.datetime.date(2026, 12, d)
        )
        # 2026-12-03 is a Thursday. Default week: Sunday to Thursday.
        self.assertEqual(day(6), "03-12-2026")  # Sunday -> Thursday
        self.assertEqual(day(4), "03-12-2026")  # Friday -> Thursday
        self.assertEqual(day(5), "03-12-2026")  # Saturday -> Thursday
        self.assertEqual(day(7), "06-12-2026")  # Monday -> Sunday
        self.assertEqual(day(3), "02-12-2026")  # Thursday -> Wednesday
        monday_to_friday = ["Mon", "tue", "Wednesday", "thu", "fri"]
        self.assertEqual(day(7, monday_to_friday), "04-12-2026")  # Monday -> Friday
        self.assertEqual(day(8, ["tuesday"]), "01-12-2026")  # a week back
        self.assertEqual(self.app.c["workdays"], list(tasks.DEFAULT_WORKDAYS))
        for bad in ([], "monday", ["funday"]):
            with self.assertRaises(ValueError):
                tasks.workday_numbers(bad)

    def test_dates(self):
        self.create()
        tz = self.app.c["timezone"]
        yesterday = tasks.report_day(None, tz, self.app.c["workdays"])
        today = tasks.datetime.datetime.now(tasks.ZoneInfo(tz)).strftime("%d-%m-%Y")
        self.assertNotEqual(yesterday, today)

        def prepare(p, date=None):
            self.app.prepare(
                argparse.Namespace(progress=["PROJ-1=" + str(p)], max_commits=None, date=date)
            )
            return list(self.app.s["reports"].values())[-1]

        def outline():
            doc = self.jira.issue("1")["fields"]["description"]["content"]
            out = []
            for n in doc:
                if tasks.node_day(n):
                    out.append(("day", tasks.node_day(n)))
                elif n["type"] == "heading":
                    out.append((n["attrs"]["level"], tasks.heading_text(n)))
                elif n["type"] == "bulletList":
                    out.append(("bullets", len(n["content"])))
            return out

        self.push()
        first = prepare(10)
        self.assertEqual(first["day"], yesterday)
        self.assertTrue(first["text"].startswith(yesterday + "\n\ntask url: "))

        # Same date again: bullets join the existing list under that date.
        self.push()
        prepare(20)
        # Another date: a new heading at the end of Work Done, before Verification.
        self.push()
        prepare(30, date="05-01-2027")
        self.assertEqual(
            outline()[-6:],
            [
                (2, "Work Done"),
                ("day", yesterday),
                ("bullets", 2),
                ("day", "05-01-2027"),
                ("bullets", 1),
                (2, "Verification"),
            ],
        )
        self.assertEqual(len(self.bullets()), 3)
        with self.assertRaises(ValueError):
            prepare(40, date="2027-01-05")


    def test_handwritten_work_done(self):
        """Descriptions written by hand: a bold "Work Done:" paragraph and Jira date chips."""

        def chip(day):
            return {"type": "paragraph", "content": [{"type": "date", "attrs": {"timestamp": tasks.day_timestamp(day), "localId": "x"}}]}

        def bullets(*texts):
            return {"type": "bulletList", "content": [
                {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": t}]}]}
                for t in texts]}

        doc = {"type": "doc", "version": 1, "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "Work Done:", "marks": [{"type": "strong"}]}]},
            chip("25-11-2026"), bullets("installed tools"),
            {"type": "paragraph"},
            chip("26-11-2026"), bullets("config structure"),
            {"type": "paragraph"},
        ]}
        self.assertEqual(tasks.node_day(doc["content"][1]), "25-11-2026")
        self.assertEqual(tasks.section_links(doc), [])
        commit = lambda n: {"url": f"https://bitbucket.example/commits/{n}", "summary": f"change {n}"}

        # An existing date: the bullet joins that date's list, not the blank line after it.
        self.assertTrue(tasks.append_bullets(doc, [commit(1)], "25-11-2026"))
        self.assertEqual(len(doc["content"][2]["content"]), 2)
        added = doc["content"][2]["content"][1]["content"][0]["content"]
        self.assertEqual(added, [{"type": "text", "text": "change 1"}])
        self.assertEqual(tasks.day_texts(doc, "25-11-2026"), ["installed tools", "change 1"])
        # A new date: a date chip and list at the end, before trailing blank lines.
        self.assertTrue(tasks.append_bullets(doc, [commit(2)], "02-12-2026"))
        self.assertEqual(tasks.node_day(doc["content"][-3]), "02-12-2026")
        self.assertEqual(doc["content"][-2]["type"], "bulletList")
        self.assertEqual(doc["content"][-1], {"type": "paragraph"})
        self.assertEqual(tasks.day_texts(doc, "02-12-2026"), ["change 2"])
        self.assertFalse(tasks.append_bullets(doc, [], "02-12-2026"))


    def test_bind_from(self):
        self.create()
        start = self.git("rev-parse", "HEAD")
        self.push()
        self.push()
        self.app.s["branches"].clear()
        self.app.save()
        with patch.object(sys, "argv", ["task-report", "bind", "PROJ-1", "fix/PROJ-1-test", "--from", start, "--project", "test"]):
            tasks.main()
        self.app = tasks.App("test")
        self.assertEqual(len(self.report(50)["rows"][0]["commits"]), 2)
        with patch.object(sys, "argv", ["task-report", "bind", "PROJ-1", "fix/PROJ-1-test", "--from", "main~5", "--project", "test"]), self.assertRaises(ValueError):
            tasks.main()


    def test_undo(self):
        self.create()
        start = self.app.s["branches"]["PROJ-1"]["sha"]
        self.push()
        self.push()
        first = self.report(40)
        self.assertEqual(len(self.bullets()), 2)
        self.push()
        second = self.report(60)

        # Only the latest report for a task can be undone.
        with self.assertRaises(ValueError):
            self.app.undo(first, confirm=False)
        # Declining the confirmation changes nothing.
        with patch("builtins.input", return_value="n"):
            self.app.undo(second)
        self.assertEqual(second["status"], "queued")

        self.app.undo(second, confirm=False)
        self.assertEqual(second["status"], "undone")
        self.assertEqual(len(self.bullets()), 2)
        self.assertEqual(len(self.recorded()), 2)
        self.assertEqual(self.app.s["latest"]["PROJ-1"], first["id"])
        self.assertEqual(self.app.s["branches"]["PROJ-1"]["percent"], 40)
        with self.assertRaises(ValueError):
            self.app.undo(second, confirm=False)

        # Undo through the command line picks the most recent report that is not undone.
        self.app.save()
        with patch.object(sys, "argv", ["task-report", "undo", "--yes", "--project", "test"]):
            tasks.main()
        self.app = tasks.App("test")
        self.assertEqual(self.app.s["reports"][first["id"]]["status"], "undone")
        doc = self.jira.issue("1")["fields"]["description"]
        self.assertEqual(self.bullets(), [])
        self.assertEqual(self.recorded(), [])
        self.assertFalse(any(tasks.node_day(n) for n in doc["content"]))
        binding = self.app.s["branches"]["PROJ-1"]
        self.assertEqual(binding["sha"], start)
        self.assertNotIn("PROJ-1", self.app.s["latest"])

        # The same three commits are reported again.
        again = self.report(70)
        self.assertEqual(len(again["rows"][0]["commits"]), 3)

    def test_remove_bullets_keeps_own_notes(self):
        def chip(day):
            return {"type": "paragraph", "content": [{"type": "date", "attrs": {"timestamp": tasks.day_timestamp(day)}}]}

        own = {"type": "bulletList", "content": [{"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "meeting"}]}]}]}
        note = {"type": "paragraph", "content": [{"type": "text", "text": "notes only"}]}
        doc = {"type": "doc", "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "Work Done:"}]},
            chip("01-12-2026"), note,
            chip("02-12-2026"), own,
        ]}
        def linked(text, url):  # the older format: description plus a linked short hash
            return {"type": "listItem", "content": [{"type": "paragraph", "content": [
                {"type": "text", "text": text + " "},
                {"type": "text", "text": "abc1234", "marks": [{"type": "link", "attrs": {"href": url}}]}]}]}

        commit = {"url": "https://bitbucket.example/commits/abc", "summary": "x"}
        own["content"].append(linked("x", commit["url"]))
        tasks.append_bullets(doc, [{"url": "https://bitbucket.example/commits/def", "summary": "y"}], "03-12-2026")
        doc["content"][-1]["content"].append(linked("z", "https://bitbucket.example/commits/def"))
        # Plain bullet "y" by text under its date, linked bullets by URL.
        self.assertTrue(tasks.remove_bullets(doc, {commit["url"], "https://bitbucket.example/commits/def"}, "03-12-2026", ["y"]))
        days = [tasks.node_day(n) for n in doc["content"] if tasks.node_day(n)]
        # 01-12 has notes and 02-12 still has your bullet; only the emptied 03-12 goes.
        self.assertEqual(days, ["01-12-2026", "02-12-2026"])
        self.assertEqual(len(doc["content"][4]["content"]), 1)
        self.assertFalse(tasks.remove_bullets(doc, {commit["url"]}))


    def test_projects(self):
        """Two projects share one install: separate repos, settings and state; one deliver for both."""
        repo = Path(self.git("rev-parse", "--show-toplevel"))
        other = repo.parent / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=other, check=True)
        settings = tasks.read(tasks.ROOT / "projects/test.json")
        settings.update(repo=str(other), chat_space="spaces/other", delay_minutes=5)
        tasks.write(tasks.ROOT / "projects/other.json", settings)
        self.assertEqual(tasks.project_names(), ["other", "test"])

        # The project is chosen from the current directory.
        cwd = os.getcwd()
        try:
            os.chdir(other)
            self.assertEqual(tasks.detect_project(), "other")
            os.chdir(repo)
            self.assertEqual(tasks.detect_project(), "test")
            os.chdir(repo.parent)
            self.assertIsNone(tasks.detect_project())
        finally:
            os.chdir(cwd)

        # Project values override defaults; each project keeps its own state.
        self.assertEqual(tasks.load_config("other")["delay_minutes"], 5)
        self.assertEqual(tasks.load_config("test")["timezone"], tasks.read(tasks.ROOT / "defaults.json")["timezone"])
        self.create()
        self.push()
        mine = self.report(40)
        self.assertEqual(tasks.App("other").s["reports"], {})
        self.assertTrue((tasks.LOCAL / "state-test.json").exists())

        # deliver without --project sends due reports of every project.
        self.clock.return_value = 10**6
        with patch.object(sys, "argv", ["task-report", "deliver"]):
            tasks.main()
        self.assertEqual(tasks.App("test").s["reports"][mine["id"]]["status"], "sent")
        with self.assertRaises(ValueError):
            tasks.load_config("missing")


    def test_chat_disabled(self):
        """Without Google Chat: Jira is updated and 100% closes at once; nothing is scheduled."""
        self.app.c.update(chat_enabled=False, chat_space="spaces/REPLACE_ME")
        self.create()
        self.push()
        r = self.report(100)
        self.assertEqual(r["status"], "done")
        self.assertFalse(r["chat"])
        self.assertIsNone(r["space"])
        self.output.assert_not_called()
        self.wakeups.assert_not_called()
        self.assertEqual(self.jira.transitions, ["/rest/api/3/issue/1/transitions"])
        self.assertEqual(len(self.bullets()), 1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.app.undo(r, confirm=False)
        self.assertIn("Google Chat is disabled", out.getvalue())
        self.assertEqual(self.bullets(), [])
        # The default is off.
        project = tasks.read(tasks.ROOT / "projects/test.json")
        del project["chat_enabled"]
        tasks.write(tasks.ROOT / "projects/test.json", project)
        defaults = tasks.read(tasks.ROOT / "defaults.json")
        defaults.pop("chat_enabled", None)
        tasks.write(tasks.ROOT / "defaults.json", defaults)
        self.assertFalse(tasks.load_config("test")["chat_enabled"])

    def test_no_scheduler(self):
        self.create()
        self.push()
        self.wakeups.side_effect = tasks.scheduler.NotScheduled("none")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            r = self.report(30)
        self.assertEqual(r["status"], "queued")
        self.assertIn("run task-report deliver after", out.getvalue())


    def test_settings_comments(self):
        path = tasks.ROOT / "projects/test.json"
        text = path.read_text().replace(
            '"chat_space"', '// "chat_space": "spaces/old",\n  /* note: "x" */ "chat_space"', 1
        )
        path.write_text(text)
        c = tasks.load_config("test")
        self.assertEqual(c["chat_space"], "spaces/example")
        self.assertEqual(tasks.strip_comments('{"u": "http://a//b"} // x'), '{"u": "http://a//b"} ')
        path.write_text("{ broken")
        with self.assertRaisesRegex(ValueError, "test.json: invalid JSON at line 1"):
            tasks.load_config("test")


    def test_toml_settings(self):
        """TOML files win over JSON ones; comments and nested tables work."""
        (tasks.ROOT / "defaults.toml").write_text(
            '# shared\ntimezone = "UTC"\nchat_enabled = true  # inline\n[reporter]\nname = "Someone"\n'
        )
        repo = tasks.read(tasks.ROOT / "projects/test.json")["repo"]
        (tasks.ROOT / "projects/test.toml").write_text(
            f'repo = "{repo}"\nproject = "PROJ"\n# chat_space = "spaces/old"\nchat_space = "spaces/new"\n'
            '[sprint]\nname = "Sprint 2"\nboardId = 7\n'
        )
        c = tasks.load_config("test")
        self.assertEqual(c["timezone"], "UTC")
        self.assertEqual(c["chat_space"], "spaces/new")
        self.assertEqual(c["sprint"], {"name": "Sprint 2", "boardId": 7})
        self.assertEqual(c["reporter"]["name"], "Someone")
        self.assertNotIn("bitbucket_repo", c)  # the JSON project file is ignored when TOML exists
        self.assertEqual(tasks.project_names(), ["test"])
        (tasks.ROOT / "projects/test.toml").write_text('repo = "unterminated\n')
        with self.assertRaisesRegex(ValueError, "test.toml: invalid TOML"):
            tasks.load_config("test")


@unittest.skipIf(os.name == "nt", "fake agent CLIs are POSIX scripts")
class Agents(unittest.TestCase):
    """summary.summarize against fake `claude` and `codex` executables on PATH."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.log = self.dir / "calls.log"
        env = {"PATH": str(self.dir), "AGENT_LOG": str(self.log)}
        environ = patch.dict(os.environ, env)
        environ.start()
        self.addCleanup(environ.stop)

    def agent(self, name, body):
        path = self.dir / name
        path.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "open(os.environ['AGENT_LOG'], 'a').write(json.dumps(sys.argv) + '\\n')\n"
            + body
        )
        path.chmod(0o755)

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def claude_ok(self, lines):
        self.agent("claude", "sys.stdin.read()\n" + f"print(json.dumps({{'type': 'result', 'subtype': 'success', "
                   f"'is_error': False, 'result': '', 'structured_output': {{'lines': {lines!r}}}}}))\n")

    def codex_ok(self, lines):
        self.agent("codex", "out = sys.argv[sys.argv.index('--output-last-message') + 1]\n"
                   f"json.dump({{'lines': {lines!r}}}, open(out, 'w'))\n")

    def test_none_installed(self):
        with self.assertRaises(summary.NotConfigured):
            REAL_SUMMARIZE("Task", ["x"])
        with self.assertRaisesRegex(RuntimeError, "claude: claude is not installed"):
            REAL_SUMMARIZE("Task", ["x"], agents=["claude"])  # chosen explicitly: say so

    def test_claude_first(self):
        self.claude_ok(["- Added tests", "  ", "Fixed   a bug", "Extra"])
        self.codex_ok(["unused"])
        notified = []
        lines = REAL_SUMMARIZE("Task", ["x"], max_lines=2, models={"claude": "opus"}, notify=notified.append)
        self.assertEqual(lines, ["Added tests", "Fixed a bug"])  # cleaned and capped
        self.assertEqual(notified, ["claude"])
        (argv,) = self.calls()
        self.assertEqual(Path(argv[0]).name, "claude")
        self.assertIn("-p", argv)
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")

    def test_effort(self):
        self.claude_ok(["Done"])
        self.codex_ok(["Done"])
        self.agent("copilot", "print(json.dumps({'lines': ['Done']}))\n")
        for agent in ("claude", "codex", "copilot"):
            REAL_SUMMARIZE("Task", ["x"], agents=[agent], effort="high")
            REAL_SUMMARIZE("Task", ["x"], agents=[agent], effort="default")
        high = self.calls()[0::2]
        own = self.calls()[1::2]
        self.assertEqual(high[0][high[0].index("--effort") + 1], "high")
        self.assertIn('model_reasoning_effort="high"', high[1])
        self.assertEqual(high[2][high[2].index("--reasoning-effort") + 1], "high")
        for argv in own:  # "default" passes nothing: the agent's own setting applies
            self.assertFalse({"--effort", "-c", "--reasoning-effort"} & set(argv), argv)

    def test_claude_retries_capped(self):
        self.agent("claude", "sys.stdin.read()\nprint(json.dumps({'subtype': 'success', 'is_error': False, "
                   "'result': os.environ.get('CLAUDE_CODE_MAX_RETRIES', '') and '{\"lines\": [\"capped\"]}'}))\n")
        self.assertEqual(REAL_SUMMARIZE("Task", ["x"], agents=["claude"]), ["capped"])

    def test_claude_error_falls_back_to_codex(self):
        self.agent("claude", "print(json.dumps({'subtype': 'success', 'is_error': True, 'result': 'Not logged in'}))\n")
        self.codex_ok(["Added tests"])
        failed = set()
        self.assertEqual(REAL_SUMMARIZE("Task", ["x"], failed=failed), ["Added tests"])
        self.assertEqual([Path(a[0]).name for a in self.calls()], ["claude", "codex"])
        argv = self.calls()[1]
        self.assertEqual(argv[1], "exec")
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertIn("--ephemeral", argv)
        self.assertEqual(argv[argv.index("-c") + 1], 'model_reasoning_effort="low"')  # low by default
        # The failed agent isn't asked again in the same run.
        self.assertEqual(failed, {"claude"})
        REAL_SUMMARIZE("Task", ["x"], failed=failed)
        self.assertEqual([Path(a[0]).name for a in self.calls()], ["claude", "codex", "codex"])

    def test_timeout_kills_the_agent(self):
        marker = self.dir / "child-alive"
        # The agent starts a helper that outlives it unless the whole group is killed.
        child = f"import time; time.sleep(3); open({str(marker)!r}, 'w')"
        self.agent("claude", f"import subprocess, time\nsubprocess.Popen([sys.executable, '-c', {child!r}])\ntime.sleep(60)\n")
        started = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "claude: no answer within 1 seconds"):
            REAL_SUMMARIZE("Task", ["x"], agents=["claude"], timeout=1)
        self.assertLess(time.monotonic() - started, 10)
        time.sleep(3.5)
        self.assertFalse(marker.exists())

    def test_other_presets(self):
        answer = "'Here you go:\\n```json\\n{\"lines\": [\"Did it\"]}\\n```'"
        self.agent("gemini", f"print(json.dumps({{'response': {answer}, 'stats': {{}}}}))\n")
        self.agent("copilot", f"print({answer})\n")
        self.agent("cursor-agent", f"print(json.dumps({{'type': 'result', 'is_error': False, 'result': {answer}}}))\n")
        self.agent("opencode", f"print({answer})\n")
        for agent in ("gemini", "copilot", "cursor", "opencode"):
            self.assertEqual(REAL_SUMMARIZE("Task", ["x"], agents=[agent], models={agent: "m"}), ["Did it"], agent)
        argvs = self.calls()
        self.assertEqual([argvs[0][1], argvs[0][3], argvs[0][4]], ["-p", "--output-format", "json"])
        self.assertIn("--silent", argvs[1])
        self.assertEqual(argvs[2][1:4], ["-p", "--output-format", "json"])
        self.assertEqual(argvs[3][1], "run")
        self.assertTrue(all("m" in argv for argv in argvs))  # the model is passed to each
        self.assertEqual(Path(argvs[0][0]).name, "gemini")
        # auto picks the first installed preset.
        self.assertEqual(REAL_SUMMARIZE("Task", ["x"]), ["Did it"])
        self.assertEqual(Path(self.calls()[-1][0]).name, "gemini")

    def test_command(self):
        self.agent("my-agent", "sys.stdin.read()\nprint('- Shipped the page')\nprint('- Fixed links')\n")
        lines = REAL_SUMMARIZE("Task", ["x"], agents=["command"], command=["my-agent", "--quiet"])
        self.assertEqual(lines, ["Shipped the page", "Fixed links"])
        self.assertEqual(self.calls()[0][1:], ["--quiet"])

    def test_all_fail(self):
        self.agent("claude", "sys.exit(1)\n")
        self.agent("codex", "sys.stderr.write('auth required'); sys.exit(1)\n")
        with self.assertRaisesRegex(RuntimeError, "claude: no output; codex: auth required"):
            REAL_SUMMARIZE("Task", ["x"])
        with self.assertRaisesRegex(ValueError, "Unknown summary agent"):
            REAL_SUMMARIZE("Task", ["x"], agents=["gemini2"])


class Scheduler(unittest.TestCase):
    """Backend choice and what each backend registers. No real scheduler is touched."""

    def test_backend_choice(self):
        s = tasks.scheduler
        self.assertEqual(s.backend({"scheduler": "none"}), "none")
        with self.assertRaises(ValueError):
            s.backend({"scheduler": "cron"})
        with patch.object(s.os, "name", "nt"):
            self.assertEqual(s.backend({}), "windows")
        with patch.object(s, "is_wsl", return_value=True):
            self.assertEqual(s.backend({"scheduler": "auto"}), "wsl")
        with patch.object(s, "is_wsl", return_value=False), patch.object(s, "systemd_available", return_value=True):
            self.assertEqual(s.backend({}), "systemd")
        with patch.object(s, "is_wsl", return_value=False), patch.object(s, "systemd_available", return_value=False):
            self.assertEqual(s.backend({}), "none")
            with self.assertRaises(s.NotScheduled):
                s.schedule("abc", 0, {}, "/opt/tool")
            s.unschedule(["abc"], {})  # nothing to remove

    def test_wsl_and_windows_commands(self):
        s = tasks.scheduler
        scripts = []
        with patch.object(s, "_powershell", side_effect=lambda script, native: scripts.append((script, native))):
            with patch.dict(s.os.environ, {"WSL_DISTRO_NAME": "Ubuntu-24.04"}):
                s.schedule("r1", 10**10, {"scheduler": "wsl", "wsl_distribution": "Other"}, "/opt/tool")
            with patch.dict(s.os.environ, {}, clear=True):
                with self.assertRaises(RuntimeError):
                    s.schedule("r1", 10**10, {"scheduler": "wsl"}, "/opt/tool")
                s.schedule("r1", 10**10, {"scheduler": "wsl", "wsl_distribution": "Ubuntu-24.04"}, "/opt/tool", 2)
            with patch.object(s.sys, "executable", "C:\\Python\\python.exe"):
                s.schedule("r2", 10**10, {"scheduler": "windows"}, "C:\\tools\\task-reporting")
            s.unschedule(["r1"], {"scheduler": "wsl"})
        wsl, retry, native, cleanup = scripts
        self.assertFalse(wsl[1])
        self.assertIn('--distribution "Ubuntu-24.04"', wsl[0])  # the terminal's name wins over the setting
        self.assertIn("conhost.exe", wsl[0])
        self.assertIn("/opt/tool/task-report", wsl[0])
        self.assertIn("'worklog-relay report r1 retry 2'", retry[0])
        self.assertTrue(native[1])
        self.assertIn("'C:\\Python\\python.exe'", native[0])  # pythonw.exe is used when it exists
        self.assertIn('lib\\tasks.py', native[0].replace("/", "\\"))
        self.assertIn("'worklog-relay report r1*'", cleanup[0])

    def test_systemd_units(self):
        s = tasks.scheduler
        calls = []
        with tempfile.TemporaryDirectory() as home, patch.dict(s.os.environ, {"XDG_CONFIG_HOME": home}), \
                patch.object(s, "_systemctl", side_effect=lambda *a: calls.append(a)), \
                patch.object(s.subprocess, "run") as run:
            s.schedule("r3", 1893456000, {"scheduler": "systemd"}, "/opt/tool")
            s.schedule("r3", 1893456000, {"scheduler": "systemd"}, "/opt/tool", 1)
            units = Path(home) / "systemd/user"
            timer = (units / "task-report-r3.timer").read_text()
            self.assertIn("OnCalendar=2030-01-01 00:00:00 UTC", timer)
            self.assertIn("Persistent=true", timer)
            self.assertIn("/opt/tool/lib/tasks.py deliver", (units / "task-report-r3.service").read_text())
            self.assertTrue((units / "task-report-r3-retry-1.timer").exists())
            self.assertIn(("enable", "--now", "task-report-r3.timer"), calls)
            s.unschedule(["r3"], {"scheduler": "systemd"})
            self.assertEqual(list(units.iterdir()), [])
            self.assertEqual(run.call_count, 2)


class Install(unittest.TestCase):
    def test_install_script(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            tool, bin_dir = Path(tmp) / "tool", Path(tmp) / "bin"
            tool.mkdir()
            for name in ("install.sh", "task-report", "task-create", "defaults.example.toml", "project.example.toml"):
                (tool / name).write_bytes((root / name).read_bytes())
            env = {**os.environ, "PATH": os.environ["PATH"], "HOME": tmp}

            def install(*args):
                return subprocess.run(
                    ["bash", str(tool / "install.sh"), "--bin", str(bin_dir), *args],
                    capture_output=True, text=True, env=env,
                )

            first = install("--project", "demo")
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(os.readlink(bin_dir / "task-report"), str(tool / "task-report"))
            self.assertTrue(os.access(tool / "task-create", os.X_OK))
            self.assertEqual((tool / ".local").stat().st_mode & 0o777, 0o700)
            self.assertTrue((tool / "projects/demo.toml").exists())
            (tool / "defaults.toml").write_text("# edited\n")
            again = install("--project", "demo")
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual((tool / "defaults.toml").read_text(), "# edited\n")
            self.assertIn("left unchanged", again.stdout)
            self.assertNotEqual(install("--project", "../bad").returncode, 0)
            (bin_dir / "task-create").unlink()
            (bin_dir / "task-create").write_text("someone else's file")
            self.assertNotEqual(install().returncode, 0)


if __name__ == "__main__":
    unittest.main()
