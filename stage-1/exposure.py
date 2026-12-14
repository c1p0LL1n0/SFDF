"""Exposure stage 1 domain logic and durable storage.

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
VERSION_RE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")

EXPORT_FORMAT = "exposure-stage-1"
EXPORT_VERSION = 1

PLAN_ROUTES = {
    "tokens", "releases", "advisories", "exploited", "scans", "changes", "plans",
}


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


def parse_version(value):
    if not isinstance(value, str):
        invalid()
    found = VERSION_RE.fullmatch(value)
    if not found:
        invalid()
    return tuple(int(part) for part in found.groups())


def valid_windows(value) -> bool:
    return (
        isinstance(value, list)
        and len(value) >= 1
        and all(is_int(v) and 0 <= v <= 6 for v in value)
        and len(set(value)) == len(value)
    )


def validate_ranges(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 10:
        invalid()
    parsed = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"introduced", "fixed"}:
            invalid()
        intro, fixed = item["introduced"], item["fixed"]
        iv = None if intro is None else parse_version(intro)
        fv = None if fixed is None else parse_version(fixed)
        if iv is not None and fv is not None and not iv < fv:
            invalid()
        parsed.append((iv, fv))
    return parsed


def inside(version_text, ranges_text) -> bool:
    """Whether `version_text` lies inside any range in the stored ranges JSON."""
    at = parse_version(version_text)
    for item in json.loads(ranges_text):
        intro = item["introduced"]
        fixed = item["fixed"]
        if intro is not None and at < parse_version(intro):
            continue
        if fixed is not None and at >= parse_version(fixed):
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
    need_keys(body, {"package", "version", "day"})
    if not valid_name(body["package"]):
        invalid()
    parse_version(body["version"])
    if not valid_day(body["day"]):
        invalid()


def validate_advisories(body):
    need_keys(body, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"})
    if not valid_id(body["advisory_id"]):
        invalid()
    if not valid_name(body["package"]):
        invalid()
    validate_ranges(body["ranges"])
    if not (is_int(body["severity"]) and 0 <= body["severity"] <= 100):
        invalid()
    if not (is_int(body["likelihood"]) and 0 <= body["likelihood"] <= 1000):
        invalid()
    if not valid_day(body["day"]):
        invalid()


def validate_exploited(body):
    need_keys(body, {"day"})
    if not valid_day(body["day"]):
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
        need_keys(item, {"package", "version"})
        if not valid_name(item["package"]):
            invalid()
        parse_version(item["version"])
        if item["package"] in seen:
            invalid()
        seen.add(item["package"])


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
}


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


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
    package TEXT NOT NULL,
    version TEXT NOT NULL,
    day INTEGER NOT NULL,
    PRIMARY KEY (package, version)
);
CREATE INDEX IF NOT EXISTS releases_package ON releases(package);
CREATE TABLE IF NOT EXISTS advisories (
    advisory_id TEXT PRIMARY KEY,
    package TEXT NOT NULL,
    ranges TEXT NOT NULL,
    severity INTEGER NOT NULL,
    likelihood INTEGER NOT NULL,
    published_day INTEGER NOT NULL,
    exploited_day INTEGER
);
CREATE INDEX IF NOT EXISTS advisories_package ON advisories(package);
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL,
    day INTEGER NOT NULL,
    packages TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS scans_deployment ON scans(deployment_id);
CREATE TABLE IF NOT EXISTS changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL,
    day INTEGER NOT NULL,
    criticality INTEGER NOT NULL,
    windows TEXT NOT NULL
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
    opened_day INTEGER NOT NULL,
    fix_by INTEGER NOT NULL,
    closed_day INTEGER
);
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
    "idempotency", "plans", "exposures", "issued_tokens", "changes", "scans",
    "advisories", "releases", "tokens", "deployments", "teams", "meta",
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
        row = self.conn.execute("SELECT value FROM meta WHERE key='highest_day'").fetchone()
        if row is None:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('highest_day','0')")
            self.conn.execute("COMMIT")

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
            "package": row["package"],
            "ranges": json.loads(row["ranges"]),
            "severity": row["severity"],
            "likelihood": row["likelihood"],
            "published_day": row["published_day"],
            "exploited_day": row["exploited_day"],
        }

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
            "packages": [{"package": p, "version": packages[p]} for p in sorted(packages)],
            "last_scan_day": row["last_scan_day"],
        }

    # ---- exposure transitions -----------------------------------------
    def _open_for_advisory(self, advisory_row, day: int) -> None:
        pkg = advisory_row["package"]
        ranges = advisory_row["ranges"]
        severity = advisory_row["severity"]
        advisory_id = advisory_row["advisory_id"]
        existing = {
            row["deployment_id"]
            for row in self.conn.execute(
                "SELECT deployment_id FROM exposures "
                "WHERE advisory_id=? AND closed_day IS NULL",
                (advisory_id,),
            )
        }
        for dep in self.conn.execute("SELECT deployment_id, packages FROM deployments"):
            packages = json.loads(dep["packages"])
            version = packages.get(pkg)
            if version is None or not inside(version, ranges):
                continue
            if dep["deployment_id"] in existing:
                continue
            self.conn.execute(
                "INSERT INTO exposures(deployment_id, advisory_id, opened_day, fix_by, closed_day) "
                "VALUES(?,?,?,?,NULL)",
                (dep["deployment_id"], advisory_id, day, fix_by(day, severity)),
            )

    def _apply_scan(self, deployment_id, new_packages, day: int) -> None:
        open_rows = self.conn.execute(
            "SELECT id, advisory_id FROM exposures "
            "WHERE deployment_id=? AND closed_day IS NULL",
            (deployment_id,),
        ).fetchall()
        open_adv = {row["advisory_id"]: row["id"] for row in open_rows}
        advisories: dict[str, sqlite3.Row] = {}
        if open_adv:
            placeholders = ",".join("?" for _ in open_adv)
            for row in self.conn.execute(
                f"SELECT * FROM advisories WHERE advisory_id IN ({placeholders})",
                tuple(open_adv),
            ):
                advisories[row["advisory_id"]] = row
        if new_packages:
            placeholders = ",".join("?" for _ in new_packages)
            for row in self.conn.execute(
                f"SELECT * FROM advisories WHERE package IN ({placeholders})",
                tuple(new_packages),
            ):
                advisories[row["advisory_id"]] = row
        by_package: dict[str, list] = {}
        for row in advisories.values():
            by_package.setdefault(row["package"], []).append(row)

        for advisory_id in list(open_adv):
            adv = advisories.get(advisory_id)
            if adv is None:
                continue
            version = new_packages.get(adv["package"])
            if version is None or not inside(version, adv["ranges"]):
                self.conn.execute(
                    "UPDATE exposures SET closed_day=? WHERE id=?", (day, open_adv.pop(advisory_id))
                )

        for package, version in new_packages.items():
            for adv in by_package.get(package, []):
                advisory_id = adv["advisory_id"]
                if advisory_id in open_adv:
                    continue
                if inside(version, adv["ranges"]):
                    self.conn.execute(
                        "INSERT INTO exposures(deployment_id, advisory_id, opened_day, fix_by, closed_day) "
                        "VALUES(?,?,?,?,NULL)",
                        (deployment_id, advisory_id, day,
                         fix_by(day, adv["severity"])),
                    )
                    open_adv[advisory_id] = True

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
        package, version, day = body["package"], body["version"], body["day"]
        if self.conn.execute(
            "SELECT 1 FROM releases WHERE package=? AND version=?", (package, version)
        ).fetchone():
            fail(409, "already_released")
        self.conn.execute(
            "INSERT INTO releases(package, version, day) VALUES(?,?,?)",
            (package, version, day),
        )
        self._set_highest(day)
        return (201, {"release": {"package": package, "version": version, "day": day}})

    def _do_advisories(self, identity, body, path_ids):
        advisory_id, day = body["advisory_id"], body["day"]
        if self.conn.execute(
            "SELECT 1 FROM advisories WHERE advisory_id=?", (advisory_id,)
        ).fetchone():
            fail(409, "already_exists")
        self.conn.execute(
            "INSERT INTO advisories(advisory_id, package, ranges, severity, likelihood, "
            "published_day, exploited_day) VALUES(?,?,?,?,?,?,NULL)",
            (
                advisory_id,
                body["package"],
                json.dumps(body["ranges"]),
                body["severity"],
                body["likelihood"],
                day,
            ),
        )
        row = self.conn.execute(
            "SELECT * FROM advisories WHERE advisory_id=?", (advisory_id,)
        ).fetchone()
        self._open_for_advisory(row, day)
        self._set_highest(day)
        return (201, {"advisory": self._advisory_json(row)})

    def _do_exploited(self, identity, body, path_ids):
        advisory_id, day = path_ids["advisory_id"], body["day"]
        row = self.conn.execute(
            "SELECT * FROM advisories WHERE advisory_id=?", (advisory_id,)
        ).fetchone()
        if row["exploited_day"] is not None:
            fail(409, "already_exploited")
        self.conn.execute(
            "UPDATE advisories SET exploited_day=? WHERE advisory_id=?", (day, advisory_id)
        )
        row = self.conn.execute(
            "SELECT * FROM advisories WHERE advisory_id=?", (advisory_id,)
        ).fetchone()
        self._set_highest(day)
        return (200, {"advisory": self._advisory_json(row)})

    def _do_scans(self, identity, body, path_ids):
        deployment_id, day = path_ids["deployment_id"], body["day"]
        for item in body["packages"]:
            if self.conn.execute(
                "SELECT 1 FROM releases WHERE package=? AND version=?",
                (item["package"], item["version"]),
            ).fetchone() is None:
                fail(409, "unknown_release")
        new_packages = {item["package"]: item["version"] for item in body["packages"]}
        self._apply_scan(deployment_id, new_packages, day)
        self.conn.execute(
            "UPDATE deployments SET packages=?, last_scan_day=? WHERE deployment_id=?",
            (json.dumps(new_packages, sort_keys=True), day, deployment_id),
        )
        self.conn.execute(
            "INSERT INTO scans(deployment_id, day, packages) VALUES(?,?,?)",
            (deployment_id, day, canonical(body["packages"])),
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
            "INSERT INTO changes(deployment_id, day, criticality, windows) VALUES(?,?,?,?)",
            (deployment_id, day, criticality, json.dumps(windows)),
        )
        self._set_highest(day)
        return (200, {"deployment": self._deployment_json(deployment_id)})

    def _compute_plan(self, day: int, slots: int) -> list:
        if slots <= 0:
            return []
        releases: dict[str, list] = {}
        for row in self.conn.execute("SELECT package, version FROM releases"):
            releases.setdefault(row["package"], []).append((parse_version(row["version"]),
                                                            row["version"]))
        version_cache: dict[str, list] = {}
        for package, items in releases.items():
            items.sort(key=lambda pair: pair[0])
            version_cache[package] = items

        wanted = []
        for row in self.conn.execute(
            "SELECT e.deployment_id, e.advisory_id, e.opened_day, e.fix_by, "
            "d.criticality, d.windows, d.packages, "
            "a.package, a.ranges, a.severity, a.exploited_day "
            "FROM exposures e "
            "JOIN deployments d ON d.deployment_id = e.deployment_id "
            "JOIN advisories a ON a.advisory_id = e.advisory_id "
            "WHERE e.closed_day IS NULL"
        ):
            windows = json.loads(row["windows"])
            if day % 7 not in windows:
                continue
            packages = json.loads(row["packages"])
            current = packages.get(row["package"])
            if current is None:
                continue
            current_tuple = parse_version(current)
            ranges = json.loads(row["ranges"])
            closers = [
                (vt, text)
                for vt, text in version_cache.get(row["package"], [])
                if vt > current_tuple and not inside(text, row["ranges"])
            ]
            if not closers:
                continue
            exploited_day = row["exploited_day"]
            factor = 1
            if exploited_day is not None and exploited_day <= day:
                factor *= 10
            if day > row["fix_by"]:
                factor *= 5
            weight = row["criticality"] * row["severity"] * factor
            wanted.append((-weight, row["deployment_id"], row["advisory_id"],
                           row["package"], closers))
        wanted.sort(key=lambda item: (item[0], item[1], item[2]))

        upgrades = []
        used_pairs = set()
        for _neg, deployment_id, _advisory_id, package, closers in wanted:
            pair = (deployment_id, package)
            if pair in used_pairs:
                continue
            used_pairs.add(pair)
            upgrades.append({"deployment_id": deployment_id, "package": package,
                             "version": closers[0][1]})
            if len(upgrades) >= slots:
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
            if body["day"] < self._highest():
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
                identity = self._identity(headers)
                if path == "/exposures":
                    self._require_role(identity, {"ops", "team"})
                    return (200, self._list_exposures(identity, query_text))
                if path == "/summary":
                    self._require_role(identity, {"ops"})
                    return (200, self._summary())
                match = re.fullmatch(r"/deployments/([^/]+)", path)
                if match:
                    self._require_role(identity, {"ops", "team"})
                    return (200, self._get_deployment(identity, match.group(1)))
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
                match = re.fullmatch(r"/advisories/([^/]+)/exploited", path)
                if match:
                    route = "exploited"
                    path_ids["advisory_id"] = match.group(1)
                    self._require_role(identity, {"feed"})
                    if self.conn.execute(
                        "SELECT 1 FROM advisories WHERE advisory_id=?",
                        (path_ids["advisory_id"],),
                    ).fetchone() is None:
                        fail(404, "not_found")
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
                    elif path == "/releases":
                        route = "releases"
                        self._require_role(identity, {"feed"})
                    elif path == "/advisories":
                        route = "advisories"
                        self._require_role(identity, {"feed"})
                    elif path == "/plans":
                        route = "plans"
                        self._require_role(identity, {"ops"})
                    else:
                        fail(404, "not_found")

                body = self._parse_body(raw)
                VALIDATORS[route](body)
                key = self._key_header(headers)
                handlers = {
                    "tokens": self._do_tokens,
                    "releases": self._do_releases,
                    "advisories": self._do_advisories,
                    "exploited": self._do_exploited,
                    "scans": self._do_scans,
                    "changes": self._do_changes,
                    "plans": self._do_plans,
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
    def _get_deployment(self, identity, deployment_id):
        row = self.conn.execute(
            "SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)
        ).fetchone()
        if row is None:
            fail(404, "not_found")
        if self._is_team(identity) and row["team_id"] != self._team_id(identity):
            fail(404, "not_found")
        return {"deployment": self._deployment_json(deployment_id)}

    def _list_exposures(self, identity, query_text):
        from urllib.parse import parse_qsl
        params = {}
        for name, value in parse_qsl(query_text, keep_blank_values=True):
            if name not in ("deployment_id", "limit", "after") or name in params:
                invalid()
            params[name] = value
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
        rows = []
        query = (
            "SELECT e.deployment_id, e.advisory_id, e.opened_day, e.fix_by, "
            "a.package, a.severity, a.exploited_day, d.team_id, d.packages "
            "FROM exposures e "
            "JOIN advisories a ON a.advisory_id = e.advisory_id "
            "JOIN deployments d ON d.deployment_id = e.deployment_id "
            "WHERE e.closed_day IS NULL"
        )
        for row in self.conn.execute(query):
            if self._is_team(identity) and row["team_id"] != self._team_id(identity):
                continue
            if deployment_filter is not None and row["deployment_id"] != deployment_filter:
                continue
            pair = (row["deployment_id"], row["advisory_id"])
            if after is not None and not pair > after:
                continue
            packages = json.loads(row["packages"])
            rows.append((pair, {
                "deployment_id": row["deployment_id"],
                "advisory_id": row["advisory_id"],
                "package": row["package"],
                "version": packages.get(row["package"], ""),
                "opened_day": row["opened_day"],
                "fix_by": row["fix_by"],
                "exploited": row["exploited_day"] is not None,
                "overdue": highest > row["fix_by"],
            }))
        rows.sort(key=lambda item: item[0])
        page = [row for _pair, row in rows[:limit]]
        has_more = len(rows) > limit
        return {"exposures": page, "has_more": has_more}

    def _summary(self):
        highest = self._highest()
        open_exposures = overdue = exploited_open = risk = 0
        for row in self.conn.execute(
            "SELECT e.fix_by, a.severity, a.exploited_day, d.criticality "
            "FROM exposures e "
            "JOIN advisories a ON a.advisory_id = e.advisory_id "
            "JOIN deployments d ON d.deployment_id = e.deployment_id "
            "WHERE e.closed_day IS NULL"
        ):
            open_exposures += 1
            is_overdue = highest > row["fix_by"]
            is_exploited = row["exploited_day"] is not None
            if is_overdue:
                overdue += 1
            if is_exploited:
                exploited_open += 1
            weight = row["criticality"] * row["severity"]
            if row["exploited_day"] is not None and row["exploited_day"] <= highest:
                weight *= 10
            if is_overdue:
                weight *= 5
            risk += weight
        return {
            "day": highest,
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
                "packages": [{"package": p, "version": packages[p]} for p in sorted(packages)],
                "last_scan_day": row["last_scan_day"],
            })
        exposures = [
            {
                "deployment_id": row["deployment_id"],
                "advisory_id": row["advisory_id"],
                "opened_day": row["opened_day"],
                "fix_by": row["fix_by"],
                "closed_day": row["closed_day"],
            }
            for row in self.conn.execute("SELECT * FROM exposures ORDER BY id")
        ]
        payload = {
            "highest_day": self._highest(),
            "teams": [{"team_id": row["team_id"]}
                      for row in self.conn.execute("SELECT team_id FROM teams ORDER BY team_id")],
            "deployments": deployments,
            "tokens": [
                {"token": row["token"], "identity": row["identity"],
                 "current": bool(row["current"])}
                for row in self.conn.execute("SELECT * FROM tokens ORDER BY token")
            ],
            "releases": [
                {"package": row["package"], "version": row["version"], "day": row["day"]}
                for row in self.conn.execute("SELECT * FROM releases ORDER BY package, version")
            ],
            "advisories": [
                {**self._advisory_json(row)}
                for row in self.conn.execute("SELECT * FROM advisories ORDER BY advisory_id")
            ],
            "scans": [
                {"deployment_id": row["deployment_id"], "day": row["day"],
                 "packages": json.loads(row["packages"])}
                for row in self.conn.execute("SELECT * FROM scans ORDER BY id")
            ],
            "changes": [
                {"deployment_id": row["deployment_id"], "day": row["day"],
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

    def _import(self, raw: bytes):
        try:
            doc = self._parse_body(raw)
            need_keys(doc, {"format", "version", "checksum", "payload"})
            if doc["format"] != EXPORT_FORMAT or doc["version"] != EXPORT_VERSION:
                invalid()
            if not isinstance(doc["checksum"], str):
                invalid()
            payload = doc["payload"]
            need_object(payload)
            expected = hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()
            if doc["checksum"] != expected:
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
            "scans", "changes", "issued_tokens", "exposures", "plans", "idempotency",
        })
        if not valid_day(payload["highest_day"]):
            invalid()
        lists = {name: payload[name] for name in (
            "teams", "deployments", "tokens", "releases", "advisories", "scans",
            "changes", "issued_tokens", "exposures", "plans", "idempotency")}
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
                need_keys(item, {"package", "version"})
                if not valid_name(item["package"]) or item["package"] in seen:
                    invalid()
                parse_version(item["version"])
                seen.add(item["package"])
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

        release_seen = set()
        for row in payload["releases"]:
            need_keys(row, {"package", "version", "day"})
            if not valid_name(row["package"]):
                invalid()
            parse_version(row["version"])
            if not valid_day(row["day"]):
                invalid()
            pair = (row["package"], row["version"])
            if pair in release_seen:
                invalid()
            release_seen.add(pair)

        advisory_ids = set()
        for row in payload["advisories"]:
            need_keys(row, {"advisory_id", "package", "ranges", "severity", "likelihood",
                            "published_day", "exploited_day"})
            if not valid_id(row["advisory_id"]) or row["advisory_id"] in advisory_ids:
                invalid()
            advisory_ids.add(row["advisory_id"])
            if not valid_name(row["package"]):
                invalid()
            validate_ranges(row["ranges"])
            if not (is_int(row["severity"]) and 0 <= row["severity"] <= 100):
                invalid()
            if not (is_int(row["likelihood"]) and 0 <= row["likelihood"] <= 1000):
                invalid()
            if not valid_day(row["published_day"]):
                invalid()
            if row["exploited_day"] is not None and not valid_day(row["exploited_day"]):
                invalid()

        for row in payload["scans"]:
            need_keys(row, {"deployment_id", "day", "packages"})
            if row["deployment_id"] not in dep_ids or not valid_day(row["day"]):
                invalid()
            if not isinstance(row["packages"], list):
                invalid()
            seen = set()
            for item in row["packages"]:
                need_keys(item, {"package", "version"})
                if not valid_name(item["package"]) or item["package"] in seen:
                    invalid()
                parse_version(item["version"])
                seen.add(item["package"])

        for row in payload["changes"]:
            need_keys(row, {"deployment_id", "day", "criticality", "windows"})
            if row["deployment_id"] not in dep_ids or not valid_day(row["day"]):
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
            need_keys(row, {"deployment_id", "advisory_id", "opened_day", "fix_by",
                            "closed_day"})
            if row["deployment_id"] not in dep_ids or row["advisory_id"] not in advisory_ids:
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
                need_keys(up, {"deployment_id", "package", "version"})
                if not valid_id(up["deployment_id"]) or not valid_name(up["package"]):
                    invalid()
                parse_version(up["version"])
                pair = (up["deployment_id"], up["package"])
                if pair in seen:
                    invalid()
                seen.add(pair)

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
        for team in payload["teams"]:
            self.conn.execute("INSERT INTO teams(team_id) VALUES(?)", (team["team_id"],))
        for dep in payload["deployments"]:
            packages = {item["package"]: item["version"] for item in dep["packages"]}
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
                "INSERT INTO releases(package, version, day) VALUES(?,?,?)",
                (row["package"], row["version"], row["day"]),
            )
        for row in payload["advisories"]:
            self.conn.execute(
                "INSERT INTO advisories(advisory_id, package, ranges, severity, likelihood, "
                "published_day, exploited_day) VALUES(?,?,?,?,?,?,?)",
                (
                    row["advisory_id"], row["package"], json.dumps(row["ranges"]),
                    row["severity"], row["likelihood"], row["published_day"],
                    row["exploited_day"],
                ),
            )
        for row in payload["scans"]:
            self.conn.execute(
                "INSERT INTO scans(deployment_id, day, packages) VALUES(?,?,?)",
                (row["deployment_id"], row["day"], canonical(row["packages"])),
            )
        for row in payload["changes"]:
            self.conn.execute(
                "INSERT INTO changes(deployment_id, day, criticality, windows) VALUES(?,?,?,?)",
                (row["deployment_id"], row["day"], row["criticality"],
                 json.dumps(row["windows"])),
            )
        for row in payload["issued_tokens"]:
            self.conn.execute(
                "INSERT INTO issued_tokens(identity, token, day) VALUES(?,?,?)",
                (row["identity"], row["token"], row["day"]),
            )
        for row in payload["exposures"]:
            self.conn.execute(
                "INSERT INTO exposures(deployment_id, advisory_id, opened_day, fix_by, "
                "closed_day) VALUES(?,?,?,?,?)",
                (row["deployment_id"], row["advisory_id"], row["opened_day"],
                 row["fix_by"], row["closed_day"]),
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
