#!/usr/bin/env python3
"""Computer Use Linux HTTP adaptörü — YALNIZCA stdlib.

Kabuk komutu çalıştıramayan ama HTTP konuşabilen harness'lar için
(uzak ajanlar, web arayüzleri, diğer makinelerdeki ajanlar). Sıfır bağımlılık.

Çalıştır:
  python3 server.py --host 127.0.0.1 --port 8788

API (hepsi POST, JSON gövde; GET /health ve GET /caps de var):
  GET  /health                 -> {"ok": true}
  GET  /caps                   -> yetenekler
  POST /observe                -> tam durum
  POST /windows                -> pencereler
  POST /tree    {window_ref}   -> erişilebilirlik ağacı (metin)
  POST /find    {query, window_ref}
  POST /click   {ref}
  POST /set_text{ref, text}
  POST /key     {combo}
  POST /type    {text}
  POST /screenshot {path, window_ref, max_width, screen, region}  -> meta (+ GET /screenshot.png)
  POST /window_action {ref, action}         activate | close | minimize
  POST /click_at {x, y, button, double, from_screenshot}
  POST /move    {x, y, from_screenshot}     imleci tıkla olmadan taşı
  POST /scroll  {steps, horizontal, x, y}   POST /drag {x1, y1, x2, y2}
  Koordinatlar ekran pikseli; from_screenshot:true (ya da --from-shot-default) → son görüntünün pikseli
  POST /cursor  {x, y, from_screenshot}   POST /cursor_hide   ajanın görünür imleci
  POST /terminals               POST /terminal_read {ref, history}
  POST /terminal_send {ref, text, enter, keys}
  POST /run     {command, session, timeout}
  POST /screen  {session}
  POST /send_keys {keys, session}
  POST /sessions                POST /cleanup   (yalnız kendi açtığı oturumları kapatır)
  POST /launch  {argv, wait}   programı ağacı açık başlat (Electron'a bayrak)
  POST /click_text {text, window_ref, role, exact}   adıyla bul + tıkla (tek okuma)
  POST /fill    {ref, text, enter}
  POST /wait    {element | window_title | gone, window_ref, timeout}
  POST /batch   {steps: [{method, ...}], after}   adımlar sırayla, ilk hatada durur
  Eylem uçlarına "after": true eklenirse yanıtta "after" (arayüzde ne değişti) döner.

Güvenlik: varsayılan olarak yalnızca localhost'a bağlanır. Başka bir arayüze
token'sız (veya 24 karakterden kısa token'la) bağlanmayı REDDEDER — masaüstü
kontrolü ağa açılmış olurdu. Token verilince Authorization: Bearer <token>
zorunludur; sabit zamanlı karşılaştırılır. Token'ı komut satırına değil
CUL_TOKEN'a ya da --token-file'a koyun (ps çıktısında görünmesin).
--tls-cert/--tls-key ile HTTPS; ağ üzerinden düz HTTP'de token okunabilir,
TLS yoksa SSH tüneli kullanın. Kurulum: deploy/install-service.sh.

Tarayıcı koruması: `Origin` ya da çapraz site `Sec-Fetch-Site` taşıyan istekler
reddedilir (bir web sayfası localhost'taki servise istek atıp komut
çalıştıramasın). Token'sız çalışırken `Host` da yerel ad olmalıdır (DNS
yeniden bağlama). Tarayıcıdan bilerek erişilecekse: --allow-origin URL.
İstekler tek tek işlenir (çekirdek iş parçacığı güvenli değildir).
"""
from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import secrets
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

_HERE = os.path.dirname(os.path.abspath(__file__))
for cand in (os.path.join(_HERE, "..", "..", "core"),
             os.path.join(_HERE, "..", "core")):
    cand = os.path.abspath(cand)
    if os.path.isdir(os.path.join(cand, "computer_use_linux")) and cand not in sys.path:
        sys.path.insert(0, cand)

TOKEN = None
ALLOW_ORIGINS: set[str] = set()
_NR = None
_LOCK = threading.RLock()                # çekirdek iş parçacığı güvenli değil: sırayla
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
_AFTER_OK = {"click", "click_at", "click_text", "fill", "set_text", "key", "type",
             "window_action", "move", "scroll", "drag", "batch"}
MAX_BODY = 4 * 1024 * 1024   # type/set_text için bol; daha büyüğü hata
MIN_REMOTE_TOKEN = 24


class BadRequest(Exception):
    """İstemci hatası (400) — gövde okunamadı veya çok büyük."""


def get_nr():
    global _NR
    with _LOCK:
        if _NR is None:
            from computer_use_linux import ComputerUseLinux
            _NR = ComputerUseLinux(long_lived=True)
        return _NR


def _finite_float(val, name: str) -> float:
    """Reject bool and non-finite (NaN/Inf) floats with HTTP 400."""
    if isinstance(val, bool):
        raise BadRequest(f"{name} sayı olmalı (bool değil)")
    try:
        out = float(val)
    except (TypeError, ValueError) as exc:
        raise BadRequest(f"{name} geçersiz sayı: {val!r}") from exc
    if not math.isfinite(out):
        raise BadRequest(f"{name} sonlu bir sayı olmalı")
    return out


def _strict_int(val, name: str) -> int:
    """Reject bool and non-integer/non-finite inputs with HTTP 400."""
    if isinstance(val, bool):
        raise BadRequest(f"{name} tam sayı olmalı (bool değil)")
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        try:
            return int(val)
        except ValueError as exc:
            raise BadRequest(f"{name} geçersiz tam sayı: {val!r}") from exc
    raise BadRequest(f"{name} tam sayı olmalı")


def _host_name(host: str) -> str:
    """'127.0.0.1:8788' → '127.0.0.1', '[::1]:8788' → '[::1]'."""
    if host.startswith("["):
        return host.split("]", 1)[0] + "]"
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def _need(body: dict, key: str):
    """Zorunlu alan; yoksa 400 (çekirdekten gelen KeyError ile karışmasın)."""
    if key not in body:
        raise BadRequest(f"eksik alan: {key}")
    return body[key]


def dispatch(method: str, body: dict):
    """Tek istek: sırayla (kilit), istenirse eylem sonrası farkla."""
    with _LOCK:
        nr = get_nr()
        after = bool(body.get("after")) and method in _AFTER_OK
        before = None
        if after:
            try:
                before = nr.windows()
            except Exception:
                before = None
        result = _dispatch(method, body)
        if after:
            result = result if isinstance(result, dict) else {"result": result}
            result["after"] = nr.after(before_windows=before)
        return result


def _batch(body: dict):
    steps = body.get("steps")
    if not isinstance(steps, list) or not steps or not all(isinstance(x, dict) for x in steps):
        raise BadRequest("batch: 'steps' boş olmayan nesne listesi olmalı")
    out = []
    for i, st in enumerate(steps):
        m = st.get("method")
        if not isinstance(m, str) or m in ("batch", "launch"):
            raise BadRequest(f"batch adım {i}: geçersiz 'method'")
        try:
            out.append({"method": m, "ok": True, "result": _dispatch(m, st)})
        except Exception as e:
            code = getattr(e, "code", None)
            out.append({"method": m, "ok": False, "error": str(e),
                        **({"code": code} if code else {}),
                        **(getattr(e, "details", None) or {})})
            break
    return {"ok": all(r["ok"] for r in out) and len(out) == len(steps),
            "steps": out, "skipped": len(steps) - len(out)}


def _dispatch(method: str, body: dict):
    nr = get_nr()
    if method == "batch":
        return _batch(body)
    if method == "click_text":
        return nr.click_text(_need(body, "text"), window_ref=body.get("window_ref"),
                             role=body.get("role"), exact=bool(body.get("exact")))
    if method == "fill":
        return {"ok": nr.fill(_need(body, "ref"), body.get("text", ""),
                              enter=bool(body.get("enter")))}
    if method == "wait":
        return nr.wait_for(element=body.get("element"), window_title=body.get("window_title"),
                           gone=body.get("gone"), window_ref=body.get("window_ref"),
                           timeout=_finite_float(body.get("timeout", 10.0), "timeout"))
    if method == "caps":
        return nr.capabilities()
    if method == "observe":
        snap = {"capabilities": nr.capabilities(), "windows": [], "terminals": []}
        try:
            snap["windows"] = [w.to_dict() for w in nr.windows()]
        except Exception as e:
            snap["windows_error"] = str(e)
        try:
            snap["terminals"] = nr.terminals()
        except Exception as e:
            snap["terminals_error"] = str(e)
        if body.get("window_ref"):
            snap["tree"] = nr.tree(body["window_ref"])
        return snap
    if method == "windows":
        return [w.to_dict() for w in nr.windows()]
    if method == "launch":
        argv = body.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
            raise ValueError("launch: 'argv' boş olmayan metin listesi olmalı")
        return nr.launch(argv, _finite_float(body.get("wait", 15.0), "wait"))
    if method == "tree":
        return {"tree": nr.tree(body.get("window_ref") or "",
                                interactive=bool(body.get("interactive")),
                                root=body.get("root") or None)}
    if method == "find":
        return [{"ref": e.ref, "role": e.role.value, "name": e.name,
                 "value": e.value, "actions": e.actions}
                for e in nr.find(body.get("query", ""), body.get("window_ref"))]
    if method == "click":
        return {"ok": nr.click(_need(body, "ref"))}
    if method == "set_text":
        return {"ok": nr.set_text(_need(body, "ref"), body.get("text", ""))}
    if method == "key":
        return {"ok": nr.key(body.get("combo", ""), window_ref=body.get("window_ref"))}
    if method == "type":
        return {"ok": nr.type_text(body.get("text", ""), window_ref=body.get("window_ref"))}
    if method == "screenshot":
        region = body.get("region")
        # Varsayılanlar CLI/MCP ile aynı: model için küçültülmüş (1568 px) ve
        # pencere/bölge verilmediyse etkin pencerenin ekranı. 0 / "all" eskisi.
        screen = body.get("screen")
        if screen is None and not body.get("window_ref") and not region:
            screen = "active"
        return nr.screenshot(body.get("path"), window_ref=body.get("window_ref"),
                             max_width=_strict_int(body.get("max_width",
                                                    os.environ.get("CUL_SHOT_MAX_WIDTH", "1568")), "max_width"),
                             screen=screen,
                             region=tuple(_finite_float(v, "region") for v in region) if region else None).to_dict()
    if method == "window_action":
        return {"ok": nr.window_action(_need(body, "ref"), _need(body, "action"))}
    if method == "click_at":
        x, y = nr.screen_point(_finite_float(_need(body, "x"), "x"), _finite_float(_need(body, "y"), "y"),
                               bool(body.get("from_screenshot", FROM_SHOT_DEFAULT)))
        nr.click_at(x, y, button=body.get("button", "left"),
                    count=2 if body.get("double") else 1)
        return {"ok": True, "clicked": [x, y]}
    if method == "move":
        x, y = nr.screen_point(_finite_float(_need(body, "x"), "x"), _finite_float(_need(body, "y"), "y"),
                               bool(body.get("from_screenshot", FROM_SHOT_DEFAULT)))
        return {"ok": nr.move(x, y), "at": [x, y]}
    if method == "cursor":
        x, y = nr.screen_point(_finite_float(_need(body, "x"), "x"), _finite_float(_need(body, "y"), "y"),
                               bool(body.get("from_screenshot", FROM_SHOT_DEFAULT)))
        return {"ok": nr.cursor(x, y), "at": [x, y]}
    if method == "cursor_hide":
        return {"ok": nr.cursor_hide()}
    if method == "scroll":
        at = None
        if "x" in body and "y" in body:
            at = nr.screen_point(_finite_float(body["x"], "x"), _finite_float(body["y"], "y"),
                                 bool(body.get("from_screenshot", FROM_SHOT_DEFAULT)))
        return {"ok": nr.scroll(_strict_int(body.get("steps", 1), "steps"), _strict_int(body.get("horizontal", 0), "horizontal"), at=at)}
    if method == "drag":
        fs = bool(body.get("from_screenshot", FROM_SHOT_DEFAULT))
        a = nr.screen_point(_finite_float(_need(body, "x1"), "x1"), _finite_float(_need(body, "y1"), "y1"), fs)
        b = nr.screen_point(_finite_float(_need(body, "x2"), "x2"), _finite_float(_need(body, "y2"), "y2"), fs)
        btn = body.get("button", "left")
        if not isinstance(btn, str):
            raise ValueError(f"bilinmeyen fare düğmesi: {btn}")
        raw_steps = body.get("steps", 12)
        if isinstance(raw_steps, bool) or not isinstance(raw_steps, int):
            raise ValueError("steps bir tam sayı olmalı")
        return {"ok": nr.drag(a[0], a[1], b[0], b[1], button=btn, steps=raw_steps)}
    if method == "terminals":
        return nr.terminals()
    if method == "terminal_read":
        return {"screen": nr.terminal_read(_need(body, "ref"), _strict_int(body.get("history", 0), "history"))}
    if method == "terminal_send":
        return {"ok": nr.terminal_send(_need(body, "ref"), body.get("text", ""),
                                       enter=bool(body.get("enter")), keys=body.get("keys"))}
    if method == "run":
        return nr.run(body.get("command", ""), body.get("session", "default"),
                      _finite_float(body.get("timeout", 30.0), "timeout")).to_dict()
    if method == "screen":
        return {"screen": nr.read_screen(body.get("session", "default"))}
    if method == "send_keys":
        return {"ok": nr.send_keys(body.get("keys", ""), body.get("session", "default"))}
    if method == "sessions":
        return nr.sessions()
    if method == "cleanup":
        return {"closed": nr.cleanup()}
    raise LookupError(f"bilinmeyen yöntem: {method}")


class Handler(BaseHTTPRequestHandler):
    server_version = "ComputerUseLinux"
    timeout = 60   # sessiz bağlantı bir iş parçacığını sonsuza dek tutmasın

    def _send(self, code: int, obj) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _browser_blocked(self) -> bool:
        """Tarayıcıdan gelen (Origin / çapraz site) ya da yerel olmayan Host'lu
        (DNS yeniden bağlama) isteği reddet."""
        origin = self.headers.get("Origin")
        if origin is not None and origin not in ALLOW_ORIGINS:
            return True
        if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site") and not ALLOW_ORIGINS:
            return True
        if not TOKEN and _host_name(self.headers.get("Host") or "") not in _LOCAL_HOSTS | {""}:
            return True
        return False

    def _authed(self) -> bool:
        if not TOKEN:
            return True
        h = self.headers.get("Authorization", "")
        return hmac.compare_digest(h.encode(), f"Bearer {TOKEN}".encode())

    def log_message(self, *a):  # sessiz
        pass

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise BadRequest("Content-Length sayı değil")
        if n > MAX_BODY:
            raise BadRequest(f"gövde çok büyük ({n} bayt, sınır {MAX_BODY})")
        if n <= 0:
            return {}
        try:
            body = json.loads(self.rfile.read(n))
        except (ValueError, UnicodeDecodeError) as e:
            raise BadRequest(f"gövde geçerli JSON değil: {e}")
        if not isinstance(body, dict):
            raise BadRequest("gövde bir JSON nesnesi olmalı")
        return body

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/")
        if path == "/health":
            from computer_use_linux import __version__
            return self._send(200, {"ok": True, "version": __version__})
        if self._browser_blocked():
            return self._send(403, {"error": "tarayıcıdan erişim kapalı (--allow-origin)"})
        if not self._authed():
            return self._send(401, {"error": "yetkisiz"})
        if path == "/caps":
            try:
                return self._send(200, dispatch("caps", {}))
            except Exception as e:
                return self._send(500, {"error": str(e)})
        if path == "/screenshot.png":
            with _LOCK:
                shot = get_nr().last_screenshot()
                if shot is None or not os.path.exists(shot.path):
                    return self._send(404, {"error": "önce POST /screenshot"})
                with open(shot.path, "rb") as f:
                    data = f.read()
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                # kayıt dosyası değiştirilmiş olabilir: PNG olmayan dosyayı asla sunma
                return self._send(404, {"error": "son ekran görüntüsü PNG değil"})
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return None
        return self._send(404, {"error": "bulunamadı"})

    def do_POST(self):
        if self._browser_blocked():
            return self._send(403, {"error": "tarayıcıdan erişim kapalı (--allow-origin)"})
        if not self._authed():
            return self._send(401, {"error": "yetkisiz"})
        method = urlparse(self.path).path.rstrip("/").lstrip("/")
        try:
            return self._send(200, dispatch(method, self._body()))
        except BadRequest as e:
            return self._send(400, {"error": str(e)})
        except KeyError as e:
            return self._send(400, {"error": f"eksik alan: {e.args[0]}"})
        except LookupError as e:
            return self._send(404, {"error": str(e)})
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except NotImplementedError:
            return self._send(501, {"error": "bu makinede mevcut değil"})
        except Exception as e:
            code = getattr(e, "code", None)
            if code:                         # STALE_REF / AMBIGUOUS_TARGET / TIMEOUT …
                # ayrıntılar (ör. AMBIGUOUS_TARGET adayları) CLI --json'daki gibi taşınır
                return self._send(409, {"error": str(e), "code": code,
                                        **(getattr(e, "details", None) or {})})
            return self._send(500, {"error": str(e)})


# Koordinatlar varsayılan olarak ekran pikseli (HTTP istemcileri genelde
# betik). MCP gibi "son ekran görüntüsünün pikseli" isteyen sunucu:
# --from-shot-default ya da CUL_HTTP_FROM_SHOT=1. İstekteki from_screenshot her zaman kazanır.
FROM_SHOT_DEFAULT = os.environ.get("CUL_HTTP_FROM_SHOT", "0") == "1"


def main(argv=None) -> int:
    global TOKEN, FROM_SHOT_DEFAULT
    from computer_use_linux import __version__
    p = argparse.ArgumentParser(description="Computer Use Linux HTTP adaptörü")
    p.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8788)
    p.add_argument("--token", default=os.environ.get("CUL_TOKEN"),
                   help="Bearer token (tercihen CUL_TOKEN ya da --token-file)")
    p.add_argument("--token-file", default=os.environ.get("CUL_TOKEN_FILE"),
                   help="token'ı bu dosyadan oku (ilk satır)")
    p.add_argument("--tls-cert", default=os.environ.get("CUL_TLS_CERT"))
    p.add_argument("--tls-key", default=os.environ.get("CUL_TLS_KEY"))
    p.add_argument("--gen-token", action="store_true", help="rastgele token yaz ve çık")
    p.add_argument("--from-shot-default", action="store_true",
                   help="koordinatlar varsayılan olarak son ekran görüntüsünün pikseli (MCP gibi)")
    p.add_argument("--allow-origin", action="append", default=[],
                   help="bu tarayıcı kökeninden gelen isteklere izin ver (tekrarlanabilir)")
    a = p.parse_args(argv)
    if a.from_shot_default:
        FROM_SHOT_DEFAULT = True
    if a.gen_token:
        print(secrets.token_urlsafe(32))
        return 0
    TOKEN = a.token
    ALLOW_ORIGINS.update(a.allow_origin)
    if a.token_file:
        try:
            with open(a.token_file) as f:
                TOKEN = f.readline().strip()
        except OSError as e:
            print(f"HATA: token dosyası okunamadı: {e}", file=sys.stderr)
            return 2
        if not TOKEN:
            # boş dosya sessizce "token yok" kipine düşmesin
            print(f"HATA: token dosyası boş: {a.token_file}", file=sys.stderr)
            return 2
    TOKEN = TOKEN or None
    if a.host not in ("127.0.0.1", "localhost", "::1"):
        if not TOKEN or len(TOKEN) < MIN_REMOTE_TOKEN:
            print("HATA: localhost dışına açmak masaüstünü ağa açar; en az "
                  f"{MIN_REMOTE_TOKEN} karakterlik token gerekir "
                  "(üretmek için: computer-use-linux-http --gen-token).", file=sys.stderr)
            return 2
        if not a.tls_cert:
            print("UYARI: TLS yok — token ağda düz metin gider. --tls-cert/--tls-key "
                  "verin ya da SSH tüneli kullanın.", file=sys.stderr)
    if bool(a.tls_cert) != bool(a.tls_key):
        print("HATA: --tls-cert ve --tls-key birlikte verilmeli.", file=sys.stderr)
        return 2
    try:
        srv = ThreadingHTTPServer((a.host, a.port), Handler)
    except OSError as e:
        print(f"HATA: {a.host}:{a.port} dinlenemiyor: {e}", file=sys.stderr)
        return 2
    scheme = "http"
    if a.tls_cert:
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(a.tls_cert, a.tls_key)
        except (OSError, ssl.SSLError) as e:
            print(f"HATA: TLS sertifikası yüklenemedi: {e}", file=sys.stderr)
            return 2
        # El sıkışma accept'te değil istek iş parçacığında olsun: yavaş/bozuk
        # bir istemci diğer bağlantıları bekletmesin.
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True,
                                     do_handshake_on_connect=False)
        scheme = "https"
    print(f"Computer Use Linux HTTP: {scheme}://{a.host}:{a.port}  (token: {'var' if TOKEN else 'yok'})",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nkapanıyor...")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
