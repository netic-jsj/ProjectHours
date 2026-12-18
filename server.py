#!/usr/bin/env python3
"""Local server for Project Hours.

Serves project-hours.html, keeps your time data in a JSON file, and talks to
Jira through the BC/PMW logwork API.

    python3 server.py            # then open http://127.0.0.1:8765

Standard library only. Settings live in <data directory>/config.json (see README.md).
Environment variables, all optional, override it:
    PROJECT_HOURS_PORT         port to listen on (default 8765)
    PROJECT_HOURS_DATA         data directory (default ~/.project-hours)
    JIRA_URL                   default https://jira.example.com
    JIRA_USER                  default $USER@example.com
    JIRA_PASSWORD              use this password/token instead of the one config.json points to
    JIRA_WORKLOG_INTEGRATION   only used once, to import settings when config.json doesn't exist yet
"""
import ast
import base64
import getpass
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE / "project-hours.html"
PORT = int(os.environ.get("PROJECT_HOURS_PORT", "8765"))
DATA_DIR = Path(os.environ.get("PROJECT_HOURS_DATA", str(Path.home() / ".project-hours")))
DATA_FILE = DATA_DIR / "data.json"
BACKUP_DIR = DATA_DIR / "backups"
CONFIG_FILE = DATA_DIR / "config.json"
JWI_DIR = Path(os.environ.get("JIRA_WORKLOG_INTEGRATION", str(Path.home() / "jira_worklog_integration")))
DEFAULT_JIRA_URL = "https://jira.example.com"
DEFAULT_JIRA_USER = f"{os.environ.get('USER') or getpass.getuser()}@example.com"
JIRA_URL = DEFAULT_JIRA_URL    # set in main() from the environment or config.json
JIRA_USER = DEFAULT_JIRA_USER
IMPORTED_FROM = None

# The BC project/activity custom fields on our Jira issues; adjust for your instance.
BC_PROJECT_FIELD = "customfield_23522"
BC_ACTIVITY_FIELD = "customfield_23523"
KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*-[1-9][0-9]*$")
MAX_COMMENT = 50


# ---------------------------------------------------------------- config.json

class ConfigError(Exception):
    pass


def read_config():
    """Read config.json. Read again on every use, so edits apply without a restart
    (except jiraUrl and jiraUser, which are read at startup)."""
    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as err:
        raise ConfigError(f"{CONFIG_FILE} isn't valid JSON: {err}")
    if not isinstance(cfg, dict):
        raise ConfigError(f"{CONFIG_FILE} must hold a JSON object.")
    return cfg


def custom_projects(cfg):
    cp = cfg.get("customProjects") or {}
    if not isinstance(cp, dict):
        raise ConfigError(f'"customProjects" in {CONFIG_FILE} must be an object of name: issue key.')
    return {str(n): k.strip().upper() for n, k in cp.items() if isinstance(k, str) and KEY_RE.match(k.strip())}


THEMES = ("auto", "light", "dark")


def config_theme(cfg):
    """The colour scheme from config.json: auto (follow the OS), light or dark."""
    theme = cfg.get("theme") or "auto"
    if theme not in THEMES:
        raise ConfigError(f'"theme" in {CONFIG_FILE} must be "auto", "light" or "dark".')
    return theme


def write_config(cfg):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)  # it may hold a Jira token
    os.replace(tmp, CONFIG_FILE)


def ensure_config():
    """Create config.json on first start, importing jira_worklog_integration/config.py if it's there."""
    if CONFIG_FILE.exists():
        return None
    cfg = {"jiraUrl": DEFAULT_JIRA_URL, "jiraUser": DEFAULT_JIRA_USER, "jiraPassword": None, "customProjects": {},
           "theme": "auto"}
    source = None
    jwi = read_jwi_config()
    if jwi:
        source = JWI_DIR / "config.py"
        cfg["customProjects"] = jwi["custom_projects"]
        if jwi["jira_api_key"]:
            cfg["jiraPassword"] = {"token": jwi["jira_api_key"]}
        elif jwi["use_1password"] and jwi["op_jira_id"] and jwi["op_jira_id"].strip("0"):
            cfg["jiraPassword"] = {"onepassword": jwi["op_jira_id"]}
        elif jwi["lastpass_jira_id"] and jwi["lastpass_jira_id"].strip("0"):
            cfg["jiraPassword"] = {"lastpass": jwi["lastpass_jira_id"]}
    write_config(cfg)
    return source


def read_jwi_config():
    """Read custom projects and credential settings from jira_worklog_integration/config.py,
    for the one-time import. Parsed with ast instead of imported, so its packages aren't needed.
    Returns None if there's no such file."""
    out = {"custom_projects": {}, "jira_api_key": None, "use_1password": False,
           "op_jira_id": None, "lastpass_jira_id": None}
    path = JWI_DIR / "config.py"
    if not path.exists():
        return None
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return None

    def lit(node):
        try:
            return ast.literal_eval(node)
        except Exception:
            return None

    def dict_of(node, env):
        res = {}
        for k, v in zip(node.keys, node.values):
            if k is None:  # **SPREAD
                if isinstance(v, ast.Name):
                    res.update(env.get(v.id, {}))
            else:
                kk, vv = lit(k), lit(v)
                if isinstance(kk, str):
                    res[kk] = vv
        return res

    env = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    env[t.id] = dict_of(node.value, env)
        if isinstance(node, ast.ClassDef) and node.name == "Config":
            for item in node.body:
                if not isinstance(item, ast.Assign) or len(item.targets) != 1 or not isinstance(item.targets[0], ast.Name):
                    continue
                name, value = item.targets[0].id, item.value
                if name == "CUSTOM_PROJECTS" and isinstance(value, ast.Dict):
                    out["custom_projects"] = {k: v for k, v in dict_of(value, env).items()
                                              if isinstance(v, str) and KEY_RE.match(v)}
                elif name == "JIRA_API_KEY":
                    out["jira_api_key"] = lit(value) if isinstance(lit(value), str) else None
                elif name == "USE_ONEPASSWORD":
                    out["use_1password"] = lit(value) is True
                elif name == "ONEPASSWORD_JIRA_ID":
                    out["op_jira_id"] = str(lit(value))
                elif name == "LASTPASS_JIRA_ID":
                    out["lastpass_jira_id"] = str(lit(value))
    return out


def load_jira_secret():
    if os.environ.get("JIRA_PASSWORD"):
        return os.environ["JIRA_PASSWORD"]
    try:
        pw = read_config().get("jiraPassword")
    except ConfigError as err:
        raise JiraError(500, str(err))
    pw = pw if isinstance(pw, dict) else {}
    if isinstance(pw.get("token"), str) and pw["token"]:
        return pw["token"]
    if pw.get("onepassword"):
        cmd = ["op", "item", "get", str(pw["onepassword"]), "--fields", "password", "--reveal"]
    elif pw.get("lastpass"):
        cmd = ["lpass", "show", str(pw["lastpass"]), "--password"]
    elif isinstance(pw.get("command"), list) and pw["command"]:
        cmd = [str(x) for x in pw["command"]]
    else:
        raise JiraError(500, f'No Jira password configured. Set "jiraPassword" in {CONFIG_FILE}, or set JIRA_PASSWORD.')
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise JiraError(500, f"Couldn't run `{cmd[0]}` to get the Jira password: {err}")
    if res.returncode != 0 or not res.stdout.strip():
        raise JiraError(500, f"`{cmd[0]}` didn't return the Jira password. Are you signed in? {res.stderr.strip()[:200]}")
    return res.stdout.strip()


# ---------------------------------------------------------------- Jira

class JiraError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def split_id_name(text):
    """'P20151 - JYSK Serverdrift' -> ('P20151', 'JYSK Serverdrift')."""
    parts = str(text).split(" - ")
    return parts[0].strip(), " - ".join(parts[1:]).strip()


def pmw_from_comment(comment):
    comment = comment or ""
    p = re.search(r"\*BC Project:\*[ ]*(.+)", comment)
    a = re.search(r"\*BC Activity:\*[ ]*(.+)", comment)
    if not (p and a):
        return None
    pid, pname = split_id_name(p.group(1))
    aid, aname = split_id_name(a.group(1))
    return {"project": pid, "projectName": pname, "activity": aid, "activityName": aname}


def first_value(v):
    if isinstance(v, list):
        v = v[0] if v else None
    if isinstance(v, dict):
        v = v.get("value") or v.get("name") or v.get("id")
    return str(v) if v not in (None, "") else None


def local_date(started):
    try:
        return datetime.fromisoformat(started).astimezone().date().isoformat()
    except ValueError:
        return started[:10]


class Jira:
    def __init__(self):
        self.lock = threading.Lock()
        self.secret = None
        self.blocked = None  # set after a 401, so a wrong password isn't retried into a CAPTCHA lock
        self.me = None
        self.cache = {}

    def _auth(self):
        with self.lock:
            if self.blocked:
                raise JiraError(401, self.blocked)
            if self.secret is None:
                self.secret = load_jira_secret()
            return "Basic " + base64.b64encode(f"{JIRA_USER}:{self.secret}".encode()).decode()

    def reconnect(self):
        with self.lock:
            self.secret, self.blocked, self.me = None, None, None
            self.cache.clear()

    def call(self, method, path, params=None, body=None):
        url = JIRA_URL + path + ("?" + urllib.parse.urlencode(params) if params else "")
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": self._auth(), "Accept": "application/json", "X-Atlassian-Token": "no-check"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=40) as res:
                raw = res.read()
        except urllib.error.HTTPError as err:
            text = err.read().decode("utf-8", "replace")
            if err.code == 401:
                with self.lock:
                    self.secret = None
                    self.blocked = (f"Jira rejected the login for {JIRA_USER}. Fix the password, then press Reconnect "
                                    "(you may need to log in once in the browser to clear a CAPTCHA).")
                raise JiraError(401, self.blocked)
            try:
                j = json.loads(text)
                msg = "; ".join(j.get("errorMessages") or []) or json.dumps(j.get("errors") or j)[:300]
            except ValueError:
                msg = re.sub(r"<[^>]+>", " ", text).strip()[:300]
            raise JiraError(err.code, f"Jira answered {err.code}: {msg}")
        except urllib.error.URLError as err:
            raise JiraError(502, f"Can't reach {JIRA_URL}: {err.reason}")
        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return raw.decode("utf-8", "replace")

    def cached(self, key, ttl, fn):
        hit = self.cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        value = fn()
        self.cache[key] = (time.time(), value)
        return value

    def myself(self):
        if self.me is None:
            m = self.call("GET", "/rest/api/2/myself")
            self.me = {"name": m.get("name"), "key": m.get("key"), "displayName": m.get("displayName")}
        return self.me

    # BC / PMW lookups (rest/bc-app is the plugin the Python tool uses)
    def bc_projects(self):
        def load():
            out = []
            for p in self.call("GET", "/rest/bc-app/1.0/opendata/projects") or []:
                _, name = split_id_name(p.get("name", ""))
                if name:
                    out.append({"id": str(p["number"]), "name": name})
            return sorted(out, key=lambda x: x["name"].lower())
        return self.cached("bc_projects", 3600, load)

    def bc_activities(self, project):
        def load():
            out = []
            for a in self.call("GET", "/rest/bc-app/1.0/opendata/activities", {"projectNumber": project}) or []:
                _, name = split_id_name(a.get("name", ""))
                if name:
                    out.append({"id": str(a["number"]), "name": name})
            return sorted(out, key=lambda x: x["name"].lower())
        return self.cached("bc_act:" + project, 3600, load)

    def resolve_pmw(self, project, activity):
        if not (project and activity):
            return None
        try:
            pname = next((p["name"] for p in self.bc_projects() if p["id"] == project), None)
            aname = next((a["name"] for a in self.bc_activities(project) if a["id"] == activity), None)
        except JiraError:
            pname = aname = None
        if pname is None or aname is None:
            return None
        return {"project": project, "projectName": pname, "activity": activity, "activityName": aname}

    @staticmethod
    def issue_brief(i):
        f = i.get("fields") or {}
        return {"key": i["key"], "summary": f.get("summary") or "",
                "status": (f.get("status") or {}).get("name"), "project": (f.get("project") or {}).get("name")}

    def issue(self, key):
        i = self.call("GET", f"/rest/api/2/issue/{urllib.parse.quote(key)}",
                      {"fields": f"summary,status,project,{BC_PROJECT_FIELD},{BC_ACTIVITY_FIELD}"})
        out = self.issue_brief(i)
        f = i.get("fields") or {}
        out["hasBcFields"] = BC_PROJECT_FIELD in f
        out["defaultPmw"] = self.resolve_pmw(first_value(f.get(BC_PROJECT_FIELD)), first_value(f.get(BC_ACTIVITY_FIELD)))
        return out

    def search(self, q):
        q = (q or "").strip()
        if KEY_RE.match(q):
            try:
                return [self.issue_brief(self.call("GET", f"/rest/api/2/issue/{q.upper()}", {"fields": "summary,status,project"}))]
            except JiraError as err:
                if err.status == 404:
                    return []
                raise
        if not q:
            jql = "issue in issueHistory() ORDER BY lastViewed DESC"
        else:
            esc = q.replace("\\", "\\\\").replace('"', '\\"')
            jql = f'text ~ "{esc}" ORDER BY updated DESC'
        body = {"jql": jql, "maxResults": 20, "fields": ["summary", "status", "project"]}
        try:
            res = self.call("POST", "/rest/api/2/search", body=body)
        except JiraError as err:
            if err.status != 400 or not q:
                raise
            # Lucene choked on special characters: retry with plain words.
            words = re.sub(r'[+\-&|!(){}\[\]^"~*?:\\/]', " ", q).strip()
            if not words:
                return []
            body["jql"] = f'text ~ "{words}" ORDER BY updated DESC'
            res = self.call("POST", "/rest/api/2/search", body=body)
        return [self.issue_brief(i) for i in res.get("issues", [])]

    def worklogs(self, key):
        res = self.call("GET", f"/rest/api/2/issue/{urllib.parse.quote(key)}/worklog")
        return (res or {}).get("worklogs", [])

    def day(self, key, day):
        """What Jira knows about one issue on one day: issue info, my worklogs that day, PMWs others used."""
        me = self.myself()
        info = self.issue(key)
        mine, used = [], {}
        for w in self.worklogs(key):
            pmw = pmw_from_comment(w.get("comment"))
            if pmw:
                used[pmw["project"] + ":" + pmw["activity"]] = pmw
            author = w.get("author") or {}
            if local_date(w.get("started", "")) == day and (author.get("name") == me["name"] or author.get("key") == me["key"]):
                mine.append({"id": str(w["id"]), "seconds": int(w.get("timeSpentSeconds") or 0),
                             "comment": (w.get("comment") or "").split("\n")[0].strip(),
                             "started": w.get("started"), "pmw": pmw})
        info["mine"] = mine
        info["usedPmw"] = sorted(used.values(), key=lambda p: (p["projectName"].lower(), p["activityName"].lower()))
        return info

    def log_work(self, key, day, hhmm, minutes, comment, pmw_project, pmw_activity):
        y, m, d = day.split("-")
        body = {
            "issueKey": key,
            "logWorkTime": f"{minutes // 60}h {minutes % 60}m",
            "logWorkDate": f"{d}-{m}-{y} {hhmm}",
            "pmwProject": pmw_project,
            "pmwActivity": pmw_activity,
            "logWorkDescription": comment,
        }
        return self.call("POST", "/rest/bc-app/1.0/logwork/", body=body)

    def delete_work(self, worklog_id):
        return self.call("DELETE", "/rest/bc-app/1.0/logwork", {"worklogId": worklog_id})


JIRA = Jira()


# ---------------------------------------------------------------- data file

DATA_LOCK = threading.Lock()


def read_data():
    try:
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"rev": 0, "data": None}


def write_data(doc):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if DATA_FILE.exists():
        BACKUP_DIR.mkdir(exist_ok=True)
        daily = BACKUP_DIR / f"data-{date.today().isoformat()}.json"
        if not daily.exists():
            shutil.copy2(DATA_FILE, daily)
            for old in sorted(BACKUP_DIR.glob("data-*.json"))[:-60]:
                old.unlink()
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, DATA_FILE)


# ---------------------------------------------------------------- HTTP

# {theme} is filled in per request from config.json, so the page is drawn in the right colours at once.
PAGE_HEAD = ('<!doctype html><html lang="en" data-theme-config="{theme}"{forced}><head><meta charset="utf-8">'
             '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
             '<link rel="manifest" href="/manifest.webmanifest">'
             '<link rel="icon" href="/icon.svg" type="image/svg+xml">'
             '<link rel="apple-touch-icon" href="/icon-512.png">'
             '<meta name="theme-color" content="#c8501a">')

# Lets Chrome ("Install") or Safari ("Add to Dock") turn the page into a desktop app.
MANIFEST = {
    "name": "Project Hours",
    "short_name": "Project Hours",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#eceff3",
    "theme_color": "#c8501a",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
        {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"},
    ],
}
STATIC = {
    "/icon.svg": ("icons/icon.svg", "image/svg+xml"),
    "/icon-192.png": ("icons/icon-192.png", "image/png"),
    "/icon-512.png": ("icons/icon-512.png", "image/png"),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "ProjectHours/1"

    def log_message(self, fmt, *args):
        if "/api/" in (args[0] if args else "") and not str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
            return
        super().log_message(fmt, *args)

    def send_json(self, status, body):
        raw = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def guard(self):
        # Only answer requests addressed to this machine (blocks DNS rebinding) and,
        # for the API, only from the page itself (the custom header forces a CORS preflight we never grant).
        host = (self.headers.get("Host") or "").lower()
        if host not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            self.send_json(403, {"error": "Forbidden host"})
            return False
        if self.path.startswith("/api/") and self.headers.get("X-Project-Hours") != "1":
            self.send_json(403, {"error": "Missing X-Project-Hours header"})
            return False
        return True

    def do_GET(self):
        if self.guard():
            self.route("GET")

    def do_PUT(self):
        if self.guard():
            self.route("PUT")

    def do_POST(self):
        if self.guard():
            self.route("POST")

    def route(self, method):
        url = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        try:
            if method == "GET" and url.path in ("/", "/index.html"):
                return self.serve_app()
            if method == "GET" and url.path == "/manifest.webmanifest":
                return self.send_raw(json.dumps(MANIFEST).encode(), "application/manifest+json")
            if method == "GET" and url.path in STATIC:
                path, ctype = STATIC[url.path]
                try:
                    return self.send_raw((HERE / path).read_bytes(), ctype, "max-age=86400")
                except FileNotFoundError:
                    return self.send_json(404, {"error": "Not found"})
            handler = ROUTES.get((method, url.path))
            if not handler:
                return self.send_json(404, {"error": "Not found"})
            status, body = handler(self, q)
            self.send_json(status, body)
        except JiraError as err:
            self.send_json(err.status if 400 <= err.status < 600 else 502, {"error": err.message})
        except (ValueError, KeyError, TypeError) as err:
            self.send_json(400, {"error": f"Bad request: {err}"})

    def send_raw(self, raw, ctype, cache="no-store"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def serve_app(self):
        try:
            theme = config_theme(read_config())
        except ConfigError as err:
            self.log_error("%s", str(err))
            theme = "auto"
        head = PAGE_HEAD.format(theme=theme, forced="" if theme == "auto" else f' data-theme="{theme}"')
        self.send_raw((head + APP.read_text(encoding="utf-8")).encode(), "text/html; charset=utf-8")


def r_health(h, q):
    return 200, {"ok": True, "jiraUrl": JIRA_URL, "jiraUser": JIRA_USER}


def r_get_data(h, q):
    with DATA_LOCK:
        return 200, read_data()


def r_put_data(h, q):
    b = h.body()
    if not isinstance(b.get("data"), dict):
        raise ValueError("data must be an object")
    with DATA_LOCK:
        cur = read_data()
        if int(b.get("rev", -1)) != cur["rev"]:
            return 409, {"error": "Changed elsewhere", "rev": cur["rev"]}
        doc = {"rev": cur["rev"] + 1, "savedAt": datetime.now().isoformat(timespec="seconds"), "data": b["data"]}
        write_data(doc)
        return 200, {"rev": doc["rev"]}


def r_me(h, q):
    return 200, JIRA.myself()


def r_reconnect(h, q):
    JIRA.reconnect()
    return 200, JIRA.myself()


def r_search(h, q):
    return 200, {"issues": JIRA.search(q.get("q", ""))}


def r_issue(h, q):
    key = q["key"].strip().upper()
    if not KEY_RE.match(key):
        raise ValueError("not an issue key")
    return 200, JIRA.issue(key)


def r_day(h, q):
    day = q["date"]
    date.fromisoformat(day)
    out, errors = {}, {}
    for key in [k.strip().upper() for k in q.get("keys", "").split(",") if k.strip()]:
        if not KEY_RE.match(key):
            continue
        try:
            out[key] = JIRA.day(key, day)
        except JiraError as err:
            if err.status == 401:
                raise
            errors[key] = err.message
    return 200, {"issues": out, "errors": errors}


def r_summary(h, q):
    """My worklogged seconds per issue per day in [from, to], for the status at the top of the page."""
    lo, hi = q["from"], q["to"]
    date.fromisoformat(lo), date.fromisoformat(hi)
    me = JIRA.myself()
    out, errors = {}, {}
    for key in [k.strip().upper() for k in q.get("keys", "").split(",") if k.strip()]:
        if not KEY_RE.match(key):
            continue
        try:
            per = {}
            for w in JIRA.worklogs(key):
                a = w.get("author") or {}
                if a.get("name") != me["name"] and a.get("key") != me["key"]:
                    continue
                d = local_date(w.get("started", ""))
                if lo <= d <= hi:
                    per[d] = per.get(d, 0) + int(w.get("timeSpentSeconds") or 0)
            out[key] = per
        except JiraError as err:
            if err.status == 401:
                raise
            errors[key] = err.message
    return 200, {"seconds": out, "errors": errors}


def r_bc_projects(h, q):
    return 200, {"projects": JIRA.bc_projects()}


def r_bc_activities(h, q):
    return 200, {"activities": JIRA.bc_activities(q["project"])}


CONFIG_LOCK = threading.Lock()


def r_set_theme(h, q):
    """The theme button: save the new theme in config.json, keeping everything else as it is."""
    theme = h.body().get("theme")
    if theme not in THEMES:
        raise ValueError('theme must be "auto", "light" or "dark"')
    with CONFIG_LOCK:
        try:
            cfg = read_config()
        except ConfigError as err:  # don't overwrite a file the user is halfway through editing
            return 409, {"error": str(err)}
        cfg["theme"] = theme
        write_config(cfg)
    return 200, {"theme": theme}


def r_custom_projects(h, q):
    try:
        cp = custom_projects(read_config())
    except ConfigError as err:
        return 500, {"error": str(err), "projects": []}
    return 200, {"projects": [{"name": n, "key": k} for n, k in cp.items()]}


def r_log(h, q):
    b = h.body()
    key = str(b["key"]).strip().upper()
    day = str(b["date"])
    date.fromisoformat(day)
    hhmm = str(b.get("time") or "08:00")
    minutes = int(b["minutes"])
    comment = str(b.get("comment") or "").strip()
    pmw_project, pmw_activity = str(b.get("pmwProject") or ""), str(b.get("pmwActivity") or "")
    replace = [str(x) for x in b.get("replace") or []]
    if not KEY_RE.match(key) or not re.match(r"^\d{2}:\d{2}$", hhmm):
        raise ValueError("bad key or time")
    if not 1 <= minutes <= 24 * 60:
        raise ValueError("minutes must be 1-1440")
    if not 1 <= len(comment) <= MAX_COMMENT:
        raise ValueError(f"comment must be 1-{MAX_COMMENT} characters")
    if not (pmw_project and pmw_activity):
        raise ValueError("pick a BC project and activity")
    # Same order as the Python tool: add the new worklog first, then remove the ones it replaces.
    JIRA.log_work(key, day, hhmm, minutes, comment, pmw_project, pmw_activity)
    failed = []
    for wid in replace:
        try:
            JIRA.delete_work(wid)
        except JiraError as err:
            failed.append(f"{wid}: {err.message}")
    if failed:
        return 207, {"ok": True, "error": "Logged the new worklog, but couldn't delete the old one(s): " + "; ".join(failed)}
    return 200, {"ok": True}


ROUTES = {
    ("GET", "/api/health"): r_health,
    ("GET", "/api/data"): r_get_data,
    ("PUT", "/api/data"): r_put_data,
    ("GET", "/api/jira/me"): r_me,
    ("POST", "/api/jira/reconnect"): r_reconnect,
    ("GET", "/api/jira/search"): r_search,
    ("GET", "/api/jira/issue"): r_issue,
    ("GET", "/api/jira/day"): r_day,
    ("GET", "/api/jira/summary"): r_summary,
    ("POST", "/api/jira/worklog"): r_log,
    ("GET", "/api/bc/projects"): r_bc_projects,
    ("GET", "/api/bc/activities"): r_bc_activities,
    ("GET", "/api/config/custom-projects"): r_custom_projects,
    ("PUT", "/api/config/theme"): r_set_theme,
}


def main():
    global JIRA_URL, JIRA_USER, IMPORTED_FROM
    try:
        IMPORTED_FROM = ensure_config()
        cfg = read_config()
    except ConfigError as err:
        raise SystemExit(f"Project Hours: {err}")
    JIRA_URL = (os.environ.get("JIRA_URL") or cfg.get("jiraUrl") or DEFAULT_JIRA_URL).rstrip("/")
    JIRA_USER = os.environ.get("JIRA_USER") or cfg.get("jiraUser") or DEFAULT_JIRA_USER
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Project Hours: http://127.0.0.1:{PORT}")
    print(f"  data: {DATA_FILE}")
    print(f"  config: {CONFIG_FILE}" + (f" (imported from {IMPORTED_FROM})" if IMPORTED_FROM else ""))
    print(f"  jira: {JIRA_URL} as {JIRA_USER}")
    try:
        print(f"  theme: {config_theme(cfg)}")
    except ConfigError as err:
        print(f"  theme: auto ({err})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
