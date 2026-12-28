"""Operator enabled browser integration. Never enumerate credentials or adopt existing tabs."""
from .deploy_spec import need

# Only start.py can select a loopback browser endpoint. Never supplied by a web request.
binding = None

class BackgroundTabs:
    def __init__(self, pw, site):
        need(binding and site == binding[0], "请在启动时显式授权此站点的浏览器连接")
        self.browser = pw.chromium.connect_over_cdp("http://127.0.0.1:%d" % binding[1], timeout=6000)
        need(len(self.browser.contexts)==1,"请只连接本人授权的浏览器会话")
        self._ctx = self.browser.contexts[0]
        self._session = self.browser.new_browser_cdp_session()
        self._owned = []
        self.site=site
        self._observe=None

    @property
    def pages(self):
        return [p for p in self._owned if not p.is_closed()]

    def on(self, event, handler):
        need(event=="response")
        self._observe=handler

    def set_default_timeout(self,n):
        self._timeout=n

    def _track(self,p):
        if p not in self._owned:
            self._owned.append(p)
            p.set_default_timeout(self._timeout)
            p.on("response",self._observe)
            p.on("popup",self._track)
        return p

    def new_page(self):
        # Match our own newly created tab, never an existing page or someone else's popup.
        import secrets
        marker="about:blank#utt-"+secrets.token_hex(16)
        with self._ctx.expect_page(predicate=lambda p:p.url==marker,timeout=8000) as ep:
            self._session.send("Target.createTarget",{"url":marker,"background":True})
        return self._track(ep.value)

    def close(self):
        for p in self.pages:
            if p.url.startswith(self.site+"/") or p.url.startswith("about:blank#utt-"):
                try: p.close()
                except Exception: pass
        self._session.detach()
