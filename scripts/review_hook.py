"""Private, signed wake-up and completion notification for the GitHub review queue."""

import asyncio
import base64
import ipaddress
import json
import re
import time

from aiohttp import web
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.serialization import load_pem_public_key

from scripts import review_worker as worker
from scripts.review_journal import exchange

TAILNET = ipaddress.ip_network("100.64.0.0/10")


def notify(repo, operator, comment_id, job):
    # Only GitHub can supply the body, operator and issue number.
    comment = worker.api(repo, f"issues/comments/{comment_id}")
    marker = f"<!-- babysitpr:v2 {job} "
    if comment["id"] != comment_id or comment["user"]["login"] != operator or marker not in comment["body"]:
        raise ValueError("Mismatched GitHub request")
    if comment["body"].startswith(marker + "requested "):
        worker.process(repo, operator, comment)


def application():
    app = web.Application(client_max_size=4 * 1024 * 1024)
    active = {}

    async def wake(request):
        if request.remote != "127.0.0.1" and ipaddress.ip_address(request.remote) not in TAILNET:
            raise web.HTTPForbidden()
        if request.path == "/review" and (request.content_length or 0) > 2048:
            raise web.HTTPBadRequest()
        raw = await request.read()
        try:
            identity = request.headers["X-Babysit-Client"]
            if not re.fullmatch(r"[a-f0-9]{64}", identity):
                raise ValueError("Invalid client ID")
            key = load_pem_public_key((worker.HOME / "clients" / f"{identity}.pub").read_bytes())
            signature = base64.b64decode(request.headers["X-Babysit-Signature"], validate=True)
            key.verify(signature, raw)
            body = json.loads(raw)
            if type(body["time"]) is not int or abs(time.time() - body["time"]) > 60:
                raise ValueError("Expired")
        except (ValueError, KeyError, TypeError, InvalidSignature, FileNotFoundError):
            raise web.HTTPForbidden() from None
        if request.path == "/journal":
            return await asyncio.to_thread(exchange, identity, body)
        if body.get("ping") is True:
            return web.Response(text="pong")
        repo, cid, job = body.get("repo"), body.get("comment"), body.get("job")
        if (
            not isinstance(repo, str)
            or type(cid) is not int
            or cid < 1
            or not isinstance(job, str)
            or not re.fullmatch(r"[a-f0-9]{64}", job)
        ):
            raise web.HTTPBadRequest()
        operator = worker.repositories().get(repo)
        if not operator:
            raise web.HTTPForbidden()
        identity = (repo, cid, job)
        if identity not in active:
            if len(active) >= 32:
                raise web.HTTPTooManyRequests()
            task = asyncio.create_task(asyncio.to_thread(notify, repo, operator, cid, job))
            active[identity] = task

            def finish(done):
                active.pop(identity, None)
                if not done.cancelled() and done.exception():
                    print(
                        f"Notification failed for {repo} comment {cid}: {type(done.exception()).__name__}", flush=True
                    )

            task.add_done_callback(finish)
        task = active[identity]
        response = web.StreamResponse(headers={"Content-Type": "text/plain", "Cache-Control": "no-store"})
        await response.prepare(request)
        # The job continues after a client disconnect. A reconnect joins it.
        while not task.done():
            await response.write(b"waiting\n")
            await asyncio.wait([task], timeout=10)
        await response.write_eof(b"fallback\n" if task.exception() else b"done\n")
        return response

    app.router.add_post("/review", wake)
    app.router.add_post("/journal", wake)
    return app


async def serve():
    settings = json.loads((worker.HOME / "hook.json").read_text())
    address = settings["listen"]
    if ipaddress.ip_address(address) not in TAILNET:
        raise ValueError("Use a Tailscale IPv4 address")
    runner = web.AppRunner(application(), access_log=None)
    await runner.setup()
    try:
        # Keep local implementation sessions working while Tailscale reconnects.
        await web.TCPSite(runner, "127.0.0.1", 8765).start()
        while True:
            site = web.TCPSite(runner, address, 8765)
            try:
                await site.start()
                break
            except OSError as error:
                await site.stop()
                print(f"Tailnet listener unavailable: {error}", flush=True)
                await asyncio.sleep(10)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(serve())
