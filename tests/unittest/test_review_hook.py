import asyncio
import base64
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scripts import review_hook as hook
from scripts import review_worker as worker


@pytest.mark.asyncio
async def test_authentication_coalescing_and_notification(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "HOME", tmp_path)
    (tmp_path / "repos").write_text("owner/app user\n")
    key = Ed25519PrivateKey.generate()
    clients = tmp_path / "clients"
    clients.mkdir()
    client_id = "1" * 64
    (clients / f"{client_id}.pub").write_bytes(
        key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    job = "e" * 64
    calls = []
    release = threading.Event()

    def notify(*args):
        calls.append(args)
        assert release.wait(5)

    monkeypatch.setattr(hook, "notify", notify)
    async with TestClient(TestServer(hook.application())) as client:

        async def post(**extra):
            raw = json.dumps(
                dict({"repo": "owner/app", "comment": 42, "job": job, "time": int(time.time())}, **extra)
            ).encode()
            headers = {"X-Babysit-Client": client_id, "X-Babysit-Signature": base64.b64encode(key.sign(raw)).decode()}
            return await client.post("/review", data=raw, headers=headers)

        assert (await client.post("/review", data=b"{}")).status == 403
        assert (await post(time=0)).status == 403
        assert (await post(repo="other/app")).status == 403
        assert (await post(comment=-5)).status == 400
        assert await (await post(ping=True)).text() == "pong"
        first, second = await asyncio.gather(post(), post())
        assert await first.content.readline() == b"waiting\n"
        release.set()
        assert (await first.text()).endswith("done\n")
        assert (await second.text()).endswith("done\n")
        assert calls == [("owner/app", "user", 42, job)]


def test_hook_reloads_author_and_job_from_github(monkeypatch):
    job = "a" * 64
    row = {"id": 3, "user": {"login": "someone"}, "body": f"<!-- babysitpr:v2 {job} requested abc -->"}
    monkeypatch.setattr(worker, "api", lambda *_: row)
    calls = []
    monkeypatch.setattr(worker, "process", lambda *args: calls.append(args))
    with pytest.raises(ValueError):
        hook.notify("o/r", "operator", 3, job)
    row["user"]["login"] = "operator"
    with pytest.raises(ValueError):
        hook.notify("o/r", "operator", 3, "b" * 64)
    hook.notify("o/r", "operator", 3, job)
    assert calls == [("o/r", "operator", row)]


@pytest.mark.parametrize("slots", [2, 5])
def test_parallel_pr_limit_and_serialization(tmp_path, monkeypatch, slots):
    monkeypatch.setenv("BABYSIT_REVIEW_SLOTS", str(slots))
    monkeypatch.setattr(worker, "HOME", tmp_path)
    lock = threading.Lock()
    group = threading.Barrier(slots)
    active = set()

    def task(n, sync):
        with worker.capacity("o/r", n):
            with lock:
                assert len(active) < slots and n not in active
                active.add(n)
            if sync:
                group.wait(3)
            time.sleep(0.02)
            with lock:
                active.remove(n)

    with ThreadPoolExecutor(max_workers=slots + 3) as pool:
        first = [pool.submit(task, n, True) for n in range(slots)]
        jobs = [pool.submit(task, n, False) for n in (1, slots, 0)]
        for future in [*first, *jobs]:
            future.result()


@pytest.mark.asyncio
async def test_two_conductors_transfer_checkpoint_and_fence_stale_requests(tmp_path, monkeypatch):
    from uuid import uuid4

    from scripts import review_journal

    monkeypatch.setattr(worker, "HOME", tmp_path)
    (tmp_path / "repos").write_text("owner/app user\n")
    key = Ed25519PrivateKey.generate()
    (tmp_path / "signing.pem").write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    clients = tmp_path / "clients"
    clients.mkdir()
    client_key = Ed25519PrivateKey.generate()
    client_id = "2" * 64
    (clients / f"{client_id}.pub").write_bytes(
        client_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    one, two = uuid4().hex, uuid4().hex
    async with TestClient(TestServer(hook.application())) as client:

        async def post(session, op, status=200, **extra):
            data = dict(
                channel="journal-v1",
                session=session,
                nonce=uuid4().hex,
                op=op,
                repo="owner/app",
                number=12,
                time=int(time.time()),
            )
            data.update(extra)
            raw = json.dumps(data).encode()
            headers = {
                "X-Babysit-Client": client_id,
                "X-Babysit-Signature": base64.b64encode(client_key.sign(raw)).decode(),
            }
            result = await client.post("/journal", headers=headers, data=raw)
            assert result.status == status
            if status == 200:
                key.public_key().verify(base64.b64decode(result.headers["X-Babysit-Receipt"]), await result.read())
                response = await result.json()
                assert response["nonce"] == data["nonce"]
                return response

        assert (await client.post("/journal", data=b"{}")).status == 403
        await post(one, "claim", 400, repo="other/app")
        nonce = uuid4().hex
        assert (await post(one, "claim", nonce=nonce))["revision"] == 0
        await post(one, "claim", 409, nonce=nonce)
        await post(two, "claim", 409)
        snapshot = "z" * 32000
        assert (await post(one, "save", revision=0, snapshot=snapshot))["revision"] == 1
        await post(one, "save", 409, revision=0, snapshot="stale")
        await post(one, "release", revision=1, snapshot=snapshot)
        restored = await post(two, "claim")
        assert restored["snapshot"] == snapshot and restored["revision"] == 2
        await post(one, "renew", 409, revision=2)
        monkeypatch.setattr(review_journal, "LEASE_SECONDS", 0)
        await post(two, "renew", revision=2)
        assert (await post(one, "claim"))["snapshot"] == snapshot
        await post(two, "save", 409, revision=2, snapshot="stale")
