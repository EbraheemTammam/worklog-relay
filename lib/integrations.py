"""Jira and Google API clients used by the local commands."""

import base64
import hashlib
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer


def request(url, body=None, headers=None, method=None):
    headers = dict(headers or {})
    if isinstance(body, dict):
        body = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, body, headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            data = response.read()
            return json.loads(data) if data else {}
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"{method or req.get_method()} {req.host}: HTTP {exc.code}: "
            + exc.read(1200).decode(errors="replace")
        ) from exc


class Jira:
    def __init__(self, config, credentials):
        self.site = config["jira_site"].rstrip("/")
        self.base = credentials.get("jira_api_base", self.site)
        pair = f"{credentials['email']}:{credentials['jira_token']}"
        self.headers = {
            "Authorization": "Basic " + base64.b64encode(pair.encode()).decode()
        }

    def api(self, path, body=None, method=None):
        return request(self.base + path, body, self.headers, method)

    def issue(self, key):
        return self.api(
            "/rest/api/3/issue/"
            + urllib.parse.quote(key, safe="")
            + "?fields=description,assignee,status,project"
        )

    def get_property(self, issue, name):
        """A hidden issue property's value, or None when it isn't set."""
        try:
            return self.api(f"/rest/api/3/issue/{urllib.parse.quote(issue, safe='')}/properties/{name}")["value"]
        except RuntimeError as e:
            if "HTTP 404" in str(e):
                return None
            raise

    def set_property(self, issue, name, value):
        self.api(f"/rest/api/3/issue/{urllib.parse.quote(issue, safe='')}/properties/{name}", value, "PUT")

    def assigned(self, project):
        token = None
        while True:
            body = {
                "jql": f'project = "{project}" AND assignee = currentUser() AND statusCategory != Done',
                "fields": ["summary"],
                "maxResults": 100,
            }
            if token:
                body["nextPageToken"] = token
            page = self.api("/rest/api/3/search/jql", body)
            yield from page["issues"]
            token = page.get("nextPageToken")
            if not token:
                return

    def creation_fields(self, c, work_type, title, template):
        reporter = c["reporter"]
        account = reporter.get("accountId")
        if not account:
            users = self.api(
                "/rest/api/3/user/search?"
                + urllib.parse.urlencode({"query": reporter["name"]})
            )
            account = unique(
                [
                    u["accountId"]
                    for u in users
                    if u["displayName"] == reporter["name"] and u["active"]
                ],
                "reporter account (set reporter.accountId for an exact match)",
            )
        category, sprint = c["category"], c["sprint"]
        fields = self.api("/rest/api/3/field")

        def field_id(setting, name):
            return setting.get("field") or unique(
                [f["id"] for f in fields if f["name"] == name], name
            )

        sprint_id = sprint.get("id")
        if not sprint_id:
            if not sprint.get("boardId"):
                raise ValueError(
                    "Configure sprint.boardId for sprint lookup, or sprint.id."
                )
            start, matches = 0, []
            while True:
                page = self.api(
                    f"/rest/agile/1.0/board/{int(sprint['boardId'])}/sprint?state=active,future&startAt={start}"
                )
                matches.extend(
                    s["id"] for s in page["values"] if s["name"] == sprint["name"]
                )
                if page["isLast"] or not page["values"]:
                    break
                start += len(page["values"])
            sprint_id = unique(matches, "active or future sprint")
        return {
            "project": {"key": c["project"]},
            "issuetype": {"name": c["issue_types"][work_type]},
            "summary": title,
            "description": template,
            "reporter": {"accountId": account},
            "assignee": {"accountId": account},
            field_id(category, category.get("field_name", "Category")): category.get(
                "value", {"value": category["name"]}
            ),
            field_id(sprint, "Sprint"): int(sprint_id),
        }


def unique(values, label):
    if len(values) != 1:
        raise ValueError(f"Expected one {label}, found {len(values)}.")
    return values[0]


TOKEN_URL = "https://oauth2.googleapis.com/token"


def google_token(client, **params):
    data = dict(
        client_id=client["client_id"], client_secret=client["client_secret"], **params
    )
    return request(TOKEN_URL, urllib.parse.urlencode(data).encode())


def authorize(client):
    state = secrets.token_urlsafe()
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):
            args = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            valid = args.get("state") == [state] and bool(args.get("code"))
            self.send_response(200 if valid else 400)
            self.end_headers()
            self.wfile.write(b"Return to your terminal.")
            if valid:
                self.server.code = args["code"][0]

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect = f"http://127.0.0.1:{server.server_port}/"
        args = {
            "client_id": client["client_id"],
            "redirect_uri": redirect,
            "response_type": "code",
            "scope": "https://www.googleapis.com/auth/chat.messages.create",
            "state": state,
            "access_type": "offline",
            "prompt": "consent",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        print(
            "Open in your browser:\nhttps://accounts.google.com/o/oauth2/v2/auth?"
            + urllib.parse.urlencode(args),
            flush=True,
        )
        server.timeout = 180
        deadline = time.monotonic() + server.timeout
        while not getattr(server, "code", None) and time.monotonic() < deadline:
            server.timeout = max(0.01, deadline - time.monotonic())
            server.handle_request()
        if not getattr(server, "code", None):
            raise ValueError("Google authorization timed out or was declined.")
        return google_token(
            client,
            code=server.code,
            redirect_uri=redirect,
            code_verifier=verifier,
            grant_type="authorization_code",
        )["refresh_token"]


def deliver_chat(client, refresh, report):
    try:
        access = google_token(
            client, refresh_token=refresh, grant_type="refresh_token"
        )["access_token"]
    except RuntimeError as e:
        if "invalid_grant" in str(e):
            raise RuntimeError(
                "Google authorization expired or was revoked. Run task-report authorize."
            ) from e
        raise
    return request(
        "https://chat.googleapis.com/v1/"
        + report["space"]
        + "/messages?requestId="
        + report["id"],
        # Explicit Chat syntax: a configured Chat app defaults to Markdown, where a
        # single newline is rendered as a space and the lines run together.
        {"text": report["text"], "markupSyntax": "MARKUP_SYNTAX_CHAT"},
        {"Authorization": "Bearer " + access},
    )["name"]
