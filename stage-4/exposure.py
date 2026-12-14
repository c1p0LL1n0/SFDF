"""Exposure stage 4 domain logic and durable storage.

All state lives in SQLite (WAL, synchronous=FULL). Every mutating request commits,
including the idempotency record, before the HTTP layer sends its response. A
single re-entrant lock serialises request handling over one connection.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading

ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")

ECOSYSTEMS = ("plain", "wren", "heron", "crane")
ECOSYSTEM_SET = frozenset(ECOSYSTEMS)

EXPORT_FORMAT = "exposure-stage-4"
EXPORT_VERSION = 4
STAGE3_EXPORT_FORMAT = "exposure-stage-3"
STAGE3_EXPORT_VERSION = 3
STAGE2_EXPORT_FORMAT = "exposure-stage-2"
STAGE2_EXPORT_VERSION = 2
STAGE1_EXPORT_FORMAT = "exposure-stage-1"
STAGE1_EXPORT_VERSION = 1

PLAN_ROUTES = {
    "tokens", "releases", "advisories", "exploited", "scans", "changes", "plans",
    "yanks", "freezes", "amendments", "withdrawal", "acceptances",
}


class HtmlPage(str):
    """An HTML payload; the HTTP layer serves it as text/html."""


class ApiError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code

    def response(self):
        return (self.status, {"error": {"code": self.code, "message": self.code}})


def fail(status: int, code: str):
    raise ApiError(status, code)


def invalid():
    fail(422, "validation_failed")


# ---- validation primitives -------------------------------------------------

def is_int(value) -> bool:
    return type(value) is int


def valid_day(value) -> bool:
    return is_int(value) and value >= 0


def valid_id(value) -> bool:
    return isinstance(value, str) and ID_RE.fullmatch(value) is not None


def valid_name(value) -> bool:
    return isinstance(value, str) and NAME_RE.fullmatch(value) is not None


_NUM = r"(?:0|[1-9][0-9]{0,8})"
_PLAIN_RE = re.compile(rf"({_NUM})\.({_NUM})\.({_NUM})")
_WREN_RE = re.compile(
    rf"({_NUM})\.({_NUM})\.({_NUM})"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)
_HERON_RE = re.compile(
    rf"(?:({_NUM})!)?({_NUM}(?:\.{_NUM}){{0,4}})"
    rf"(?:(a|b|rc)({_NUM})|\.(post|dev)({_NUM}))?"
)
_CRANE_RE = re.compile(rf"(?:({_NUM}):)?([0-9][0-9A-Za-z.+~]*)(?:-([0-9A-Za-z.+~]+))?")
_DIGIT_RUN_RE = re.compile(r"[0-9]+")


def valid_ecosystem(value) -> bool:
    return isinstance(value, str) and value in ECOSYSTEM_SET


def ecosystem_of(obj) -> str:
    eco = obj.get("ecosystem", "plain") if isinstance(obj, dict) else "plain"
    if not valid_ecosystem(eco):
        invalid()
    return eco


def _parse_plain(text):
    found = _PLAIN_RE.fullmatch(text)
    if not found:
        invalid()
    return tuple(int(part) for part in found.groups())


def _parse_wren(text):
    found = _WREN_RE.fullmatch(text)
    if not found:
        invalid()
    major, minor, patch = (int(part) for part in found.groups()[:3])
    pre = found.group(4)
    if pre is None:
        return (major, minor, patch, 1, ())
    identifiers = []
    for ident in pre.split("."):
        if ident.isdigit():
            if len(ident) > 9 or (len(ident) > 1 and ident[0] == "0"):
                invalid()
            identifiers.append((1, int(ident), ""))
        else:
            identifiers.append((0, 0, ident))
    return (major, minor, patch, 0, tuple(identifiers))


_HERON_SUFFIX_RANK = {"dev": 0, "a": 1, "b": 2, "rc": 3, "post": 5}


def _parse_heron(text):
    found = _HERON_RE.fullmatch(text)
    if not found:
        invalid()
    epoch = int(found.group(1)) if found.group(1) is not None else 0
    release = [int(part) for part in found.group(2).split(".")]
    release.extend([0] * (5 - len(release)))
    if found.group(3) is not None:
        rank, number = _HERON_SUFFIX_RANK[found.group(3)], int(found.group(4))
    elif found.group(5) is not None:
        rank, number = _HERON_SUFFIX_RANK[found.group(5)], int(found.group(6))
    else:
        rank, number = 4, 0
    return (epoch, tuple(release), rank, number)


def _crane_pairs(part: str):
    pairs = []
    index = 0
    while index < len(part):
        start = index
        while index < len(part) and not part[index].isdigit():
            index += 1
        nondigit = part[start:index]
        start = index
        while index < len(part) and part[index].isdigit():
            index += 1
        digit_run = part[start:index]
        pairs.append((nondigit, int(digit_run) if digit_run else 0))
    return tuple(pairs)


def _parse_crane(text):
    found = _CRANE_RE.fullmatch(text)
    if not found:
        invalid()
    epoch = int(found.group(1)) if found.group(1) is not None else 0
    upstream = found.group(2)
    revision = found.group(3) if found.group(3) is not None else "0"
    for part in (upstream, revision):
        for run in _DIGIT_RUN_RE.findall(part):
            if len(run) > 9:
                invalid()
    return (epoch, _crane_pairs(upstream), _crane_pairs(revision))


def _cmp_nondigit(a: str, b: str) -> int:
    def rank(char):
        if char is None:
            return 1
        if char == "~":
            return 0
        if char == ".":
            return 3
        if char == "+":
            return 4
        return 2

    for index in range(max(len(a), len(b))):
        ca = a[index] if index < len(a) else None
        cb = b[index] if index < len(b) else None
        ra, rb = rank(ca), rank(cb)
        if ra != rb:
            return -1 if ra < rb else 1
        if ra == 2 and ca != cb:
            return -1 if ca < cb else 1
    return 0


def _cmp_crane_pairs(a_pairs, b_pairs) -> int:
    for index in range(max(len(a_pairs), len(b_pairs))):
        a_nd, a_digit = a_pairs[index] if index < len(a_pairs) else ("", 0)
        b_nd, b_digit = b_pairs[index] if index < len(b_pairs) else ("", 0)
        order = _cmp_nondigit(a_nd, b_nd)
        if order:
            return order
        if a_digit != b_digit:
            return -1 if a_digit < b_digit else 1
    return 0


_VERSION_PARSERS = {
    "plain": _parse_plain,
    "wren": _parse_wren,
    "heron": _parse_heron,
    "crane": _parse_crane,
}


def parse_version(eco, value):
    if not isinstance(value, str) or len(value) > 64:
        invalid()
    parser = _VERSION_PARSERS.get(eco)
    if parser is None:
        invalid()
    return parser(value)


def cmp_parsed(eco, a, b) -> int:
    if eco == "crane":
        if a[0] != b[0]:
            return -1 if a[0] < b[0] else 1
        order = _cmp_crane_pairs(a[1], b[1])
        if order:
            return order
        return _cmp_crane_pairs(a[2], b[2])
    if a == b:
        return 0
    return -1 if a < b else 1


def cmp_versions(eco, a_text, b_text) -> int:
    return cmp_parsed(eco, parse_version(eco, a_text), parse_version(eco, b_text))


def _crane_normalize(part_pairs):
    pairs = list(part_pairs)
    while pairs and pairs[-1] == ("", 0):
        pairs.pop()
    return tuple(pairs)


def version_key(eco, value):
    """Hashable canonical identity of a version: equal iff same version."""
    parsed = parse_version(eco, value)
    if eco == "crane":
        return (parsed[0], _crane_normalize(parsed[1]), _crane_normalize(parsed[2]))
    return parsed


def version_key_text(eco, value) -> str:
    return json.dumps(version_key(eco, value), separators=(",", ":"))


def valid_windows(value) -> bool:
    return (
        isinstance(value, list)
        and len(value) >= 1
        and all(is_int(v) and 0 <= v <= 6 for v in value)
        and len(set(value)) == len(value)
    )


def validate_single_range(eco, item):
    if not isinstance(item, dict) or set(item) != {"introduced", "fixed"}:
        invalid()
    intro, fixed = item["introduced"], item["fixed"]
    iv = None if intro is None else parse_version(eco, intro)
    fv = None if fixed is None else parse_version(eco, fixed)
    if iv is not None and fv is not None and cmp_parsed(eco, iv, fv) >= 0:
        invalid()


def validate_requires(eco, own_package, value):
    if not isinstance(value, list) or len(value) > 10:
        invalid()
    seen = set()
    for item in value:
        need_keys(item, {"package", "range"})
        if not valid_name(item["package"]):
            invalid()
        if item["package"] == own_package or item["package"] in seen:
            invalid()
        seen.add(item["package"])
        validate_single_range(eco, item["range"])


def inside_single(eco, version_text, range_item) -> bool:
    return inside(eco, version_text, [range_item])


def validate_ranges(eco, value):
    if not isinstance(value, list) or not 1 <= len(value) <= 10:
        invalid()
    parsed = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"introduced", "fixed"}:
            invalid()
        intro, fixed = item["introduced"], item["fixed"]
        iv = None if intro is None else parse_version(eco, intro)
        fv = None if fixed is None else parse_version(eco, fixed)
        if iv is not None and fv is not None and cmp_parsed(eco, iv, fv) >= 0:
            invalid()
        parsed.append((iv, fv))
    return parsed


def inside(eco, version_text, ranges) -> bool:
    """Whether `version_text` lies inside any of `ranges` (list of dicts)."""
    at = parse_version(eco, version_text)
    for item in ranges:
        intro = item["introduced"]
        fixed = item["fixed"]
        if intro is not None and cmp_parsed(eco, at, parse_version(eco, intro)) < 0:
            continue
        if fixed is not None and cmp_parsed(eco, at, parse_version(eco, fixed)) >= 0:
            continue
        return True
    return False


def fix_by(opened_day: int, severity: int) -> int:
    if severity >= 90:
        span = 7
    elif severity >= 70:
        span = 30
    elif severity >= 40:
        span = 90
    else:
        span = 180
    return opened_day + span


def need_object(value):
    if not isinstance(value, dict):
        invalid()


def need_keys(obj, required, optional=()):
    need_object(obj)
    keys = set(obj)
    req = set(required)
    allowed = req | set(optional)
    if not req <= keys or not keys <= allowed:
        invalid()


# ---- body validators -------------------------------------------------------

def validate_tokens(body):
    need_object(body)
    keys = set(body)
    if keys == {"team_id", "token", "day"}:
        if not valid_id(body["team_id"]):
            invalid()
    elif keys == {"role", "token", "day"}:
        if body["role"] not in ("feed", "scanner"):
            invalid()
    else:
        invalid()
    if not (isinstance(body["token"], str) and body["token"] != ""):
        invalid()
    if not valid_day(body["day"]):
        invalid()


def validate_releases(body):
    need_keys(body, {"package", "version", "day"}, {"ecosystem", "requires"})
    eco = ecosystem_of(body)
    if not valid_name(body["package"]):
        invalid()
    parse_version(eco, body["version"])
    if not valid_day(body["day"]):
        invalid()
    if "requires" in body:
        validate_requires(eco, body["package"], body["requires"])


def validate_yanks(body):
    need_keys(body, {"package", "version", "day"}, {"ecosystem"})
    eco = ecosystem_of(body)
    if not valid_name(body["package"]):
        invalid()
    parse_version(eco, body["version"])
    if not valid_day(body["day"]):
        invalid()


def validate_freezes(body):
    need_keys(body, {"deployment_id", "from", "until", "day"})
    if not valid_id(body["deployment_id"]):
        invalid()
    if not (valid_day(body["from"]) and valid_day(body["until"]) and valid_day(body["day"])):
        invalid()
    if body["from"] < body["day"] or body["until"] < body["from"]:
        invalid()


def validate_advisories(body):
    need_keys(body, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"},
              {"ecosystem"})
    eco = ecosystem_of(body)
    if not valid_id(body["advisory_id"]):
        invalid()
    if not valid_name(body["package"]):
        invalid()
    validate_ranges(eco, body["ranges"])
    if not (is_int(body["severity"]) and 0 <= body["severity"] <= 100):
        invalid()
    if not (is_int(body["likelihood"]) and 0 <= body["likelihood"] <= 1000):
        invalid()
    if not valid_day(body["day"]):
        invalid()


def validate_exploited(body):
    need_keys(body, {"day"}, {"since"})
    if not valid_day(body["day"]):
        invalid()
    if "since" in body:
        if not valid_day(body["since"]) or body["since"] > body["day"]:
            invalid()


def validate_amendment_shape(body):
    need_object(body)
    keys = set(body)
    if "day" not in keys or not keys <= {"day", "ranges", "severity"}:
        invalid()
    if "ranges" not in keys and "severity" not in keys:
        invalid()
    if not valid_day(body["day"]):
        invalid()
    if "severity" in keys and not (is_int(body["severity"]) and 0 <= body["severity"] <= 100):
        invalid()


def validate_withdrawal(body):
    need_keys(body, {"day"})
    if not valid_day(body["day"]):
        invalid()


def validate_acceptances(body):
    need_keys(body, {"deployment_id", "advisory_id", "until", "day"})
    if not valid_id(body["deployment_id"]) or not valid_id(body["advisory_id"]):
        invalid()
    if not valid_day(body["until"]) or not valid_day(body["day"]):
        invalid()
    if body["until"] < body["day"]:
        invalid()


def validate_scans(body):
    need_keys(body, {"day", "packages"})
    if not valid_day(body["day"]):
        invalid()
    packages = body["packages"]
    if not isinstance(packages, list):
        invalid()
    seen = set()
    for item in packages:
        need_keys(item, {"package", "version"}, {"ecosystem"})
        eco = ecosystem_of(item)
        if not valid_name(item["package"]):
            invalid()
        parse_version(eco, item["version"])
        pair = (eco, item["package"])
        if pair in seen:
            invalid()
        seen.add(pair)


def validate_changes(body):
    need_object(body)
    keys = set(body)
    if "day" not in keys or not keys <= {"day", "criticality", "windows"}:
        invalid()
    if "criticality" not in keys and "windows" not in keys:
        invalid()
    if not valid_day(body["day"]):
        invalid()
    if "criticality" in keys:
        if not (is_int(body["criticality"]) and 1 <= body["criticality"] <= 5):
            invalid()
    if "windows" in keys:
        if not valid_windows(body["windows"]):
            invalid()


def validate_plans(body):
    need_keys(body, {"day", "slots"})
    if not valid_day(body["day"]):
        invalid()
    if not (is_int(body["slots"]) and 0 <= body["slots"] <= 1000):
        invalid()


VALIDATORS = {
    "tokens": validate_tokens,
    "releases": validate_releases,
    "advisories": validate_advisories,
    "exploited": validate_exploited,
    "scans": validate_scans,
    "changes": validate_changes,
    "plans": validate_plans,
    "yanks": validate_yanks,
    "freezes": validate_freezes,
    "amendments": validate_amendment_shape,
    "withdrawal": validate_withdrawal,
    "acceptances": validate_acceptances,
}


def pkg_key(eco, package) -> str:
    return f"{eco}|{package}"


def split_pkg_key(key: str):
    eco, package = key.split("|", 1)
    return eco, package


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Exposure dashboard</title>
<style>
body { font-family: sans-serif; margin: 2em; }
#dashboard-error { color: #b00020; font-weight: bold; }
table { border-collapse: collapse; }
td, th { border: 1px solid #999; padding: 0.25em 0.5em; }
</style>
</head>
<body>
<h1>Exposure dashboard</h1>
<div>
  <label>Ops token <input data-testid="dashboard-token" type="text"></label>
  <button data-testid="dashboard-open" type="button">Open</button>
  <button data-testid="dashboard-refresh" type="button">Refresh</button>
</div>
<div data-testid="dashboard-error" style="display: none"></div>
<div id="fleet" style="display: none">
  <dl>
    <dt>Day</dt><dd data-testid="summary-day"></dd>
    <dt>Open exposures</dt><dd data-testid="summary-open-exposures"></dd>
    <dt>Overdue</dt><dd data-testid="summary-overdue"></dd>
    <dt>Exploited open</dt><dd data-testid="summary-exploited-open"></dd>
    <dt>Risk</dt><dd data-testid="summary-risk"></dd>
  </dl>
  <label>Ecosystem
    <select data-testid="exposures-ecosystem">
      <option value="">All ecosystems</option>
      <option value="plain">plain</option>
      <option value="wren">wren</option>
      <option value="heron">heron</option>
      <option value="crane">crane</option>
    </select>
  </label>
  <div data-testid="exposures"></div>
</div>
<script>
(function () {
  var tokenInput = document.querySelector('[data-testid="dashboard-token"]');
  var openBtn = document.querySelector('[data-testid="dashboard-open"]');
  var refreshBtn = document.querySelector('[data-testid="dashboard-refresh"]');
  var errorBox = document.querySelector('[data-testid="dashboard-error"]');
  var fleet = document.getElementById('fleet');
  var ecoSelect = document.querySelector('[data-testid="exposures-ecosystem"]');
  var exposuresBox = document.querySelector('[data-testid="exposures"]');
  var opened = false;

  function showError(message) {
    opened = false;
    errorBox.textContent = message;
    errorBox.style.display = 'block';
    fleet.style.display = 'none';
    exposuresBox.replaceChildren();
    ['summary-day', 'summary-open-exposures', 'summary-overdue',
     'summary-exploited-open', 'summary-risk'].forEach(function (id) {
      document.querySelector('[data-testid="' + id + '"]').textContent = '';
    });
  }
  function hideError() {
    errorBox.style.display = 'none';
    errorBox.textContent = '';
  }
  function headers() {
    return { 'Authorization': 'Bearer ' + tokenInput.value.trim() };
  }
  function renderSummary(s) {
    document.querySelector('[data-testid="summary-day"]').textContent = String(s.day);
    document.querySelector('[data-testid="summary-open-exposures"]').textContent = String(s.open_exposures);
    document.querySelector('[data-testid="summary-overdue"]').textContent = String(s.overdue);
    document.querySelector('[data-testid="summary-exploited-open"]').textContent = String(s.exploited_open);
    document.querySelector('[data-testid="summary-risk"]').textContent = String(s.risk);
  }
  function renderExposures(list) {
    exposuresBox.replaceChildren();
    list.forEach(function (e) {
      var row = document.createElement('div');
      row.setAttribute('data-testid', 'exposure-' + e.deployment_id + '/' + e.advisory_id);
      function field(suffix, text) {
        var span = document.createElement('span');
        span.setAttribute('data-testid',
          'exposure-' + e.deployment_id + '/' + e.advisory_id + suffix);
        span.textContent = text;
        return span;
      }
      row.appendChild(field('-package', e.ecosystem + ' ' + e.package));
      row.appendChild(document.createTextNode(' '));
      row.appendChild(field('-version', e.version));
      row.appendChild(document.createTextNode(' '));
      row.appendChild(field('-due', String(e.fix_by)));
      row.appendChild(document.createTextNode(' '));
      row.appendChild(field('-state', e.exploited ? 'exploited' : (e.overdue ? 'overdue' : 'open')));
      exposuresBox.appendChild(row);
    });
  }
  function exposuresUrl() {
    var eco = ecoSelect.value;
    return '/exposures?limit=50' + (eco ? '&ecosystem=' + encodeURIComponent(eco) : '');
  }
  function loadExposures() {
    return fetch(exposuresUrl(), { headers: headers() }).then(function (resp) {
      if (!resp.ok) { throw new Error('exposures ' + resp.status); }
      return resp.json();
    }).then(function (data) { renderExposures(data.exposures); });
  }
  function loadFleet() {
    return fetch('/summary', { headers: headers() }).then(function (resp) {
      if (!resp.ok) { throw new Error('summary ' + resp.status); }
      return resp.json();
    }).then(function (summary) {
      return loadExposures().then(function () { return summary; });
    }).then(function (summary) {
      hideError();
      fleet.style.display = 'block';
      renderSummary(summary);
      opened = true;
    }).catch(function (err) {
      showError('Could not read the fleet with that token (' + err.message + ').');
    });
  }
  openBtn.addEventListener('click', loadFleet);
  refreshBtn.addEventListener('click', loadFleet);
  ecoSelect.addEventListener('change', function () {
    if (!opened) { return; }
    loadExposures().catch(function (err) {
      showError('Could not read the fleet with that token (' + err.message + ').');
    });
  });
})();
</script>
</body>
</html>
"""


# ---- SQLite service --------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS teams (team_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS deployments (
    deployment_id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    criticality INTEGER NOT NULL,
    windows TEXT NOT NULL,
    packages TEXT NOT NULL,
    last_scan_day INTEGER
);
CREATE TABLE IF NOT EXISTS tokens (
    token TEXT PRIMARY KEY,
    identity TEXT NOT NULL,
    current INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS releases (
    ecosystem TEXT NOT NULL,
    package TEXT NOT NULL,
    version TEXT NOT NULL,
    version_key TEXT NOT NULL,
    day INTEGER NOT NULL,
    yanked INTEGER NOT NULL DEFAULT 0,
    requires TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (ecosystem, package, version_key)
);
CREATE TABLE IF NOT EXISTS deployment_initials (
    deployment_id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    criticality INTEGER NOT NULL,
    windows TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS releases_package ON releases(ecosystem, package);
CREATE TABLE IF NOT EXISTS advisories (
    advisory_id TEXT PRIMARY KEY,
    ecosystem TEXT NOT NULL,
    package TEXT NOT NULL,
    ranges TEXT NOT NULL,
    severity INTEGER NOT NULL,
    likelihood INTEGER NOT NULL,
    published_day INTEGER NOT NULL,
    exploited_day INTEGER,
    amended_day INTEGER,
    withdrawn_day INTEGER,
    withdrawn_seq INTEGER NOT NULL DEFAULT 0,
    pub_seq INTEGER NOT NULL DEFAULT 0,
    exploited_seq INTEGER NOT NULL DEFAULT 0,
    init_ranges TEXT,
    init_severity INTEGER
);
CREATE INDEX IF NOT EXISTS advisories_package ON advisories(package);
CREATE TABLE IF NOT EXISTS amendments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    advisory_id TEXT NOT NULL,
    day INTEGER NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    ranges TEXT,
    severity INTEGER
);
CREATE TABLE IF NOT EXISTS acceptances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL,
    advisory_id TEXT NOT NULL,
    from_day INTEGER NOT NULL,
    until_day INTEGER NOT NULL,
    day INTEGER NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS acceptances_pair ON acceptances(deployment_id, advisory_id);
CREATE TABLE IF NOT EXISTS accepted_days (
    seq INTEGER PRIMARY KEY,
    day INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL,
    day INTEGER NOT NULL,
    packages TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS scans_deployment ON scans(deployment_id);
CREATE TABLE IF NOT EXISTS changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL,
    day INTEGER NOT NULL,
    criticality INTEGER NOT NULL,
    windows TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS issued_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identity TEXT NOT NULL,
    token TEXT NOT NULL,
    day INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS exposures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL,
    advisory_id TEXT NOT NULL,
    ecosystem TEXT NOT NULL,
    opened_day INTEGER NOT NULL,
    fix_by INTEGER NOT NULL,
    closed_day INTEGER
);
CREATE TABLE IF NOT EXISTS freezes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL,
    from_day INTEGER NOT NULL,
    until_day INTEGER NOT NULL,
    day INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS freezes_deployment ON freezes(deployment_id);
CREATE INDEX IF NOT EXISTS exposures_open ON exposures(closed_day, deployment_id);
CREATE TABLE IF NOT EXISTS plans (
    day INTEGER PRIMARY KEY,
    slots INTEGER NOT NULL,
    upgrades TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
    identity TEXT NOT NULL,
    key TEXT NOT NULL,
    path TEXT NOT NULL,
    body TEXT NOT NULL,
    status INTEGER NOT NULL,
    response TEXT NOT NULL,
    PRIMARY KEY (identity, key)
);
"""

ALL_TABLES = (
    "idempotency", "plans", "freezes", "acceptances", "amendments", "accepted_days",
    "exposures", "issued_tokens", "changes", "scans",
    "advisories", "releases", "tokens", "deployment_initials", "deployments", "teams", "meta",
)


class Service:
    def __init__(self, db_path: str):
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA foreign_keys=OFF")
        self.conn.executescript(SCHEMA)
        # Migrate a pre-stage-3 database in place if one is ever reused.
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(releases)")}
        if "requires" not in cols:
            self.conn.execute("ALTER TABLE releases ADD COLUMN requires TEXT NOT NULL DEFAULT '[]'")
        for table, wanted in (
            ("advisories", {"amended_day": "INTEGER", "withdrawn_day": "INTEGER",
                            "withdrawn_seq": "INTEGER NOT NULL DEFAULT 0",
                            "pub_seq": "INTEGER NOT NULL DEFAULT 0",
                            "exploited_seq": "INTEGER NOT NULL DEFAULT 0",
                            "init_ranges": "TEXT", "init_severity": "INTEGER"}),
            ("scans", {"seq": "INTEGER NOT NULL DEFAULT 0"}),
            ("changes", {"seq": "INTEGER NOT NULL DEFAULT 0"}),
        ):
            have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for col, decl in wanted.items():
                if col not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        self._cur_seq = 0
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('highest_day','0')")
            self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('asof_floor','0')")
            self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('known_floor','0')")
            self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('scan_floor','0')")
            self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('seq_counter','0')")
            # Backfills for a reused pre-stage-4 database.
            self.conn.execute(
                "UPDATE advisories SET init_ranges=ranges, init_severity=severity "
                "WHERE init_ranges IS NULL")
            self.conn.execute("UPDATE scans SET seq=id WHERE seq=0")
            self.conn.execute("UPDATE changes SET seq=id WHERE seq=0")
            # Backfill initials for any deployment that predates this table.
            self.conn.execute(
                "INSERT OR IGNORE INTO deployment_initials"
                "(deployment_id, team_id, criticality, windows) "
                "SELECT deployment_id, team_id, criticality, windows FROM deployments")
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    # ---- core helpers --------------------------------------------------
    def _highest(self) -> int:
        row = self.conn.execute("SELECT value FROM meta WHERE key='highest_day'").fetchone()
        return int(row["value"]) if row else 0

    def _set_highest(self, day: int) -> None:
        if day > self._highest():
            self.conn.execute("UPDATE meta SET value=? WHERE key='highest_day'", (str(day),))

    def _wipe(self) -> None:
        for table in ALL_TABLES:
            self.conn.execute(f"DELETE FROM {table}")
        self.conn.execute("INSERT INTO meta(key, value) VALUES('highest_day','0')")
        self.conn.execute("INSERT INTO meta(key, value) VALUES('asof_floor','0')")
        self.conn.execute("INSERT INTO meta(key, value) VALUES('known_floor','0')")
        self.conn.execute("INSERT INTO meta(key, value) VALUES('scan_floor','0')")
        self.conn.execute("INSERT INTO meta(key, value) VALUES('seq_counter','0')")

    def _meta_int(self, key: str) -> int:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return int(row["value"]) if row else 0

    def _set_meta(self, key: str, value: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)", (key, str(value)))

    def _known_floor(self) -> int:
        return self._meta_int("known_floor")

    def _scan_floor(self) -> int:
        return self._meta_int("scan_floor")

    def _next_seq(self) -> int:
        seq = self._meta_int("seq_counter") + 1
        self._set_meta("seq_counter", seq)
        return seq

    def _known_cutoff(self, known):
        """First acceptance seq of a request with day > known, or None (no filter)."""
        if known is None:
            return None
        row = self.conn.execute(
            "SELECT MIN(seq) AS s FROM accepted_days WHERE day>?", (known,)).fetchone()
        if row is None or row["s"] is None:
            return None
        return int(row["s"])

    def _asof_floor(self) -> int:
        row = self.conn.execute("SELECT value FROM meta WHERE key='asof_floor'").fetchone()
        return int(row["value"]) if row else 0

    def _parse_asof(self, query_text):
        """Return as_of day or None; 422 on any malformed/out-of-range value."""
        from urllib.parse import parse_qsl
        values = [v for (n, v) in parse_qsl(query_text or "", keep_blank_values=True)
                  if n == "as_of"]
        if not values:
            return None
        if len(values) != 1:
            invalid()
        text = values[0]
        if not re.fullmatch(r"[0-9]+", text or ""):
            invalid()
        day = int(text)
        if day > self._highest() or day < self._asof_floor():
            invalid()
        return day

    def _parse_known_value(self, text, as_of):
        """Validate a `known` value (checked after as_of, stage 4)."""
        if as_of is None or not re.fullmatch(r"[0-9]+", text or ""):
            invalid()
        day = int(text)
        if day < as_of or day > self._highest() or day < self._known_floor():
            invalid()
        return day

    # ---- dependency graph / history helpers ---------------------------
    def _req_map(self):
        reqmap = {}
        for row in self.conn.execute(
                "SELECT ecosystem, package, version_key, requires FROM releases"):
            try:
                reqs = json.loads(row["requires"] or "[]")
            except Exception:
                reqs = []
            reqmap[(row["ecosystem"], row["package"], row["version_key"])] = reqs
        return reqmap

    @staticmethod
    def _via(packages: dict, reqmap) -> dict:
        """packages: pkg_key -> version_text. Returns pkg_key -> via names."""
        nodes = list(packages)
        node_set = set(nodes)
        adj = {}
        for key in nodes:
            eco, _pkg = split_pkg_key(key)
            reqs = []
            entry = reqmap.get((eco, _pkg, version_key_text(eco, packages[key])))
            for req in (entry or []):
                target = pkg_key(eco, req["package"])
                if target in node_set:
                    reqs.append(target)
            adj[key] = reqs
        required_by_other = set()
        for key in nodes:
            for target in adj[key]:
                if target != key:
                    required_by_other.add(target)
        via = {key: set() for key in nodes}
        for top in nodes:
            if top in required_by_other:
                continue
            seen = set()
            stack = [top]
            while stack:
                cur = stack.pop()
                if cur in seen:
                    continue
                seen.add(cur)
                stack.extend(adj.get(cur, []))
            top_name = split_pkg_key(top)[1]
            for reached in seen:
                via[reached].add(top_name)
        return {key: sorted(names) for key, names in via.items()}

    def _packages_at(self, deployment_id, as_of, cutoff=None):
        if as_of is None and cutoff is None:
            row = self.conn.execute(
                "SELECT packages FROM deployments WHERE deployment_id=?",
                (deployment_id,)).fetchone()
            return json.loads(row["packages"]) if row else {}
        if as_of is None:
            as_of = self._highest()
        if cutoff is None:
            row = self.conn.execute(
                "SELECT packages, day FROM scans WHERE deployment_id=? AND day<=? "
                "ORDER BY day DESC, seq DESC, id DESC LIMIT 1",
                (deployment_id, as_of)).fetchone()
        else:
            row = self.conn.execute(
                "SELECT packages, day FROM scans WHERE deployment_id=? AND day<=? AND seq<? "
                "ORDER BY day DESC, seq DESC, id DESC LIMIT 1",
                (deployment_id, as_of, cutoff)).fetchone()
        if row is None:
            return {}
        result = {}
        for item in json.loads(row["packages"]):
            result[pkg_key(item.get("ecosystem", "plain"), item["package"])] = item["version"]
        return result

    def _scan_day_at(self, deployment_id, as_of):
        row = self.conn.execute(
            "SELECT MAX(day) AS d FROM scans WHERE deployment_id=? AND day<=?",
            (deployment_id, as_of)).fetchone()
        return row["d"] if row else None

    def _crit_windows_at(self, deployment_id, as_of, cutoff=None):
        if as_of is None and cutoff is None:
            row = self.conn.execute(
                "SELECT criticality, windows FROM deployments WHERE deployment_id=?",
                (deployment_id,)).fetchone()
            return row["criticality"], json.loads(row["windows"])
        if as_of is None:
            as_of = self._highest()
        if cutoff is None:
            row = self.conn.execute(
                "SELECT criticality, windows FROM changes WHERE deployment_id=? AND day<=? "
                "ORDER BY day DESC, seq DESC, id DESC LIMIT 1",
                (deployment_id, as_of)).fetchone()
        else:
            row = self.conn.execute(
                "SELECT criticality, windows FROM changes "
                "WHERE deployment_id=? AND day<=? AND seq<? "
                "ORDER BY day DESC, seq DESC, id DESC LIMIT 1",
                (deployment_id, as_of, cutoff)).fetchone()
        if row is not None:
            return row["criticality"], json.loads(row["windows"])
        init = self.conn.execute(
            "SELECT criticality, windows FROM deployment_initials WHERE deployment_id=?",
            (deployment_id,)).fetchone()
        if init is not None:
            return init["criticality"], json.loads(init["windows"])
        row2 = self.conn.execute(
            "SELECT criticality, windows FROM deployments WHERE deployment_id=?",
            (deployment_id,)).fetchone()
        return row2["criticality"], json.loads(row2["windows"])

    # ---- stage-4 moment history -----------------------------------------
    def _scan_rows(self, deployment_id, cutoff=None):
        if cutoff is None:
            rows = self.conn.execute(
                "SELECT day, seq, packages FROM scans WHERE deployment_id=? "
                "ORDER BY day ASC, seq ASC, id ASC", (deployment_id,)).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT day, seq, packages FROM scans WHERE deployment_id=? AND seq<? "
                "ORDER BY day ASC, seq ASC, id ASC", (deployment_id, cutoff)).fetchall()
        out = []
        for row in rows:
            packages = {}
            for item in json.loads(row["packages"]):
                packages[pkg_key(item.get("ecosystem", "plain"), item["package"])] = item["version"]
            out.append((row["day"], row["seq"], packages))
        return out

    def _adv_events(self, adv_row, cutoff=None):
        """Events for one advisory: list of (day, seq, kind, ranges, severity).

        kind is 'publish' / 'amend' / 'withdraw'. Ranges/severity carry the
        values in force after the event (for withdrawal, the last values).
        """
        events = []
        init_ranges = json.loads(adv_row["init_ranges"]) if adv_row["init_ranges"] else json.loads(adv_row["ranges"])
        init_severity = adv_row["init_severity"] if adv_row["init_severity"] is not None else adv_row["severity"]
        cur_ranges, cur_severity = init_ranges, init_severity
        if cutoff is None or adv_row["pub_seq"] < cutoff:
            events.append((adv_row["published_day"], adv_row["pub_seq"], "publish",
                           cur_ranges, cur_severity))
        if cutoff is None:
            amendments = self.conn.execute(
                "SELECT day, seq, ranges, severity FROM amendments WHERE advisory_id=? "
                "ORDER BY day ASC, seq ASC, id ASC", (adv_row["advisory_id"],)).fetchall()
        else:
            amendments = self.conn.execute(
                "SELECT day, seq, ranges, severity FROM amendments "
                "WHERE advisory_id=? AND seq<? ORDER BY day ASC, seq ASC, id ASC",
                (adv_row["advisory_id"], cutoff)).fetchall()
        for row in amendments:
            if row["ranges"] is not None:
                cur_ranges = json.loads(row["ranges"])
            if row["severity"] is not None:
                cur_severity = row["severity"]
            events.append((row["day"], row["seq"], "amend", cur_ranges, cur_severity))
        if adv_row["withdrawn_day"] is not None and (
                cutoff is None or adv_row["withdrawn_seq"] < cutoff):
            events.append((adv_row["withdrawn_day"], adv_row["withdrawn_seq"],
                           "withdraw", cur_ranges, cur_severity))
        events.sort(key=lambda e: (e[0], e[1]))
        return events

    def _intervals(self, deployment_id, adv_row, cutoff=None):
        """Exposure intervals [(opened_day, closed_day|None)] for one pair."""
        eco = adv_row["ecosystem"]
        key = pkg_key(eco, adv_row["package"])
        moments = []
        for day, seq, packages in self._scan_rows(deployment_id, cutoff):
            moments.append((day, seq, 0, "scan", packages, None, None))
        for day, seq, kind, ranges, severity in self._adv_events(adv_row, cutoff):
            moments.append((day, seq, 1, kind, ranges, ranges, severity))
        moments.sort(key=lambda m: (m[0], m[1], m[2]))
        running = {}
        active = False
        ranges = None
        opened = None
        intervals = []
        exposed = False
        for day, _seq, _ord, kind, payload, _r, _s in moments:
            if kind == "scan":
                running = payload
            elif kind == "publish" or kind == "amend":
                active = True
                ranges = payload
            elif kind == "withdraw":
                active = False
            version = running.get(key)
            now_exposed = bool(active and version is not None and ranges is not None
                               and inside(eco, version, ranges))
            if now_exposed and not exposed:
                opened = day
            elif exposed and not now_exposed:
                intervals.append((opened, day))
                opened = None
            exposed = now_exposed
        if exposed:
            intervals.append((opened, None))
        return intervals

    def _severity_ranges_at(self, adv_row, day, cutoff=None):
        """(ranges, severity) in force at end of `day` in the (filtered) history."""
        ranges = json.loads(adv_row["init_ranges"]) if adv_row["init_ranges"] else json.loads(adv_row["ranges"])
        severity = adv_row["init_severity"] if adv_row["init_severity"] is not None else adv_row["severity"]
        for ev_day, _seq, kind, ev_ranges, ev_severity in self._adv_events(adv_row, cutoff):
            if ev_day > day:
                break
            if kind in ("publish", "amend"):
                ranges, severity = ev_ranges, ev_severity
        return ranges, severity

    def _exploited_filtered(self, adv_row, cutoff=None):
        if adv_row["exploited_day"] is None:
            return None
        if cutoff is not None and not (adv_row["exploited_seq"] < cutoff):
            return None
        return adv_row["exploited_day"]

    def _accepted_until(self, deployment_id, advisory_id, day, cutoff=None):
        if cutoff is None:
            row = self.conn.execute(
                "SELECT MAX(until_day) AS u FROM acceptances "
                "WHERE deployment_id=? AND advisory_id=? AND from_day<=? AND until_day>=?",
                (deployment_id, advisory_id, day, day)).fetchone()
        else:
            row = self.conn.execute(
                "SELECT MAX(until_day) AS u FROM acceptances "
                "WHERE deployment_id=? AND advisory_id=? AND from_day<=? AND until_day>=? AND seq<?",
                (deployment_id, advisory_id, day, day, cutoff)).fetchone()
        return row["u"] if row else None

    @staticmethod
    def _walk_intervals(scans, adv_events, eco, key):
        moments = []
        for day, seq, packages in scans:
            moments.append((day, seq, 0, "scan", packages))
        for day, seq, kind, ranges, _severity in adv_events:
            moments.append((day, seq, 1, kind, ranges))
        moments.sort(key=lambda m: (m[0], m[1], m[2]))
        running = {}
        active = False
        ranges = None
        opened = None
        intervals = []
        exposed = False
        for day, _seq, _ord, kind, payload in moments:
            if kind == "scan":
                running = payload
            elif kind in ("publish", "amend"):
                active = True
                ranges = payload
            elif kind == "withdraw":
                active = False
            version = running.get(key)
            now_exposed = bool(active and version is not None and ranges is not None
                               and inside(eco, version, ranges))
            if now_exposed and not exposed:
                opened = day
            elif exposed and not now_exposed:
                intervals.append((opened, day))
                opened = None
            exposed = now_exposed
        if exposed:
            intervals.append((opened, None))
        return intervals

    def _preload(self, cutoff=None):
        """(advisories, by_package, scans_by_dep, events_by_adv, acceptances)."""
        advisories = self.conn.execute("SELECT * FROM advisories").fetchall()
        by_package = {}
        for adv in advisories:
            by_package.setdefault(pkg_key(adv["ecosystem"], adv["package"]), []).append(adv)
        if cutoff is None:
            scan_rows = self.conn.execute(
                "SELECT deployment_id, day, seq, packages FROM scans "
                "ORDER BY deployment_id, day ASC, seq ASC, id ASC").fetchall()
            amendment_rows = self.conn.execute(
                "SELECT advisory_id, day, seq, ranges, severity FROM amendments "
                "ORDER BY advisory_id, day ASC, seq ASC, id ASC").fetchall()
            acceptance_rows = self.conn.execute("SELECT * FROM acceptances").fetchall()
        else:
            scan_rows = self.conn.execute(
                "SELECT deployment_id, day, seq, packages FROM scans WHERE seq<? "
                "ORDER BY deployment_id, day ASC, seq ASC, id ASC", (cutoff,)).fetchall()
            amendment_rows = self.conn.execute(
                "SELECT advisory_id, day, seq, ranges, severity FROM amendments "
                "WHERE seq<? ORDER BY advisory_id, day ASC, seq ASC, id ASC",
                (cutoff,)).fetchall()
            acceptance_rows = self.conn.execute(
                "SELECT * FROM acceptances WHERE seq<?", (cutoff,)).fetchall()
        scans_by_dep = {}
        for row in scan_rows:
            packages = {}
            for item in json.loads(row["packages"]):
                packages[pkg_key(item.get("ecosystem", "plain"), item["package"])] = item["version"]
            scans_by_dep.setdefault(row["deployment_id"], []).append(
                (row["day"], row["seq"], packages))
        amendments_by_adv = {}
        for row in amendment_rows:
            amendments_by_adv.setdefault(row["advisory_id"], []).append(row)
        events_by_adv = {}
        for adv in advisories:
            events = []
            init_ranges = json.loads(adv["init_ranges"]) if adv["init_ranges"] else json.loads(adv["ranges"])
            init_severity = adv["init_severity"] if adv["init_severity"] is not None else adv["severity"]
            cur_ranges, cur_severity = init_ranges, init_severity
            if cutoff is None or adv["pub_seq"] < cutoff:
                events.append((adv["published_day"], adv["pub_seq"], "publish",
                               cur_ranges, cur_severity))
            for row in amendments_by_adv.get(adv["advisory_id"], []):
                if row["ranges"] is not None:
                    cur_ranges = json.loads(row["ranges"])
                if row["severity"] is not None:
                    cur_severity = row["severity"]
                events.append((row["day"], row["seq"], "amend", cur_ranges, cur_severity))
            if adv["withdrawn_day"] is not None and (
                    cutoff is None or adv["withdrawn_seq"] < cutoff):
                events.append((adv["withdrawn_day"], adv["withdrawn_seq"],
                               "withdraw", cur_ranges, cur_severity))
            events.sort(key=lambda e: (e[0], e[1]))
            events_by_adv[adv["advisory_id"]] = events
        acceptances = {}
        for row in acceptance_rows:
            acceptances.setdefault(
                (row["deployment_id"], row["advisory_id"]), []).append(
                    (row["from_day"], row["until_day"]))
        return advisories, by_package, scans_by_dep, events_by_adv, acceptances

    @staticmethod
    def _packages_from_scans(scans, day_read):
        result = {}
        for day, _seq, packages in scans:
            if day > day_read:
                break
            result = packages
        return result

    def _exposure_entries(self, day_read, cutoff=None):
        """Open-at-`day_read` exposure entries (internal dicts), in pair order."""
        entries = []
        _advs, by_package, scans_by_dep, events_by_adv, acceptances = self._preload(cutoff)
        adv_by_id = {a["advisory_id"]: a for a in _advs}
        for dep in self.conn.execute(
                "SELECT deployment_id, team_id FROM deployments ORDER BY deployment_id"):
            dep_id = dep["deployment_id"]
            scans = scans_by_dep.get(dep_id, [])
            packages = self._packages_from_scans(scans, day_read)
            ever = set()
            for _d, _s, scan_packages in scans:
                ever.update(scan_packages)
            ever.update(packages)
            for key in sorted(ever):
                if key not in packages:
                    continue
                for adv in by_package.get(key, []):
                    covering = None
                    for opened, closed in self._walk_intervals(
                            scans, events_by_adv[adv["advisory_id"]], adv["ecosystem"], key):
                        if opened <= day_read and (closed is None or closed > day_read):
                            covering = (opened, closed)
                            break
                    if covering is None:
                        continue
                    ranges = severity = None
                    for ev_day, _seq, kind, ev_ranges, ev_severity in events_by_adv[adv["advisory_id"]]:
                        if ev_day > day_read:
                            break
                        if kind in ("publish", "amend"):
                            ranges, severity = ev_ranges, ev_severity
                    if severity is None:
                        continue
                    opened = covering[0]
                    exploited_day = self._exploited_filtered(adv, cutoff)
                    accepted_until = None
                    for from_day, until_day in acceptances.get((dep_id, adv["advisory_id"]), []):
                        if from_day <= day_read <= until_day and (
                                accepted_until is None or until_day > accepted_until):
                            accepted_until = until_day
                    entries.append({
                        "deployment_id": dep_id,
                        "team_id": dep["team_id"],
                        "advisory_id": adv["advisory_id"],
                        "ecosystem": adv["ecosystem"],
                        "package": adv["package"],
                        "pkgkey": key,
                        "version": packages[key],
                        "packages": packages,
                        "opened_day": opened,
                        "fix_by": fix_by(opened, severity),
                        "severity": severity,
                        "ranges": ranges,
                        "exploited_day": exploited_day,
                        "exploited": exploited_day is not None and exploited_day <= day_read,
                        "accepted_until": accepted_until,
                    })
        entries.sort(key=lambda e: (e["deployment_id"], e["advisory_id"]))
        return entries

    def _rebuild_exposures_table(self) -> None:
        self.conn.execute("DELETE FROM exposures")
        highest = self._highest()
        _advs, by_package, scans_by_dep, events_by_adv, _acc = self._preload(None)
        for dep_id, scans in scans_by_dep.items():
            ever = set()
            for _d, _s, scan_packages in scans:
                ever.update(scan_packages)
            for key in sorted(ever):
                for adv in by_package.get(key, []):
                    events = events_by_adv[adv["advisory_id"]]
                    severity = self._severity_ranges_at(adv, highest)
                    for opened, closed in self._walk_intervals(
                            scans, events, adv["ecosystem"], key):
                        self.conn.execute(
                            "INSERT INTO exposures(deployment_id, advisory_id, ecosystem, "
                            "opened_day, fix_by, closed_day) VALUES(?,?,?,?,?,?)",
                            (dep_id, adv["advisory_id"], adv["ecosystem"], opened,
                             fix_by(opened, severity[1]), closed))

    def _store_idem(self, identity, key, path, body_text, response) -> None:
        status, payload = response
        self.conn.execute(
            "INSERT INTO idempotency(identity, key, path, body, status, response) "
            "VALUES(?,?,?,?,?,?)",
            (identity, key, path, body_text, status, canonical(payload)),
        )

    # ---- auth ----------------------------------------------------------
    def _identity(self, headers):
        header = headers.get("Authorization")
        if not header or not header.startswith("Bearer "):
            fail(401, "unauthenticated")
        token = header[len("Bearer "):]
        if not token:
            fail(401, "unauthenticated")
        row = self.conn.execute(
            "SELECT identity FROM tokens WHERE token=? AND current=1", (token,)
        ).fetchone()
        if row is None:
            fail(401, "unauthenticated")
        return row["identity"]

    @staticmethod
    def _is_team(identity) -> bool:
        return identity.startswith("team:")

    @staticmethod
    def _team_id(identity) -> str:
        return identity[len("team:"):]

    @staticmethod
    def _require_role(identity, roles) -> None:
        if identity == "feed" and "feed" in roles:
            return
        if identity == "scanner" and "scanner" in roles:
            return
        if identity == "ops" and "ops" in roles:
            return
        if identity.startswith("team:") and "team" in roles:
            return
        fail(403, "forbidden")

    # ---- JSON views ----------------------------------------------------
    def _advisory_json(self, row) -> dict:
        return {
            "advisory_id": row["advisory_id"],
            "ecosystem": row["ecosystem"],
            "package": row["package"],
            "ranges": json.loads(row["ranges"]),
            "severity": row["severity"],
            "likelihood": row["likelihood"],
            "published_day": row["published_day"],
            "exploited_day": row["exploited_day"],
            "amended_day": row["amended_day"],
            "withdrawn_day": row["withdrawn_day"],
        }

    @staticmethod
    def _packages_json(packages: dict) -> list:
        entries = []
        for key in sorted(packages, key=lambda k: split_pkg_key(k)):
            eco, package = split_pkg_key(key)
            entries.append({"ecosystem": eco, "package": package, "version": packages[key]})
        return entries

    def _deployment_json(self, deployment_id) -> dict:
        row = self.conn.execute(
            "SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)
        ).fetchone()
        packages = json.loads(row["packages"])
        return {
            "deployment_id": row["deployment_id"],
            "team_id": row["team_id"],
            "criticality": row["criticality"],
            "windows": json.loads(row["windows"]),
            "packages": self._packages_json(packages),
            "last_scan_day": row["last_scan_day"],
        }

    # ---- POST state handlers ------------------------------------------
    def _do_tokens(self, identity, body, path_ids):
        day = body["day"]
        if "team_id" in body:
            team_id = body["team_id"]
            if self.conn.execute(
                "SELECT 1 FROM teams WHERE team_id=?", (team_id,)
            ).fetchone() is None:
                fail(404, "not_found")
            target = f"team:{team_id}"
            answer = {"token": {"team_id": team_id, "day": day}}
        else:
            role = body["role"]
            target = role
            answer = {"token": {"role": role, "day": day}}
        token = body["token"]
        if self.conn.execute("SELECT 1 FROM tokens WHERE token=?", (token,)).fetchone():
            fail(409, "token_taken")
        self.conn.execute("UPDATE tokens SET current=0 WHERE identity=? AND current=1", (target,))
        self.conn.execute(
            "INSERT INTO tokens(token, identity, current) VALUES(?,?,1)", (token, target)
        )
        self.conn.execute(
            "INSERT INTO issued_tokens(identity, token, day) VALUES(?,?,?)",
            (target, token, day),
        )
        self._set_highest(day)
        return (200, answer)

    def _do_releases(self, identity, body, path_ids):
        eco = ecosystem_of(body)
        package, version, day = body["package"], body["version"], body["day"]
        key_text = version_key_text(eco, version)
        if self.conn.execute(
            "SELECT 1 FROM releases WHERE ecosystem=? AND package=? AND version_key=?",
            (eco, package, key_text),
        ).fetchone():
            fail(409, "already_released")
        requires = body.get("requires", [])
        self.conn.execute(
            "INSERT INTO releases(ecosystem, package, version, version_key, day, yanked, requires) "
            "VALUES(?,?,?,?,?,0,?)",
            (eco, package, version, key_text, day, json.dumps(requires)),
        )
        self._set_highest(day)
        return (201, {"release": {"ecosystem": eco, "package": package,
                                   "version": version, "day": day,
                                   "requires": requires}})

    def _do_yanks(self, identity, body, path_ids):
        eco = ecosystem_of(body)
        package, version, day = body["package"], body["version"], body["day"]
        key_text = version_key_text(eco, version)
        row = self.conn.execute(
            "SELECT * FROM releases WHERE ecosystem=? AND package=? AND version_key=?",
            (eco, package, key_text),
        ).fetchone()
        if row is None:
            fail(409, "unknown_release")
        if row["yanked"]:
            fail(409, "already_yanked")
        self.conn.execute(
            "UPDATE releases SET yanked=1 WHERE ecosystem=? AND package=? AND version_key=?",
            (eco, package, key_text),
        )
        self._set_highest(day)
        return (200, {"yank": {"ecosystem": eco, "package": package,
                                "version": row["version"], "day": day}})

    def _do_freezes(self, identity, body, path_ids):
        deployment_id = body["deployment_id"]
        day = body["day"]
        row = self.conn.execute(
            "SELECT team_id FROM deployments WHERE deployment_id=?", (deployment_id,)
        ).fetchone()
        if row is None:
            fail(404, "not_found")
        if self._is_team(identity) and row["team_id"] != self._team_id(identity):
            fail(404, "not_found")
        self.conn.execute(
            "INSERT INTO freezes(deployment_id, from_day, until_day, day) VALUES(?,?,?,?)",
            (deployment_id, body["from"], body["until"], day),
        )
        self._set_highest(day)
        return (201, {"freeze": {"deployment_id": deployment_id, "from": body["from"],
                                  "until": body["until"], "day": day}})

    def _do_advisories(self, identity, body, path_ids):
        advisory_id, day = body["advisory_id"], body["day"]
        if self.conn.execute(
            "SELECT 1 FROM advisories WHERE advisory_id=?", (advisory_id,)
        ).fetchone():
            fail(409, "already_exists")
        self.conn.execute(
            "INSERT INTO advisories(advisory_id, ecosystem, package, ranges, severity, likelihood, "
            "published_day, exploited_day, amended_day, withdrawn_day, withdrawn_seq, pub_seq, "
            "exploited_seq, init_ranges, init_severity) VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL,0,?,0,?,?)",
            (
                advisory_id,
                ecosystem_of(body),
                body["package"],
                json.dumps(body["ranges"]),
                body["severity"],
                body["likelihood"],
                day,
                self._cur_seq,
                json.dumps(body["ranges"]),
                body["severity"],
            ),
        )
        row = self.conn.execute(
            "SELECT * FROM advisories WHERE advisory_id=?", (advisory_id,)
        ).fetchone()
        self._set_highest(day)
        return (201, {"advisory": self._advisory_json(row)})

    def _do_amendments(self, identity, body, path_ids):
        advisory_id, day = path_ids["advisory_id"], body["day"]
        row = self.conn.execute(
            "SELECT * FROM advisories WHERE advisory_id=?", (advisory_id,)
        ).fetchone()
        if row["withdrawn_day"] is not None:
            fail(409, "withdrawn")
        ranges = body.get("ranges")
        severity = body.get("severity")
        self.conn.execute(
            "INSERT INTO amendments(advisory_id, day, seq, ranges, severity) VALUES(?,?,?,?,?)",
            (advisory_id, day, self._cur_seq,
             json.dumps(ranges) if ranges is not None else None, severity),
        )
        if ranges is not None:
            self.conn.execute(
                "UPDATE advisories SET ranges=? WHERE advisory_id=?",
                (json.dumps(ranges), advisory_id))
        if severity is not None:
            self.conn.execute(
                "UPDATE advisories SET severity=? WHERE advisory_id=?",
                (severity, advisory_id))
        self.conn.execute(
            "UPDATE advisories SET amended_day=? WHERE advisory_id=?", (day, advisory_id))
        row = self.conn.execute(
            "SELECT * FROM advisories WHERE advisory_id=?", (advisory_id,)
        ).fetchone()
        self._set_highest(day)
        return (200, {"advisory": self._advisory_json(row)})

    def _do_withdrawal(self, identity, body, path_ids):
        advisory_id, day = path_ids["advisory_id"], body["day"]
        row = self.conn.execute(
            "SELECT * FROM advisories WHERE advisory_id=?", (advisory_id,)
        ).fetchone()
        if row["withdrawn_day"] is not None:
            fail(409, "withdrawn")
        self.conn.execute(
            "UPDATE advisories SET withdrawn_day=?, withdrawn_seq=? WHERE advisory_id=?",
            (day, self._cur_seq, advisory_id))
        row = self.conn.execute(
            "SELECT * FROM advisories WHERE advisory_id=?", (advisory_id,)
        ).fetchone()
        self._set_highest(day)
        return (200, {"advisory": self._advisory_json(row)})

    def _do_exploited(self, identity, body, path_ids):
        advisory_id, day = path_ids["advisory_id"], body["day"]
        row = self.conn.execute(
            "SELECT * FROM advisories WHERE advisory_id=?", (advisory_id,)
        ).fetchone()
        if row["withdrawn_day"] is not None:
            fail(409, "withdrawn")
        if row["exploited_day"] is not None:
            fail(409, "already_exploited")
        since = body.get("since")
        if since is not None and since < row["published_day"]:
            fail(409, "before_publication")
        effective = since if since is not None else day
        self.conn.execute(
            "UPDATE advisories SET exploited_day=?, exploited_seq=? WHERE advisory_id=?",
            (effective, self._cur_seq, advisory_id)
        )
        row = self.conn.execute(
            "SELECT * FROM advisories WHERE advisory_id=?", (advisory_id,)
        ).fetchone()
        self._set_highest(day)
        return (200, {"advisory": self._advisory_json(row)})

    def _do_acceptances(self, identity, body, path_ids):
        deployment_id = body["deployment_id"]
        advisory_id = body["advisory_id"]
        day, until = body["day"], body["until"]
        row = self.conn.execute(
            "SELECT team_id FROM deployments WHERE deployment_id=?", (deployment_id,)
        ).fetchone()
        if row is None:
            fail(404, "not_found")
        if self._is_team(identity) and row["team_id"] != self._team_id(identity):
            fail(404, "not_found")
        highest = self._highest()
        adv_row = self.conn.execute(
            "SELECT * FROM advisories WHERE advisory_id=?", (advisory_id,)).fetchone()
        open_now = False
        if adv_row is not None:
            intervals = self._intervals(deployment_id, adv_row)
            open_now = any(o <= highest and (c is None or c > highest)
                           for o, c in intervals)
        if not open_now:
            fail(409, "not_exposed")
        self.conn.execute(
            "INSERT INTO acceptances(deployment_id, advisory_id, from_day, until_day, day, seq) "
            "VALUES(?,?,?,?,?,?)",
            (deployment_id, advisory_id, day, until, day, self._cur_seq))
        self._set_highest(day)
        return (201, {"acceptance": {"deployment_id": deployment_id,
                                      "advisory_id": advisory_id,
                                      "from": day, "until": until}})

    def _do_scans(self, identity, body, path_ids):
        deployment_id, day = path_ids["deployment_id"], body["day"]
        new_packages = {}
        scan_entries = []
        for item in body["packages"]:
            eco = ecosystem_of(item)
            key_text = version_key_text(eco, item["version"])
            if self.conn.execute(
                "SELECT 1 FROM releases WHERE ecosystem=? AND package=? AND version_key=?",
                (eco, item["package"], key_text),
            ).fetchone() is None:
                fail(409, "unknown_release")
            new_packages[pkg_key(eco, item["package"])] = item["version"]
            scan_entries.append({"ecosystem": eco, "package": item["package"],
                                 "version": item["version"]})
        self.conn.execute(
            "INSERT INTO scans(deployment_id, day, packages, seq) VALUES(?,?,?,?)",
            (deployment_id, day, canonical(scan_entries), self._cur_seq),
        )
        dep_row = self.conn.execute(
            "SELECT last_scan_day FROM deployments WHERE deployment_id=?",
            (deployment_id,)).fetchone()
        prev_last = dep_row["last_scan_day"]
        if prev_last is None or day >= prev_last:
            # Latest scan in (day, seq) order: becomes what runs now.
            self.conn.execute(
                "UPDATE deployments SET packages=?, last_scan_day=? WHERE deployment_id=?",
                (json.dumps(new_packages, sort_keys=True), day, deployment_id),
            )
        self._set_highest(day)
        return (200, {"deployment": self._deployment_json(deployment_id)})

    def _do_changes(self, identity, body, path_ids):
        deployment_id, day = path_ids["deployment_id"], body["day"]
        row = self.conn.execute(
            "SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)
        ).fetchone()
        criticality = body["criticality"] if "criticality" in body else row["criticality"]
        windows = body["windows"] if "windows" in body else json.loads(row["windows"])
        self.conn.execute(
            "UPDATE deployments SET criticality=?, windows=? WHERE deployment_id=?",
            (criticality, json.dumps(windows), deployment_id),
        )
        self.conn.execute(
            "INSERT INTO changes(deployment_id, day, criticality, windows, seq) VALUES(?,?,?,?,?)",
            (deployment_id, day, criticality, json.dumps(windows), self._cur_seq),
        )
        self._set_highest(day)
        return (200, {"deployment": self._deployment_json(deployment_id)})

    def _compute_plan(self, day: int, slots: int) -> list:
        import time
        from functools import cmp_to_key

        deadline = time.monotonic() + 0.75

        # --- release index -------------------------------------------------
        releases_by_pkg: dict = {}
        release_by_key: dict = {}
        for row in self.conn.execute(
                "SELECT ecosystem, package, version, version_key, yanked, requires FROM releases"):
            eco = row["ecosystem"]
            try:
                reqs = json.loads(row["requires"] or "[]")
            except Exception:
                reqs = []
            entry = {
                "eco": eco, "package": row["package"], "version": row["version"],
                "parsed": parse_version(eco, row["version"]),
                "key_text": row["version_key"], "yanked": bool(row["yanked"]),
                "requires": reqs,
            }
            releases_by_pkg.setdefault((eco, row["package"]), []).append(entry)
            release_by_key[(eco, row["package"], row["version_key"])] = entry
        for items in releases_by_pkg.values():
            items.sort(key=cmp_to_key(
                lambda a, b: cmp_parsed(a["eco"], a["parsed"], b["parsed"])))

        def requires_of(pkgkey, version_text):
            eco, pkg = split_pkg_key(pkgkey)
            entry = release_by_key.get((eco, pkg, version_key_text(eco, version_text)))
            return entry["requires"] if entry else []

        def newer_entries(pkgkey):
            eco, pkg = split_pkg_key(pkgkey)
            return releases_by_pkg.get((eco, pkg), [])

        frozen = {
            row["deployment_id"]
            for row in self.conn.execute(
                "SELECT deployment_id FROM freezes WHERE from_day<=? AND until_day>=?",
                (day, day))
        }

        deployments = {}
        for row in self.conn.execute(
                "SELECT deployment_id, criticality, windows, packages FROM deployments"):
            deployments[row["deployment_id"]] = {
                "criticality": row["criticality"],
                "windows": json.loads(row["windows"]),
                "packages": json.loads(row["packages"]),
            }

        # --- ranked exposure list (stage-1/2 policy) -----------------------
        wanted = []
        for entry in self._exposure_entries(day):
            dep_id = entry["deployment_id"]
            if dep_id in frozen:
                continue
            if entry["accepted_until"] is not None:
                continue
            dep = deployments.get(dep_id)
            if dep is None or day % 7 not in dep["windows"]:
                continue
            eco = entry["ecosystem"]
            packages = entry["packages"]
            pkgkey = entry["pkgkey"]
            current = packages.get(pkgkey)
            if current is None:
                continue
            current_parsed = parse_version(eco, current)
            ranges = entry["ranges"]
            closers = [
                e for e in releases_by_pkg.get((eco, entry["package"]), [])
                if not e["yanked"]
                and cmp_parsed(eco, e["parsed"], current_parsed) > 0
                and not inside(eco, e["version"], ranges)
            ]
            if not closers:
                continue
            factor = 1
            if entry["exploited"]:
                factor *= 10
            if day > entry["fix_by"]:
                factor *= 5
            weight = dep["criticality"] * entry["severity"] * factor
            wanted.append({
                "neg_weight": -weight, "deployment_id": dep_id,
                "advisory_id": entry["advisory_id"], "eco": eco,
                "package": entry["package"], "pkgkey": pkgkey,
                "ranges": ranges, "closers": closers,
            })
        wanted.sort(key=lambda w: (w["neg_weight"], w["deployment_id"], w["advisory_id"]))

        # --- plan state -----------------------------------------------------
        upgrades = []            # output dicts in insertion order
        upgraded_by_dep: dict = {}   # dep -> {pkgkey: entry}
        slot_groups = set()
        slots_used = 0

        def dep_violations(dep_id, extra=None):
            """Rule-3 (stage 3) violations for a deployment given plan upgrades.

            extra: optional {pkgkey: entry} additionally applied (tentative).
            Returns list of (kind, a_key, b_key, req): 'out' = upgraded a
            requires b (unsatisfied); 'in' = a requires upgraded b (unsatisfied).
            """
            dep = deployments[dep_id]
            current = dep["packages"]
            final = dict(current)
            upgraded = set()
            for src in (upgraded_by_dep.get(dep_id, {}), extra or {}):
                for k, e in src.items():
                    final[k] = e["version"]
                    upgraded.add(k)
            violations = []
            seen = set()
            for a_key in upgraded:
                eco_a, _ = split_pkg_key(a_key)
                for req in requires_of(a_key, final[a_key]):
                    b_key = pkg_key(eco_a, req["package"])
                    sig = ("out", a_key, b_key, canonical(req["range"]))
                    if sig in seen:
                        continue
                    seen.add(sig)
                    if b_key not in final or not inside_single(eco_a, final[b_key], req["range"]):
                        violations.append(("out", a_key, b_key, req))
            for a_key in current:
                eco_a, _ = split_pkg_key(a_key)
                for req in requires_of(a_key, final[a_key]):
                    b_key = pkg_key(eco_a, req["package"])
                    if b_key not in upgraded:
                        continue
                    sig = ("in", a_key, b_key, canonical(req["range"]))
                    if sig in seen:
                        continue
                    seen.add(sig)
                    if b_key not in final or not inside_single(eco_a, final[b_key], req["range"]):
                        violations.append(("in", a_key, b_key, req))
            return violations

        def apply_set(dep_id, mapping):
            """mapping pkgkey->entry; assumes validity+slots already checked."""
            nonlocal slots_used
            for pkgkey in sorted(mapping):
                eco, package = split_pkg_key(pkgkey)
                entry = mapping[pkgkey]
                cost = 1 if eco == "plain" else (
                    0 if (eco, package, entry["key_text"]) in slot_groups else 1)
                slots_used += cost
                if eco != "plain":
                    slot_groups.add((eco, package, entry["key_text"]))
                upgraded_by_dep.setdefault(dep_id, {})[pkgkey] = entry
                upgrades.append({"deployment_id": dep_id, "ecosystem": eco,
                                 "package": package, "version": entry["version"]})

        def extra_slot_cost(mapping):
            added_groups = set()
            cost = 0
            for pkgkey, entry in mapping.items():
                eco, package = split_pkg_key(pkgkey)
                if eco == "plain":
                    cost += 1
                else:
                    group = (eco, package, entry["key_text"])
                    if group not in slot_groups and group not in added_groups:
                        cost += 1
                        added_groups.add(group)
            return cost

        def domain(pkgkey, dep_id, target_pkgkey, closers):
            dep = deployments[dep_id]
            current = dep["packages"].get(pkgkey)
            if current is None:
                return []
            eco, _ = split_pkg_key(pkgkey)
            cur_parsed = parse_version(eco, current)
            if pkgkey == target_pkgkey:
                return list(closers)
            return [e for e in newer_entries(pkgkey)
                    if not e["yanked"] and cmp_parsed(eco, e["parsed"], cur_parsed) > 0]

        def find_set(w):
            """Minimal simultaneous set closing exposure w, or None."""
            dep_id = w["deployment_id"]
            dep = deployments[dep_id]
            target = w["pkgkey"]
            already = upgraded_by_dep.get(dep_id, {})
            if target in already:
                return None  # already decided (closes or not); sets can't re-decide it
            closers = w["closers"]
            remaining_slots = slots - slots_used
            if remaining_slots <= 0:
                return None
            max_k = len([k for k in dep["packages"] if k not in already])
            max_k = min(max_k, 10)
            cache_key = (dep_id, target, canonical(w["ranges"]),
                         canonical(sorted((k, e["key_text"]) for k, e in already.items())),
                         remaining_slots)
            # (cache kept per-plan in w-adjacent dict below via attribute)
            if cache_key in find_set.cache:
                return find_set.cache[cache_key]

            def final_map(assign):
                final = dict(dep["packages"])
                for src in (already, assign):
                    for k, e in src.items():
                        final[k] = e["version"]
                return final

            def violations_for(assign):
                # dep_violations uses upgraded_by_dep + extra=assign
                return dep_violations(dep_id, extra=assign)

            def options_for(violation, assign):
                kind, a_key, b_key, req = violation
                final = final_map(assign)
                opts = []  # (is_new, pkgkey, entry)

                def dom(k):
                    return domain(k, dep_id, target, closers)

                def add_opts(k, entries):
                    for e in entries:
                        if final.get(k) == e["version"]:
                            continue
                        opts.append((0 if k in assign else 1, k, e))

                if kind == "out":
                    p_key, q_key = a_key, b_key  # upgraded p requires q
                    eco_p, _ = split_pkg_key(p_key)
                    # change p (if assignable) to a version whose req on q holds / absent
                    if p_key in assign:
                        cands = []
                        for e in dom(p_key):
                            reqs_p = e["requires"]
                            rq = next((r for r in reqs_p
                                       if pkg_key(eco_p, r["package"]) == q_key), None)
                            if rq is None:
                                cands.append(e)
                            elif q_key in final and inside_single(eco_p, final[q_key], rq["range"]):
                                cands.append(e)
                        add_opts(p_key, cands)
                    # upgrade/change q into range
                    if q_key in dep["packages"] and q_key not in already:
                        cands = [e for e in dom(q_key)
                                 if inside_single(eco_p, e["version"], req["range"])]
                        add_opts(q_key, cands)
                else:  # "in": a requires upgraded b, unsatisfied
                    r_key, p_key = a_key, b_key
                    eco_r, _ = split_pkg_key(r_key)
                    # change p into r's range
                    if p_key in assign:
                        cands = [e for e in dom(p_key)
                                 if inside_single(eco_r, e["version"], req["range"])]
                        add_opts(p_key, cands)
                    # upgrade/change r to a version whose req on p holds / absent
                    if r_key not in already:
                        cands = []
                        for e in dom(r_key):
                            rp = next((rr for rr in e["requires"]
                                       if pkg_key(eco_r, rr["package"]) == p_key), None)
                            if rp is None:
                                cands.append(e)
                            elif p_key in final and inside_single(eco_r, final[p_key], rp["range"]):
                                cands.append(e)
                        add_opts(r_key, cands)
                # dedupe, prefer changing assigned (is_new=0) then package order, version order by domain index
                seen_opts = set()
                uniq = []
                for is_new, k, e in opts:
                    sig = (k, e["key_text"])
                    if sig in seen_opts:
                        continue
                    seen_opts.add(sig)
                    uniq.append((is_new, k, e))
                dom_index = {}
                uniq.sort(key=lambda t: (t[0], t[1]))
                # stable: within same pkg preserve domain (ascending) order via entries order in dom lists
                return uniq

            budget = [20000]

            def dfs(assign, k_limit, visited):
                if budget[0] <= 0 or time.monotonic() > deadline:
                    return None
                budget[0] -= 1
                sig = frozenset((k, e["key_text"]) for k, e in assign.items())
                if sig in visited:
                    return None
                visited.add(sig)
                if extra_slot_cost(assign) > remaining_slots:
                    return None
                viols = violations_for(assign)
                if not viols:
                    return dict(assign)
                for opt in options_for(viols[0], assign):
                    is_new, k, e = opt
                    if is_new and len(assign) >= k_limit:
                        continue
                    nxt = dict(assign)
                    nxt[k] = e
                    got = dfs(nxt, k_limit, visited)
                    if got is not None:
                        return got
                    if budget[0] <= 0 or time.monotonic() > deadline:
                        return None
                return None

            result = None
            # k = total additional upgrades including target
            for k_limit in range(1, max_k + 1):
                if time.monotonic() > deadline:
                    break
                for t_entry in closers:
                    if extra_slot_cost({target: t_entry}) > remaining_slots:
                        continue
                    got = dfs({target: t_entry}, k_limit, set())
                    if got is not None:
                        result = got
                        break
                if result is not None:
                    break
            find_set.cache[cache_key] = result
            return result

        find_set.cache = {}

        def already_closed(w):
            dep_id = w["deployment_id"]
            entry = upgraded_by_dep.get(dep_id, {}).get(w["pkgkey"])
            if entry is None:
                return False
            return not inside(w["eco"], entry["version"], w["ranges"])

        # --- single-add walks ----------------------------------------------
        while True:
            added_any = False
            for w in wanted:
                if time.monotonic() > deadline:
                    break
                dep_id = w["deployment_id"]
                if w["pkgkey"] in upgraded_by_dep.get(dep_id, {}):
                    continue
                for entry in w["closers"]:
                    eco, package = w["eco"], w["package"]
                    cost = 1 if eco == "plain" else (
                        0 if (eco, package, entry["key_text"]) in slot_groups else 1)
                    if slots_used + cost > slots:
                        continue
                    if dep_violations(dep_id, extra={w["pkgkey"]: entry}):
                        continue
                    apply_set(dep_id, {w["pkgkey"]: entry})
                    added_any = True
                    break
            if added_any:
                continue
            # --- simultaneous-set phase -------------------------------------
            progressed = False
            for w in wanted:
                if time.monotonic() > deadline:
                    break
                if already_closed(w):
                    continue
                if w["pkgkey"] in upgraded_by_dep.get(w["deployment_id"], {}):
                    continue
                got = find_set(w)
                if got:
                    apply_set(w["deployment_id"], got)
                    progressed = True
                    break
            if not progressed:
                break
        return upgrades


    def _do_plans(self, identity, body, path_ids):
        day, slots = body["day"], body["slots"]
        if self.conn.execute("SELECT 1 FROM plans WHERE day=?", (day,)).fetchone():
            fail(409, "already_planned")
        upgrades = self._compute_plan(day, slots)
        self.conn.execute(
            "INSERT INTO plans(day, slots, upgrades) VALUES(?,?,?)",
            (day, slots, canonical(upgrades)),
        )
        self._set_highest(day)
        return (201, {"plan": {"day": day, "slots": slots, "upgrades": upgrades}})

    # ---- POST orchestration -------------------------------------------
    def _post_transaction(self, identity, path, body, key, handler, path_ids):
        body_text = canonical(body)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT path, body, status, response FROM idempotency "
                "WHERE identity=? AND key=?",
                (identity, key),
            ).fetchone()
            if row is not None:
                self.conn.execute("ROLLBACK")
                if row["path"] == path and row["body"] == body_text:
                    return (row["status"], json.loads(row["response"]))
                return ApiError(409, "idempotency_key_reuse").response()
            self._cur_seq = self._next_seq()
            is_scan = path.rsplit("/", 1)[-1] == "scans"
            if is_scan:
                scan_floor = max(self._highest() - 14, self._scan_floor())
                stale = body["day"] < scan_floor
            else:
                stale = body["day"] < self._highest()
            if stale:
                answer = ApiError(409, "stale_time").response()
                self._store_idem(identity, key, path, body_text, answer)
                self.conn.execute("COMMIT")
                return answer
            self.conn.execute("SAVEPOINT state")
            try:
                answer = handler(identity, body, path_ids)
            except ApiError as error:
                self.conn.execute("ROLLBACK TO state")
                self.conn.execute("RELEASE state")
                answer = error.response()
            else:
                self.conn.execute("RELEASE state")
                if answer[0] in (200, 201):
                    self.conn.execute(
                        "INSERT OR IGNORE INTO accepted_days(seq, day) VALUES(?,?)",
                        (self._cur_seq, body["day"]))
            self._store_idem(identity, key, path, body_text, answer)
            self.conn.execute("COMMIT")
            return answer
        except Exception:
            try:
                self.conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def _key_header(self, headers):
        key = headers.get("Idempotency-Key")
        if key is None or not (1 <= len(key) <= 200):
            fail(422, "validation_failed")
        return key

    # ---- public dispatch ----------------------------------------------
    def handle_get(self, path: str, headers, query_text: str):
        with self.lock:
            try:
                if path == "/health":
                    return (200, {"status": "ok"})
                if path == "/_test/export":
                    return (200, self._export_state())
                if path == "/dashboard":
                    return (200, HtmlPage(DASHBOARD_HTML))
                identity = self._identity(headers)
                if path == "/exposures":
                    self._require_role(identity, {"ops", "team"})
                    return (200, self._list_exposures(identity, query_text))
                if path == "/summary":
                    self._require_role(identity, {"ops"})
                    return (200, self._summary(query_text))
                match = re.fullmatch(r"/deployments/([^/]+)", path)
                if match:
                    self._require_role(identity, {"ops", "team"})
                    return (200, self._get_deployment(identity, match.group(1), query_text))
                match = re.fullmatch(r"/advisories/([^/]+)", path)
                if match:
                    self._require_role(identity, {"ops"})
                    row = self.conn.execute(
                        "SELECT * FROM advisories WHERE advisory_id=?", (match.group(1),)
                    ).fetchone()
                    if row is None:
                        fail(404, "not_found")
                    return (200, {"advisory": self._advisory_json(row)})
                fail(404, "not_found")
            except ApiError as error:
                return error.response()

    def handle_post(self, path: str, headers, raw: bytes):
        with self.lock:
            try:
                if path == "/_test/reset":
                    return self._reset(raw)
                if path == "/_test/import":
                    return self._import(raw)
                identity = self._identity(headers)
                path_ids: dict = {}
                route = None
                adv_eco = None
                match = re.fullmatch(r"/advisories/([^/]+)/(exploited|amendments|withdrawal)", path)
                if match:
                    route = match.group(2)
                    path_ids["advisory_id"] = match.group(1)
                    self._require_role(identity, {"feed"})
                    adv_row = self.conn.execute(
                        "SELECT ecosystem FROM advisories WHERE advisory_id=?",
                        (path_ids["advisory_id"],),
                    ).fetchone()
                    if adv_row is None:
                        fail(404, "not_found")
                    adv_eco = adv_row["ecosystem"]
                else:
                    match = re.fullmatch(r"/deployments/([^/]+)/(scans|changes)", path)
                    if match:
                        route = "scans" if match.group(2) == "scans" else "changes"
                        path_ids["deployment_id"] = match.group(1)
                        self._require_role(identity, {"scanner"} if route == "scans" else {"ops"})
                        if self.conn.execute(
                            "SELECT 1 FROM deployments WHERE deployment_id=?",
                            (path_ids["deployment_id"],),
                        ).fetchone() is None:
                            fail(404, "not_found")
                    elif path == "/tokens":
                        route = "tokens"
                        self._require_role(identity, {"ops"})
                    elif path == "/yanks":
                        route = "yanks"
                        self._require_role(identity, {"feed"})
                    elif path == "/freezes":
                        route = "freezes"
                        self._require_role(identity, {"team", "ops"})
                    elif path == "/releases":
                        route = "releases"
                        self._require_role(identity, {"feed"})
                    elif path == "/advisories":
                        route = "advisories"
                        self._require_role(identity, {"feed"})
                    elif path == "/plans":
                        route = "plans"
                        self._require_role(identity, {"ops"})
                    elif path == "/acceptances":
                        route = "acceptances"
                        self._require_role(identity, {"team", "ops"})
                    else:
                        fail(404, "not_found")

                body = self._parse_body(raw)
                VALIDATORS[route](body)
                if route == "amendments" and "ranges" in body:
                    validate_ranges(adv_eco, body["ranges"])
                key = self._key_header(headers)
                handlers = {
                    "tokens": self._do_tokens,
                    "releases": self._do_releases,
                    "advisories": self._do_advisories,
                    "exploited": self._do_exploited,
                    "scans": self._do_scans,
                    "changes": self._do_changes,
                    "plans": self._do_plans,
                    "yanks": self._do_yanks,
                    "freezes": self._do_freezes,
                    "amendments": self._do_amendments,
                    "withdrawal": self._do_withdrawal,
                    "acceptances": self._do_acceptances,
                }
                return self._post_transaction(
                    identity, path, body, key, handlers[route], path_ids
                )
            except ApiError as error:
                return error.response()

    @staticmethod
    def _parse_body(raw: bytes):
        if not raw:
            invalid()
        try:
            text = raw.decode("utf-8")
            value = json.loads(text, parse_constant=lambda _x: (_ for _ in ()).throw(ValueError()))
        except (UnicodeDecodeError, ValueError, TypeError):
            invalid()
        need_object(value)
        return value

    # ---- GET handlers --------------------------------------------------
    def _get_deployment(self, identity, deployment_id, query_text=""):
        row = self.conn.execute(
            "SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)
        ).fetchone()
        if row is None:
            fail(404, "not_found")
        if self._is_team(identity) and row["team_id"] != self._team_id(identity):
            fail(404, "not_found")
        as_of = self._parse_asof(query_text)
        if as_of is None:
            return {"deployment": self._deployment_json(deployment_id)}
        criticality, windows = self._crit_windows_at(deployment_id, as_of)
        packages = self._packages_at(deployment_id, as_of)
        return {"deployment": {
            "deployment_id": deployment_id,
            "team_id": row["team_id"],
            "criticality": criticality,
            "windows": windows,
            "packages": self._packages_json(packages),
            "last_scan_day": self._scan_day_at(deployment_id, as_of),
        }}

    def _list_exposures(self, identity, query_text):
        from urllib.parse import parse_qsl
        params = {}
        for name, value in parse_qsl(query_text, keep_blank_values=True):
            if name not in ("deployment_id", "limit", "after", "ecosystem", "as_of", "known") or name in params:
                invalid()
            params[name] = value
        ecosystem_filter = None
        if "ecosystem" in params:
            if params["ecosystem"] not in ECOSYSTEM_SET:
                invalid()
            ecosystem_filter = params["ecosystem"]
        limit = 100
        if "limit" in params:
            text = params["limit"]
            if not re.fullmatch(r"[0-9]+", text or ""):
                invalid()
            limit = int(text)
            if not 1 <= limit <= 500:
                invalid()
        after = None
        if "after" in params:
            parts = params["after"].split("/")
            if len(parts) != 2 or not all(valid_id(part) for part in parts):
                invalid()
            after = (parts[0], parts[1])
        as_of = None
        if "as_of" in params:
            text = params["as_of"]
            if not re.fullmatch(r"[0-9]+", text or ""):
                invalid()
            as_of = int(text)
            if as_of > self._highest() or as_of < self._asof_floor():
                invalid()
        known = None
        if "known" in params:
            known = self._parse_known_value(params["known"], as_of)
        deployment_filter = None
        if "deployment_id" in params:
            deployment_filter = params["deployment_id"]
            dep = self.conn.execute(
                "SELECT team_id FROM deployments WHERE deployment_id=?", (deployment_filter,)
            ).fetchone()
            if dep is None:
                fail(404, "not_found")
            if self._is_team(identity) and dep["team_id"] != self._team_id(identity):
                fail(404, "not_found")

        highest = self._highest()
        day_read = as_of if as_of is not None else highest
        cutoff = self._known_cutoff(known) if known is not None else None
        reqmap = self._req_map()
        via_cache = {}

        def via_for(packages):
            cache_key = canonical(packages)
            if cache_key not in via_cache:
                via_cache[cache_key] = self._via(packages, reqmap)
            return via_cache[cache_key]

        rows = []
        for entry in self._exposure_entries(day_read, cutoff):
            if self._is_team(identity) and entry["team_id"] != self._team_id(identity):
                continue
            if deployment_filter is not None and entry["deployment_id"] != deployment_filter:
                continue
            if ecosystem_filter is not None and entry["ecosystem"] != ecosystem_filter:
                continue
            pair = (entry["deployment_id"], entry["advisory_id"])
            if after is not None and not pair > after:
                continue
            accepted_until = entry["accepted_until"]
            rows.append((pair, {
                "deployment_id": entry["deployment_id"],
                "advisory_id": entry["advisory_id"],
                "ecosystem": entry["ecosystem"],
                "package": entry["package"],
                "version": entry["version"],
                "via": via_for(entry["packages"]).get(entry["pkgkey"], []),
                "opened_day": entry["opened_day"],
                "fix_by": entry["fix_by"],
                "exploited": entry["exploited"],
                "overdue": bool(day_read > entry["fix_by"] and accepted_until is None),
                "accepted_until": accepted_until,
            }))
        rows.sort(key=lambda item: item[0])
        page = [row for _pair, row in rows[:limit]]
        has_more = len(rows) > limit
        return {"exposures": page, "has_more": has_more}

    def _summary(self, query_text=""):
        from urllib.parse import parse_qsl
        params = {}
        for name, value in parse_qsl(query_text or "", keep_blank_values=True):
            if name in ("as_of", "known"):
                if name in params:
                    invalid()
                params[name] = value
        as_of = None
        if "as_of" in params:
            text = params["as_of"]
            if not re.fullmatch(r"[0-9]+", text or ""):
                invalid()
            as_of = int(text)
            if as_of > self._highest() or as_of < self._asof_floor():
                invalid()
        known = None
        if "known" in params:
            known = self._parse_known_value(params["known"], as_of)
        highest = self._highest()
        day = as_of if as_of is not None else highest
        cutoff = self._known_cutoff(known) if known is not None else None
        open_exposures = overdue = exploited_open = risk = 0
        crit_cache = {}
        for entry in self._exposure_entries(day, cutoff):
            dep_id = entry["deployment_id"]
            if dep_id not in crit_cache:
                crit_cache[dep_id] = self._crit_windows_at(dep_id, day, cutoff)[0]
            criticality = crit_cache[dep_id]
            open_exposures += 1
            accepted = entry["accepted_until"] is not None
            is_overdue = bool(day > entry["fix_by"] and not accepted)
            is_exploited = entry["exploited"]
            if is_overdue:
                overdue += 1
            if is_exploited:
                exploited_open += 1
            if accepted:
                continue
            weight = criticality * entry["severity"]
            if is_exploited:
                weight *= 10
            if is_overdue:
                weight *= 5
            risk += weight
        return {
            "day": day,
            "open_exposures": open_exposures,
            "overdue": overdue,
            "exploited_open": exploited_open,
            "risk": risk,
        }


    # ---- reset ---------------------------------------------------------
    def _reset(self, raw: bytes):
        try:
            body = self._parse_body(raw)
            need_keys(body, {"teams", "deployments", "feed_token", "scanner_token", "ops_token"})
            teams = body["teams"]
            deployments = body["deployments"]
            if not isinstance(teams, list) or not isinstance(deployments, list):
                invalid()
            seen_ids = set()
            seen_tokens = set()
            clean_teams = []
            for team in teams:
                need_keys(team, {"team_id", "token"})
                if not valid_id(team["team_id"]) or not (
                    isinstance(team["token"], str) and team["token"] != ""
                ):
                    invalid()
                if team["team_id"] in seen_ids or team["token"] in seen_tokens:
                    invalid()
                seen_ids.add(team["team_id"])
                seen_tokens.add(team["token"])
                clean_teams.append((team["team_id"], team["token"]))
            clean_deployments = []
            seen_deployments = set()
            for dep in deployments:
                need_keys(dep, {"deployment_id", "team_id", "criticality", "windows"})
                if not valid_id(dep["deployment_id"]) or not valid_id(dep["team_id"]):
                    invalid()
                if dep["deployment_id"] in seen_deployments or dep["team_id"] not in seen_ids:
                    invalid()
                if not (is_int(dep["criticality"]) and 1 <= dep["criticality"] <= 5):
                    invalid()
                if not valid_windows(dep["windows"]):
                    invalid()
                seen_deployments.add(dep["deployment_id"])
                clean_deployments.append(dep)
            tokens = {}
            for role in ("feed_token", "scanner_token", "ops_token"):
                value = body[role]
                if not (isinstance(value, str) and value != "") or value in seen_tokens:
                    invalid()
                seen_tokens.add(value)
                tokens[role] = value
        except ApiError:
            return (422, {"error": {"code": "validation_failed",
                                    "message": "validation_failed"}})
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._wipe()
            for team_id, token in clean_teams:
                self.conn.execute("INSERT INTO teams(team_id) VALUES(?)", (team_id,))
                self.conn.execute(
                    "INSERT INTO tokens(token, identity, current) VALUES(?,?,1)",
                    (token, f"team:{team_id}"),
                )
            for dep in clean_deployments:
                self.conn.execute(
                    "INSERT INTO deployments(deployment_id, team_id, criticality, windows, "
                    "packages, last_scan_day) VALUES(?,?,?,?,?,NULL)",
                    (
                        dep["deployment_id"], dep["team_id"], dep["criticality"],
                        json.dumps(dep["windows"]), "{}",
                    ),
                )
                self.conn.execute(
                    "INSERT INTO deployment_initials(deployment_id, team_id, criticality, windows) "
                    "VALUES(?,?,?,?)",
                    (dep["deployment_id"], dep["team_id"], dep["criticality"],
                     json.dumps(dep["windows"])),
                )
            for role, identity in (("feed_token", "feed"), ("scanner_token", "scanner"),
                                   ("ops_token", "ops")):
                self.conn.execute(
                    "INSERT INTO tokens(token, identity, current) VALUES(?,?,1)",
                    (tokens[role], identity),
                )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return (204, None)

    # ---- export / import ----------------------------------------------
    def _export_state(self) -> dict:
        def rows(sql):
            return [dict(row) for row in self.conn.execute(sql)]

        self._rebuild_exposures_table()
        deployments = []
        for row in self.conn.execute(
            "SELECT * FROM deployments ORDER BY deployment_id"
        ):
            packages = json.loads(row["packages"])
            deployments.append({
                "deployment_id": row["deployment_id"],
                "team_id": row["team_id"],
                "criticality": row["criticality"],
                "windows": json.loads(row["windows"]),
                "packages": self._packages_json(packages),
                "last_scan_day": row["last_scan_day"],
            })
        exposures = [
            {
                "deployment_id": row["deployment_id"],
                "advisory_id": row["advisory_id"],
                "ecosystem": row["ecosystem"],
                "opened_day": row["opened_day"],
                "fix_by": row["fix_by"],
                "closed_day": row["closed_day"],
            }
            for row in self.conn.execute("SELECT * FROM exposures ORDER BY id")
        ]
        payload = {
            "highest_day": self._highest(),
            "asof_floor": self._asof_floor(),
            "known_floor": self._known_floor(),
            "scan_floor": self._scan_floor(),
            "seq_counter": self._meta_int("seq_counter"),
            "deployment_initials": [
                {"deployment_id": r["deployment_id"], "team_id": r["team_id"],
                 "criticality": r["criticality"], "windows": json.loads(r["windows"])}
                for r in self.conn.execute(
                    "SELECT * FROM deployment_initials ORDER BY deployment_id")
            ],
            "teams": [{"team_id": row["team_id"]}
                      for row in self.conn.execute("SELECT team_id FROM teams ORDER BY team_id")],
            "deployments": deployments,
            "tokens": [
                {"token": row["token"], "identity": row["identity"],
                 "current": bool(row["current"])}
                for row in self.conn.execute("SELECT * FROM tokens ORDER BY token")
            ],
            "releases": [
                {"ecosystem": row["ecosystem"], "package": row["package"],
                 "version": row["version"], "day": row["day"], "yanked": bool(row["yanked"]),
                 "requires": json.loads(row["requires"] or "[]")}
                for row in self.conn.execute(
                    "SELECT * FROM releases ORDER BY ecosystem, package, version")
            ],
            "advisories": [
                {**self._advisory_json(row),
                 "init_ranges": json.loads(row["init_ranges"]) if row["init_ranges"]
                 else json.loads(row["ranges"]),
                 "init_severity": row["init_severity"] if row["init_severity"] is not None
                 else row["severity"],
                 "pub_seq": row["pub_seq"], "exploited_seq": row["exploited_seq"],
                 "withdrawn_seq": row["withdrawn_seq"]}
                for row in self.conn.execute("SELECT * FROM advisories ORDER BY advisory_id")
            ],
            "amendments": [
                {"advisory_id": row["advisory_id"], "day": row["day"], "seq": row["seq"],
                 "ranges": json.loads(row["ranges"]) if row["ranges"] is not None else None,
                 "severity": row["severity"]}
                for row in self.conn.execute("SELECT * FROM amendments ORDER BY id")
            ],
            "acceptances": [
                {"deployment_id": row["deployment_id"], "advisory_id": row["advisory_id"],
                 "from": row["from_day"], "until": row["until_day"], "day": row["day"],
                 "seq": row["seq"]}
                for row in self.conn.execute("SELECT * FROM acceptances ORDER BY id")
            ],
            "accepted_days": [
                {"seq": row["seq"], "day": row["day"]}
                for row in self.conn.execute("SELECT * FROM accepted_days ORDER BY seq")
            ],
            "scans": [
                {"deployment_id": row["deployment_id"], "day": row["day"], "seq": row["seq"],
                 "packages": json.loads(row["packages"])}
                for row in self.conn.execute("SELECT * FROM scans ORDER BY id")
            ],
            "changes": [
                {"deployment_id": row["deployment_id"], "day": row["day"], "seq": row["seq"],
                 "criticality": row["criticality"], "windows": json.loads(row["windows"])}
                for row in self.conn.execute("SELECT * FROM changes ORDER BY id")
            ],
            "issued_tokens": [
                {"identity": row["identity"], "token": row["token"], "day": row["day"]}
                for row in self.conn.execute("SELECT * FROM issued_tokens ORDER BY id")
            ],
            "exposures": exposures,
            "plans": [
                {"day": row["day"], "slots": row["slots"],
                 "upgrades": json.loads(row["upgrades"])}
                for row in self.conn.execute("SELECT * FROM plans ORDER BY day")
            ],
            "freezes": [
                {"deployment_id": row["deployment_id"], "from": row["from_day"],
                 "until": row["until_day"], "day": row["day"]}
                for row in self.conn.execute("SELECT * FROM freezes ORDER BY id")
            ],
            "idempotency": [
                {"identity": row["identity"], "key": row["key"], "path": row["path"],
                 "body": row["body"], "status": row["status"], "response": row["response"]}
                for row in self.conn.execute("SELECT * FROM idempotency ORDER BY identity, key")
            ],
        }
        checksum = hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()
        return {
            "format": EXPORT_FORMAT,
            "version": EXPORT_VERSION,
            "checksum": checksum,
            "payload": payload,
        }

    @staticmethod
    def _stage1_payload_to_stage2(payload):
        def with_plain(entries, fields):
            converted = []
            for entry in entries:
                entry = dict(entry)
                entry["ecosystem"] = "plain"
                converted.append(entry)
            return converted

        deployments = []
        for dep in payload["deployments"]:
            dep = dict(dep)
            dep["packages"] = with_plain(dep["packages"], ("package", "version"))
            deployments.append(dep)
        scans = []
        for scan in payload["scans"]:
            scan = dict(scan)
            scan["packages"] = with_plain(scan["packages"], ("package", "version"))
            scans.append(scan)
        plans = []
        for plan in payload["plans"]:
            plan = dict(plan)
            plan["upgrades"] = with_plain(plan["upgrades"], ("deployment_id", "package", "version"))
            plans.append(plan)
        return {
            "highest_day": payload["highest_day"],
            "teams": payload["teams"],
            "deployments": deployments,
            "tokens": payload["tokens"],
            "releases": with_plain(payload["releases"], ("package", "version", "day")),
            "advisories": with_plain(payload["advisories"], ()),
            "scans": scans,
            "changes": payload["changes"],
            "issued_tokens": payload["issued_tokens"],
            "exposures": with_plain(payload["exposures"], ()),
            "plans": plans,
            "freezes": [],
            "idempotency": payload["idempotency"],
        }

    @staticmethod
    def _stage2_payload_to_stage3(payload):
        # Floor: highest day the document records (event days; highest_day is
        # the max accepted day and bounds all event days in a real export).
        floor = payload.get("highest_day", 0)
        for row in payload.get("releases", []):
            row.setdefault("requires", [])
            if type(row.get("day")) is int:
                floor = max(floor, row["day"])
        for key in ("scans", "changes", "issued_tokens"):
            for row in payload.get(key, []):
                if type(row.get("day")) is int:
                    floor = max(floor, row["day"])
        initials = []
        for dep in payload["deployments"]:
            initials.append({
                "deployment_id": dep["deployment_id"], "team_id": dep["team_id"],
                "criticality": dep["criticality"], "windows": dep["windows"],
            })
        payload = dict(payload)
        payload["deployment_initials"] = initials
        payload["asof_floor"] = floor
        return payload

    @staticmethod
    def _stage3_payload_to_stage4(payload):
        # Synthetic acceptance seqs: stage-3 acceptance order is day order
        # (no late scans), so sorting day-events by day reproduces a valid
        # order for known/scan floors. Floors are the highest day recorded.
        floor = payload.get("highest_day", 0)
        if type(floor) is not int:
            floor = 0
        events = []  # (day, original_index, seq_target or None, field or None)
        counter = [0]

        def take(day, target=None, field=None):
            if type(day) is not int:
                day = 0
            events.append((day, counter[0], target, field))
            counter[0] += 1

        for row in payload.get("releases", []):
            take(row.get("day"))
        for row in payload.get("advisories", []):
            take(row.get("published_day"), row, "pub_seq")
            if row.get("exploited_day") is not None:
                take(row.get("exploited_day"), row, "exploited_seq")
        for row in payload.get("scans", []):
            take(row.get("day"), row, "seq")
        for row in payload.get("changes", []):
            take(row.get("day"), row, "seq")
        for row in payload.get("issued_tokens", []):
            take(row.get("day"))
        for row in payload.get("plans", []):
            take(row.get("day"))
        for row in payload.get("freezes", []):
            take(row.get("day"))
        events.sort(key=lambda e: (e[0], e[1]))
        accepted_days = []
        for seq, (day, _idx, target, field) in enumerate(events, start=1):
            accepted_days.append({"seq": seq, "day": day})
            if target is not None:
                target[field] = seq
        for row in payload.get("advisories", []):
            row.setdefault("amended_day", None)
            row.setdefault("withdrawn_day", None)
            row.setdefault("init_ranges", row.get("ranges"))
            row.setdefault("init_severity", row.get("severity"))
            row.setdefault("pub_seq", 0)
            row.setdefault("exploited_seq", 0)
            row.setdefault("withdrawn_seq", 0)
        payload = dict(payload)
        payload["amendments"] = []
        payload["acceptances"] = []
        payload["accepted_days"] = accepted_days
        payload["known_floor"] = floor
        payload["scan_floor"] = floor
        payload["seq_counter"] = len(events)
        return payload

    def _import(self, raw: bytes):
        try:
            doc = self._parse_body(raw)
            need_keys(doc, {"format", "version", "checksum", "payload"})
            if type(doc["version"]) is not int or not isinstance(doc["format"], str):
                invalid()
            is_stage4 = doc["format"] == EXPORT_FORMAT and doc["version"] == EXPORT_VERSION
            is_stage3 = (doc["format"] == STAGE3_EXPORT_FORMAT
                         and doc["version"] == STAGE3_EXPORT_VERSION)
            is_stage2 = (doc["format"] == STAGE2_EXPORT_FORMAT
                         and doc["version"] == STAGE2_EXPORT_VERSION)
            is_stage1 = (doc["format"] == STAGE1_EXPORT_FORMAT
                         and doc["version"] == STAGE1_EXPORT_VERSION)
            if not (is_stage4 or is_stage3 or is_stage2 or is_stage1):
                invalid()
            if not isinstance(doc["checksum"], str):
                invalid()
            payload = doc["payload"]
            need_object(payload)
            expected = hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()
            if doc["checksum"] != expected:
                invalid()
            if is_stage1 or is_stage2 or is_stage3:
                try:
                    if is_stage1:
                        payload = self._stage1_payload_to_stage2(payload)
                        for release in payload["releases"]:
                            release.setdefault("yanked", False)
                    if is_stage1 or is_stage2:
                        payload = self._stage2_payload_to_stage3(payload)
                    payload = self._stage3_payload_to_stage4(payload)
                except Exception:
                    invalid()
            self._validate_payload(payload)
        except ApiError as error:
            if error.status == 422:
                return (422, {"error": {"code": "validation_failed",
                                        "message": "validation_failed"}})
            return error.response()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._wipe()
            self._load_payload(payload)
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return (204, None)

    def _validate_payload(self, payload):
        need_keys(payload, {
            "highest_day", "teams", "deployments", "tokens", "releases", "advisories",
            "scans", "changes", "issued_tokens", "exposures", "plans", "freezes", "idempotency",
            "deployment_initials", "asof_floor", "known_floor", "scan_floor", "seq_counter",
            "amendments", "acceptances", "accepted_days",
        })
        if not valid_day(payload["highest_day"]):
            invalid()
        if not valid_day(payload["asof_floor"]) or payload["asof_floor"] > payload["highest_day"]:
            invalid()
        if not valid_day(payload["known_floor"]) or not valid_day(payload["scan_floor"]):
            invalid()
        if not (is_int(payload["seq_counter"]) and payload["seq_counter"] >= 0):
            invalid()
        lists = {name: payload[name] for name in (
            "teams", "deployments", "tokens", "releases", "advisories", "scans",
            "changes", "issued_tokens", "exposures", "plans", "freezes", "idempotency",
            "deployment_initials", "amendments", "acceptances", "accepted_days")}
        if any(not isinstance(value, list) for value in lists.values()):
            invalid()

        team_ids = set()
        for team in payload["teams"]:
            need_keys(team, {"team_id"})
            if not valid_id(team["team_id"]) or team["team_id"] in team_ids:
                invalid()
            team_ids.add(team["team_id"])

        def valid_identity(identity):
            if identity in ("feed", "scanner", "ops"):
                return True
            return isinstance(identity, str) and identity.startswith("team:") and \
                identity[5:] in team_ids

        dep_ids = set()
        for dep in payload["deployments"]:
            need_keys(dep, {"deployment_id", "team_id", "criticality", "windows",
                            "packages", "last_scan_day"})
            if not valid_id(dep["deployment_id"]) or dep["deployment_id"] in dep_ids:
                invalid()
            dep_ids.add(dep["deployment_id"])
            if dep["team_id"] not in team_ids or not valid_id(dep["team_id"]):
                invalid()
            if not (is_int(dep["criticality"]) and 1 <= dep["criticality"] <= 5):
                invalid()
            if not valid_windows(dep["windows"]):
                invalid()
            if not isinstance(dep["packages"], list):
                invalid()
            seen = set()
            for item in dep["packages"]:
                need_keys(item, {"package", "version"}, {"ecosystem"})
                eco = ecosystem_of(item)
                pair = (eco, item["package"])
                if not valid_name(item["package"]) or pair in seen:
                    invalid()
                parse_version(eco, item["version"])
                seen.add(pair)
            if dep["last_scan_day"] is not None and not valid_day(dep["last_scan_day"]):
                invalid()

        token_seen = set()
        for row in payload["tokens"]:
            need_keys(row, {"token", "identity", "current"})
            if not (isinstance(row["token"], str) and row["token"] != "") or \
                    row["token"] in token_seen:
                invalid()
            token_seen.add(row["token"])
            if not valid_identity(row["identity"]) or type(row["current"]) is not bool:
                invalid()

        # deployment initials must cover exactly the deployments
        init_ids = set()
        dep_team = {}
        for dep in payload["deployments"]:
            dep_team[dep["deployment_id"]] = dep["team_id"]
        for row in payload["deployment_initials"]:
            need_keys(row, {"deployment_id", "team_id", "criticality", "windows"})
            if row["deployment_id"] not in dep_ids or row["deployment_id"] in init_ids:
                invalid()
            init_ids.add(row["deployment_id"])
            if row["team_id"] != dep_team[row["deployment_id"]]:
                invalid()
            if not (is_int(row["criticality"]) and 1 <= row["criticality"] <= 5):
                invalid()
            if not valid_windows(row["windows"]):
                invalid()
        if init_ids != dep_ids:
            invalid()

        release_seen = set()
        for row in payload["releases"]:
            need_keys(row, {"ecosystem", "package", "version", "day", "yanked", "requires"})
            if not valid_ecosystem(row["ecosystem"]) or not valid_name(row["package"]):
                invalid()
            validate_requires(row["ecosystem"], row["package"], row["requires"])
            parse_version(row["ecosystem"], row["version"])
            if not valid_day(row["day"]) or type(row["yanked"]) is not bool:
                invalid()
            pair = (row["ecosystem"], row["package"],
                    version_key(row["ecosystem"], row["version"]))
            if pair in release_seen:
                invalid()
            release_seen.add(pair)

        advisory_ids = set()
        advisory_ecosystems = {}
        for row in payload["advisories"]:
            need_keys(row, {"advisory_id", "ecosystem", "package", "ranges", "severity",
                            "likelihood", "published_day", "exploited_day",
                            "amended_day", "withdrawn_day", "init_ranges", "init_severity",
                            "pub_seq", "exploited_seq", "withdrawn_seq"})
            if not valid_id(row["advisory_id"]) or row["advisory_id"] in advisory_ids:
                invalid()
            advisory_ids.add(row["advisory_id"])
            if not valid_ecosystem(row["ecosystem"]) or not valid_name(row["package"]):
                invalid()
            advisory_ecosystems[row["advisory_id"]] = row["ecosystem"]
            validate_ranges(row["ecosystem"], row["ranges"])
            if not (is_int(row["severity"]) and 0 <= row["severity"] <= 100):
                invalid()
            if not (is_int(row["likelihood"]) and 0 <= row["likelihood"] <= 1000):
                invalid()
            if not valid_day(row["published_day"]):
                invalid()
            if row["exploited_day"] is not None and not valid_day(row["exploited_day"]):
                invalid()
            if row["amended_day"] is not None and not valid_day(row["amended_day"]):
                invalid()
            if row["withdrawn_day"] is not None and not valid_day(row["withdrawn_day"]):
                invalid()
            validate_ranges(row["ecosystem"], row["init_ranges"])
            if not (is_int(row["init_severity"]) and 0 <= row["init_severity"] <= 100):
                invalid()
            for seq_field in ("pub_seq", "exploited_seq", "withdrawn_seq"):
                if not (is_int(row[seq_field]) and row[seq_field] >= 0):
                    invalid()

        for row in payload["scans"]:
            need_keys(row, {"deployment_id", "day", "packages", "seq"})
            if row["deployment_id"] not in dep_ids or not valid_day(row["day"]):
                invalid()
            if not (is_int(row["seq"]) and row["seq"] >= 0):
                invalid()
            if not isinstance(row["packages"], list):
                invalid()
            seen = set()
            for item in row["packages"]:
                need_keys(item, {"package", "version"}, {"ecosystem"})
                eco = ecosystem_of(item)
                pair = (eco, item["package"])
                if not valid_name(item["package"]) or pair in seen:
                    invalid()
                parse_version(eco, item["version"])
                seen.add(pair)

        for row in payload["changes"]:
            need_keys(row, {"deployment_id", "day", "criticality", "windows", "seq"})
            if row["deployment_id"] not in dep_ids or not valid_day(row["day"]):
                invalid()
            if not (is_int(row["seq"]) and row["seq"] >= 0):
                invalid()
            if not (is_int(row["criticality"]) and 1 <= row["criticality"] <= 5):
                invalid()
            if not valid_windows(row["windows"]):
                invalid()

        for row in payload["issued_tokens"]:
            need_keys(row, {"identity", "token", "day"})
            if not valid_identity(row["identity"]) or not isinstance(row["token"], str) \
                    or row["token"] == "" or not valid_day(row["day"]):
                invalid()

        open_pairs = set()
        for row in payload["exposures"]:
            need_keys(row, {"deployment_id", "advisory_id", "ecosystem", "opened_day",
                            "fix_by", "closed_day"})
            if row["deployment_id"] not in dep_ids or row["advisory_id"] not in advisory_ids:
                invalid()
            if not valid_ecosystem(row["ecosystem"]) or \
                    row["ecosystem"] != advisory_ecosystems[row["advisory_id"]]:
                invalid()
            if not valid_day(row["opened_day"]) or not valid_day(row["fix_by"]):
                invalid()
            if row["closed_day"] is not None:
                if not valid_day(row["closed_day"]) or row["closed_day"] < row["opened_day"]:
                    invalid()
            else:
                pair = (row["deployment_id"], row["advisory_id"])
                if pair in open_pairs:
                    invalid()
                open_pairs.add(pair)

        plan_days = set()
        for row in payload["plans"]:
            need_keys(row, {"day", "slots", "upgrades"})
            if not valid_day(row["day"]) or row["day"] in plan_days:
                invalid()
            plan_days.add(row["day"])
            if not (is_int(row["slots"]) and 0 <= row["slots"] <= 1000):
                invalid()
            if not isinstance(row["upgrades"], list):
                invalid()
            seen = set()
            for up in row["upgrades"]:
                need_keys(up, {"deployment_id", "package", "version"}, {"ecosystem"})
                eco = ecosystem_of(up)
                if not valid_id(up["deployment_id"]) or not valid_name(up["package"]):
                    invalid()
                parse_version(eco, up["version"])
                pair = (up["deployment_id"], eco, up["package"])
                if pair in seen:
                    invalid()
                seen.add(pair)

        for row in payload["freezes"]:
            need_keys(row, {"deployment_id", "from", "until", "day"})
            if row["deployment_id"] not in dep_ids:
                invalid()
            if not (valid_day(row["from"]) and valid_day(row["until"])
                    and valid_day(row["day"])):
                invalid()
            if row["from"] < row["day"] or row["until"] < row["from"]:
                invalid()

        for row in payload["amendments"]:
            need_keys(row, {"advisory_id", "day", "seq", "ranges", "severity"})
            if row["advisory_id"] not in advisory_ids or not valid_day(row["day"]):
                invalid()
            if not (is_int(row["seq"]) and row["seq"] >= 0):
                invalid()
            if row["ranges"] is None and row["severity"] is None:
                invalid()
            if row["ranges"] is not None:
                validate_ranges(advisory_ecosystems[row["advisory_id"]], row["ranges"])
            if row["severity"] is not None and not (
                    is_int(row["severity"]) and 0 <= row["severity"] <= 100):
                invalid()

        for row in payload["acceptances"]:
            need_keys(row, {"deployment_id", "advisory_id", "from", "until", "day", "seq"})
            if row["deployment_id"] not in dep_ids or row["advisory_id"] not in advisory_ids:
                invalid()
            if not (valid_day(row["from"]) and valid_day(row["until"])
                    and valid_day(row["day"])):
                invalid()
            if row["until"] < row["from"] or not (is_int(row["seq"]) and row["seq"] >= 0):
                invalid()

        accepted_seqs = set()
        for row in payload["accepted_days"]:
            need_keys(row, {"seq", "day"})
            if not (is_int(row["seq"]) and row["seq"] >= 0) or not valid_day(row["day"]):
                invalid()
            if row["seq"] in accepted_seqs:
                invalid()
            accepted_seqs.add(row["seq"])

        idem_keys = set()
        for row in payload["idempotency"]:
            need_keys(row, {"identity", "key", "path", "body", "status", "response"})
            if not valid_identity(row["identity"]):
                invalid()
            if not (isinstance(row["key"], str) and 1 <= len(row["key"]) <= 200):
                invalid()
            if not (isinstance(row["path"], str) and isinstance(row["body"], str)
                    and isinstance(row["response"], str)):
                invalid()
            if not (is_int(row["status"]) and 200 <= row["status"] <= 599):
                invalid()
            try:
                json.loads(row["response"])
            except ValueError:
                invalid()
            pair = (row["identity"], row["key"])
            if pair in idem_keys:
                invalid()
            idem_keys.add(pair)

    def _load_payload(self, payload):
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('highest_day',?)",
            (str(payload["highest_day"]),),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('asof_floor',?)",
            (str(payload.get("asof_floor", 0)),),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('known_floor',?)",
            (str(payload.get("known_floor", 0)),),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('scan_floor',?)",
            (str(payload.get("scan_floor", 0)),),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('seq_counter',?)",
            (str(payload.get("seq_counter", 0)),),
        )
        for row in payload["deployment_initials"]:
            self.conn.execute(
                "INSERT INTO deployment_initials(deployment_id, team_id, criticality, windows) "
                "VALUES(?,?,?,?)",
                (row["deployment_id"], row["team_id"], row["criticality"],
                 json.dumps(row["windows"])),
            )
        for team in payload["teams"]:
            self.conn.execute("INSERT INTO teams(team_id) VALUES(?)", (team["team_id"],))
        for dep in payload["deployments"]:
            packages = {pkg_key(ecosystem_of(item), item["package"]): item["version"]
                        for item in dep["packages"]}
            self.conn.execute(
                "INSERT INTO deployments(deployment_id, team_id, criticality, windows, "
                "packages, last_scan_day) VALUES(?,?,?,?,?,?)",
                (
                    dep["deployment_id"], dep["team_id"], dep["criticality"],
                    json.dumps(dep["windows"]), canonical(packages), dep["last_scan_day"],
                ),
            )
        for row in payload["tokens"]:
            self.conn.execute(
                "INSERT INTO tokens(token, identity, current) VALUES(?,?,?)",
                (row["token"], row["identity"], 1 if row["current"] else 0),
            )
        for row in payload["releases"]:
            self.conn.execute(
                "INSERT INTO releases(ecosystem, package, version, version_key, day, yanked, requires) "
                "VALUES(?,?,?,?,?,?,?)",
                (row["ecosystem"], row["package"], row["version"],
                 version_key_text(row["ecosystem"], row["version"]), row["day"],
                 1 if row["yanked"] else 0, json.dumps(row.get("requires", []))),
            )
        for row in payload["advisories"]:
            self.conn.execute(
                "INSERT INTO advisories(advisory_id, ecosystem, package, ranges, severity, likelihood, "
                "published_day, exploited_day, amended_day, withdrawn_day, withdrawn_seq, pub_seq, "
                "exploited_seq, init_ranges, init_severity) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    row["advisory_id"], row["ecosystem"], row["package"], json.dumps(row["ranges"]),
                    row["severity"], row["likelihood"], row["published_day"],
                    row["exploited_day"], row["amended_day"], row["withdrawn_day"],
                    row["withdrawn_seq"], row["pub_seq"], row["exploited_seq"],
                    json.dumps(row["init_ranges"]), row["init_severity"],
                ),
            )
        for row in payload["amendments"]:
            self.conn.execute(
                "INSERT INTO amendments(advisory_id, day, seq, ranges, severity) VALUES(?,?,?,?,?)",
                (row["advisory_id"], row["day"], row["seq"],
                 json.dumps(row["ranges"]) if row["ranges"] is not None else None,
                 row["severity"]),
            )
        for row in payload["acceptances"]:
            self.conn.execute(
                "INSERT INTO acceptances(deployment_id, advisory_id, from_day, until_day, day, seq) "
                "VALUES(?,?,?,?,?,?)",
                (row["deployment_id"], row["advisory_id"], row["from"], row["until"],
                 row["day"], row["seq"]),
            )
        for row in payload["accepted_days"]:
            self.conn.execute(
                "INSERT INTO accepted_days(seq, day) VALUES(?,?)", (row["seq"], row["day"]))
        for row in payload["scans"]:
            self.conn.execute(
                "INSERT INTO scans(deployment_id, day, packages, seq) VALUES(?,?,?,?)",
                (row["deployment_id"], row["day"], canonical(row["packages"]), row["seq"]),
            )
        for row in payload["changes"]:
            self.conn.execute(
                "INSERT INTO changes(deployment_id, day, criticality, windows, seq) VALUES(?,?,?,?,?)",
                (row["deployment_id"], row["day"], row["criticality"],
                 json.dumps(row["windows"]), row["seq"]),
            )
        for row in payload["issued_tokens"]:
            self.conn.execute(
                "INSERT INTO issued_tokens(identity, token, day) VALUES(?,?,?)",
                (row["identity"], row["token"], row["day"]),
            )
        for row in payload["exposures"]:
            self.conn.execute(
                "INSERT INTO exposures(deployment_id, advisory_id, ecosystem, opened_day, fix_by, "
                "closed_day) VALUES(?,?,?,?,?,?)",
                (row["deployment_id"], row["advisory_id"], row["ecosystem"], row["opened_day"],
                 row["fix_by"], row["closed_day"]),
            )
        for row in payload["freezes"]:
            self.conn.execute(
                "INSERT INTO freezes(deployment_id, from_day, until_day, day) VALUES(?,?,?,?)",
                (row["deployment_id"], row["from"], row["until"], row["day"]),
            )
        for row in payload["plans"]:
            self.conn.execute(
                "INSERT INTO plans(day, slots, upgrades) VALUES(?,?,?)",
                (row["day"], row["slots"], canonical(row["upgrades"])),
            )
        for row in payload["idempotency"]:
            self.conn.execute(
                "INSERT INTO idempotency(identity, key, path, body, status, response) "
                "VALUES(?,?,?,?,?,?)",
                (row["identity"], row["key"], row["path"], row["body"], row["status"],
                 row["response"]),
            )
        self._rebuild_exposures_table()
