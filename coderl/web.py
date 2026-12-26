"""Private dashboard, review API and signed GitHub deliveries."""
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import threading

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
from urllib.parse import urlsplit

from . import __version__, github, worker
from .auth import Access
from .engine import Change
from .replay import parse_contracts
from .sources import example, fingerprint
from .store import Store

STATIC = Path(__file__).parent/"static"


async def body(request, limit=300_000):
    buf = bytearray()
    async for part in request.stream():
        if len(buf)+len(part) > limit:
            raise HTTPException(413,"Payload exceeds limit")
        buf.extend(part)
    return bytes(buf)


def decode(raw):
    try:
        obj = json.loads(raw)
        if isinstance(obj,dict):
            return obj
    except (ValueError, TypeError, RecursionError):
        pass
    raise HTTPException(400,"Expected a JSON object")


def create_app(store=None, token=None, embedded=True):
    store = store or Store()
    access = Access(token or os.environ["CODERL_TOKEN"], github.repositories(), store.locals)
    secret = os.getenv("GITHUB_WEBHOOK_SECRET","")
    if secret and len(secret) < 32:
        raise ValueError("Use a strong webhook secret with at least 32 characters")
    stop = threading.Event()

    @asynccontextmanager
    async def lifespan(app):
        if embedded:
            stop.clear()
            thread = threading.Thread(target=worker.loop,args=(store,stop),daemon=True)
            thread.start()
        yield
        stop.set()
        if embedded:
            thread.join(4)

    app = FastAPI(title="CodeRL++", version=__version__, docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    hosts = ["localhost","127.0.0.1","testserver"]
    if access.url:
        hosts.append(urlsplit(access.url).hostname)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)

    @app.middleware("http")
    async def protect(request, call_next):
        if (request.method not in ("GET","HEAD") and request.url.path != "/api/github/events"
                and request.headers.get("X-CodeRL") != "1" and not request.headers.get("Authorization","").startswith("Bearer ")):
            return JSONResponse({"detail":"Missing X-CodeRL header"},403)
        response = await call_next(request)
        response.headers.update({"Cache-Control":"no-store","X-Content-Type-Options":"nosniff",
            "Referrer-Policy":"no-referrer", "Content-Security-Policy":"default-src 'self'; "
            "frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'"})
        return response

    @app.get("/")
    def home():
        return FileResponse(STATIC/"index.html")

    @app.get("/static/{name}")
    def assets(name: str):
        if name not in ("app.js","app.css","mark.svg"):
            raise HTTPException(404)
        return FileResponse(STATIC/name)

    @app.get("/healthz")
    def health():
        return {"version":__version__}

    @app.get("/readyz")
    def ready():
        with store.connection() as db:
            db.execute("SELECT 1")
        return {"ready":True}

    @app.get("/auth/github")
    def start():
        return access.start()

    @app.get("/auth/callback")
    def finish(request: Request, state: str, code: str):
        return access.finish(request,state,code)

    @app.post("/api/login")
    async def login(request: Request):
        token = decode(await body(request,2048)).get("token")
        if not isinstance(token,str) or not access.matches(token):
            raise HTTPException(401,"Invalid operator token")
        response = JSONResponse({"signed_in":True})
        response.set_cookie("session",access.sign({"operator":True}),max_age=1800,**access.cookie)
        return response

    @app.post("/api/logout")
    def logout():
        response = JSONResponse({"signed_in":False})
        response.delete_cookie("session",path="/")
        return response

    @app.get("/api/me")
    def me(request: Request):
        try:
            user, repos = access.user(request)
        except HTTPException:
            return {"signed_in":False,"oauth":access.oauth}
        return {"signed_in":True,"name":user,"repos":sorted(repos),"operator":worker.LOCAL in repos,
                "github":bool(secret and access.allowed),
                "model":bool(os.getenv("CODERL_MODEL_URL") and os.getenv("CODERL_MODEL_REPOS"))}

    @app.post("/api/github/events",status_code=202)
    async def hook(request: Request):
        raw = await body(request,2_000_000)
        if not github.valid_signature(secret,raw,request.headers.get("X-Hub-Signature-256","")):
            raise HTTPException(401,"Delivery signature rejected")
        try:
            return await run_in_threadpool(github.event,store,request.headers["X-GitHub-Event"],
                                           decode(raw),request.headers["X-GitHub-Delivery"],access.allowed)
        except (ValueError,KeyError,TypeError,AttributeError):
            raise HTTPException(400,"Invalid event") from None

    @app.get("/api/reviews")
    def reviews(request: Request):
        return store.list(access.user(request)[1])

    @app.get("/api/reviews/{rid}")
    def detail(request: Request,rid: str):
        item = store.get(rid,access.user(request)[1])
        if not item:
            raise HTTPException(404)
        return item

    @app.post("/api/reviews",status_code=202)
    async def run(request: Request):
        if worker.LOCAL not in access.user(request)[1]:
            raise HTTPException(403)
        data = decode(await body(request))
        try:
            if data.get("example") is True:
                changes, contracts = example()
                kind, title, payload = "example","Refund policy · Order lookup",{}
            else:
                if not all(isinstance(data.get(k),str) for k in ("path","base","head")):
                    raise ValueError
                changes = [Change(data["path"],data["base"],data["head"])]
                contracts = parse_contracts(json.dumps(data.get("contracts",[])))
                payload={"changes":[vars(c) for c in changes],"contracts":contracts}
                kind, title = "manual", data["path"]
            rid, _ = await run_in_threadpool(store.enqueue,worker.LOCAL,kind,title,
                                             fingerprint(changes,contracts),payload)
            return {"id":rid}
        except (KeyError, ValueError, TypeError, RecursionError):
            raise HTTPException(400,"Check the Python path, file size, contracts and queue capacity.") from None

    @app.post("/api/reviews/{rid}/feedback/{fid}")
    async def feedback(request: Request, rid: str, fid: int):
        user,repos = access.user(request)
        data = decode(await body(request,4096))
        try:
            note = data.get("note","")
            if not isinstance(note,str):
                raise ValueError
            await run_in_threadpool(store.decide, rid, fid, repos, user, data["decision"], note)
        except LookupError:
            raise HTTPException(404) from None
        except (TypeError,ValueError):
            raise HTTPException(400,"Incorrect feedback") from None
        return {"saved":True}

    @app.get("/metrics", response_class=PlainTextResponse)
    def metrics(request: Request):
        repos = access.user(request)[1]
        recent = store.list(repos)
        return "".join(f'coderl_recent_jobs{{state="{state}"}} {sum(j["state"]==state for j in recent)}\n'
                       for state in ("queued","running","done","failed"))
    return app
