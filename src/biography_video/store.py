from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from typing import Any


class BudgetExceeded(RuntimeError):
    pass


class SubmissionUnknown(RuntimeError):
    pass


class QualityFailed(RuntimeError):
    pass


def canonical(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def digest(data: Any) -> str:
    return hashlib.sha256(canonical(data).encode()).hexdigest()


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_json(path: Path, data: Any):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)


def units(value: Decimal | str) -> int:
    return int((Decimal(value) * 1_000_000).to_integral_value(rounding=ROUND_CEILING))


class Store:
    """One transaction reserves the job and its cost ceiling; all attempts remain charged.

    We retain reservation amounts conservatively until externally reconciled. These
    amounts are estimates, never claimed to be provider invoices.
    """
    def __init__(self, path: Path, budget: Decimal):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.budget = units(budget)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            fingerprint TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL,
            reserved INTEGER NOT NULL, remote_id TEXT, result TEXT, error TEXT,
            updated TEXT NOT NULL)""")
        self.db.commit()

    def close(self):
        self.db.close()

    def get(self, key: str) -> dict | None:
        r = self.db.execute("SELECT * FROM jobs WHERE fingerprint=?", (key,)).fetchone()
        return dict(r) if r else None

    def reserve(self, key: str, name: str, cost: Decimal) -> dict:
        amount = units(cost)
        if amount < 0:
            raise ValueError("负数费用")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            old = self.get(key)
            if old:
                self.db.commit()
                return old
            used = self.db.execute("SELECT COALESCE(SUM(reserved),0) FROM jobs").fetchone()[0]
            if used + amount > self.budget:
                raise BudgetExceeded("预算不足，未发起新的收费请求")
            self.db.execute("INSERT INTO jobs VALUES (?,?, 'RESERVED', ?,NULL,NULL,NULL,?)",
                            (key, name, amount, self.now()))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        return self.get(key)

    @staticmethod
    def now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def transition(self, key: str, status: str, *, remote_id=None, result=None, error=None):
        allowed = {
            "RESERVED": {"SUBMITTING"},
            "SUBMITTING": {"PENDING", "SUCCEEDED", "UNKNOWN", "FAILED"},
            "PENDING": {"SUCCEEDED", "FAILED"},
            "UNKNOWN": {"PENDING", "FAILED"},
            "FAILED": set(), "SUCCEEDED": set(),
        }
        self.db.execute("BEGIN IMMEDIATE")
        try:
            old = self.get(key)
            if old is None or status not in allowed[old["status"]]:
                raise ValueError("非法任务状态迁移")
            self.db.execute("""UPDATE jobs SET status=?,remote_id=COALESCE(?,remote_id),
                result=COALESCE(?,result),error=?,updated=? WHERE fingerprint=?""",
                (status, remote_id, canonical(result) if result is not None else None,
                 error, self.now(), key))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def recover_crashes(self):
        self.db.execute("UPDATE jobs SET status='UNKNOWN',error='process_interrupted',updated=? WHERE status='SUBMITTING'", (self.now(),))
        self.db.commit()

    def summary(self) -> dict:
        rows = self.db.execute("SELECT name,status,COUNT(*) count,SUM(reserved) reserved FROM jobs GROUP BY name,status").fetchall()
        return {"budget_usd": str(Decimal(self.budget)/1_000_000),
                "reserved_upper_bound_usd": str(Decimal(sum(r["reserved"] for r in rows))/1_000_000),
                "cost_basis": "configured_upper_bounds_not_invoices",
                "jobs": [dict(r) for r in rows]}
