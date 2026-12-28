"""Browser acceptance test. Requires Playwright and a Chromium browser."""
import os
import secrets
import socket
import tempfile
import threading
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

from coderl.store import Store
from coderl.web import create_app


def check():
    token = secrets.token_urlsafe(40)
    with tempfile.TemporaryDirectory() as d, socket.socket() as sock, sync_playwright() as pw:
        sock.bind(("127.0.0.1",0))
        sock.listen()
        app = create_app(Store(Path(d)/"acceptance.db"),token)
        server = uvicorn.Server(uvicorn.Config(app,access_log=False,log_level="warning"))
        thread = threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
        thread.start()
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME_BIN") or None)
        try:
            errors=[]
            page=browser.new_page(viewport={"width":1360,"height":940})
            page.on("pageerror",lambda error: errors.append(error))
            page.goto(f"http://127.0.0.1:{sock.getsockname()[1]}/#token={token}")
            page.get_by_text("Run refund example",exact=True).filter(visible=True).click()
            page.get_by_text("Boundary comparison",exact=True).wait_for()
            assert token not in page.url
            if os.getenv("CODERL_PREVIEWS"):
                previews = Path(os.environ["CODERL_PREVIEWS"])
                previews.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=previews/"inbox.png",full_page=True)
            page.get_by_placeholder("Optional feedback").first.fill("Matches our policy")
            page.get_by_role("button",name="Accept").first.click()
            page.get_by_text("Feedback saved for this repository",exact=True).wait_for()
            page.locator('[data-tab="Checks"]').click()
            page.get_by_text("IndexError",exact=True).wait_for()
            if os.getenv("CODERL_PREVIEWS"):
                page.locator("#toast").wait_for(state="hidden")
                page.screenshot(path=previews/"checks.png",full_page=True)
            page.locator('[data-tab="Patch"]').click()
            with page.expect_download() as result:
                page.get_by_text("Download patch",exact=True).click()
            assert result.value.suggested_filename=="candidate.patch"
            page.get_by_text("New review",exact=True).click()
            page.get_by_text("Load price example",exact=True).click()
            page.get_by_text("Start review",exact=True).click()
            page.locator("article h2").filter(has_text="pricing.py").wait_for()
            page.get_by_text("Boundary comparison",exact=True).wait_for()
            page.get_by_text("Insights",exact=True).click()
            page.get_by_text("Repository activity",exact=True).wait_for()
            page.get_by_role("button",name="Reviews",exact=True).click()
            for width in (1360,390):
                page.set_viewport_size({"width":width,"height":920})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                for tab in ("Checks","Findings","Patch","Tests"):
                    page.locator(f'[data-tab="{tab}"]').click()
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.get_by_text("Sign out",exact=True).click()
            page.get_by_text("Open your workspace",exact=True).wait_for()
            assert not errors,errors
        finally:
            browser.close()
            server.should_exit=True
            thread.join(5)


if __name__=="__main__":
    check()
