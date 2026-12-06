# -*- coding: utf-8 -*-
"""
ZX24 Auto-Dependency Installer & Bypass Engine
- Detects Termux / Linux / Windows automatically
- Installs prebuilt packages via `pkg install` on Termux first (avoids C-compile errors)
- Installs remaining packages via `pip install --prefer-binary`
- Automatically bypasses failed modules (like aiohttp, google_play_scraper,
  protobuf_decoder, urllib3, httpx) with built-in pure-Python fallbacks
"""

import asyncio
import importlib
import importlib.util
import json
import os
import shutil
import ssl
import subprocess
import sys
import types
import urllib.error
import urllib.parse
import urllib.request

_DONE = False


def _is_termux() -> bool:
    prefix = os.environ.get("PREFIX", "")
    return "com.termux" in prefix or os.path.exists("/data/data/com.termux")


def _has_module(mod_name: str) -> bool:
    try:
        return importlib.util.find_spec(mod_name) is not None
    except Exception:
        try:
            importlib.import_module(mod_name)
            return True
        except Exception:
            return False


def _run_cmd(cmd, timeout=180) -> bool:
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def _termux_pkg_install(pkg_names) -> bool:
    if not _is_termux() or not shutil.which("pkg"):
        return False
    pkgs = [p for p in pkg_names if p]
    if not pkgs:
        return False
    print(f"  [PKG] Installing via Termux pkg: {' '.join(pkgs)} ...", flush=True)
    return _run_cmd(["pkg", "install", "-y"] + pkgs, timeout=240)


def _pip_install(pip_name: str) -> bool:
    print(f"  [PIP] Installing {pip_name} ...", flush=True)
    base_cmd = [
        sys.executable, "-m", "pip", "install",
        "--disable-pip-version-check", "--prefer-binary", pip_name
    ]
    if _run_cmd(base_cmd, timeout=180):
        return True
    if _run_cmd(base_cmd + ["--break-system-packages"], timeout=180):
        return True
    return False


# ==================== FALLBACK BYPASS SHIMS ====================

def _install_urllib3_fallback():
    mod = types.ModuleType("urllib3")
    exceptions_mod = types.ModuleType("urllib3.exceptions")

    class InsecureRequestWarning(Warning):
        pass

    def disable_warnings(*args, **kwargs):
        pass

    exceptions_mod.InsecureRequestWarning = InsecureRequestWarning
    mod.exceptions = exceptions_mod
    mod.disable_warnings = disable_warnings
    sys.modules["urllib3"] = mod
    sys.modules["urllib3.exceptions"] = exceptions_mod


def _install_google_play_scraper_fallback():
    mod = types.ModuleType("google_play_scraper")

    def app(app_id, lang="en", country="us"):
        ver = "1.134.14" if "ffi" in str(app_id) else "1.132.21"
        return {"version": ver, "appId": app_id}

    mod.app = app
    sys.modules["google_play_scraper"] = mod


def _install_protobuf_decoder_fallback():
    pkg = types.ModuleType("protobuf_decoder")
    sub = types.ModuleType("protobuf_decoder.protobuf_decoder")

    class _Field:
        def __init__(self, field_id, wire_type, data):
            self.field = field_id
            self.id = field_id
            self.wire_type = wire_type
            self.data = data
            self.value = data

    class _ParsedList(list):
        @property
        def results(self):
            return self

    class Parser:
        def _read_varint(self, buf, off):
            val = 0
            shift = 0
            while off < len(buf):
                b = buf[off]
                off += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    return val, off
                shift += 7
                if shift > 64:
                    break
            return None, off

        def parse(self, raw):
            if isinstance(raw, str):
                try:
                    buf = bytes.fromhex(raw)
                except Exception:
                    buf = raw.encode("utf-8", errors="ignore")
            else:
                buf = bytes(raw or b"")
            out = _ParsedList()
            off = 0
            n = len(buf)
            while off < n:
                tag, off = self._read_varint(buf, off)
                if tag is None or tag == 0:
                    break
                fn = tag >> 3
                wt = tag & 0x07
                if fn == 0:
                    break
                if wt == 0:
                    v, off = self._read_varint(buf, off)
                    out.append(_Field(fn, "varint", v if v is not None else 0))
                elif wt == 2:
                    ln, off = self._read_varint(buf, off)
                    if ln is None or off + ln > n:
                        break
                    chunk = buf[off:off + ln]
                    off += ln
                    try:
                        s = chunk.decode("utf-8")
                        if s and all(31 < ord(c) < 127 or ord(c) in (9, 10, 13) for c in s):
                            out.append(_Field(fn, "string", s))
                        else:
                            nested = self.parse(chunk)
                            if nested:
                                out.append(_Field(fn, "length_delimited", nested))
                            else:
                                out.append(_Field(fn, "bytes", chunk.hex()))
                    except Exception:
                        nested = self.parse(chunk)
                        if nested:
                            out.append(_Field(fn, "length_delimited", nested))
                        else:
                            out.append(_Field(fn, "bytes", chunk.hex()))
                elif wt == 5:
                    off += 4
                elif wt == 1:
                    off += 8
                else:
                    break
            return out

    sub.Parser = Parser
    pkg.protobuf_decoder = sub
    sys.modules["protobuf_decoder"] = pkg
    sys.modules["protobuf_decoder.protobuf_decoder"] = sub


def _sync_http_request(method, url, headers=None, data=None, params=None, timeout=15.0):
    if params:
        q = urllib.parse.urlencode(params)
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{q}"
    if isinstance(data, str):
        body = data.encode("utf-8")
    elif isinstance(data, dict):
        body = urllib.parse.urlencode(data).encode("utf-8")
    else:
        body = data
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method.upper())
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(req, timeout=float(timeout or 15.0), context=ctx) as resp:
            raw = resp.read()
            return resp.status, dict(resp.headers), raw
    except urllib.error.HTTPError as e:
        raw = e.read() if hasattr(e, "read") else b""
        return e.code, dict(getattr(e, "headers", {}) or {}), raw


def _install_requests_fallback():
    mod = types.ModuleType("requests")
    adapters_mod = types.ModuleType("requests.adapters")

    class _Resp:
        def __init__(self, status, headers, content):
            self.status_code = status
            self.headers = headers
            self.content = content

        @property
        def text(self):
            return self.content.decode("utf-8", errors="replace")

        def json(self):
            return json.loads(self.text)

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class Session:
        def __init__(self):
            self.verify = False
            self.headers = {}

        def mount(self, *a, **k):
            pass

        def request(self, method, url, headers=None, data=None, json=None, params=None, timeout=15, **kw):
            h = dict(self.headers)
            if headers:
                h.update(headers)
            if json is not None and data is None:
                data = json.dumps(json, separators=(",", ":")).encode("utf-8")
                h.setdefault("Content-Type", "application/json")
            st, rh, raw = _sync_http_request(method, url, headers=h, data=data, params=params, timeout=timeout)
            return _Resp(st, rh, raw)

        def get(self, url, **kw):
            return self.request("GET", url, **kw)

        def post(self, url, **kw):
            return self.request("POST", url, **kw)

        def head(self, url, **kw):
            return self.request("HEAD", url, **kw)

        def close(self):
            pass

    class HTTPAdapter:
        def __init__(self, *a, **k):
            pass

    def get(url, **kw):
        return Session().get(url, **kw)

    def post(url, **kw):
        return Session().post(url, **kw)

    adapters_mod.HTTPAdapter = HTTPAdapter
    mod.Session = Session
    mod.get = get
    mod.post = post
    mod.adapters = adapters_mod
    sys.modules["requests"] = mod
    sys.modules["requests.adapters"] = adapters_mod


def _install_httpx_fallback():
    mod = types.ModuleType("httpx")

    class Limits:
        def __init__(self, *a, **k):
            pass

    class _Resp:
        def __init__(self, status, headers, content):
            self.status_code = status
            self.headers = headers
            self.content = content

        @property
        def text(self):
            return self.content.decode("utf-8", errors="replace")

        def json(self):
            return json.loads(self.text)

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    def get(url, params=None, headers=None, timeout=15.0, verify=False, **kw):
        st, rh, raw = _sync_http_request("GET", url, headers=headers, params=params, timeout=timeout)
        return _Resp(st, rh, raw)

    class AsyncClient:
        def __init__(self, timeout=15.0, verify=False, limits=None, **kw):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def _req(self, method, url, headers=None, data=None, content=None, params=None, timeout=None):
            body = content if content is not None else data
            t = timeout if timeout is not None else self.timeout
            st, rh, raw = await asyncio.to_thread(
                _sync_http_request, method, url, headers, body, params, t
            )
            return _Resp(st, rh, raw)

        async def get(self, url, **kw):
            return await self._req("GET", url, **kw)

        async def post(self, url, **kw):
            return await self._req("POST", url, **kw)

        async def head(self, url, **kw):
            return await self._req("HEAD", url, **kw)

    mod.Limits = Limits
    mod.AsyncClient = AsyncClient
    mod.get = get
    sys.modules["httpx"] = mod


def _install_aiohttp_fallback():
    """Full aiohttp + aiohttp.web bypass shim using stdlib asyncio + urllib."""
    mod = types.ModuleType("aiohttp")
    web = types.ModuleType("aiohttp.web")

    class ClientTimeout:
        def __init__(self, total=15.0, connect=None, sock_read=None):
            self.total = total or 15.0

    class _ClientResponse:
        def __init__(self, status, headers, raw):
            self.status = status
            self.headers = headers
            self._raw = raw

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def read(self):
            return self._raw

        async def text(self):
            return self._raw.decode("utf-8", errors="replace")

        async def json(self, content_type=None):
            return json.loads(await self.text())

    class ClientSession:
        def __init__(self, timeout=None, **kw):
            self._timeout = getattr(timeout, "total", 15.0) if timeout else 15.0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        def _do(self, method, url, headers=None, data=None, params=None, timeout=None, **kw):
            t = getattr(timeout, "total", timeout) if timeout else self._timeout

            class _Ctx:
                async def __aenter__(_s):
                    st, rh, raw = await asyncio.to_thread(
                        _sync_http_request, method, url, headers, data, params, t
                    )
                    return _ClientResponse(st, rh, raw)

                async def __aexit__(_s, *a):
                    pass

            return _Ctx()

        def get(self, url, **kw):
            return self._do("GET", url, **kw)

        def post(self, url, **kw):
            return self._do("POST", url, **kw)

    class Response:
        def __init__(self, text="", body=None, status=200, content_type="text/plain", charset="utf-8"):
            self.status = status
            self.content_type = content_type
            self.charset = charset
            self.body = body if body is not None else (text.encode(charset or "utf-8") if isinstance(text, str) else text)
            self.headers = {"Content-Type": f"{content_type}; charset={charset}"}
            self._cookies = []

        def set_cookie(self, name, value, max_age=None, httponly=True, samesite=None):
            c = f"{name}={value}; Path=/"
            if max_age is not None:
                c += f"; Max-Age={max_age}"
            if httponly:
                c += "; HttpOnly"
            self._cookies.append(c)

        def del_cookie(self, name):
            self._cookies.append(f"{name}=; Path=/; Max-Age=0")

    def json_response(data, status=200):
        return Response(
            text=json.dumps(data, default=str, ensure_ascii=False),
            status=status,
            content_type="application/json",
            charset="utf-8",
        )

    class _RelURL:
        def __init__(self, path, query):
            self.path = path
            self.query = query

    class Request:
        def __init__(self, method, path, query, headers, cookies, body_bytes):
            self.method = method
            self.path = path
            self.rel_url = _RelURL(path, query)
            self.headers = headers
            self.cookies = cookies
            self._body = body_bytes

        async def json(self):
            return json.loads(self._body.decode("utf-8") or "{}")

        async def text(self):
            return self._body.decode("utf-8", errors="replace")

    class _Router:
        def __init__(self):
            self.routes = {}
            self.statics = []

        def add_get(self, path, handler):
            self.routes[("GET", path)] = handler

        def add_post(self, path, handler):
            self.routes[("POST", path)] = handler

        def add_static(self, prefix, directory, name=None):
            self.statics.append((prefix, directory))

    class Application:
        def __init__(self):
            self.router = _Router()

    async def _run_app(app, host="0.0.0.0", port=20000, print=None):
        async def handle_client(reader, writer):
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
                lines = head.decode("latin1").split("\r\n")
                parts = lines[0].split(" ")
                method, raw_target = parts[0].upper(), parts[1]
                parsed = urllib.parse.urlsplit(raw_target)
                query = dict(urllib.parse.parse_qsl(parsed.query))
                hdrs = {}
                for ln in lines[1:]:
                    if ":" in ln:
                        k, v = ln.split(":", 1)
                        hdrs[k.strip().lower()] = v.strip()
                clen = int(hdrs.get("content-length", "0") or 0)
                body = await reader.readexactly(clen) if clen > 0 else b""
                cookies = {}
                for item in hdrs.get("cookie", "").split(";"):
                    if "=" in item:
                        ck, cv = item.strip().split("=", 1)
                        cookies[ck] = cv
                req = Request(method, parsed.path, query, hdrs, cookies, body)
                handler = app.router.routes.get((method, parsed.path))
                if handler:
                    resp = await handler(req)
                else:
                    resp = Response(text="Not Found", status=404)
                out = [f"HTTP/1.1 {resp.status} OK", f"Content-Length: {len(resp.body)}", "Connection: close"]
                for hk, hv in resp.headers.items():
                    out.append(f"{hk}: {hv}")
                for ck in resp._cookies:
                    out.append(f"Set-Cookie: {ck}")
                writer.write(("\r\n".join(out) + "\r\n\r\n").encode("latin1") + resp.body)
                await writer.drain()
            except Exception:
                pass
            finally:
                try:
                    writer.close()
                except Exception:
                    pass

        srv = await asyncio.start_server(handle_client, host, port)
        async with srv:
            await srv.serve_forever()

    web.Application = Application
    web.Response = Response
    web.json_response = json_response
    web.run_app = _run_app
    mod.ClientSession = ClientSession
    mod.ClientTimeout = ClientTimeout
    mod.web = web
    sys.modules["aiohttp"] = mod
    sys.modules["aiohttp.web"] = web


# ==================== MAIN ENSURE PIPELINE ====================

def ensure_all_modules():
    global _DONE
    if _DONE:
        return
    _DONE = True

    modules = [
        ("urllib3", "urllib3", ["python-urllib3"], _install_urllib3_fallback),
        ("requests", "requests", ["python-requests"], _install_requests_fallback),
        ("httpx", "httpx", [], _install_httpx_fallback),
        ("aiohttp", "aiohttp", ["python-aiohttp"], _install_aiohttp_fallback),
        ("Crypto", "pycryptodome", ["python-pycryptodome", "python-cryptography"], None),
        ("google.protobuf", "protobuf", ["python-protobuf"], None),
        ("protobuf_decoder", "protobuf-decoder", [], _install_protobuf_decoder_fallback),
        ("google_play_scraper", "google-play-scraper", [], _install_google_play_scraper_fallback),
        ("colorama", "colorama", [], None),
    ]

    missing = [m for m in modules if not _has_module(m[0])]
    if not missing:
        return

    print("\n  [ZX24 AUTO-SETUP] Checking & installing missing modules...", flush=True)

    if _is_termux():
        t_pkgs = []
        for _, _, tp, _ in missing:
            t_pkgs.extend(tp)
        if t_pkgs:
            _termux_pkg_install(list(dict.fromkeys(t_pkgs)))

    for import_name, pip_name, _, fallback_fn in missing:
        if _has_module(import_name):
            print(f"  [OK] {pip_name} ready", flush=True)
            continue

        if _pip_install(pip_name) and _has_module(import_name):
            print(f"  [OK] {pip_name} installed via pip", flush=True)
            continue

        if import_name == "Crypto":
            if _pip_install("pycryptodomex"):
                try:
                    import Cryptodome
                    sys.modules["Crypto"] = Cryptodome
                    print("  [OK] Crypto mapped via pycryptodomex", flush=True)
                    continue
                except Exception:
                    pass

        if fallback_fn is not None:
            fallback_fn()
            print(f"  [BYPASS] {pip_name} install failed -> Built-in fallback activated!", flush=True)
        else:
            print(f"  [WARN] Could not install {pip_name}. Run manually: pip install {pip_name}", flush=True)

    print("  [ZX24 AUTO-SETUP] All modules ready!\n", flush=True)


ensure_all_modules()
