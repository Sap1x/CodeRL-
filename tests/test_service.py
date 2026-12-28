from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from coderl import github, worker
from coderl.auth import Access
from coderl.sources import example
from coderl.store import Store
from coderl.web import create_app

TOKEN = "example-for-tests-only-"*3
SECRET = "example-webhook-test-only-"*2
REPO = "example/demo"
HEAD = "a"*40
BASE = "b"*40
MERGE = "c"*40


def delivery():
    return {"repository":{"full_name":REPO,"id":1},"installation":{"id":17},"action":"opened",
            "number":42,"pull_request":{"head":{"sha":HEAD},"base":{"sha":BASE},
                                         "title":"Change refunds","state":"open"}}


class App(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = Store(self.folder.name+"/service.db")
        env = patch.dict(os.environ,{"CODERL_REPOS":REPO,"GITHUB_WEBHOOK_SECRET":SECRET,
                         "CODERL_MODEL_URL":"","CODERL_PUBLIC_URL":"","CODERL_POLICY":""})
        env.start()
        self.addCleanup(env.stop)
        self.client = TestClient(create_app(self.db,TOKEN,False))
        self.addCleanup(self.client.close)
        self.headers={"Authorization":"Bearer "+TOKEN}

    def event(self, data, delivery_id="event", secret=SECRET, event_name="pull_request"):
        raw=json.dumps(data).encode()
        signature="sha256="+hmac.new(secret.encode(),raw,hashlib.sha256).hexdigest()
        return self.client.post("/api/github/events",content=raw,headers={
            "X-GitHub-Event":event_name, "X-GitHub-Delivery":delivery_id,"X-Hub-Signature-256":signature})

    def test_session_and_origin(self):
        c=self.client
        self.assertEqual(c.get("/api/reviews").status_code,401)
        self.assertEqual(c.get("/metrics").status_code,401)
        self.assertEqual(c.get("/readyz").status_code,200)
        self.assertEqual(c.get("/",headers={"Host":"other.invalid"}).status_code,400)
        self.assertEqual(c.post("/api/login",json={"token":TOKEN}).status_code,403)
        hdr={"X-CodeRL":"1"}
        self.assertEqual(c.post("/api/login",json={"token":"wrong"},headers=hdr).status_code,401)
        login=c.post("/api/login",json={"token":TOKEN},headers=hdr)
        self.assertIn("HttpOnly",login.headers["set-cookie"])
        self.assertTrue(c.get("/api/me").json()["signed_in"])
        self.assertEqual(c.get("/api/reviews").json(),[])
        self.assertEqual(c.post("/api/reviews",json={"example":True}).status_code,403)
        c.post("/api/logout",headers=hdr)
        self.assertEqual(c.get("/api/reviews").status_code,401)

    def test_dashboard_assets(self):
        self.assertIn("Review inbox",self.client.get("/").text)
        for name in ["app.css","app.js","mark.svg"]:
            r=self.client.get("/static/"+name)
            self.assertEqual(r.status_code,200)
            self.assertIn("default-src 'self'",r.headers["Content-Security-Policy"])
        self.assertEqual(self.client.get("/static/unknown").status_code,404)

    def test_feedback_and_repository_isolation(self):
        def enqueue():
            resp=self.client.post("/api/reviews",json={"example":True},headers=self.headers)
            self.assertEqual(resp.status_code,202)
            self.assertTrue(worker.process(self.db))
            return "/api/reviews/"+resp.json()["id"]
        path=enqueue()
        detail=self.client.get(path,headers=self.headers).json()
        self.assertEqual(detail["result"]["failed"],2)
        self.assertNotIn("payload",detail)
        vote={"decision":"accepted","note":"matches policy"}
        self.assertEqual(self.client.post(path+"/feedback/0",json=vote,headers=self.headers).status_code,200)
        self.assertEqual(self.client.post(path+"/feedback/100",json=vote,headers=self.headers).status_code,404)
        self.assertEqual([],self.db.memory(REPO))
        self.assertEqual(len(list(self.db.training(worker.LOCAL))),1)
        next_item=self.client.get(enqueue(),headers=self.headers).json()
        self.assertEqual(next_item["result"]["files"][0]["findings"][0]["memory"],[vote])
        self.client.cookies.set("session",Access(TOKEN,{REPO}).sign({"repos":[REPO],"name":"dev"}))
        self.assertEqual(self.client.get(path).status_code,404)
        self.assertEqual(self.client.get("/api/reviews").json(),[])
        self.assertEqual(self.client.post(path+"/feedback/0",json=vote,headers={"X-CodeRL":"1"}).status_code,404)

    def test_manual_input(self):
        files, contracts=example()
        raw={**vars(files[0]),"contracts":contracts}
        c=self.client
        r=c.post("/api/reviews",json=raw,headers=self.headers)
        self.assertEqual(r.status_code,202)
        self.assertTrue(worker.process(self.db))
        detail=c.get("/api/reviews/"+r.json()["id"],headers=self.headers).json()
        self.assertEqual(detail["result"]["passed"],4)
        for k,v in {"path":"../bad.py","base":True,"contracts":[{}]}.items():
            self.assertEqual(c.post("/api/reviews",json={**raw,k:v},headers=self.headers).status_code,400)
        self.assertEqual(c.post("/api/reviews",content=b" " * 300001,headers=self.headers).status_code,413)

    def test_webhook_rejection(self):
        self.assertEqual(self.event(delivery(),secret="bad").status_code,401)
        self.assertEqual(self.event({}).status_code,400)
        data=delivery()
        data["repository"]["full_name"]="outside/other"
        self.assertTrue(self.event(data).json()["ignored"])
        data=delivery()
        data["pull_request"]["draft"]=True
        self.assertTrue(self.event(data).json()["ignored"])
        self.assertFalse(self.db.claim())

    def test_duplicate_deliveries(self):
        first=self.event(delivery()).json()
        self.assertTrue(first["queued"])
        for key in ["event","resend"]:
            d=self.event(delivery(),key).json()
            self.assertFalse(d["queued"])
            self.assertEqual(first["id"],d["id"])
        self.assertEqual(len(self.db.list([REPO])),1)

    def test_concurrent_claims(self):
        for i in range(12):
            self.db.enqueue(REPO,"example",str(i),HEAD,{})
        with ThreadPoolExecutor(max_workers=6) as pool:
            jobs=list(pool.map(lambda _:self.db.claim(),range(16)))
        self.assertEqual(len({j["id"] for j in jobs if j}),12)
        self.assertEqual(jobs.count(None),4)

    def test_lease_and_backoff(self):
        self.db.enqueue(REPO,"example","one",HEAD,{})
        old=self.db.claim(-1)
        current=self.db.claim()
        self.assertFalse(self.db.complete(old,{}))
        self.assertTrue(self.db.complete(current,error="temporary",retry=True))
        self.assertFalse(self.db.claim())
        with patch("coderl.store.now",return_value=10**11):
            final=self.db.claim()
            self.assertEqual(final["attempts"],3)
            self.db.complete(final,error="expired",retry=True)
        self.assertEqual(self.db.list([REPO])[0]["state"],"failed")

    def test_latest_sha_only(self):
        self.event(delivery())
        job=self.db.claim()
        with httpx.Client(base_url=github.API,transport=httpx.MockTransport(
            lambda req:httpx.Response(200,json={"state":"open","head":{"sha":"d"*40}}))) as client:
            with self.assertRaises(github.Superseded):
                github.GitHub(job,client).pull()

    def test_review_to_check_run(self):
        response=self.event(delivery())
        rid=response.json()["id"]
        checks=[]
        files,contracts=example()
        def handle(req):
            path=req.url.path
            if path.endswith("/pulls/42"):
                return httpx.Response(200,json=delivery()["pull_request"])
            if "/compare/" in path:
                return httpx.Response(200,json={"merge_base_commit":{"sha":MERGE}})
            if path.endswith("/files"):
                return httpx.Response(200,json=[{"filename":"orders.py","status":"modified"}])
            if path.endswith("orders.py"):
                return httpx.Response(200,text=files[0].base if req.url.params["ref"]==MERGE else files[0].head)
            if path.endswith("/.coderl.json"):
                self.assertEqual(req.url.params["ref"],MERGE)
                return httpx.Response(200,json=contracts)
            if path.endswith("/check-runs") and req.method=="GET":
                return httpx.Response(200,json={"check_runs":[]})
            if path.endswith("/check-runs") and req.method=="POST":
                checks.append(json.loads(req.content))
                return httpx.Response(201,json={"html_url":"https://github.com/example/demo"})
            raise AssertionError(path)
        client=httpx.Client(base_url=github.API,transport=httpx.MockTransport(handle))
        with patch.dict(os.environ,CODERL_PUBLISH_CHECKS="1"),patch("coderl.github.client_for",return_value=client):
            worker.process(self.db)
        self.assertEqual(len(checks),1)
        self.assertEqual(checks[0]["head_sha"],HEAD)
        self.assertEqual(checks[0]["conclusion"],"neutral")
        self.assertEqual(checks[0]["external_id"],rid)
        self.assertEqual(len(checks[0]["output"]["annotations"]),2)
        self.assertNotIn("processed_orders",str(checks))
        self.assertNotIn("days_since_purchase",str(checks))
        self.assertNotIn("IndexError",str(checks))
        self.assertEqual(self.db.get(rid,[REPO])["state"],"done")

    def test_workflow_event(self):
        data=delivery()
        data.update(action="completed",workflow_run={"name":"ci","head_sha":HEAD,"run_attempt":2,
                    "id":54,"conclusion":"failure"})
        r=self.event(data,event_name="workflow_run")
        self.assertEqual(r.status_code,202)
        job=self.db.claim()
        def serve(req):
            if req.url.path.endswith("/attempts/2/jobs"):
                return httpx.Response(200,json={"jobs":[{"name":"tests","conclusion":"failure","id":42,
                       "steps":[{"name":"Unit tests","conclusion":"failure"}]}]})
            return httpx.Response(302,headers={"location":"https://outside.invalid/log"})
        with httpx.Client(base_url=github.API,transport=httpx.MockTransport(serve)) as client:
            group=github.GitHub(job,client).failures()["ci"][0]
            self.assertEqual(group["steps"],["Unit tests"])
            self.assertEqual(group["diagnostics"],[])

    def test_oauth_state(self):
        with patch.dict(os.environ,CODERL_PUBLIC_URL="https://reviews.example.org",
                        GITHUB_CLIENT_ID="client",GITHUB_CLIENT_SECRET="test"):
            app=create_app(self.db,TOKEN,False)
            with TestClient(app,base_url="https://reviews.example.org") as client:
                r=client.get("/auth/github",follow_redirects=False)
                self.assertIn("code_challenge_method=S256",r.headers["location"])
                self.assertEqual(client.get("/auth/callback?state=bad&code=bad").status_code,403)
