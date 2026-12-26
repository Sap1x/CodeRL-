"""Operator sessions and optional GitHub App web flow."""
import base64
import hashlib
import os
import secrets
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import HTTPException
from fastapi.responses import RedirectResponse
import time
import jwt
from jwt import InvalidTokenError

from .github import API, VERSION
from .worker import LOCAL


def public_url():
    url = os.getenv("CODERL_PUBLIC_URL","").rstrip("/")
    parsed = urlsplit(url)
    if url and (parsed.scheme != "https" or not parsed.hostname or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("CODERL_PUBLIC_URL must be an HTTPS origin")
    return url


class Access:
    def __init__(self, secret, allowed, local_repos=set):
        self.local_repos = local_repos
        if len(secret) < 32 or not secret.isascii():
            raise ValueError("Set a random ASCII CODERL_TOKEN of 32+ characters")
        self.token, self.allowed = secret, allowed
        self.url = public_url()
        self.oauth = bool(self.url and os.getenv("GITHUB_CLIENT_ID") and os.getenv("GITHUB_CLIENT_SECRET"))
        self.cookie = {"httponly": True, "secure":bool(self.url), "samesite":"lax", "path":"/"}

    def sign(self, data, audience="session"):
        ts = int(time.time())
        return jwt.encode({"iat":ts,"exp":ts+(600 if audience == "oauth" else 1800),
                           "aud":audience, "data":data}, self.token, algorithm="HS256")

    def read(self, token, audience="session"):
        return jwt.decode(token, self.token, algorithms=["HS256"], audience=audience,
                          options={"require":["exp","iat","aud"]})["data"]

    def matches(self, value):
        return value.isascii() and secrets.compare_digest(self.token, value)

    def user(self, request):
        header = request.headers.get("Authorization", "")
        if header.startswith("Bearer ") and self.matches(header[7:]):
            return "operator", self.allowed | {LOCAL} | self.local_repos()
        try:
            data = self.read(request.cookies.get("session",""))
            if data.get("operator"):
                return "operator", self.allowed | {LOCAL} | self.local_repos()
            repos = self.allowed & set(data.get("repos", []))
            if repos:
                return data["name"], repos
        except InvalidTokenError:
            pass
        raise HTTPException(401, "Sign in to view reviews")

    def start(self):
        if not self.oauth:
            raise HTTPException(404)
        verifier = secrets.token_urlsafe(48)
        state = secrets.token_urlsafe(24)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        url = "https://github.com/login/oauth/authorize?" + urlencode({
            "client_id":os.environ["GITHUB_CLIENT_ID"],"state":state,"code_challenge":challenge,
            "code_challenge_method":"S256","redirect_uri":self.url+"/auth/callback"})
        response = RedirectResponse(url,303)
        response.set_cookie("oauth", self.sign({"state":state,"verifier":verifier},"oauth"),
                            max_age=600, **self.cookie)
        return response

    def finish(self, request, state, code):
        if not self.oauth:
            raise HTTPException(404)
        try:
            session = self.read(request.cookies.get("oauth",""),"oauth")
            if not state.isascii() or not secrets.compare_digest(state, session["state"]):
                raise InvalidTokenError("state")
        except InvalidTokenError:
            raise HTTPException(403,"Expired or invalid login") from None
        with httpx.Client(timeout=10, trust_env=False) as client:
            r = client.post("https://github.com/login/oauth/access_token", headers={"Accept":"application/json"},
                data={"code":code, "client_id":os.environ["GITHUB_CLIENT_ID"],
                      "client_secret":os.environ["GITHUB_CLIENT_SECRET"],
                      "redirect_uri":self.url+"/auth/callback","code_verifier":session["verifier"]})
            token = r.json().get("access_token")
            if not token:
                raise HTTPException(403,"Authorization failed")
            client.headers.update({"Authorization":"Bearer "+token, "X-GitHub-Api-Version":VERSION})
            me = client.get(API+"/user")
            if me.status_code != 200:
                raise HTTPException(403)
            repos = []
            for repo in sorted(self.allowed):
                info = client.get(API+"/repos/"+repo)
                if info.status_code == 200 and info.json().get("permissions",{}).get("push"):
                    repos.append(repo)
        if not repos:
            raise HTTPException(403,"No enabled repositories with write access")
        result = RedirectResponse("/",303)
        result.delete_cookie("oauth",path="/")
        result.set_cookie("session",self.sign({"name":me.json()["login"],"repos":repos}),
                          max_age=1800, **self.cookie)
        return result
