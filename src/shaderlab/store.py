"""Persistent evidence store: SQLite metadata + content-addressed artifacts.

Artifacts are immutable and addressed by ``sha256:<hex>``. Runs, test cases,
experiments and hypotheses live in SQLite so an agent can resume work after a
context reset. Failed runs and rejected hypotheses are stored like any other.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .errors import E_INPUT, E_NOT_FOUND, ShaderLabError

SCHEMA_VERSION = 1

_DDL = """
CREATE TABLE IF NOT EXISTS artifacts(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, size INTEGER NOT NULL,
  created TEXT NOT NULL, meta TEXT);
CREATE TABLE IF NOT EXISTS testcases(
  id TEXT PRIMARY KEY, title TEXT, origin_kind TEXT, artifact TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY, tool TEXT NOT NULL, created TEXT NOT NULL,
  testcase_id TEXT, experiment_id TEXT, parent_id TEXT,
  verdict TEXT, summary TEXT, config_key TEXT, record TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS runs_config ON runs(config_key);
CREATE INDEX IF NOT EXISTS runs_testcase ON runs(testcase_id);
CREATE INDEX IF NOT EXISTS runs_experiment ON runs(experiment_id);
CREATE TABLE IF NOT EXISTS experiments(
  id TEXT PRIMARY KEY, title TEXT NOT NULL, question TEXT, status TEXT NOT NULL,
  created TEXT NOT NULL, updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hypotheses(
  id TEXT PRIMARY KEY, experiment_id TEXT NOT NULL, statement TEXT NOT NULL,
  status TEXT NOT NULL, created TEXT NOT NULL, resolved TEXT, note TEXT, run_ids TEXT);
CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, value TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS environments(id TEXT PRIMARY KEY, created TEXT NOT NULL, data TEXT NOT NULL);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_id(prefix: str) -> str:
    """Time-sortable, collision-resistant id: <prefix>_<ms-hex><random>."""
    return f"{prefix}_{int(time.time() * 1000):011x}{secrets.token_hex(3)}"


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Store:
    def __init__(self, home: Path):
        self.home = home
        self.artifact_dir = home / "artifacts"
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: the MCP SDK runs sync tools in worker threads; callers serialise access.
        self.db = sqlite3.connect(str(home / "store.sqlite"), timeout=30.0, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise ShaderLabError(E_INPUT, f"store schema {version} is newer than this ShaderLab ({SCHEMA_VERSION})")
        self.db.executescript(_DDL)
        self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------ artifacts
    def _artifact_path(self, digest: str) -> Path:
        return self.artifact_dir / digest[:2] / digest

    def put_bytes(self, data: bytes, kind: str, meta: dict | None = None) -> str:
        digest = sha256_hex(data)
        art_id = f"sha256:{digest}"
        path = self._artifact_path(digest)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp" + secrets.token_hex(4))
            tmp.write_bytes(data)
            tmp.replace(path)
        self.db.execute(
            "INSERT OR IGNORE INTO artifacts(id, kind, size, created, meta) VALUES (?,?,?,?,?)",
            (art_id, kind, len(data), utcnow(), canonical_json(meta or {})),
        )
        return art_id

    def put_text(self, text: str, kind: str, meta: dict | None = None) -> str:
        return self.put_bytes(text.encode("utf-8"), kind, meta)

    def put_json(self, obj: Any, kind: str, meta: dict | None = None) -> str:
        return self.put_bytes(canonical_json(obj).encode("utf-8"), kind, meta)

    def resolve_artifact(self, ref: str) -> str:
        """Accept a full id or a unique prefix (>= 12 hex chars) such as sha256:1c3193cb05d1."""
        if not isinstance(ref, str) or not re.match(r"^sha256:[0-9a-f]{12,64}$", ref):
            raise ShaderLabError(E_INPUT, f"malformed artifact id {ref!r}", "artifact ids look like sha256:<12..64 hex>")
        if len(ref) == 71:
            return ref
        rows = self.db.execute("SELECT id FROM artifacts WHERE id LIKE ? LIMIT 2", (ref + "%",)).fetchall()
        if not rows:
            raise ShaderLabError(E_NOT_FOUND, f"unknown artifact {ref}")
        if len(rows) > 1:
            raise ShaderLabError(E_INPUT, f"artifact prefix {ref} is ambiguous; give more hex digits")
        return rows[0]["id"]

    def artifact_info(self, art_id: str) -> dict:
        art_id = self.resolve_artifact(art_id)
        row = self.db.execute("SELECT * FROM artifacts WHERE id=?", (art_id,)).fetchone()
        if row is None:
            raise ShaderLabError(E_NOT_FOUND, f"unknown artifact {art_id}", "artifact ids look like sha256:<64 hex>")
        return {"id": row["id"], "kind": row["kind"], "size": row["size"], "created": row["created"], "meta": json.loads(row["meta"] or "{}")}

    def get_bytes(self, art_id: str) -> bytes:
        art_id = self.resolve_artifact(art_id)
        digest = art_id[7:]
        if any(c not in "0123456789abcdef" for c in digest):
            raise ShaderLabError(E_INPUT, f"malformed artifact id {art_id!r}")
        path = self._artifact_path(digest)
        if not path.is_file():
            raise ShaderLabError(E_NOT_FOUND, f"artifact {art_id} not present on disk")
        data = path.read_bytes()
        if sha256_hex(data) != digest:
            raise ShaderLabError(E_INPUT, f"artifact {art_id} failed integrity check")
        return data

    def get_json(self, art_id: str, kinds: tuple[str, ...] | None = None) -> Any:
        if kinds is not None:
            kind = self.artifact_info(art_id)["kind"]
            if kind not in kinds:
                raise ShaderLabError(E_INPUT, f"artifact is a {kind}, expected {' or '.join(kinds)}")
        try:
            return json.loads(self.get_bytes(art_id).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ShaderLabError(E_INPUT, f"artifact {art_id[:23]} is not JSON") from exc

    # ------------------------------------------------------------ test cases
    def put_testcase(self, tc_id: str, tc: dict) -> None:
        art = self.put_json(tc, "testcase")
        row = self.db.execute("SELECT artifact FROM testcases WHERE id=?", (tc_id,)).fetchone()
        if row is not None:
            if row["artifact"] != art:
                raise ShaderLabError(E_INPUT, f"test case id collision for {tc_id}; refusing to store different content")
            return
        self.db.execute(
            "INSERT INTO testcases(id, title, origin_kind, artifact, created) VALUES (?,?,?,?,?)",
            (tc_id, tc.get("title"), (tc.get("origin") or {}).get("kind"), art, utcnow()),
        )

    def completed_runs_for_testcase(self, tc_id: str, verdicts: tuple[str, ...], limit: int = 200) -> list[dict]:
        marks = ",".join("?" * len(verdicts))
        rows = self.db.execute(
            f"SELECT record FROM runs WHERE testcase_id=? AND verdict IN ({marks}) ORDER BY created DESC LIMIT ?",
            (tc_id, *verdicts, limit),
        ).fetchall()
        return [json.loads(r["record"]) for r in rows]

    def get_testcase(self, tc_id: str) -> dict:
        row = self.db.execute("SELECT artifact FROM testcases WHERE id=?", (tc_id,)).fetchone()
        if row is None:
            raise ShaderLabError(E_NOT_FOUND, f"unknown test case {tc_id}", "create one with generate_test_case or create_test_case")
        return self.get_json(row["artifact"])  # rows are only written after admission checks

    # ------------------------------------------------------------ runs
    def insert_run(self, record: dict) -> None:
        self.db.execute(
            "INSERT INTO runs(id, tool, created, testcase_id, experiment_id, parent_id, verdict, summary, config_key, record)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                record["run_id"],
                record["tool"],
                record["created"],
                record.get("testcase_id"),
                record.get("experiment_id"),
                record.get("parent_id"),
                record.get("verdict"),
                record.get("summary"),
                record.get("config_key"),
                canonical_json(record),
            ),
        )
        if record.get("experiment_id"):
            self.touch_experiment(record["experiment_id"])

    def get_run(self, run_id: str) -> dict:
        row = self.db.execute("SELECT record FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise ShaderLabError(E_NOT_FOUND, f"unknown run {run_id}")
        return json.loads(row["record"])

    def runs_with_config(self, config_key: str, limit: int = 3) -> list[dict]:
        rows = self.db.execute(
            "SELECT id, verdict, created FROM runs WHERE config_key=? ORDER BY created DESC LIMIT ?",
            (config_key, limit),
        ).fetchall()
        return [{"run": r["id"], "verdict": r["verdict"], "created": r["created"]} for r in rows]

    def runs_for_experiment(self, exp_id: str, offset: int, limit: int) -> list[dict]:
        rows = self.db.execute(
            "SELECT id, tool, verdict, summary, testcase_id, created FROM runs WHERE experiment_id=?"
            " ORDER BY created LIMIT ? OFFSET ?",
            (exp_id, limit, offset),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_runs_for_experiment(self, exp_id: str) -> dict:
        rows = self.db.execute(
            "SELECT verdict, COUNT(*) AS n FROM runs WHERE experiment_id=? GROUP BY verdict", (exp_id,)
        ).fetchall()
        return {r["verdict"] or "none": r["n"] for r in rows}

    def run_exists(self, run_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone() is not None

    # ------------------------------------------------------------ cache
    def cache_get(self, key: str) -> Any | None:
        row = self.db.execute("SELECT value FROM cache WHERE key=?", (key,)).fetchone()
        return None if row is None else json.loads(row["value"])

    def cache_put(self, key: str, value: Any) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO cache(key, value, created) VALUES (?,?,?)", (key, canonical_json(value), utcnow())
        )

    # ------------------------------------------------------------ environments
    def put_environment(self, env_id: str, data: dict) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO environments(id, created, data) VALUES (?,?,?)", (env_id, utcnow(), canonical_json(data))
        )

    def get_environment(self, env_id: str) -> dict:
        row = self.db.execute("SELECT data FROM environments WHERE id=?", (env_id,)).fetchone()
        if row is None:
            raise ShaderLabError(E_NOT_FOUND, f"unknown environment {env_id}")
        return json.loads(row["data"])

    # ------------------------------------------------------------ experiments
    def create_experiment(self, title: str, question: str | None) -> str:
        exp_id = new_id("exp")
        now = utcnow()
        self.db.execute(
            "INSERT INTO experiments(id, title, question, status, created, updated) VALUES (?,?,?,?,?,?)",
            (exp_id, title, question, "open", now, now),
        )
        return exp_id

    def get_experiment(self, exp_id: str) -> dict:
        row = self.db.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone()
        if row is None:
            raise ShaderLabError(E_NOT_FOUND, f"unknown experiment {exp_id}")
        return dict(row)

    def touch_experiment(self, exp_id: str) -> None:
        self.db.execute("UPDATE experiments SET updated=? WHERE id=?", (utcnow(), exp_id))

    def add_hypothesis(self, exp_id: str, statement: str) -> str:
        self.get_experiment(exp_id)
        hyp_id = new_id("hyp")
        self.db.execute(
            "INSERT INTO hypotheses(id, experiment_id, statement, status, created, run_ids) VALUES (?,?,?,?,?,?)",
            (hyp_id, exp_id, statement, "open", utcnow(), "[]"),
        )
        self.touch_experiment(exp_id)
        return hyp_id

    def get_hypothesis(self, hyp_id: str) -> dict:
        row = self.db.execute("SELECT * FROM hypotheses WHERE id=?", (hyp_id,)).fetchone()
        if row is None:
            raise ShaderLabError(E_NOT_FOUND, f"unknown hypothesis {hyp_id}")
        d = dict(row)
        d["run_ids"] = json.loads(d["run_ids"] or "[]")
        return d

    def resolve_hypothesis(self, hyp_id: str, status: str, note: str | None, run_ids: Iterable[str]) -> None:
        hyp = self.get_hypothesis(hyp_id)
        self.db.execute(
            "UPDATE hypotheses SET status=?, resolved=?, note=?, run_ids=? WHERE id=?",
            (status, utcnow(), note, json.dumps(list(run_ids)), hyp_id),
        )
        self.touch_experiment(hyp["experiment_id"])

    def link_runs(self, exp_id: str, run_ids: Iterable[str]) -> int:
        """Attach unlinked runs (and the children of cited differential runs) to an experiment."""
        ids = list(run_ids)
        if not ids:
            return 0
        marks = ",".join("?" * len(ids))
        rows = self.db.execute(
            f"SELECT id, record FROM runs WHERE experiment_id IS NULL AND (id IN ({marks}) OR parent_id IN ({marks}))",
            (*ids, *ids),
        ).fetchall()
        for row in rows:
            rec = json.loads(row["record"])
            rec["experiment_id"] = exp_id
            self.db.execute("UPDATE runs SET experiment_id=?, record=? WHERE id=?", (exp_id, canonical_json(rec), row["id"]))
        if rows:
            self.touch_experiment(exp_id)
        return len(rows)

    def hypotheses_for(self, exp_id: str) -> list[dict]:
        rows = self.db.execute("SELECT * FROM hypotheses WHERE experiment_id=? ORDER BY created", (exp_id,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["run_ids"] = json.loads(d["run_ids"] or "[]")
            out.append(d)
        return out

    def search_experiments(self, query: str, limit: int) -> list[dict]:
        if not query.strip():
            rows = self.db.execute("SELECT * FROM experiments ORDER BY updated DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) | {"matched": "recent"} for r in rows]
        terms = [t for t in query.lower().split() if t][:8]
        rows = self.db.execute("SELECT * FROM experiments ORDER BY updated DESC").fetchall()
        scored = []
        for r in rows:
            hyps = self.hypotheses_for(r["id"])
            tcs = {
                row["testcase_id"]
                for row in self.db.execute("SELECT DISTINCT testcase_id FROM runs WHERE experiment_id=?", (r["id"],))
                if row["testcase_id"]
            }
            fields = {
                "title": (r["title"] or "").lower(),
                "question": (r["question"] or "").lower(),
                "hypotheses": " ".join(h["statement"] + " " + (h["note"] or "") for h in hyps).lower(),
                "testcases": " ".join(tcs).lower(),
            }
            hits = sorted({name for name, text in fields.items() for t in terms if t in text})
            score = sum(1 for t in terms for text in fields.values() if t in text)
            if score:
                scored.append((score, dict(r) | {"matched": hits}))
        scored.sort(key=lambda x: -x[0])  # stable: ties stay most-recently-updated first
        return [d for _, d in scored[:limit]]
