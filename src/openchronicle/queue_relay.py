"""Owner-only durable OpenChronicle inference queue and loopback OpenAI endpoint."""

import argparse
import random
from email.utils import parsedate_to_datetime

from openchronicle.queue_guard import held, initialize
from contextlib import closing
import fcntl
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import sys
import threading
import time
from urllib.parse import urlsplit


MAX_BODY = 12 * 2**20
MAX_QUEUE = 256
MAX_TRIES = 5
MAX_AGE = 24 * 3600
SCOPE_FORMAT = re.compile(r"(?:off|unset|[a-f0-9]{64})\Z")
KEY_FORMAT = re.compile(r"[a-f0-9]{64}\Z")


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def error(message):
    return encode({"error": {"message": message, "type": "pa_queue_error"}})


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def private_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Credential input must be an owner-only file")
        return stream.read(128 * 1024)


def private_dir(path):
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Queue directory must be owner-only")


class Store:
    def __init__(self, root, replay_seconds):
        private_dir(root)
        self.path = root / "queue.sqlite3"
        if self.path.is_symlink():
            raise ValueError("Queue database must be a regular owner-only file")
        if self.path.exists():
            info = self.path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("Queue database must be a regular owner-only file")
        self.replay_seconds = replay_seconds
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    seq INTEGER PRIMARY KEY,
                    id TEXT NOT NULL UNIQUE,
                    digest TEXT NOT NULL,
                    privacy_revision TEXT NOT NULL,
                    payload BLOB,
                    state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed')),
                    submitted_at REAL NOT NULL,
                    available_at REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    response_status INTEGER,
                    response BLOB,
                    finished_at REAL
                );
                CREATE INDEX IF NOT EXISTS jobs_state_seq ON jobs(state, seq);
            """)
            db.execute("PRAGMA foreign_keys=ON")
            initialize(db)
            db.execute("""CREATE TABLE IF NOT EXISTS dependencies(
                       child TEXT PRIMARY KEY REFERENCES jobs(id), parent TEXT NOT NULL REFERENCES jobs(id))""")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA secure_delete=ON")
        return db

    def bind(self, secret):
        # The loopback secret is also the legacy id namespace. Rotating it
        # must not silently make identical requests acquire new identities.
        fingerprint = hmac.digest(secret, b"queue namespace v1", "sha256")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS namespace(slot INTEGER PRIMARY KEY, tag BLOB)")
            db.execute("INSERT OR IGNORE INTO namespace VALUES(1,?)", (fingerprint,))
            if db.execute("SELECT tag FROM namespace WHERE slot=1").fetchone()[0] != fingerprint:
                raise ValueError("Queue namespace changed")

    def blocked(self, db=None):
        if held(self.path.parent):
            return True
        if db is None:
            with closing(self.connect()) as conn:
                return self.blocked(conn)
        return db.execute("SELECT 1 FROM relay_breaker").fetchone() is not None

    def open_breaker(self, reason):
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO relay_breaker VALUES(1,?,?)", (reason, time.time()))

    def reset_breaker(self, opened):
        # Explicit operator acknowledgement after correcting the root cause.
        # Never releases a hold, a quarantined job or a delivery in doubt.
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not held(self.path.parent):
                raise ValueError("Upstream hold required")
            if not db.execute("DELETE FROM relay_breaker WHERE slot=1 AND opened=?", (opened,)).rowcount:
                raise ValueError("Breaker changed")

    def enqueue(self, job_id, digest, revision, payload, *, after=None):
        now = time.time()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("""SELECT digest,privacy_revision,phase FROM jobs
                LEFT JOIN delivery ON id=job_id WHERE id=?""", (job_id,)).fetchone()
            if existing:
                prior = db.execute("SELECT parent FROM dependencies WHERE child=?", (job_id,)).fetchone()
                if (prior[0] if prior else None) != after:
                    raise Refused(409, "Dependency changed")
                if (existing["digest"] != digest or existing["privacy_revision"] != revision
                        or existing["phase"] not in ("ready", "leased", "done", "failed")):
                    raise Refused(409, "Job identity or delivery requires review")
                return
            if db.execute("""SELECT 1 FROM delivery WHERE original_digest=?
                            AND (phase IN ('unknown','quarantined') OR reason='legacy')""",
                          (digest,)).fetchone():
                raise Refused(409, "Prior delivery requires review")
            if self.blocked(db):
                raise Refused(503, "Queue suspended")
            if after is not None:
                # Only earlier jobs may be predecessors, so cycles cannot be formed.
                parent = db.execute("""SELECT phase,reason,privacy_revision FROM jobs
                                     JOIN delivery ON id=job_id WHERE id=?""", (after,)).fetchone()
                if (not parent or parent["privacy_revision"] != revision or parent["reason"] == "legacy"
                        or parent["phase"] not in ("done", "ready", "leased")):
                    raise Refused(409, "Predecessor unavailable")
            total = db.execute("SELECT count(*) FROM delivery WHERE phase IN ('ready','leased')").fetchone()[0]
            if total >= MAX_QUEUE:
                raise Refused(429, "Background queue is full")
            db.execute("INSERT INTO jobs(id,digest,privacy_revision,payload,state,submitted_at,available_at) "
                       "VALUES(?,?,?,?,'queued',?,?)", (job_id, digest, revision, payload, now, now))
            db.execute("INSERT INTO delivery VALUES(?,'ready','new',NULL,?,?)", (job_id, digest, revision))

            if after is not None:
                db.execute("INSERT INTO dependencies VALUES(?,?)", (job_id, after))

    def claim(self):
        now = time.time()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self.blocked(db):
                return None
            db.execute("""UPDATE delivery SET phase='quarantined',reason='dependency'
                WHERE phase='ready' AND job_id IN (
                  SELECT child FROM dependencies JOIN delivery p ON parent=p.job_id
                  JOIN jobs j ON j.id=parent WHERE p.phase IN ('unknown','quarantined','failed')
                  OR (p.phase='expired' AND j.state!='done'))""")
            row = db.execute("""SELECT j.*,d.original_digest,d.original_scope FROM jobs j
                JOIN delivery d ON j.id=d.job_id WHERE state='queued' AND phase='ready'
                AND available_at<=? AND NOT EXISTS (
                  SELECT 1 FROM dependencies x WHERE x.child=j.id AND NOT EXISTS (
                    SELECT 1 FROM delivery p JOIN jobs prior ON prior.id=p.job_id
                    WHERE p.job_id=x.parent AND prior.state='done' AND prior.response_status=200
                    AND prior.privacy_revision=j.privacy_revision AND p.phase IN ('done','expired')))
                ORDER BY available_at,seq LIMIT 1""", (now,)).fetchone()
            if row is None:
                return None
            if (row["attempts"] >= MAX_TRIES or now - row["submitted_at"] > MAX_AGE
                    or row["digest"] != row["original_digest"] or not isinstance(row["payload"], bytes)
                    or hashlib.sha256(row["payload"]).hexdigest() != row["digest"]
                    or row["privacy_revision"] != row["original_scope"]):
                db.execute("UPDATE delivery SET phase='quarantined',reason='limits_or_identity' WHERE job_id=?",
                           (row["id"],))
                return None
            token = os.urandom(16).hex()
            db.execute("UPDATE delivery SET phase='leased',lease=? WHERE job_id=?", (token, row["id"]))
            db.execute("UPDATE jobs SET state='running', attempts=attempts+1 WHERE id=?", (row["id"],))
            return dict(row) | {"attempts": row["attempts"] + 1, "lease": token}

    def authorize_send(self, row):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self.blocked(db):
                return False
            return bool(db.execute("""UPDATE delivery SET reason='sending' WHERE job_id=?
                AND phase='leased' AND lease=? AND reason!='sending' AND original_digest=?
                AND original_scope=?""", (row["id"], row["lease"], hashlib.sha256(row["payload"]).hexdigest(),
                                          row["privacy_revision"])).rowcount)

    def resolve(self, row, phase, reason, *, code=None, response=None, delay=0, trip=False):
        now = time.time()
        if phase == "ready" and (row["attempts"] >= MAX_TRIES or now + delay - row["submitted_at"] >= MAX_AGE):
            phase, reason = "quarantined", "exhausted"
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("""UPDATE delivery SET phase=?,reason=?,lease=NULL
                                WHERE job_id=? AND phase='leased' AND lease=?""",
                              (phase, reason, row["id"], row["lease"])).rowcount:
                return False
            if trip:
                db.execute("INSERT OR IGNORE INTO relay_breaker VALUES(1,?,?)", (reason, now))
            if phase == "ready":
                db.execute("UPDATE jobs SET state='queued', available_at=? WHERE id=?", (now + delay, row["id"]))
            elif phase in ("done", "failed"):
                db.execute("""UPDATE jobs SET state=?,response_status=?,response=?,finished_at=?,payload=NULL
                              WHERE id=?""", (phase, code, response, now, row["id"]))
            else:
                db.execute("UPDATE jobs SET state='failed',response_status=? WHERE id=?", (code, row["id"]))
            return True

    def get(self, job_id):
        with closing(self.connect()) as db:
            return db.execute("""SELECT id,state,privacy_revision,attempts,response_status,response,phase
                               FROM jobs LEFT JOIN delivery ON job_id=id WHERE id=?""", (job_id,)).fetchone()

    def status(self):
        with closing(self.connect()) as db:
            counts = dict(db.execute("SELECT phase,count(*) FROM delivery GROUP BY phase"))
            earliest = db.execute("""SELECT min(submitted_at) FROM jobs JOIN delivery ON job_id=id
                                     WHERE phase IN ('ready','leased')""").fetchone()[0]
            circuit = db.execute("SELECT reason,opened FROM relay_breaker").fetchone()
            return {"states": counts, "held": held(self.path.parent),
                    "breaker": dict(circuit) if circuit else None,
                    "oldest_pending_seconds": round(max(time.time() - earliest, 0), 2) if earliest else 0}

    def prune(self):
        # Retire only new cached replies. Keep idempotency tombstones indefinitely.
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""UPDATE delivery SET phase='expired' WHERE reason!='legacy'
                AND phase IN ('done','failed') AND job_id IN
                (SELECT id FROM jobs WHERE finished_at < ?)""", (time.time() - self.replay_seconds,))
            db.execute("UPDATE jobs SET response=NULL WHERE response IS NOT NULL AND id IN "
                       "(SELECT job_id FROM delivery WHERE phase='expired')")


class Upstream:
    def __init__(self, settings, approved_https_host=None):
        import httpx
        base = settings["base_url"].rstrip("/")
        url = urlsplit(base)
        local = url.scheme == "http" and url.hostname == "127.0.0.1" and url.port is not None
        approved = approved_https_host
        secure = (url.scheme == "https" and approved and url.hostname == approved
                 and re.fullmatch(r"[a-z0-9.-]+", approved) and url.port in (None, 443))
        if (not (local or secure) or url.path not in ("/openchronicle/v1", "/v1") or url.username
                or url.password or url.query or url.fragment):
            raise ValueError("Unexpected inference upstream")
        self.base = base
        self.headers = {"Authorization": "Bearer " + settings["key"], "Content-Type": "application/json"}
        if settings.get("proof"):
            self.headers["X-PA-Agent-Proof"] = settings["proof"]
        self.http = httpx.Client(verify=True, proxy=settings.get("proxy"), trust_env=False,
                                 follow_redirects=False, timeout=httpx.Timeout(360, connect=12))

    def request(self, path, payload=None, key=None):
        if payload is None:
            response = self.http.get(self.base + path, headers=self.headers, timeout=10)
        else:
            response = self.http.post(self.base + path, headers={**self.headers, "Idempotency-Key": key}, content=payload)
        wait = response.headers.get("Retry-After", "0")
        if wait.isascii() and wait.isdigit() and len(wait) < 12:
            delay = int(wait)
        else:
            try:
                delay = max(0, parsedate_to_datetime(wait).timestamp() - time.time())
            except (ValueError, OverflowError, TypeError, OSError):
                delay = MAX_AGE
        return response.status_code, response.content, delay


class Service:
    def __init__(self, store, upstream, revision, secret, wait_seconds, retry_min):
        self.store, self.upstream, self.revision = store, upstream, revision
        self.secret = secret
        store.bind(secret)
        self.wait_seconds, self.retry_min = wait_seconds, retry_min
        self.changed = threading.Condition()
        self.stopping = threading.Event()

    def notify(self):
        with self.changed:
            self.changed.notify_all()

    def current_revision(self):
        try:
            scope = self.revision()
            if not SCOPE_FORMAT.fullmatch(scope):
                raise ValueError()
            return scope
        except Exception:
            raise Refused(503, "OpenChronicle privacy settings are temporarily unavailable") from None

    def submit(self, supplied_key, rev, payload, *, after=None):
        if not SCOPE_FORMAT.fullmatch(rev or "") or rev != self.current_revision():
            raise Refused(409, "OpenChronicle privacy settings changed. Rebuild this request before retrying")
        if not KEY_FORMAT.fullmatch(supplied_key or ""):
            raise Refused(400, "Stable OpenChronicle job key is required")
        digest = hashlib.sha256(payload).hexdigest()
        job_id = hmac.digest(self.secret, supplied_key.encode(), "sha256").hex()
        self.store.enqueue(job_id, digest, rev, payload, after=after)
        self.notify()
        return job_id

    def visible(self, job_id):
        row = self.store.get(job_id)
        if row is None:
            raise Refused(404, "Queue job not found")
        if row["phase"] not in ("ready", "leased", "done", "failed"):
            raise Refused(409, "Prior delivery requires review")
        if row["privacy_revision"] != self.current_revision():
            raise Refused(409, "OpenChronicle privacy settings changed. Rebuild this request before retrying")
        return row

    def process(self, row):
        import httpx

        def finish(*args, **options):
            self.store.resolve(row, *args, **options)

        def retry(reason, minimum=0):
            base = min(300, max(1, self.retry_min) * 2 ** (row["attempts"] - 1))
            finish("ready", reason, delay=max(minimum, base + random.uniform(0, base / 4)))

        try:
            if self.stopping.is_set() or row["privacy_revision"] != self.current_revision():
                return finish("quarantined", "scope_or_shutdown")
        except Refused:
            return finish("quarantined", "privacy_unavailable", trip=True)
        if not self.store.authorize_send(row):
            return finish("quarantined", "send_blocked")
        try:
            status, body, wait = self.upstream.request("/chat/completions", row["payload"], row["id"])
        except (httpx.ConnectTimeout, httpx.ConnectError, httpx.PoolTimeout):
            return retry("not_connected")
        except Exception:
            return finish("unknown", "transport")
        if status in (401, 403):
            return finish("quarantined", "authorization", code=status, trip=True)
        try:
            if row["privacy_revision"] != self.current_revision():
                return finish("unknown", "scope_changed", code=status)
        except Refused:
            return finish("unknown", "privacy_unavailable", code=status, trip=True)
        if status == 429:
            return retry("rate_limited", wait)
        if status in (400, 404, 413, 422):
            return finish("failed", "rejected", code=status, response=error("Inference rejected request"))
        if status != 200 or len(body) > MAX_BODY:
            return finish("unknown", "unconfirmed", code=status)
        try:
            parsed = json.loads(body)
            if not isinstance(parsed["choices"], list) or not isinstance(parsed["choices"][0]["message"], dict):
                raise ValueError()
        except (KeyError, IndexError, TypeError, ValueError):
            return finish("unknown", "invalid_result", code=status)
        finish("done", "confirmed", code=200, response=body)

    def worker(self):
        next_cleanup = 0
        while not self.stopping.is_set():
            if time.monotonic() >= next_cleanup:
                self.store.prune()
                next_cleanup = time.monotonic() + 60
            if self.store.blocked():
                self.stopping.wait(0.25)
                continue
            row = self.store.claim()
            if row is not None:
                self.process(row)
                self.notify()
                continue
            with self.changed:
                self.changed.wait(0.25)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 12

    def log_message(self, *_):
        pass

    def setup(self):
        self.request.settimeout(self.timeout)
        super().setup()

    @property
    def service(self):
        return self.server.service

    def reply(self, code, body, job_id=None, retry=None):
        self.close_connection = True
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            if job_id:
                self.send_header("X-PA-Job-ID", job_id)
            if retry:
                self.send_header("Retry-After", str(retry))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def authorize(self):
        supplied = self.headers.get("Authorization", "").removeprefix("Bearer ")
        if not self.headers.get("Authorization", "").startswith("Bearer ") or not hmac.compare_digest(
                supplied.encode(), self.service.secret):
            raise Refused(401, "OpenChronicle queue credential required")

    def do_GET(self):
        try:
            self.authorize()
            if self.path == "/health":
                self.reply(200, encode(self.service.store.status()))
            elif self.path == "/v1/models":
                import httpx
                try:
                    if self.service.store.blocked():
                        raise Refused(503, "Queue suspended")
                    code, body, _ = self.service.upstream.request("/models")
                    if code in (401, 403):
                        self.service.store.open_breaker("authorization")
                except httpx.RequestError:
                    code, body = 503, None
                if code != 200:
                    raise Refused(503, "Inference engine is warming up or temporarily unavailable")
                self.reply(200, body)
            elif self.path.startswith("/v1/queue/jobs/") and KEY_FORMAT.fullmatch(self.path.rsplit("/", 1)[-1]):
                job_id = self.path.rsplit("/", 1)[-1]
                row = self.service.visible(job_id)
                payload = {k: row[k] for k in ("id", "state", "attempts", "response_status")}
                if row["response"] is not None:
                    payload["result"] = json.loads(row["response"])
                self.reply(200, encode(payload), job_id)
            else:
                raise Refused(404, "Unknown queue endpoint")
        except Refused as exc:
            self.reply(exc.status, error(str(exc)))

    def do_POST(self):
        try:
            self.authorize()
            if self.path not in ("/v1/chat/completions", "/v1/queue/jobs"):
                raise Refused(404, "Unknown queue endpoint")
            n = int(self.headers.get("Content-Length", "-1"))
            if not 0 < n <= MAX_BODY:
                raise Refused(413, "Request body outside the allowed size")
            payload = json.loads(self.rfile.read(n))
            if not isinstance(payload, dict) or payload.get("model") != "pa-agent" or not isinstance(payload.get("messages"), list):
                raise Refused(400, "Expected pa-agent and a messages array")
            if payload.get("stream", False) is not False:
                raise Refused(400, "The OpenChronicle offline queue uses non-streaming completions")
            revision = self.headers.get("X-OC-Privacy-Revision", "")
            job_id = self.service.submit(self.headers.get("Idempotency-Key", ""), revision, encode(payload),
                                         after=self.headers.get("X-OC-After-Job"))
            if self.path == "/v1/queue/jobs":
                self.reply(202, encode({"id": job_id}), job_id)
                return
            end = time.monotonic() + self.service.wait_seconds
            while True:
                row = self.service.visible(job_id)
                if row["response"] is not None:
                    self.reply(row["response_status"], row["response"], job_id)
                    return
                remaining = end - time.monotonic()
                if remaining <= 0:
                    self.reply(503, error("Background job retained. Retry with the same job key"), job_id, 5)
                    return
                with self.service.changed:
                    self.service.changed.wait(min(remaining, 0.5))
        except Refused as exc:
            self.reply(exc.status, error(str(exc)))
        except (ValueError, TypeError):
            self.reply(400, error("Invalid OpenAI request"))


def scope_revision(config_path):
    from openchronicle import content_privacy, privacy_scope
    from openchronicle.config import load
    if not config_path.is_file():
        raise ValueError("OpenChronicle configuration is unavailable")
    from openchronicle import paths
    if config_path.resolve() != (paths.root() / "config.toml").resolve():
        raise ValueError("Scope must belong to the configured root")
    cfg = load(config_path)
    return privacy_scope.load().revision if content_privacy.enabled(cfg) else "off"


def serve(args):
    private_dir(args.state)
    guard = (args.state / "worker.lock").open("a+")
    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    credentials = json.loads(private_file(args.credentials))
    secret = credentials["local_token"].encode()
    if len(secret) < 32 or len(credentials["key"]) < 16:
        raise ValueError("The loopback and upstream credentials must be provisioned")
    store = Store(args.state, args.replay_seconds)
    upstream = Upstream(credentials, args.approved_https_host)
    service = Service(store, upstream, lambda: scope_revision(args.openchronicle_config),
                      secret, args.wait_seconds, args.retry_min_seconds)
    # Fail fast on unavailable privacy configuration before accepting any work.
    service.current_revision()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.daemon_threads = True
    server.service = service
    def stop(_signal, _frame):
        service.stopping.set()
        service.notify()
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    print(f"OpenChronicle inference queue listening on 127.0.0.1:{server.server_address[1]}", flush=True)

    def worker_main():
        try:
            service.worker()
        except Exception as exc:
            # A supervisor must restart the worker; a healthy listener must not hide a dead queue.
            print(f"Queue worker stopped ({type(exc).__name__})", file=sys.stderr, flush=True)
            os._exit(1)

    worker = threading.Thread(target=worker_main, daemon=True)
    worker.start()
    try:
        server.serve_forever()
    finally:
        service.stopping.set()
        service.notify()
        server.server_close()
        worker.join(5)
        if worker.is_alive():
            # Keep the exclusive lock until the process exits. Interrupted leases are never replayed.
            os._exit(0)
        upstream.http.close()
        guard.close()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--openchronicle-config", type=Path, required=True)
    parser.add_argument("--approved-https-host", help="Exact independently approved HTTPS host")
    parser.add_argument("--port", type=int, default=18747)
    parser.add_argument("--wait-seconds", type=float, default=180)
    parser.add_argument("--retry-min-seconds", type=float, default=5)
    parser.add_argument("--replay-seconds", type=int, default=3600)
    args = parser.parse_args()
    if not (0 <= args.port <= 65535 and args.wait_seconds > 0 and args.retry_min_seconds > 0 and args.replay_seconds > 0):
        parser.error("Invalid port or durations")
    try:
        serve(args)
    except (KeyError, OSError, ValueError, Refused) as exc:
        print(f"Queue startup failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
