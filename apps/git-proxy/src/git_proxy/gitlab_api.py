"""GitLab REST API for clients that hold no GitLab token: read-only, plus
opening merge requests for clients with ``"api_create": true`` and full
merge-request writes for clients with ``"api_write": true``.

    GET/HEAD http://127.0.0.1:8092/api/v4/projects/<group>%2F<repo>/pipelines ...

Only clients whose entry has ``"api": true`` may use it; they authenticate with
their LOCAL client token (PRIVATE-TOKEN, Bearer or Basic), which the proxy
removes before it adds the real token (``gitlab.api_token``, ideally scope
read_api). What passes:

  * methods GET and HEAD;
  * projects in the allowed groups (``gitlab.groups``), given as the URL-encoded
    path (``acme%2Fwebapp``) or as the numeric id (looked up once, cached);
  * per project: the project itself, pipelines (and their jobs, bridges, test
    reports), jobs (trace, artifacts), merge requests (commits, pipelines,
    diffs, changes), repository commits (diff, statuses, refs), branches, labels
    and deployments (the list and one by id, read only) - never anything with variables, settings,
    members, hooks, deploy keys or tokens;
  * ``/api/v4/version`` and ``/api/v4/user`` (glab checks its login with them).

Opening merge requests, for clients with ``"api_create": true`` (which
also need ``"api"``), only with ``gitlab.api_create_token`` (a Developer token,
an identity that cannot merge); without that token these writes answer 503:

  * POST a merge request;
  * PUT one, changing only ``title``, ``description``, ``labels``, ``add_labels``
    and ``remove_labels`` (read from the query and from a JSON object or
    form-encoded body); any other field, ``state_event`` (closing, reopening)
    among them, is refused with 403;
  * POST notes and discussions on a merge request (and replies), PUT a note.

Nothing else: no approve, unapprove, merge, rebase or CI retry. Such a client's
writes must carry a JSON object or form-encoded body (or none); anything else is
refused. GitLab runs quick actions (``/approve``, ``/close``, ``/merge``, ...)
found in a description or a note as their author, which would get round every
check here, so a ``title``, ``description`` or ``body`` with a line that starts
with ``/`` (also behind odd whitespace or inside code blocks) is refused with 403.

Full writes, only for clients with ``"api_write": true`` and only with
``gitlab.api_write_token`` (an identity that may merge in the repositories it is
meant for); without that token writes answer 503. Such a client needs no
``api_create`` to open merge requests, and all its writes use this token:

  * POST a merge request; PUT one (any field, state included);
  * POST notes and discussions on a merge request (and replies), PUT a note;
  * PUT rebase and merge; POST approve and unapprove. Merge, rebase and approve
    pass only in projects whose full path starts with one of
    ``gitlab.merge_groups`` (path prefixes ending in ``/``, e.g.
    ``acme/sandbox/``); a missing or empty list means no merges,
    rebases or approvals anywhere (fail closed). Unapprove is not limited;
  * CI retries: POST ``/pipelines/<id>/retry`` (the failed jobs of a
    pipeline) and POST ``/jobs/<id>/retry`` (one job). A retry re-runs the same
    commit with the same CI configuration; it changes no code, branch, tag,
    variable, setting or permission. It is allowed only in projects whose full
    path starts with one of ``gitlab.retry_groups`` (path prefixes ending in
    ``/``, e.g. ``acme/sandbox/``); a missing or empty list means
    no retries anywhere (fail closed). A retry with a query string is refused.

Auto-merge, for clients with ``"api_write": true``, only in projects
listed (exact path) in ``gitlab.auto_merge_projects`` (missing or empty: none)
and only with ``gitlab.auto_merge_token`` (without it: 503): PUT
``/merge_requests/<iid>/merge`` with ``merge_when_pipeline_succeeds`` or
``auto_merge`` true, optionally ``should_remove_source_branch``, ``squash`` and
``sha``, nothing else. The proxy first reads the project (a successful pipeline
must be required, default CI config path) and the merge request's changes, and
refuses a draft, a target other than ``main``, conflicts, a fork, a truncated
change list or any changed path for the owner (``sensitive_path``, plus the
prefixes in ``gitlab.auto_merge_protected_paths``). It sends its
own body with ``sha`` set to the head it checked, so GitLab drops the merge if
the branch moves on. Every allowed and refused auto-merge is logged.
A client with ``"api_auto_merge": true`` (needs ``"api"``) and without
``api_write`` may make this one call and no other merge, rebase, approve or
retry; a client with neither is told ``auto-merge needs api_auto_merge``.

Creating projects, only for clients with ``"api_projects": true`` (needs ``"api"``), only with
``gitlab.api_write_token``: POST ``/api/v4/projects`` whose body (no query) sets nothing but ``name``/``path``,
``namespace_id``, ``visibility`` and ``description``, with ``namespace_id`` in ``gitlab.project_groups`` and
``visibility`` exactly ``private``. GET of those groups and of their ``/projects`` is read-only for any ``api``
client. Everything else on projects and groups (delete, update, transfer, archive, members, tokens,
deploy keys, protected branches) stays refused.

Nothing else is ever written: no branches, tags, files, settings, and no other
pipeline or job write (no new pipeline, no play, cancel or erase, no schedules,
triggers or variables).
Request bodies are capped at 1 MiB and passed with their content type.

A project may carry the GitLab host as a prefix (``gitlab.com%2F<group>%2F<repo>``, also
``gitlab%2Ecom%2F...``; that is what glab derives from the proxy's git remote). The prefix of
``gitlab.base_url`` is removed first, then the same group and client checks apply; the path
GitLab sees is the one without it. Any other host prefix stays and is refused.

Paths are matched on the raw, still URL-encoded path and forwarded byte for byte
(GitLab needs ``%2F`` undecoded). Artifact downloads that GitLab redirects to its
storage are followed here, without the token, to allowed hosts only. Every
request is logged as one line (client, method, path, status, time) without
headers or bodies.
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

import httpx

logger = logging.getLogger("git_proxy.api")

_SEG = r"[A-Za-z0-9_.-]+"
_PROJECT = rf"(?P<pid>[0-9]+|{_SEG}(?:%2[Ff]{_SEG})+)"
_FILE = r"[A-Za-z0-9_.\-/%+]+"          # an artifact path; ".." is refused before matching
_REF = r"[A-Za-z0-9_.\-%+]+"            # a branch or tag, "/" in it encoded as %2F
_SHA = r"[0-9a-fA-F]{7,64}"
_PROJECT_PATHS = [
    r"",
    r"/pipelines", r"/pipelines/\d+", r"/pipelines/\d+/(?:jobs|bridges|test_report|test_report_summary)",
    r"/jobs", r"/jobs/\d+", r"/jobs/\d+/trace", r"/jobs/\d+/artifacts", rf"/jobs/\d+/artifacts/{_FILE}",
    rf"/jobs/artifacts/{_REF}/download", rf"/jobs/artifacts/{_REF}/raw/{_FILE}",
    r"/merge_requests", r"/merge_requests/\d+", r"/merge_requests/\d+/(?:commits|pipelines|diffs|changes)",
    r"/repository/commits", rf"/repository/commits/{_SHA}", rf"/repository/commits/{_SHA}/(?:diff|statuses|refs)",
    r"/repository/branches", rf"/repository/branches/{_REF}",
    r"/merge_requests/\d+/(?:notes|discussions|approvals)", r"/merge_requests/\d+/notes/\d+",
    r"/merge_requests/\d+/discussions/[0-9a-f]+", r"/labels",
    r"/deployments", r"/deployments/\d+",                     # read only
]
_ROUTE = re.compile(rf"/api/v4/projects/{_PROJECT}(?:{'|'.join(_PROJECT_PATHS)})")
# Merge-request writes (clients with api_write), by method.
_WRITE_PATHS = {
    "POST": [r"/merge_requests", r"/merge_requests/\d+/(?:notes|discussions|approve|unapprove)",
             r"/merge_requests/\d+/discussions/[0-9a-f]+/notes",
             r"/pipelines/\d+/retry", r"/jobs/\d+/retry"],
    "PUT": [r"/merge_requests/\d+", r"/merge_requests/\d+/(?:merge|rebase)", r"/merge_requests/\d+/notes/\d+"],
}
_WRITE_ROUTE = {m: re.compile(rf"/api/v4/projects/{_PROJECT}(?:{'|'.join(p)})") for m, p in _WRITE_PATHS.items()}
_RETRY_ROUTE = re.compile(rf"/api/v4/projects/{_PROJECT}/(?:pipelines|jobs)/\d+/retry")
# Opening merge requests (clients with api_create only): a subset of the writes above.
_CREATE_PATHS = {
    "POST": [r"/merge_requests", r"/merge_requests/\d+/(?:notes|discussions)",
             r"/merge_requests/\d+/discussions/[0-9a-f]+/notes"],
    "PUT": [r"/merge_requests/\d+", r"/merge_requests/\d+/notes/\d+"],
}
_CREATE_ROUTE = {m: re.compile(rf"/api/v4/projects/{_PROJECT}(?:{'|'.join(p)})") for m, p in _CREATE_PATHS.items()}
_MR_UPDATE_ROUTE = re.compile(rf"/api/v4/projects/{_PROJECT}/merge_requests/\d+")
# What an api_create client may change on a merge request (no state_event: no closing).
MR_UPDATE_FIELDS = frozenset({"title", "description", "labels", "add_labels", "remove_labels"})
# What an api_create client may send when it opens a merge request, a comment or a thread. The keys are the
# last part of the path. target_project_id must also name an allowed project, for every client.
_OPEN_FIELDS = {
    "merge_requests": frozenset({"source_branch", "target_branch", "target_project_id", "title", "description",
                                 "labels", "remove_source_branch", "squash", "allow_collaboration"}),
    "notes": frozenset({"body", "internal", "confidential"}),
    "discussions": frozenset({"body", "position", "commit_id"}),
}
# In a project or group answer for an account that administers it: whoever has it can register a CI runner.
_SECRET_FIELD = "runners_token"
_SECRET_ROUTE = re.compile(rf"/api/v4/(?:projects(?:/{_PROJECT})?|groups/.+)")
# Fields whose text GitLab scans for quick actions. Refused, except from api_write in the merge groups.
_TEXT_FIELDS = ("title", "description", "body")
# WHY not only spaces: bots trim any Unicode whitespace, so "\u00a0/merge" is a command to them.
_QUICK_ACTION = re.compile(r"^[\s\x00-\x1f\x7f-\x9f\u00ad\u180e\u200b-\u200f\u2028-\u202f\u2060-\u206f\ufeff]*/[A-Za-z_]")
# GitLab may drop these (\r at least) before it looks for commands, so "/\rmerge" could be one too.
_DROPPED = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u180e\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]")
# Names Rack reads as they are; it could turn "[body]" or " body" into "body".
_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\[[A-Za-z0-9_]*\])*")
# Writes that change what lands on a branch or count towards it: only in gitlab.merge_groups.
_MERGE_ROUTES = {"PUT": re.compile(rf"/api/v4/projects/{_PROJECT}/merge_requests/\d+/(?:merge|rebase)"),
                 "POST": re.compile(rf"/api/v4/projects/{_PROJECT}/merge_requests/\d+/approve")}
MAX_WRITE_BODY = 1024 * 1024
# Auto-merge: PUT .../merge_requests/<iid>/merge in gitlab.auto_merge_projects.
_MERGE_CALL = re.compile(rf"/api/v4/projects/{_PROJECT}/merge_requests/(?P<iid>\d+)/merge")
AUTO_MERGE_FIELDS = frozenset({"merge_when_pipeline_succeeds", "auto_merge", "should_remove_source_branch",
                               "squash", "sha"})
_AUTO_FLAGS = ("merge_when_pipeline_succeeds", "auto_merge")
# Changed paths (old or new, lower case) whose merge request stays for the owner.
_SENSITIVE_EXACT = {".gitlab-ci.yml", "scripts/secret-scan.sh"}
_SENSITIVE_PREFIX = ("ci/", ".gitlab/", ".claude/", "docs/adr/", "docker/")
_SENSITIVE_NAME = re.compile(r"^(?:\.gitleaks.*|\.betterleaks.*|agents\.md|claude\.md|\.gitlab-ci\.yml|codeowners"
                             r"|(?:docker-)?compose.*\.ya?ml)$")
_SENSITIVE_WORD = ("secret", "token", "credential", "allowlist", "profiles")
_GLOBAL = {"/api/v4/version", "/api/v4/user"}
# Project creation: POST /api/v4/projects in gitlab.project_groups, private, these fields only.
_GROUP_ROUTE = re.compile(rf"/api/v4/groups/(?P<gid>[0-9]+|{_SEG}(?:%2[Ff]{_SEG})+)(?:/projects)?")
CREATE_PROJECT_PATH = "/api/v4/projects"
CREATE_PROJECT_FIELDS = frozenset({"name", "path", "namespace_id", "visibility", "description"})
_PROJECT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,99}")
# Never in an allowed path, whatever the pattern above would say.
_BLOCKED = re.compile(r"variables|/settings|/members|/hooks|access_tokens|deploy_|/runners|/triggers", re.I)
_BAD = re.compile(r"\.\.|%2[eE]|%00|%5[cC]|//|\\")
_PASS_REQUEST = {"accept", "user-agent", "accept-encoding", "if-none-match", "if-modified-since", "range"}
_PASS_STORAGE = {"accept", "user-agent", "range"}
_HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "server", "date", "set-cookie"}
_AUTH_QUERY = {"private_token", "access_token", "job_token"}


def strip_host(raw_path: str, host: str) -> str:
    """Drop the GitLab host from the project part of an API path.

    glab derives the project name from the git remote (``127.0.0.1:8092/gitlab.com/<group>/<repo>``),
    so it asks for ``/api/v4/projects/gitlab%2Ecom%2F<group>%2F<repo>``. The prefix is removed only when
    it is exactly the configured GitLab host (``.`` plain or as ``%2E``, then ``%2F``), once; any other
    host stays in the path and fails the group check. Nothing else is rewritten.
    """
    if not host:
        return raw_path
    dotted = r"(?:\.|%2[Ee])".join(re.escape(part) for part in host.split("."))
    return re.sub(rf"^(/api/v4/projects/){dotted}%2[Ff](?=[^/])", r"\1", raw_path, count=1, flags=re.I)


def route(raw_path: str) -> Optional[str]:
    """The project part of an allowed path ('' for the global endpoints), else None."""
    if _BAD.search(raw_path) or _BLOCKED.search(raw_path):
        return None
    if raw_path in _GLOBAL:
        return ""
    m = _ROUTE.fullmatch(raw_path)
    return m.group("pid") if m else None


def group_route(raw_path: str) -> Optional[str]:
    """The group (encoded path or numeric id) of GET /groups/<g> or /groups/<g>/projects, else None."""
    if _BAD.search(raw_path) or _BLOCKED.search(raw_path):
        return None
    m = _GROUP_ROUTE.fullmatch(raw_path)
    return m.group("gid") if m else None


def project_create_request(fields: Dict[str, list], namespaces: List[int]) -> str:
    """"" when these fields may create a project, else why not (a short sentence).

    Exactly the allowed fields, each once; a name or path; namespace_id one of
    gitlab.project_groups; visibility explicitly private. Nothing else (no import,
    template, mirror, CI or runner settings).
    """
    extra = set(fields) - CREATE_PROJECT_FIELDS
    if extra:
        return f"field not allowed: {sorted(extra)[0]}"
    if any(len(v) != 1 for v in fields.values()):
        return "every field may be given once"
    if "name" not in fields and "path" not in fields:
        return "name or path is required"
    for key in ("name", "path"):
        if key in fields and not (isinstance(fields[key][0], str) and _PROJECT_NAME.fullmatch(fields[key][0])):
            return f"bad {key}"
    if "description" in fields and not (isinstance(fields["description"][0], str) and len(fields["description"][0]) <= 2000):
        return "bad description"
    ns = fields.get("namespace_id", [None])[0]
    if isinstance(ns, str) and ns.isdigit():
        ns = int(ns)
    if isinstance(ns, bool) or not isinstance(ns, int) or ns not in namespaces:
        return "projects may be created only in the allowed groups (namespace_id)"
    if fields.get("visibility", [None])[0] != "private":
        return "projects are created private (visibility=private)"
    return ""


def write_route(method: str, raw_path: str) -> Optional[str]:
    """The project of an allowed merge-request write, else None."""
    pattern = _WRITE_ROUTE.get(method)
    if pattern is None or _BAD.search(raw_path) or _BLOCKED.search(raw_path):
        return None
    m = pattern.fullmatch(raw_path)
    return m.group("pid") if m else None


def create_route(method: str, raw_path: str) -> Optional[str]:
    """The project of a write an api_create client may make (open, edit, comment), else None."""
    pattern = _CREATE_ROUTE.get(method)
    if pattern is None or _BAD.search(raw_path) or _BLOCKED.search(raw_path):
        return None
    m = pattern.fullmatch(raw_path)
    return m.group("pid") if m else None


def is_mr_update(method: str, raw_path: str) -> bool:
    """Whether this is PUT on a merge request itself (its fields; an api_create client: some only)."""
    return method == "PUT" and _MR_UPDATE_ROUTE.fullmatch(raw_path) is not None


def open_fields(raw_path: str) -> frozenset:
    """The fields an api_create client may send with this POST."""
    return _OPEN_FIELDS.get(raw_path.rsplit("/", 1)[-1], frozenset())


def without_secret(body: bytes) -> bytes:
    """A JSON answer without GitLab's runner registration token, at any depth."""
    if _SECRET_FIELD.encode() not in body:
        return body

    def clean(value):
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items() if k != _SECRET_FIELD}
        return [clean(v) for v in value] if isinstance(value, list) else value

    return json.dumps(clean(json.loads(body))).encode()


def is_merge(method: str, raw_path: str) -> bool:
    """Whether this write is a merge, a rebase or an approval (it needs a project in gitlab.merge_groups)."""
    pattern = _MERGE_ROUTES.get(method)
    return pattern is not None and pattern.fullmatch(raw_path) is not None


def request_fields(body: bytes, content_type: str, query: str) -> Optional[Dict[str, list]]:
    """The parameters of a write (query and body; name -> values), or None when the body cannot be read.

    GitLab takes parameters from the query string and from a JSON object or a
    form-encoded body; anything else (multipart, a JSON array, broken JSON) is
    None, so the caller refuses it instead of guessing what GitLab would read.
    """
    import json

    fields: Dict[str, list] = {}

    def add(pairs) -> None:
        for k, v in pairs:
            fields.setdefault(k, []).append(v)

    add(parse_qsl(query, keep_blank_values=True))
    if not body.strip():
        return fields
    kind = content_type.split(";", 1)[0].strip().lower()
    if kind == "application/json":
        try:
            data = json.loads(body)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        add(data.items())
        return fields
    if kind == "application/x-www-form-urlencoded":
        try:
            add(parse_qsl(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True))
        except (UnicodeDecodeError, ValueError):
            return None
        return fields
    return None


def clear_names(fields: Dict[str, list]) -> bool:
    """Whether GitLab cannot read a field name differently than the checks here do."""
    return all(_FIELD_NAME.fullmatch(name) and (name in _TEXT_FIELDS or name.split("[", 1)[0] not in _TEXT_FIELDS)
               for name in fields)


def checked_body(body: bytes, content_type: str) -> bytes:
    """A body that request_fields has read, in a form GitLab cannot split differently.

    Rack may also separate form fields at ";" and drop spaces before a name, so a form is encoded anew."""
    if content_type.split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded" or not body.strip():
        return body
    return urlencode(parse_qsl(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True)).encode()


def update_fields(body: bytes, content_type: str, query: str) -> Optional[set]:
    """The names of the fields a merge-request update sets, or None when the body cannot be read."""
    fields = request_fields(body, content_type, query)
    return None if fields is None else set(fields)


def has_quick_action(fields: Dict[str, list]) -> bool:
    """Whether a title, description or note body has a line GitLab could run as a quick action."""
    for name in _TEXT_FIELDS:
        for value in fields.get(name, []):
            if value is None:                            # an optional field that a client left unset
                continue
            if not isinstance(value, str):
                return True
            if any(_QUICK_ACTION.match(line) for text in (value, _DROPPED.sub("", value)) for line in text.splitlines()):
                return True
    return False


def sensitive_path(path: str, extra: Sequence[str] = ()) -> Optional[str]:
    """Why a changed path keeps its merge request for the owner (a short rule), or None.

    ``extra``: the project's own protected prefixes (gitlab.auto_merge_protected_paths)."""
    p = path.lower().lstrip("/")
    name = p.rsplit("/", 1)[-1]
    if p in _SENSITIVE_EXACT or _SENSITIVE_NAME.fullmatch(name):
        return name
    for prefix in (*_SENSITIVE_PREFIX, *(e.lower() for e in extra)):
        if p.startswith(prefix):
            return prefix
    for word in _SENSITIVE_WORD:
        if word in p:
            return word
    return None


def merge_call(method: str, raw_path: str) -> Optional[Tuple[str, str]]:
    """(project, iid) of PUT .../merge_requests/<iid>/merge, else None."""
    if method != "PUT" or _BAD.search(raw_path):
        return None
    m = _MERGE_CALL.fullmatch(raw_path)
    return (m.group("pid"), m.group("iid")) if m else None


def _flag(values: list) -> Optional[bool]:
    """A single boolean parameter (JSON or form), else None."""
    if len(values) != 1:
        return None
    v = values[0]
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.lower() in ("true", "false"):
        return v.lower() == "true"
    return None


def auto_merge_request(fields: Dict[str, list]) -> Tuple[Optional[dict], str]:
    """The body to send for an auto-merge request, or (None, why it is refused)."""
    extra = set(fields) - AUTO_MERGE_FIELDS
    if extra:
        return None, f"field not allowed: {sorted(extra)[0]}"
    out: dict = {}
    for name in AUTO_MERGE_FIELDS - {"sha"}:
        if name in fields:
            value = _flag(fields[name])
            if value is None:
                return None, f"{name} must be true or false"
            out[name] = value
    if not any(out.get(f) for f in _AUTO_FLAGS):
        return None, "only merge_when_pipeline_succeeds=true or auto_merge=true (no immediate merge)"
    if any(f in out and not out[f] for f in _AUTO_FLAGS):
        return None, "merge_when_pipeline_succeeds and auto_merge may not be false"
    if "sha" in fields:
        sha = fields["sha"]
        if len(sha) != 1 or not isinstance(sha[0], str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha[0]):
            return None, "sha must be a full commit SHA"
        out["sha"] = sha[0]
    return out, ""


def is_retry(method: str, raw_path: str) -> bool:
    """Whether this write is a CI retry (it needs a project in gitlab.retry_groups as well)."""
    return method == "POST" and _RETRY_ROUTE.fullmatch(raw_path) is not None


class ClientGone(Exception):
    """The client disconnected before its whole request arrived."""


async def read_body(receive, limit: int) -> Optional[bytes]:
    """The whole request body, or None when it is larger than limit.

    Raises ClientGone when the client hangs up first: half a request must never be
    acted on (a merge without its body would lose the commit it was meant for)."""
    body = bytearray()
    while True:
        message = await receive()
        if message.get("type") != "http.request":
            raise ClientGone
        body += message.get("body", b"")
        if len(body) > limit:
            return None
        if not message.get("more_body", False):
            return bytes(body)


def clean_query(query: str) -> str:
    """The client's query without credentials (they never reach GitLab or the log)."""
    pairs = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k.lower() not in _AUTH_QUERY]
    return urlencode(pairs)


def client_token(headers: Dict[str, str]) -> str:
    """The local client token, however the client sends it (glab: PRIVATE-TOKEN)."""
    import base64

    if headers.get("private-token"):
        return headers["private-token"].strip()
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    if auth.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth[6:].strip()).decode()
        except ValueError:
            return ""
        return decoded.split(":", 1)[1] if ":" in decoded else ""
    return ""


class GitLabAPI:
    def __init__(self, settings, client: Optional[httpx.AsyncClient] = None):
        self.s = settings
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=15.0), follow_redirects=False)
        self.project_paths: Dict[str, str] = {}      # numeric id -> path_with_namespace

    def _group_allowed(self, path: str) -> bool:
        first = path.split("/", 1)[0].lower()
        return "/" in path and first in {g.lower() for g in self.s.gitlab_groups}

    def _group_known(self, gid: str) -> bool:
        """Whether a group (numeric id or encoded path) is one of gitlab.project_groups."""
        if gid.isdigit():
            return int(gid) in {g["id"] for g in self.s.gitlab_project_groups}
        return unquote(gid).lower() in {g["path"].lower() for g in self.s.gitlab_project_groups}

    async def _project_path(self, pid: str) -> Optional[str]:
        """The full project path of an encoded path or a numeric id (looked up once, cached)."""
        if not pid.isdigit():
            return unquote(pid)
        if pid not in self.project_paths:
            try:
                r = await self.client.get(f"{self.s.gitlab_base}/api/v4/projects/{pid}",
                                          headers={"private-token": self.s.api_token})
            except httpx.HTTPError:
                return None
            if r.status_code != 200:
                return None
            self.project_paths[pid] = str(r.json().get("path_with_namespace", ""))
        return self.project_paths[pid]

    async def _project_allowed(self, pid: str) -> bool:
        if not pid:
            return True
        path = await self._project_path(pid)
        return path is not None and self._group_allowed(path)

    async def _under(self, pid: str, prefixes: List[str]) -> bool:
        """Whether the project's full path starts with one of prefixes (each ends in "/"); none given: no."""
        path = await self._project_path(pid)
        if not path:
            return False
        path = path.lower()
        return any(path.startswith(prefix.lower()) for prefix in prefixes)

    async def _retry_allowed(self, pid: str) -> bool:
        """CI retries only in projects under gitlab.retry_groups; none configured: none."""
        return await self._under(pid, self.s.gitlab_retry_groups)

    async def _auto_merge_project(self, pid: str) -> bool:
        """Whether the project is listed in gitlab.auto_merge_projects (exact path); none: no."""
        path = await self._project_path(pid)
        return bool(path) and path.lower() in {p.lower() for p in self.s.gitlab_auto_merge_projects}

    async def _get_json(self, url: str):
        try:
            r = await self.client.get(url, headers={"private-token": self.s.api_token,
                                                     "accept-encoding": "identity"})
        except httpx.HTTPError:
            return None
        if r.status_code != 200:
            return None
        try:
            return r.json()
        except ValueError:
            return None

    async def _auto_merge_check(self, pid: str, iid: str, wanted: dict) -> Tuple[Optional[str], int, str]:
        """(head sha to merge, changed paths, "") when this merge request may auto-merge, else (None, n, why).

        Read with the read-only token: the project's merge settings, then the merge request with its
        changes in one answer, so the paths, the state and the head SHA belong together.
        """
        base = f"{self.s.gitlab_base}/api/v4/projects/{pid}"
        project = await self._get_json(base)
        if not isinstance(project, dict):
            return None, 0, "project could not be read"
        if project.get("only_allow_merge_if_pipeline_succeeds") is not True:
            return None, 0, "the project does not require a successful pipeline"
        if project.get("ci_config_path") not in (None, "", ".gitlab-ci.yml"):
            return None, 0, "the project uses another CI config path"
        mr = await self._get_json(f"{base}/merge_requests/{iid}/changes")
        if not isinstance(mr, dict) or not isinstance(mr.get("changes"), list):
            return None, 0, "merge request changes could not be read"
        changes = mr["changes"]
        n = len(changes)
        if mr.get("overflow") or not str(mr.get("changes_count", "")).isdigit() \
                or int(mr["changes_count"]) != n:
            return None, n, "the change list is truncated"
        if mr.get("state") != "opened":
            return None, n, "merge request is not open"
        if mr.get("draft") or mr.get("work_in_progress"):
            return None, n, "merge request is a draft"
        if mr.get("target_branch") != "main":
            return None, n, "merge request does not target main"
        if mr.get("has_conflicts") is not False:
            return None, n, "merge request has conflicts"
        if mr.get("source_project_id") != project.get("id") or mr.get("target_project_id") != project.get("id"):
            return None, n, "merge request comes from another project"
        if n == 0:
            return None, n, "merge request changes nothing"
        for change in changes:
            if not isinstance(change, dict):
                return None, n, "merge request changes could not be read"
            for key in ("old_path", "new_path"):
                rule = sensitive_path(str(change.get(key) or ""), self.s.gitlab_auto_merge_protected_paths)
                if rule:
                    return None, n, f"changes a path for the owner ({rule})"
        head = (mr.get("diff_refs") or {}).get("head_sha") or mr.get("sha")
        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
            return None, n, "head commit unknown"
        if wanted.get("sha", head) != head:
            return None, n, "sha is not the head of the merge request"
        return head, n, ""

    async def _merge_allowed(self, pid: str) -> bool:
        """Merge, rebase and approve only in projects under gitlab.merge_groups; none configured: none."""
        return await self._under(pid, self.s.gitlab_merge_groups)

    def _local_base(self) -> str:
        return f"http://{self.s.http_tcp}" if self.s.http_tcp else ""

    def _response_headers(self, response: httpx.Response) -> List[Tuple[bytes, bytes]]:
        out = []
        upstream = f"{self.s.gitlab_base}/api/v4"
        local = self._local_base()
        for k, v in response.headers.items():
            if k.lower() in _HOP_BY_HOP:
                continue
            if local and k.lower() in ("link", "location") and upstream in v:
                v = v.replace(upstream, f"{local}/api/v4")     # pagination and redirects come back here
            out.append((k.encode(), v.encode()))
        return out

    async def _follow_storage(self, response: httpx.Response, method: str, headers: Dict[str, str]):
        """GitLab answers an artifact download with a redirect to signed storage URLs."""
        for _ in range(3):
            if response.status_code not in (301, 302, 303, 307, 308):
                return response, ""
            location = response.headers.get("location", "")
            target = urlsplit(location)
            if target.hostname and target.hostname == urlsplit(self.s.gitlab_base).hostname:
                return response, ""                       # within GitLab: the client follows it through us
            if target.scheme != "https" or target.hostname not in self.s.api_redirect_hosts:
                await response.aclose()
                return None, target.hostname or "?"
            await response.aclose()
            request = self.client.build_request(method, location,
                                                headers={k: v for k, v in headers.items() if k in _PASS_STORAGE})
            response = await self.client.send(request, stream=True)
        return response, ""

    async def __call__(self, scope, receive, send) -> None:
        from .proxy import Trace

        method = scope.get("method", "")
        trace = Trace("api_read" if method in ("GET", "HEAD") else "api_write" if method in _WRITE_ROUTE else "other")

        async def tracked_send(message) -> None:
            if message["type"] == "http.response.start" and trace.status is None:
                trace.status = message["status"]
            await send(message)

        try:
            await self._handle(scope, receive, tracked_send, trace)
        except ClientGone:
            logger.info("client disconnected before its request was complete; nothing sent")
        finally:
            trace.finish(self.s.metrics)

    async def _handle(self, scope, receive, send, trace) -> None:
        from .proxy import _plain, note_refusal

        started = time.monotonic()
        method = scope.get("method", "")
        raw = (scope.get("raw_path") or scope.get("path", "").encode()).decode("latin-1").split("?", 1)[0]
        query = clean_query(scope.get("query_string", b"").decode("latin-1"))
        raw = strip_host(raw, urlsplit(self.s.gitlab_base).hostname or "")
        shown = raw + (f"?{query}" if query else "")
        headers = {k.decode().lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        client = self.s.client(client_token(headers))
        name = client.name if client else "?"

        async def refuse(status: int, text: str, reason: str = "other") -> None:
            if status in (401, 403):
                note_refusal(self.s.metrics, trace.client, reason)
            await _plain(send, status, f"git-proxy: {text}")
            logger.info("api %s %s %s -> %s %dms", name, method, shown, status, (time.monotonic() - started) * 1000)

        trace.client = client.name if client else None
        if client is None:
            await refuse(401, "client token required", "bad_token")
            return
        if not client.api:
            await refuse(403, f"{client.name} may not use the GitLab API", "api_not_allowed")
            return
        body: Optional[bytes] = None
        create_project = False
        call = merge_call(method, raw)
        auto_only = False                                # an api_auto_merge client's one write
        if call is not None and not client.api_write:
            known = await self._project_allowed(call[0])
            if client.api_auto_merge:
                if not known or not await self._auto_merge_project(call[0]):
                    await refuse(403, "auto-merge is allowed only in the auto-merge projects", "auto_merge")
                    return
                auto_only = True
            elif known and await self._auto_merge_project(call[0]):
                await refuse(403, "auto-merge needs api_auto_merge", "auto_merge")
                return
        if auto_only:
            pid, token = call[0], self.s.auto_merge_token
        elif method in ("GET", "HEAD"):
            pid, token = route(raw), self.s.api_token
            gid = group_route(raw) if pid is None else None
            if gid is not None and self._group_known(gid):       # the project-creation group, read only
                pid = ""
        elif method == "POST" and raw == CREATE_PROJECT_PATH:
            if not client.api_projects:
                await refuse(403, f"{client.name} may not create projects", "method_not_allowed")
                return
            create_project = True
            pid, token = "", self.s.api_write_token
        elif method in _WRITE_ROUTE:
            if client.api_write:                         # full writes; opening MRs included
                pid, token = write_route(method, raw), self.s.api_write_token
            elif client.api_create:                      # open, edit and comment only, as a Developer
                pid, token = create_route(method, raw), self.s.api_create_token
                trace.kind = "api_create"
            else:
                await refuse(403, "the GitLab API is read-only here (GET, HEAD)", "method_not_allowed")
                return
        else:
            await refuse(403, "method not allowed on the GitLab API here", "method_not_allowed")
            return
        if is_retry(method, raw):
            trace.kind = "api_retry"
        if pid is None or not await self._project_allowed(pid):
            await refuse(403, "not an allowed GitLab API path", "path_not_allowed")
            return
        if not token:
            await refuse(503, "auto-merge token not configured on the workstation" if auto_only
                         else "GitLab API token not configured on the workstation")
            return
        if is_retry(method, raw):
            if query:                                    # a retry takes no parameters, least of all variables
                await refuse(403, "not an allowed GitLab API path", "path_not_allowed")
                return
            if not await self._retry_allowed(pid):
                await refuse(403, "CI retries are allowed only in the retry groups", "retry_group")
                return
        auto = call[1] if auto_only else None            # (iid) of an auto-merge
        if auto_only:
            pass                                         # never the merge groups' plain merge
        elif is_merge(method, raw) and not await self._merge_allowed(pid):
            call = merge_call(method, raw)
            if call is None or not client.api_write or not await self._auto_merge_project(pid):
                await refuse(403, "merges, rebases and approvals are allowed only in the merge groups", "merge_group")
                return
            auto = call[1]
        if method not in ("GET", "HEAD"):
            body = await read_body(receive, MAX_WRITE_BODY)
            if body is None:
                await refuse(413, "request body too large")
                return
        if create_project:
            if query:                                    # parameters only in the body, so one place is checked
                await refuse(403, "project creation takes its parameters in the body", "field_not_allowed")
                return
            fields = request_fields(body or b"", headers.get("content-type", ""), "")
            if fields is None:
                await refuse(403, "the body must be a JSON object or form-encoded here", "body_invalid")
                return
            why = project_create_request(fields, [g["id"] for g in self.s.gitlab_project_groups])
            if why:
                logger.info("project creation by %s refused: %s", name, why)
                await refuse(403, f"project creation refused: {why}", "field_not_allowed")
                return
            body = checked_body(body or b"", headers.get("content-type", ""))
            logger.info("project creation by %s allowed: %s", name, fields.get("path", fields.get("name"))[0])
        if auto is not None:
            project_name = await self._project_path(pid) or pid

            async def refuse_auto(why: str, paths: int = 0) -> None:
                logger.info("auto-merge %s %s !%s refused paths=%d reason=%s", name, project_name, auto, paths, why)
                await refuse(403, f"auto-merge refused: {why}", "auto_merge")

            if not self.s.auto_merge_token:
                await refuse(503, "auto-merge token not configured on the workstation")
                return
            if query:
                await refuse_auto("parameters go in the body")
                return
            fields = request_fields(body or b"", headers.get("content-type", ""), "")
            if fields is None:
                await refuse_auto("the body must be a JSON object or form-encoded")
                return
            wanted, why = auto_merge_request(fields)
            if wanted is None:
                await refuse_auto(why)
                return
            head, paths, why = await self._auto_merge_check(pid, auto, wanted)
            if head is None:
                await refuse_auto(why, paths)
                return
            wanted["sha"] = head                         # GitLab refuses the merge if the branch moves on
            body = json.dumps(wanted).encode()
            headers["content-type"] = "application/json"
            token = self.s.auto_merge_token
            logger.info("auto-merge %s %s !%s allowed paths=%d sha=%s", name, project_name, auto, paths, head[:12])
        if body is not None and auto is None and not create_project:         # check what the write sets
            fields = request_fields(body, headers.get("content-type", ""), query)
            if fields is None:
                await refuse(403, "the body must be a JSON object or form-encoded here", "body_invalid")
                return
            limited = not client.api_write               # api_create
            if limited and is_mr_update(method, raw) and not set(fields) <= MR_UPDATE_FIELDS:
                await refuse(403, "only title, description and labels of a merge request may be changed here",
                              "field_not_allowed")
                return
            if limited and method == "POST":
                extra = sorted({f.split("[", 1)[0] for f in fields} - open_fields(raw))
                if extra:
                    await refuse(403, f"field not allowed here: {extra[0][:40]!r}", "field_not_allowed")
                    return
            # A merge request can be opened in another project than the one in the path.
            targets = [v for f, vs in fields.items() if f.startswith("target_project_id") for v in vs if v is not None]
            for value in targets:
                target = str(value)
                if isinstance(value, bool) or not re.fullmatch(r"[0-9]{1,18}", target) \
                        or not await self._project_allowed(target):
                    await refuse(403, "target_project_id is not an allowed project", "path_not_allowed")
                    return
            # WHY also for api_write: "/merge" and "/approve" in a comment do the same as the calls that
            # are allowed only in the merge groups, and skip every check of an auto-merge.
            free = not limited and all([await self._merge_allowed(str(p)) for p in [pid, *targets]])
            if not free and has_quick_action(fields):
                await refuse(403, "quick actions are not allowed here (a line may not start with '/')", "quick_action")
                return
            if not clear_names(fields):
                await refuse(403, "a field name is not allowed here", "field_not_allowed")
                return
            body = checked_body(body, headers.get("content-type", ""))

        out = {k: v for k, v in headers.items() if k in _PASS_REQUEST}
        if body is not None and headers.get("content-type"):
            out["content-type"] = headers["content-type"]
        # WHY identity: httpx would ask for gzip on its own and the raw bytes are
        # relayed as they come, so a client that never asked (plain curl) got gzip.
        out.setdefault("accept-encoding", "identity")
        filtered = _SECRET_ROUTE.fullmatch(raw) is not None      # everything else is streamed
        if filtered:
            out["accept-encoding"] = "identity"
            out.pop("range", None)                       # a part of the answer could not be checked
        out["private-token"] = token
        url = self.s.gitlab_base + raw + (f"?{query}" if query else "")
        try:
            response = await self.client.send(self.client.build_request(method, url, headers=out, content=body),
                                              stream=True)
            response, bad_host = ((await self._follow_storage(response, method, out)) if body is None
                                  else (response, ""))
        except httpx.HTTPError as exc:
            logger.error("GitLab API unreachable: %s", type(exc).__name__)
            trace.upstream_error = True
            await refuse(502, "GitLab unreachable")
            return
        if response is None:
            logger.warning("artifact redirect to %s refused (not in api_redirect_hosts)", bad_host)
            await refuse(502, f"redirect to {bad_host} is not allowed")
            return
        try:
            answer = self._response_headers(response)
            if method != "HEAD" and filtered:
                try:
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise ValueError("compressed")
                    data = without_secret(await response.aread())
                except (ValueError, RecursionError, httpx.HTTPError) as exc:
                    logger.error("unreadable answer from GitLab: %s", type(exc).__name__)
                    trace.upstream_error = True
                    await refuse(502, "unreadable answer from GitLab")
                    return
                answer = [(k, v) for k, v in answer if k.lower() != b"content-length"]
                if response.status_code not in (204, 304):
                    answer.append((b"content-length", str(len(data)).encode()))
                await send({"type": "http.response.start", "status": response.status_code, "headers": answer})
                await send({"type": "http.response.body", "body": data})
                trace.upstream_error = response.status_code >= 500
                logger.info("api %s %s %s -> %s %dms", name, method, shown, response.status_code,
                            (time.monotonic() - started) * 1000)
                return
            await send({"type": "http.response.start", "status": response.status_code, "headers": answer})
            async for chunk in response.aiter_raw():
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b""})
        finally:
            await response.aclose()
        trace.upstream_error = response.status_code >= 500
        logger.info("api %s %s %s -> %s %dms", name, method, shown, response.status_code,
                    (time.monotonic() - started) * 1000)
