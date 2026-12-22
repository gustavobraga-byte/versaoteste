#!/usr/bin/env python3
"""inkling_bridge.py — ponte HTTP local → API Inkling (Mercurio/UFV) via SOCKS5 (VPN).

A API Inkling (`cl1.mercurio.dti.ufv.br:11437`, modelo `inkling-2-mini`) exige
Bearer Token e só é alcançável por dentro da VPN. O OpenCode não fala SOCKS5;
esta ponte escuta em 127.0.0.1:<porta> e encaminha cada requisição pelo SOCKS5
do ovpn-socks (127.0.0.1:1081), injetando o cabeçalho Authorization a partir do
arquivo de token (fora do Drive; permissão 600). O token NÃO fica em config nem
em log.

Uso:
    python3 inkling_bridge.py --listen 127.0.0.1:11538 \
        --token-file /root/.config/ufvai/inkling/token
"""
from __future__ import annotations

import argparse
import os
import socket
import struct
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("conexão SOCKS encerrada")
        buf += chunk
    return buf


def socks5_connect(proxy: tuple[str, int], host: str, port: int, timeout: float = 20.0) -> socket.socket:
    """Abre uma conexão TCP pelo SOCKS5 (método sem autenticação) até host:port."""
    s = socket.create_connection(proxy, timeout=timeout)
    s.settimeout(timeout)
    s.sendall(b"\x05\x01\x00")
    rep = _recv_exact(s, 2)
    if rep != b"\x05\x00":
        raise ConnectionError(f"SOCKS5 recusou: {rep!r}")
    # v0.7.13-guia: aceita também NOME de host (ATYP=3) — resolve no próprio
    # SOCKS5 da VPN (nomes internos da UFV não resolvem fora dela).
    try:
        addr = b"\x01" + socket.inet_aton(host)
    except OSError:
        _hb = host.encode("idna")
        addr = b"\x03" + bytes([len(_hb)]) + _hb
    s.sendall(b"\x05\x01\x00" + addr + struct.pack(">H", port))
    head = _recv_exact(s, 4)
    if head[0] != 5 or head[1] != 0:
        raise ConnectionError(f"SOCKS5 connect falhou (código {head[1]})")
    atyp = head[3]
    if atyp == 1:
        _recv_exact(s, 4)
    elif atyp == 3:
        n = _recv_exact(s, 1)[0]
        _recv_exact(s, n)
    elif atyp == 4:
        _recv_exact(s, 16)
    _recv_exact(s, 2)
    return s


class _ClientGone(Exception):
    pass


class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Preenchidos em main()
    socks = ("127.0.0.1", 1081)
    upstream_ip = "200.235.187.140"
    upstream_port = 11437
    upstream_host = "cl1.mercurio.dti.ufv.br"
    token_file = ""
    token_url = ""
    no_auth = False
    upstream_url = ""
    _token_cache = ""

    def log_message(self, fmt, *args):  # noqa: A003
        sys.stderr.write("[inkling-bridge] " + (fmt % args) + "\n")

    def _read_body(self) -> bytes:
        length = self.headers.get("Content-Length")
        if length:
            return self.rfile.read(int(length))
        if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            out = b""
            while True:
                line = self.rfile.readline().strip()
                size = int(line.split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                out += self.rfile.read(size)
                self.rfile.read(2)
            return out
        return b""

    def _token(self) -> str:
        """Token Bearer: arquivo 0600 → env → serviço interno (só memória).

        v0.7.13-guia — **modo organizacional**: definindo ``--token-url`` (ou
        ``INKLING_TOKEN_URL``) a ponte busca o token num serviço da rede da UFV,
        que só responde a quem está NA VPN, e guarda o valor **apenas em
        memória** (nunca no disco, no Drive ou em log). Para um gateway que já
        injeta o token no servidor, use ``--no-auth`` e ``--upstream-url``.
        """
        if getattr(self, "no_auth", False):
            return ""
        try:
            tok = Path(self.token_file).read_text().strip()
            if tok:
                return tok
        except OSError:
            pass
        tok = os.environ.get("INKLING_TOKEN", "").strip()
        if tok:
            return tok
        url = getattr(self, "token_url", "") or os.environ.get("INKLING_TOKEN_URL", "").strip()
        if url:
            cached = __class__._token_cache
            if cached:
                return cached
            try:
                tok = self._fetch_token_url(url)
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"[inkling-bridge] token-url falhou: {exc!r}\n")
                return ""
            if tok:
                __class__._token_cache = tok
                sys.stderr.write("[inkling-bridge] token obtido do serviço interno (somente em memória)\n")
            return tok
        return ""

    @staticmethod
    def _fetch_token_url(url: str) -> str:
        """GET no serviço de token (rede da UFV, via SOCKS). Aceita JSON ou texto."""
        import json as _json
        from urllib.parse import urlsplit as _urlsplit
        parts = _urlsplit(url)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        if parts.scheme == "https":
            raise ValueError("use http interno (a própria VPN cifra o caminho)")
        if host in ("127.0.0.1", "localhost", "::1"):
            # teste local do serviço de token (sem passar pela VPN)
            up = socket.create_connection((host, port), timeout=10)
        else:
            up = socks5_connect(self.socks, host, port)
        try:
            req = (f"GET {path} HTTP/1.1\r\nHost: {parts.netloc}\r\n"
                   "Accept: application/json\r\nConnection: close\r\n\r\n")
            up.sendall(req.encode("latin-1"))
            buf = b""
            while True:
                chunk = up.recv(65536)
                if not chunk:
                    break
                buf += chunk
        finally:
            try:
                up.close()
            except OSError:
                pass
        head, _, body = buf.partition(b"\r\n\r\n")
        if b" 200 " not in head.split(b"\r\n", 1)[0] + b" ":
            raise RuntimeError(f"HTTP {head.split(b'\r\n', 1)[0]!r}")
        text = body.decode("utf-8", "replace").strip()
        try:
            data = _json.loads(text)
            if isinstance(data, dict):
                tok = str(data.get("token") or data.get("access_token") or "").strip()
                if tok:
                    return tok
        except ValueError:
            pass
        if text and " " not in text and len(text) >= 8:
            return text
        return ""

    def _proxy(self) -> None:
        started = False
        try:
            body = self._read_body()
            sys.stderr.write(f"[inkling-bridge] {self.command} {self.path} body={len(body)}B\n")
            sys.stderr.flush()
            try:
                _dd = os.environ.get("INKLING_BRIDGE_DUMP_DIR", "").strip()
                if _dd and body:
                    from time import time as _t
                    import pathlib as _pl
                    _pl.Path(_dd).mkdir(parents=True, exist_ok=True)
                    import threading as _th
                    _th.Thread(target=lambda: _pl.Path(_dd, f"req-{int(_t()*1000)}-{len(body)}.json").write_bytes(body), daemon=True).start()
            except Exception:
                pass
            lines = [f"{self.command} {self.path} HTTP/1.1",
                     f"Host: {self.upstream_host}"]
            skip = {"host", "connection", "proxy-connection", "content-length",
                    "accept-encoding", "transfer-encoding", "authorization"}
            for name, value in self.headers.items():
                if name.lower() in skip:
                    continue
                lines.append(f"{name}: {value}")
            tok = self._token()
            if tok:
                lines.append(f"Authorization: Bearer {tok}")
            lines.append("Connection: close")
            if body or self.command in ("POST", "PUT", "PATCH"):
                lines.append(f"Content-Length: {len(body)}")
            head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

            up = socks5_connect(self.socks, self.upstream_ip, self.upstream_port)
            try:
                up.settimeout(None)
                up.sendall(head + body)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = up.recv(65536)
                    if not chunk:
                        raise ConnectionError("upstream fechou antes do cabeçalho")
                    buf += chunk
                resp_head, _, rest = buf.partition(b"\r\n\r\n")
                started = True
                self.wfile.write(resp_head + b"\r\n\r\n")
                if rest:
                    self.wfile.write(rest)
                self.wfile.flush()
                while True:
                    chunk = up.recv(65536)
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except (ConnectionResetError, BrokenPipeError):
                        # o cliente (OpenCode) fechou depois de receber o fim
                        # do stream — não é erro da ponte
                        raise _ClientGone()
            finally:
                try:
                    up.close()
                except OSError:
                    pass
        except _ClientGone:
            return
        except Exception as exc:  # noqa: BLE001
            try:
                import traceback as _tb
                sys.stderr.write(f"[inkling-bridge] ERRO: {exc!r}\n")
                _tb.print_exc(file=sys.stderr)
                sys.stderr.flush()
            except Exception:  # noqa: BLE001
                pass
            try:
                if not started:
                    msg = ('{"error":{"message":"inkling_bridge: %s","type":"bridge_error"}}'
                           % str(exc).replace('"', "'")).encode()
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(msg)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(msg)
            except Exception:  # noqa: BLE001
                pass
        finally:
            self.close_connection = True

    do_GET = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_PATCH = _proxy
    do_DELETE = _proxy
    do_HEAD = _proxy


class BridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    ap = argparse.ArgumentParser(description="Ponte local para a API Inkling (Mercurio UFV) via SOCKS5")
    ap.add_argument("--listen", default="127.0.0.1:11538")
    ap.add_argument("--socks", default="127.0.0.1:1081")
    ap.add_argument("--upstream-ip", default="200.235.187.140")
    ap.add_argument("--upstream-port", type=int, default=11437)
    ap.add_argument("--upstream-host", default="cl1.mercurio.dti.ufv.br")
    ap.add_argument("--token-file", default="/root/.config/ufvai/inkling/token")
    ap.add_argument("--token-url", default="",
                    help="URL interna (só via VPN) que devolve o token; fica só em memória")
    ap.add_argument("--no-auth", action="store_true",
                    help="não injeta Authorization (um gateway no lado UFV já injeta o token)")
    ap.add_argument("--upstream-url", default="",
                    help="ex.: http://pesquisai-gateway.ufv:8080 — substitui host/porta padrão")
    args = ap.parse_args()

    host, port = args.listen.rsplit(":", 1)
    BridgeHandler.socks = (args.socks.rsplit(":", 1)[0], int(args.socks.rsplit(":", 1)[1]))
    BridgeHandler.upstream_ip = args.upstream_ip
    BridgeHandler.upstream_port = args.upstream_port
    BridgeHandler.upstream_host = args.upstream_host
    BridgeHandler.token_file = args.token_file
    BridgeHandler.token_url = args.token_url or os.environ.get("INKLING_TOKEN_URL", "")
    BridgeHandler.no_auth = bool(args.no_auth or os.environ.get("INKLING_NO_AUTH", "") == "1")
    BridgeHandler.upstream_url = args.upstream_url or os.environ.get("INKLING_UPSTREAM_URL", "")
    if BridgeHandler.upstream_url:
        from urllib.parse import urlsplit as _us
        _u = _us(BridgeHandler.upstream_url)
        BridgeHandler.upstream_ip = _u.hostname or BridgeHandler.upstream_ip
        BridgeHandler.upstream_port = int(_u.port or 80)
        BridgeHandler.upstream_host = _u.netloc or BridgeHandler.upstream_host

    srv = BridgeServer((host, int(port)), BridgeHandler)
    print(f"[inkling-bridge] http://{host}:{port} → {args.upstream_host}@"
          f"{args.upstream_ip}:{args.upstream_port} via SOCKS {args.socks}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
