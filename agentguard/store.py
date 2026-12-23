import contextlib
import hashlib
import hmac
import json
import time

from psycopg2.extras import RealDictCursor

from app.database import engine
from merchant_sdk import require


@contextlib.contextmanager
def transaction():
    connection = engine.raw_connection()
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as db:
            db.execute("SET LOCAL lock_timeout='10s'")
            yield db
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def one(db, sql, *args):
    db.execute(sql, args)
    return db.fetchone()


class Audit:
    def __init__(self, key):
        require(len(key) >= 32, "weak_mac")
        self.key = key

    def tag(self, prev, seq, tenant, event):
        return hmac.new(
            self.key, json.dumps([prev, seq, tenant, event]).encode(), hashlib.sha256
        ).hexdigest()

    def record(self, db, actor, what, **details):
        tenant = actor.tenant
        db.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("audit/" + tenant,))
        prev = one(
            db,
            "SELECT seq,tag FROM ag_audit WHERE tenant=%s ORDER BY seq DESC LIMIT 1",
            tenant,
        ) or dict(seq=0, tag="")
        seq = prev["seq"] + 1
        event = json.dumps(
            dict(
                ts=time.time_ns(),
                actor=actor.id,
                role=actor.role,
                event=what,
                **details,
            ),
            sort_keys=True,
        )
        db.execute(
            "INSERT INTO ag_audit VALUES(%s,%s,%s,%s)",
            (tenant, seq, event, self.tag(prev["tag"], seq, tenant, event)),
        )

    def verify(self, tenant, checkpoint=None):
        seq, prev = 0, ""
        with transaction() as db:
            db.execute("SELECT * FROM ag_audit WHERE tenant=%s ORDER BY seq", (tenant,))
            for row in db:
                i, tag = row["seq"], row["tag"]
                require(
                    i == seq + 1
                    and hmac.compare_digest(
                        tag, self.tag(prev, i, tenant, row["event"])
                    ),
                    "audit_corrupt",
                )
                if checkpoint and checkpoint["seq"] == i:
                    require(tag == checkpoint["tag"], "checkpoint_mismatch")
                seq, prev = i, tag
        require(not checkpoint or seq >= checkpoint["seq"], "audit_truncated")
        return dict(seq=seq, tag=prev)
