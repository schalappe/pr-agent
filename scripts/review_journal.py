"""One private, versioned checkpoint and a renewable conductor lease per repository and PR."""

import base64
import json
import re
import sqlite3
import time

from aiohttp import web
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from scripts import review_worker as worker

LEASE_SECONDS = 300


def exchange(client, body):
    repo, number = body.get("repo"), body.get("number")
    session, nonce = body.get("session"), body.get("nonce")
    op = body.get("op")
    if (
        body.get("channel") != "journal-v1"
        or not isinstance(repo, str)
        or repo not in worker.repositories()
        or type(number) is not int
        or number < 1
        or not all(isinstance(s, str) and re.fullmatch("[a-f0-9]{32}", s) for s in (session, nonce))
        or op not in ("claim", "renew", "save", "release")
    ):
        raise web.HTTPBadRequest()
    owner = client + "/" + session
    key = f"{repo}#{number}"
    now = int(time.time())
    db = sqlite3.connect(worker.HOME / "journal.db")
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS journals (target TEXT PRIMARY KEY, owner TEXT, "
            "expires INTEGER, revision INTEGER, snapshot TEXT)"
        )
        db.execute("CREATE TABLE IF NOT EXISTS seen (nonce TEXT PRIMARY KEY, expires INTEGER)")
        db.execute("DELETE FROM seen WHERE expires < ?", (now,))
        if not db.execute("INSERT OR IGNORE INTO seen VALUES (?, ?)", (nonce, now + 130)).rowcount:
            raise web.HTTPConflict(text="Already processed")
        db.execute("INSERT OR IGNORE INTO journals VALUES (?, '', 0, 0, NULL)", (key,))
        active, expires, revision, snapshot = db.execute(
            "SELECT owner, expires, revision, snapshot FROM journals WHERE target=?", (key,)
        ).fetchone()
        if op == "claim":
            if active != owner and expires > now:
                raise web.HTTPConflict(text=f"Another conductor owns this PR for up to {expires - now}s")
        # The current owner can renew after a long check only if nobody took over.
        elif active != owner or revision != body.get("revision"):
            raise web.HTTPConflict(text="Expired or stale session. Claim and inspect the latest checkpoint.")
        if op in ("save", "release"):
            snapshot = body.get("snapshot")
            if not isinstance(snapshot, str) or not snapshot:
                raise web.HTTPBadRequest()
            revision += 1
        if op == "release":
            owner = ""
        expires = now + LEASE_SECONDS if owner else 0
        db.execute(
            "UPDATE journals SET owner=?,expires=?,revision=?,snapshot=? WHERE target=?",
            (owner, expires, revision, snapshot, key),
        )
        payload = json.dumps(
            dict(
                channel="journal-response-v1",
                nonce=nonce,
                revision=revision,
                snapshot=snapshot if op == "claim" else None,
            )
        ).encode()
        signer = load_pem_private_key((worker.HOME / "signing.pem").read_bytes(), password=None)
        signature = base64.b64encode(signer.sign(payload)).decode()
        db.commit()
        return web.Response(
            body=payload,
            content_type="application/json",
            headers={"X-Babysit-Receipt": signature, "Cache-Control": "no-store"},
        )
    finally:
        db.close()
