#!/usr/bin/env python3
"""guia_token_service.py — serviço interno (só-VPN) que entrega o token do
Assistente Guia UFV para as pontes dos usuários autenticados na VPN.

Como funciona (opção B do projeto "Assistente Guia UFV")
-------------------------------------------------------
* Roda **dentro da rede da UFV** (ex.: junto ao Mercurio/DTI), atrás do
  firewall — de fora da VPN ele nem é alcançável.
* Responde ``GET /pesquisai/token`` → ``{"token": "..."}`` **somente** se o IP
  de origem pertence à rede do túnel da VPN (ACL por IP, padrão 10.255.0.0/16;
  o túnel da UFV entrega 10.255.x.x conforme ``state.json`` da VPN do UFVAI).
* O token fica num arquivo 0600 no servidor (``--token-file``) e **nunca** é
  gravado em log.
* Na máquina do usuário (Colab), a ponte ``inkling_bridge.py`` é iniciada com
  ``--token-url http://<host-interno>:<porta>/pesquisai/token`` e guarda o
  valor **somente em memória**.

Uso no servidor da UFV:
    python3 guia_token_service.py --listen 0.0.0.0:8099 \
        --token-file /etc/pesquisai/guia_ufv_token \
        --allow 10.255.0.0/16

Verificação (de uma máquina na VPN):
    curl http://<host-interno>:8099/pesquisai/health
    curl http://<host-interno>:8099/pesquisai/token
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_REQ_BYTES = 0


class TokenServiceHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "guia-token-service/1.0"

    token_file = "/etc/pesquisai/guia_ufv_token"
    token_path = "/pesquisai/token"
    health_path = "/pesquisai/health"
    allowed = [ipaddress.ip_network("10.255.0.0/16")]

    def log_message(self, fmt, *args):  # noqa: A003 — sem corpo/segredo no log
        sys.stderr.write("[guia-token] " + (fmt % args) + "\n")

    # ── ACL ────────────────────────────────────────────────────────────
    def _addr(self) -> str:
        raw = (self.client_address or ("", 0))[0]
        return str(raw or "")

    def _permitido(self) -> bool:
        ip = self._addr()
        if ip.startswith("::ffff:"):
            ip = ip[7:]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        if addr.is_loopback:
            return True
        return any(addr in net for net in self.allowed)

    # ── respostas ──────────────────────────────────────────────────────
    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == self.health_path:
            self._json(200, {"ok": True, "service": "guia-token-service",
                             "time": int(time.time())})
            return
        if path != self.token_path:
            self._json(404, {"error": "rota desconhecida"})
            return
        if not self._permitido():
            sys.stderr.write(f"[guia-token] negado para {self._addr()}\n")
            self._json(403, {"error": "acesso permitido somente a partir da VPN da UFV"})
            return
        try:
            tok = Path(self.token_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            sys.stderr.write(f"[guia-token] falha ao ler token: {exc}\n")
            self._json(500, {"error": "token indisponível no servidor"})
            return
        if not tok:
            self._json(500, {"error": "token vazio no servidor"})
            return
        self._json(200, {"token": tok})

    do_POST = do_GET


class TokenServiceServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    ap = argparse.ArgumentParser(description="Serviço de token (só-VPN) do Assistente Guia UFV")
    ap.add_argument("--listen", default="0.0.0.0:8099")
    ap.add_argument("--token-file", default="/etc/pesquisai/guia_ufv_token")
    ap.add_argument("--token-path", default="/pesquisai/token")
    ap.add_argument("--health-path", default="/pesquisai/health")
    ap.add_argument("--allow", action="append", default=[],
                    help="rede permitida (CIDR). Padrão: 10.255.0.0/16 (túnel da VPN UFV)")
    args = ap.parse_args()

    redes = [ipaddress.ip_network(c, strict=False) for c in args.allow] if args.allow else []
    if not redes:
        redes = [ipaddress.ip_network("10.255.0.0/16")]
    host, port = args.listen.rsplit(":", 1)
    TokenServiceHandler.token_file = args.token_file
    TokenServiceHandler.token_path = args.token_path
    TokenServiceHandler.health_path = args.health_path
    TokenServiceHandler.allowed = redes

    srv = TokenServiceServer((host, int(port)), TokenServiceHandler)
    print(f"[guia-token] http://{host}:{port}{args.token_path} · arquivo {args.token_file} · "
          f"redes permitidas: {', '.join(str(r) for r in redes)}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
