"""
Keyless Cloudflare Turnstile solver using Camoufox.

Camoufox is an anti-detect Firefox build driven by Playwright. It needs no
captcha-solver API key: it loads the Turnstile widget in a real browser
fingerprint and reads the token the widget produces.

Used automatically when Capsolver is disabled in config.toml.

Design note: Playwright's ``page.evaluate`` runs in a separate JS realm from
scripts injected into the page, so ``window.turnstile`` is not observable from
Python. The DOM, however, IS shared — so the onload callback writes the token
into a hidden ``<input>`` and we read it back through a locator.
"""

from __future__ import annotations

import threading
import warnings
from typing import Optional
from urllib.parse import unquote, urlsplit

from tools.tokenharbor import config

# Camoufox launches a full browser per solve — cap how many run at once.
_SOLVE_SEMAPHORE = threading.BoundedSemaphore(max(1, config.CAMOUFOX_MAX_CONCURRENCY))


class SolveSession:
    """A solved Turnstile session whose browser stays open for inspection."""

    def __init__(self, token: str, browser, page, cm=None) -> None:
        self.token = token
        self.browser = browser
        self.page = page
        self.cm = cm  # Camoufox context manager (its __exit__ tears down Playwright)

    def show_response(self, result: dict) -> None:
        """Render the raw server-action response in the open browser window."""
        import html as _html

        status = result.get("status", "?")
        message = result.get("error") or "No error message"
        raw = result.get("raw") or result.get("body") or ""
        hold = max(0.0, config.CAMOUFOX_INSPECT_HOLD)
        doc = f"""<!doctype html><html><head><meta charset="utf-8">
        <title>TokenHarbor — signup response</title>
        <style>
          body {{ background:#141517; color:#e8e6e3; font:14px/1.5 -apple-system,Segoe UI,sans-serif;
                  margin:0; padding:28px; }}
          h1 {{ font-size:18px; margin:0 0 16px; }}
          .box {{ background:#1e2023; border:1px solid #36393d; border-radius:10px;
                  padding:18px; margin-bottom:16px; }}
          .k {{ color:#8b8f94; font-size:12px; text-transform:uppercase; letter-spacing:.08em; }}
          .v {{ font-size:16px; margin-top:6px; }}
          pre {{ white-space:pre-wrap; word-break:break-word; max-height:55vh; overflow:auto;
                 font:12px/1.5 Menlo,Consolas,monospace; color:#c8d3de; }}
          .note {{ color:#e2b87b; font-size:13px; }}
        </style></head><body>
        <h1>TokenHarbor — respons Server Action signup</h1>
        <div class="box"><div class="k">HTTP status</div><div class="v">{_html.escape(str(status))}</div></div>
        <div class="box"><div class="k">Pesan server</div><div class="v">{_html.escape(str(message))}</div></div>
        <div class="box"><div class="k">Raw response body</div><pre>{_html.escape(str(raw)[:8000])}</pre></div>
        <div class="note">Jendela ini ditutup otomatis dalam {hold:.0f}s.</div>
        </body></html>"""
        try:
            self.page.set_content(doc, timeout=15000)
            if hold:
                self.page.wait_for_timeout(hold * 1000)
        except Exception as e:
            print(f"  Camoufox inspect failed ({type(e).__name__}: {e})")

    def close(self) -> None:
        try:
            if self.cm is not None:
                self.cm.__exit__(None, None, None)
            else:
                self.browser.close()
        except Exception:
            pass


def is_available() -> bool:
    """Return True when camoufox and its browser binary are usable."""
    try:
        from camoufox.sync_api import Camoufox  # noqa: F401
    except Exception:
        return False
    return True


def _proxy_options(proxy: Optional[str]) -> Optional[dict]:
    """Convert ``scheme://user:pass@host:port`` into Camoufox/Playwright form."""
    if not proxy:
        return None
    try:
        u = urlsplit(proxy)
        server = f"{u.scheme}://{u.hostname}:{u.port}" if u.scheme else proxy
        opts: dict = {"server": server}
        if u.username:
            opts["username"] = unquote(u.username)
        if u.password:
            opts["password"] = unquote(u.password)
        return opts
    except Exception:
        return {"server": proxy}


def solve_turnstile(
    page_url: Optional[str] = None,
    sitekey: Optional[str] = None,
    timeout: Optional[float] = None,
    proxy: Optional[str] = None,
    headless: Optional[bool] = None,
    humanize: Optional[bool] = None,
    keep_open: bool = False,
    use_proxy: Optional[bool] = None,
):
    """
    Solve a Turnstile challenge with Camoufox. Returns the token or None.

    No API key required. Returns None on any failure so the caller can surface
    a clean error instead of crashing.
    """
    if not config.CAMOUFOX_ENABLED:
        print("  Camoufox: disabled in config")
        return None

    try:
        from camoufox.sync_api import Camoufox
        from camoufox._warnings import LeakWarning

        # Camoufox's multi-line fingerprint notices overwhelm the signup progress
        # output. Keep other Python warnings visible.
        warnings.filterwarnings("ignore", category=LeakWarning)
    except Exception as e:  # pragma: no cover - environment dependent
        print(f"  Camoufox: not installed ({e}). Run: pip install camoufox && camoufox fetch")
        return None

    page_url = page_url or config.SIGNUP_URL
    sitekey = sitekey or config.TURNSTILE_SITEKEY
    timeout = config.CAMOUFOX_TIMEOUT if timeout is None else timeout
    headless = config.CAMOUFOX_HEADLESS if headless is None else headless
    humanize = config.CAMOUFOX_HUMANIZE if humanize is None else humanize

    launch: dict = {"headless": headless, "humanize": humanize}
    if config.CAMOUFOX_GEOIP:
        launch["geoip"] = True
    if config.CAMOUFOX_USE_PROXY if use_proxy is None else use_proxy:
        popts = _proxy_options(proxy)
        if popts:
            launch["proxy"] = popts

    _SOLVE_SEMAPHORE.acquire()
    try:
        return _solve_with_browser(Camoufox, launch, page_url, sitekey, timeout, keep_open)
    finally:
        _SOLVE_SEMAPHORE.release()


def _solve_with_browser(
    Camoufox, launch: dict, page_url: str, sitekey: str, timeout: float, keep_open: bool = False
):
    import time
    from contextlib import contextmanager

    # Camoufox itself is NOT a Playwright Browser: __enter__() starts Playwright
    # and returns the actual browser. Keep that context manager so __exit__()
    # can fully tear it down later (needed for the kept-open inspect mode).
    cm_holder: list = []

    @contextmanager
    def _managed():
        cm = Camoufox(**launch)
        cm_holder.append(cm)
        browser = cm.__enter__()
        try:
            yield browser
        finally:
            if not keep_open:
                cm.__exit__(None, None, None)

    browser = None
    try:
        with _managed() as browser:
            page = browser.new_page()
            page.goto(page_url, timeout=min(60, timeout) * 1000, wait_until="domcontentloaded")

            # Define, in the page's main world, an onload callback that renders
            # the widget and copies the token into a hidden input (DOM is shared
            # with Python; window.* is not).
            page.add_script_tag(content=f"""
                (function() {{
                    window.__thSolveErr = "";
                    window.__thSolveRender = function() {{
                        try {{
                            var host = document.createElement('div');
                            host.id = '__th_ts_host';
                            document.body.appendChild(host);
                            var out = document.createElement('input');
                            out.id = '__th_ts_token';
                            out.type = 'hidden';
                            document.body.appendChild(out);
                            window.turnstile.render('#__th_ts_host', {{
                                sitekey: '{sitekey}',
                                callback: function(t) {{ document.getElementById('__th_ts_token').value = t; }},
                                'error-callback': function(e) {{ window.__thSolveErr = String(e); }},
                                'timeout-callback': function() {{ window.__thSolveErr = 'timeout'; }}
                            }});
                        }} catch (e) {{ window.__thSolveErr = 'render:' + e; }}
                    }};
                }})();
            """)
            page.add_script_tag(
                url="https://challenges.cloudflare.com/turnstile/v0/api.js?onload=__thSolveRender&render=explicit"
            )

            deadline = time.time() + timeout
            while time.time() < deadline:
                token = ""
                try:
                    token = page.locator("#__th_ts_token").input_value(timeout=500)
                except Exception:
                    token = ""
                if token:
                    return SolveSession(token, browser, page, cm_holder[0]) if keep_open else token
                # also accept a token the page itself may have produced
                try:
                    native = page.locator('input[name="cf-turnstile-response"]').input_value(timeout=300)
                except Exception:
                    native = ""
                if native:
                    return SolveSession(native, browser, page, cm_holder[0]) if keep_open else native
                time.sleep(1)

            print("  Camoufox: timeout waiting for Turnstile token")
            return None
    except Exception as e:
        print(f"  Camoufox: solve failed ({type(e).__name__}: {e})")
        if keep_open and cm_holder:
            try:
                cm_holder[0].__exit__(None, None, None)
            except Exception:
                pass
        return None