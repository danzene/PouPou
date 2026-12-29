"""API de busca e comparação de preços (Fase 3 — com categorias, identidade e sparkline).

Endpoints:
    GET /categorias          -> categorias (com flag disponivel)
    GET /categoria/{slug}     -> produtos da categoria + ranking enriquecido
    GET /buscar?q=            -> produtos que casam (nome/EAN) + ranking enriquecido
    GET /produto/{ean}        -> um produto + ranking enriquecido
    GET /historico/{ean}      -> todos os snapshots por mercado (série completa)
    GET /                     -> front (front/index.html)

Cada linha de ranking traz: mercado (nome, slug, cor_badge, logo_url), preço,
preço/unidade, origem, data, sparkline (série curta) e tendência textual.
Roda com:  python -m uvicorn api.main:app --port 8000
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv
from fastapi import Body, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as ErroHTTP

from analise import normalizar
from analise.ranking import _unaccent, buscar_com_tipos
from db import database
from api import paginas, parceiros, recrutadores

load_dotenv()
RAIZ = Path(__file__).resolve().parent.parent
FRONT = RAIZ / "front" / "index.html"
LOGOS_DIR = RAIZ / "front" / "logos"
SUPABASE_URL = os.getenv("SUPABASE_URL", "https://ijtnozcomqzxfaidurso.supabase.co").rstrip("/")

# sem /docs, /redoc e /openapi.json: a lista de endereços do servidor não é pública
app = FastAPI(title="Comparador de Preços — RM Campinas", version="0.5", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(GZipMiddleware, minimum_size=1000)   # fora da Vercel ninguém garante a compressão


class _SemWww:
    """www.poupouapp.com.br manda pro endereço principal (a Vercel fazia isso; o login é por endereço)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            host = dict(scope["headers"]).get(b"host", b"").decode("latin-1")
            if host.lower() == "www.poupouapp.com.br":
                q = scope.get("query_string", b"").decode("latin-1")
                # um "/" só no começo: "//outro.site" viraria endereço de fora
                url = "https://poupouapp.com.br/" + scope["path"].lstrip("/") + (f"?{q}" if q else "")
                return await RedirectResponse(url, status_code=308)(scope, receive, send)
        await self.app(scope, receive, send)


app.add_middleware(_SemWww)


class _Protecao:
    """Proteções do navegador em toda resposta: nenhum outro site abre o PouPou dentro dele (clique enganado), só HTTPS,
    e o navegador não "adivinha" tipo de arquivo. Na gestão e no painel do parceiro (dinheiro e CPF), também só entra
    código do próprio site; no app isso fica de fora porque a medição dos anúncios (Google e Meta) carrega de fora."""
    FIXOS = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "SAMEORIGIN",
             "Referrer-Policy": "strict-origin-when-cross-origin", "Strict-Transport-Security": "max-age=31536000",
             "Permissions-Policy": "camera=(), geolocation=(), microphone=()"}
    BASE = "object-src 'none'; base-uri 'self'; frame-ancestors 'self'"

    def __init__(self, app):
        self.app = app
        self.fechada = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
                        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
                        f"img-src 'self' data: https:; connect-src 'self' {SUPABASE_URL}; form-action 'self'; " + self.BASE)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def envia(msg):
            if msg["type"] == "http.response.start":
                h = MutableHeaders(scope=msg)
                for k, v in self.FIXOS.items():
                    h.setdefault(k, v)
                h.setdefault("Content-Security-Policy", self.fechada if scope["path"] in ("/gestao", "/parceiros") else self.BASE)
            await send(msg)
        await self.app(scope, receive, envia)


app.add_middleware(_Protecao)


@app.exception_handler(ErroHTTP)
async def _erro_http(request: Request, exc: ErroHTTP):
    """Endereço errado aberto no navegador: página do PouPou com o caminho de volta, no lugar do "Not Found"."""
    if exc.status_code == 404 and request.method == "GET" and "text/html" in request.headers.get("accept", ""):
        return HTMLResponse((RAIZ / "front" / "404.html").read_text(encoding="utf-8"), 404, headers={"Cache-Control": "no-store"})
    return await http_exception_handler(request, exc)


# ---- Auth (Supabase): valida o Bearer token e diz QUEM é o usuário + se é premium ----
SUPABASE_ANON = os.getenv(
    "SUPABASE_ANON_KEY",
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6ImlqdG5vemNvbXF6"
    "eGZhaWR1cnNvIiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODY2NzY2MTAsImV4cCI6MjEwMjI1MjYxMH0."
    "9Hl9d2fK0yiD7WAaMZZfRuqAJeJ5F8skGIpWNkpfl9o")  # chave PÚBLICA (anon)
_tok_cache: dict = {}   # token -> (user_id, expira_em): evita bater no Supabase a cada request

# ---- Mercado Pago (pagamentos) ----
# .strip(): blinda contra espaço/tab/newline que vem colado no copy-paste do painel de env.
MP_ACCESS_TOKEN = os.getenv("MP_ACCESS_TOKEN", "").strip()            # SECRETO — nunca no front
MP_WEBHOOK_SECRET = os.getenv("MP_WEBHOOK_SECRET", "").strip()        # SECRETO — assina os webhooks
# Endereço público do app (volta do Mercado Pago, webhook, link de indicação). Domínio
# próprio desde out/2026. SITE_URL só pra sobrescrever (ex.: teste local); a antiga
# PUBLIC_BASE_URL ficou presa como "secret" na Vercel com o endereço velho, por isso é ignorada.
PUBLIC_BASE_URL = (os.getenv("SITE_URL") or "https://poupouapp.com.br").strip().rstrip("/")
# janela do 'ts' da assinatura do webhook: 3 dias, pra o REENVIO do MP (que acontece quando
# respondemos 500) também passar. Repetir um aviso não faz mal: o servidor consulta o status
# real no MP e a chave em mp_eventos impede creditar 2x.
_MP_TOLERANCIA_TS = 3 * 86400
# Preço e duração num só lugar: o SERVIDOR escolhe o valor a partir do id do plano —
# o cliente NUNCA manda preço. 'meses' é pra recorrência no cartão (auto_recurring).
PLANOS = {
    "mensal": {"valor": 9.90, "dias": 30, "meses": 1, "titulo": "PouPou+ Mensal"},
    "anual": {"valor": 99.90, "dias": 365, "meses": 12, "titulo": "PouPou+ Anual"},
}
# Folga do CARTÃO: o MP cobra a assinatura no mesmo dia de cada mês (e tenta de novo se o
# cartão recusar), mas cada cobrança libera 30 dias — em mês de 31 dias o acesso venceria
# ~1 dia ANTES da cobrança. Com assinatura ativa no cartão (mp_status 'authorized'), o acesso
# vale até a validade + esta folga. A folga só entra na CONFERÊNCIA (nunca é gravada), então
# não se acumula mês a mês. O front (assinanteAtivo) usa a mesma folga.
FOLGA_CARTAO = timedelta(days=3)
# ---- Formas de pagar (nov/2026; mensal no Pix em dez/2026) ----
#   mensal no cartão: assinatura que renova sozinha (preapproval) — ref "uid:mensal:cartao"
#   mensal no Pix: pagamento único de 30 dias, NÃO renova — ref "uid:mensal:pix:0"
#     (o Mercado Pago não oferece Pix Automático na API de assinaturas; conferido em 24/12/2026)
#   anual no Pix: pagamento único em DESTAQUE, com bônus — ref "uid:anual:pix:<dias de bônus>"
#   anual no cartão: pagamento ÚNICO (Checkout Pro), à vista ou em até N parcelas, NÃO renova —
#     ref "uid:anual:parcelado"
# Refs antigas continuam valendo no aviso do MP: ":avulso" (Pix/à vista de antes, sem bônus) e
# ":cartao" (assinaturas recorrentes, inclusive as anuais recorrentes de antes).
# Bônus do Pix anual, em dias (30 = "+1 mês grátis no Pix"). 0 = sem bônus: some da tela (o app lê
# /assinatura/oferta) e os pedidos NOVOS saem sem bônus. Só entra quando o MP confirma um pagamento
# Pix do anual; vale o bônus gravado no pedido (nunca o que o app manda), limitado a BONUS_PIX_MAX_DIAS.
BONUS_PIX_ANUAL_DIAS = 30
# Teto de segurança do bônus que o aviso do MP honra. O bônus de cada pedido vai na ref (escrita aqui
# no servidor, quem paga não muda) e é honrado mesmo que BONUS_PIX_ANUAL_DIAS baixe depois que a pessoa
# abriu o Pix (a oferta mostrada vale — CDC art. 30 e Termos 7.1/7.5). Nunca abaixo do maior bônus já usado.
BONUS_PIX_MAX_DIAS = 60
PARCELAS_MAX_ANUAL = 12          # anual no cartão: à vista ou em até 12x
# "sem juros" na tela: só é verdade se o parcelamento SEM ACRÉSCIMO estiver ligado na conta do
# Mercado Pago (quem paga os juros é o vendedor). Desligado lá -> pôr False aqui.
PARCELAS_SEM_JUROS = True


def _mp():
    """SDK do Mercado Pago (import tardio: não quebra o boot se o pacote faltar num env)."""
    import mercadopago
    return mercadopago.SDK(MP_ACCESS_TOKEN)


# conexão reaproveitada com o Supabase Auth (agora toda listagem de quem está logado valida o
# token pra saber se mostra o "onde"): sem abrir TLS novo a cada vez e sem esperar 8 s
_AUTH_HTTP = httpx.Client(timeout=3)


def _uid_do_header(authorization: str | None) -> str | None:
    """Valida o token do Supabase (via /auth/v1/user) e devolve o user_id (uuid), ou None."""
    if not authorization:
        return None
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1]
    ent = _tok_cache.get(token)
    if ent and ent[1] > time.time():
        return ent[0]
    uid = None
    for _ in range(2):   # falha de rede ou do Supabase não pode transformar assinante em visitante: tenta 2x
        try:
            r = _AUTH_HTTP.get(f"{SUPABASE_URL}/auth/v1/user",
                               headers={"Authorization": f"Bearer {token}", "apikey": SUPABASE_ANON})
            if r.status_code == 200:
                uid = r.json().get("id")
            if r.status_code < 500 and r.status_code != 429:
                break
        except Exception:  # noqa: BLE001
            pass
    if uid:
        _tok_cache[token] = (uid, time.time() + 300)  # cache 5 min
    return uid


_email_cache: dict = {}


def _email_do_header(authorization: str | None) -> str | None:
    """E-mail do usuário logado (via Supabase /auth/v1/user). Necessário pro payer_email do
    preapproval. Cacheado 5 min por token."""
    if not authorization:
        return None
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1]
    ent = _email_cache.get(token)
    if ent and ent[1] > time.time():
        return ent[0]
    try:
        r = httpx.get(f"{SUPABASE_URL}/auth/v1/user",
                      headers={"Authorization": f"Bearer {token}", "apikey": SUPABASE_ANON}, timeout=8)
        email = r.json().get("email") if r.status_code == 200 else None
    except Exception:  # noqa: BLE001
        email = None
    if email:
        _email_cache[token] = (email, time.time() + 300)
    return email


def _premium(conn, uid: str | None) -> bool:
    """True se o usuário é assinante COM validade no futuro OU está com o reverse trial
    de 3 dias ativo (lê profiles). A assinatura agora expira: plano='assinante' só libera
    enquanto plano_expira_em > agora (cada pagamento aprovado estende essa data no webhook)."""
    if not uid:
        return False
    r = conn.execute("SELECT plano, trial_ini, plano_expira_em, trial_dias, mp_status FROM profiles WHERE id = ?",
                     (uid,)).fetchone()
    if not r:
        return False
    if r["plano"] == "assinante":
        exp = r["plano_expira_em"]
        if not exp:
            return True   # compat: assinante legado sem validade (pré-Mercado Pago)
        if isinstance(exp, str):
            try:
                exp = datetime.fromisoformat(exp)
            except ValueError:
                return True
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if r["mp_status"] == "authorized":   # cartão ativo: folga até a próxima cobrança
            exp = exp + FOLGA_CARTAO
        return datetime.now(timezone.utc) < exp
    if r["plano"] == "trial" and r["trial_ini"]:
        ini = r["trial_ini"]
        if isinstance(ini, str):
            try:
                ini = datetime.fromisoformat(ini)
            except ValueError:
                return False
        if ini.tzinfo is None:
            ini = ini.replace(tzinfo=timezone.utc)
        dias = r["trial_dias"] or TRIAL_DIAS_PADRAO   # indicado teve trial dobrado (ver trial_iniciar)
        return datetime.now(timezone.utc) - ini < timedelta(days=dias)
    return False


def _admin_uid(conn, authorization: str | None) -> str | None:
    """Devolve o uid SÓ se o usuário autenticado for admin (is_admin em profiles); senão None.
    Todo endpoint /admin/* passa por aqui — sem admin, 403."""
    uid = _uid_do_header(authorization)
    if not uid:
        return None
    r = conn.execute("SELECT is_admin FROM profiles WHERE id = ?", (uid,)).fetchone()
    return uid if (r and r["is_admin"]) else None


def _cutoff_horas(horas: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=horas)).isoformat()


def _premium_req(conn, authorization: str | None) -> bool:
    """premium (teste ativo ou assinante) de quem fez a requisição; visitante sem token sai
    na hora (não consulta o Supabase)."""
    return _premium(conn, _uid_do_header(authorization)) if authorization else False


def _rk_publico(rk: list[dict]) -> list[dict]:
    """Ranking SEM identificar a loja, pra quem não tem PouPou+: só os preços, em ordem.
    O menor preço é público (é a isca); qualquer coisa que diga DE QUAL loja ele é fica de
    fora — nome, slug, id, cor, logo, link (o domínio já é o mercado), selo de clube (cada
    programa é de 1 mercado), horário da coleta (cada mercado coleta num horário próprio),
    preço "de"/desconto e sparkline."""
    return [{"preco": l["preco"], "preco_por_unidade": l.get("preco_por_unidade"),
             "rotulo_unidade": l.get("rotulo_unidade")} for l in rk]


def _resposta_privada(response: Response | None) -> None:
    """Resposta muda conforme quem pede (premium x visitante): nunca guardar em cache
    compartilhado (CDN) — senão a versão do assinante iria pro visitante."""
    if response is not None:
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Vary"] = "Authorization"


def _historico_agregado(series: dict[str, dict], atuais: set[str]) -> list[dict]:
    """Histórico de quem não tem PouPou+: UMA linha com o menor preço de cada dia entre os
    mercados, sem dizer de qual loja. Cada mercado vale pelo último preço conhecido (o
    histórico só guarda mudanças); quem não vende mais o produto (sem preço atual) só conta
    até o seu último registro. Data sem horário: o horário da coleta entrega o mercado.
    "maior" = o preço mais alto do dia entre os mesmos mercados (a faixa do gráfico), também
    sem loja: só o valor, que o visitante já vê (sem nome) na lista "Comparar mercados"."""
    # ordem pela data-HORA completa (ISO em UTC ordena como o tempo): no mesmo dia, o último
    # preço do mercado é o que vale — ordenar só pelo dia punha os pontos em ordem de PREÇO
    ev = sorted((str(p["coletado_em"]), m, p["preco"])
                for m, s in series.items() for p in s["pontos"])
    ultimo_dia = {m: max(str(p["coletado_em"])[:10] for p in s["pontos"])
                  for m, s in series.items() if s["pontos"]}
    # quem parou de vender sai da conta no dia SEGUINTE ao último visto, mesmo que nada mais mude nesse dia
    dias = {e[0][:10] for e in ev}
    saidas = {(datetime.fromisoformat(d) + timedelta(days=1)).strftime("%Y-%m-%d")
              for m, d in ultimo_dia.items() if m not in atuais}
    ult: dict[str, float] = {}
    out: dict[str, tuple[float, float]] = {}
    i = 0
    for d in sorted(dias | {d for d in saidas if d < max(dias, default="")}):
        while i < len(ev) and ev[i][0][:10] == d:
            ult[ev[i][1]] = ev[i][2]
            i += 1
        vivos = [v for m, v in ult.items() if m in atuais or ultimo_dia.get(m, "") >= d]
        if vivos:
            out[d] = (min(vivos), max(vivos))
    return [{"preco": round(lo, 2), "maior": round(hi, 2), "coletado_em": f"{d}T12:00:00"}
            for d, (lo, hi) in sorted(out.items())]


def _gate_cesta(resp: dict, premium: bool) -> dict:
    """TRAVA NO SERVIDOR: pra quem NÃO é premium, remove o "onde comprar" (rota, ranking,
    preço por mercado e qual loja) do payload — o dado acionável nem sai do backend. Mantém
    os NÚMEROS (economia, totais) que são a isca. Assinante/trial recebe tudo."""
    if premium:
        return resp
    resp["mix"]["divisao"] = []          # tira a rota "compre X no mercado Y"
    resp["mercados"] = []                # tira o ranking completo de lojas
    mm = resp.get("melhor_mercado")
    if mm:                               # mantém o TOTAL, mascara QUAL loja
        mm["nome"] = mm["slug"] = mm["cor_badge"] = None
        mm["faltantes"] = []             # os itens que ELA não tem também apontam a loja
    for it in resp.get("itens", []):
        m = it.get("melhor")
        it["melhor"] = {"preco": m.get("preco"), "rotulo": m.get("rotulo")} if m else None  # só o menor preço
        it["precos"] = []                # tira os preços por mercado
    return resp

def _valida_assinatura_mp(x_signature: str | None, x_request_id: str | None,
                          data_id: str | None) -> bool:
    """Valida o webhook do Mercado Pago: HMAC-SHA256 sobre o manifest 'id:..;request-id:..;ts:..;'.
    Sem secret/assinatura -> rejeita. Janela do ts: _MP_TOLERANCIA_TS."""
    if not (x_signature and x_request_id and data_id and MP_WEBHOOK_SECRET):
        return False
    ts = v1 = None
    for parte in x_signature.split(","):
        chave, _, valor = parte.partition("=")
        chave, valor = chave.strip(), valor.strip()
        if chave == "ts":
            ts = valor
        elif chave == "v1":
            v1 = valor
    if not (ts and v1):
        return False
    try:
        quando = int(ts)
        if quando > 10 ** 11:   # o MP manda em segundos ou em milissegundos
            quando //= 1000
        if abs(time.time() - quando) > _MP_TOLERANCIA_TS:
            return False
    except ValueError:
        return False
    did = data_id.lower() if data_id.isalnum() else data_id
    manifest = f"id:{did};request-id:{x_request_id};ts:{ts};"
    esperado = hmac.new(MP_WEBHOOK_SECRET.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, v1)


def _transacao(conn):
    """Grava o evento e estende o acesso JUNTOS: se cair no meio, nada fica gravado e o reenvio
    do MP (ou o 2º aviso da mesma cobrança) credita. No SQLite (dev) não tem efeito."""
    c = getattr(conn, "_c", None)
    return c.transaction() if c is not None and hasattr(c, "transaction") else nullcontext()


def _registra_evento(conn, payment_id, topico, status, uid, plano_id, valor, raw) -> bool:
    """Grava o evento MP e devolve True só se for NOVO. Idempotência: a mesma (payment_id,status)
    entra 1x (UNIQUE), então reprocessar um webhook não estende o acesso de novo."""
    cur = conn.execute(
        "INSERT INTO mp_eventos (payment_id, topico, status, uid, plano_alvo, valor, raw) "
        "VALUES (?, ?, ?, ?, ?, ?, ?::jsonb) ON CONFLICT (payment_id, status) DO NOTHING",
        (str(payment_id), topico, status, uid, plano_id, valor, json.dumps(raw, default=str)))
    return getattr(cur, "rowcount", 0) != 0


def _data_utc(v) -> datetime | None:
    """Data do banco (Postgres devolve datetime; o SQLite, texto) sempre com fuso; None se vazia ou ilegível."""
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v)
        except ValueError:
            return None
    return v.replace(tzinfo=timezone.utc) if v and v.tzinfo is None else (v or None)


def _validade(conn, uid) -> datetime | None:
    r = conn.execute("SELECT plano_expira_em FROM profiles WHERE id = ?", (uid,)).fetchone()
    return _data_utc(r["plano_expira_em"]) if r else None


def _e_assinatura(pay: dict) -> bool:
    """O pagamento é uma cobrança da assinatura que renova sozinha no cartão?"""
    ext = (pay.get("external_reference") or "").split(":")
    return (ext[2] if len(ext) > 2 else "") != "parcelado" and (
        (pay.get("point_of_interaction") or {}).get("type") == "SUBSCRIPTIONS"
        or pay.get("operation_type") == "recurring_payment"
        or bool((pay.get("metadata") or {}).get("preapproval_id")))


def _assinatura_do_pagamento(pay: dict) -> str | None:
    """Id da assinatura (preapproval) que gerou esta cobrança; o Mercado Pago manda nos dois lugares."""
    return ((pay.get("metadata") or {}).get("preapproval_id")
            or ((pay.get("point_of_interaction") or {}).get("transaction_data") or {}).get("subscription_id") or None)


def _bonus_do_pagamento(pay: dict, plano_id: str) -> int:
    """Bônus do Pix anual, em dias: só com ref nova ":pix" e pago de fato no Pix. Vale o bônus gravado no pedido (o que
    a pessoa viu), com teto fixo; mudar BONUS_PIX_ANUAL_DIAS só afeta pedidos novos."""
    ext = (pay.get("external_reference") or "").split(":")
    if plano_id != "anual" or len(ext) < 4 or ext[2] != "pix" or _forma_pagamento(pay, _e_assinatura(pay)) != "pix":
        return 0
    try:
        return max(0, min(int(ext[3]), BONUS_PIX_MAX_DIAS))
    except ValueError:
        return 0


def _fim_sem(conn, uid, payment_id) -> datetime | None:
    """Até quando vai o PouPou+ se o pagamento `payment_id` for desfeito. Refaz a fila dos pagamentos (cada um começa
    quando o anterior acaba) e tira só os dias dele que ainda não passaram: o que foi pago nos outros e os meses ganhos na
    indicação ficam. None = nada a tirar (esse pagamento não deu dias, ou já foi desfeito)."""
    atual, agora, fim, sobra = _validade(conn, uid), datetime.now(timezone.utc), None, None
    for e in conn.execute(
            "SELECT e.payment_id, e.plano_alvo, e.raw, e.processado_em, (SELECT min(d.processado_em) FROM mp_eventos d "
            "WHERE d.payment_id = e.payment_id AND d.status IN ('refunded', 'charged_back')) AS desfeito_em "
            "FROM mp_eventos e WHERE e.uid = ?::uuid AND e.status = 'approved' ORDER BY e.processado_em, e.id",
            (uid,)).fetchall():
        if e["plano_alvo"] not in PLANOS:
            continue
        raw = json.loads(e["raw"]) if isinstance(e["raw"], str) else (e["raw"] or {})
        ini = max(_data_utc(e["processado_em"]), fim or _data_utc(e["processado_em"]))
        fim = ini + timedelta(days=PLANOS[e["plano_alvo"]]["dias"] + _bonus_do_pagamento(raw, e["plano_alvo"]))
        if e["desfeito_em"]:   # só valeu até o dia em que foi desfeito
            fim = max(ini, min(fim, _data_utc(e["desfeito_em"])))
        elif e["payment_id"] == payment_id:
            sobra = max(timedelta(0), fim - max(agora, ini))
    if not atual or sobra is None:
        return None
    resta = atual - sobra
    return min(atual, resta if resta > agora + timedelta(minutes=1) else agora)   # menos de 1 minuto: acabou


def _mp_cancela(pid) -> None:
    """Para a renovação no Mercado Pago. Levanta erro se não der para ter certeza de que parou."""
    res = _mp().preapproval().update(pid, {"status": "cancelled"}) or {}
    if 200 <= int(res.get("status") or 0) < 300:
        return
    # o SDK não levanta erro em 4xx: confere no MP (já cancelada ou inexistente = nada mais é cobrado)
    cod, sub = _mp_get_cod(f"/preapproval/{pid}")
    if not (cod == 404 or (cod == 200 and sub.get("status") == "cancelled")):
        raise RuntimeError(f"MP preapproval {pid}: HTTP {res.get('status')}")


def _estende_assinatura(conn, uid, plano_id, *, mp_status="approved", preapproval_id=None,
                        dias_extra=0) -> str:
    """Marca plano='assinante' e estende plano_expira_em a partir do MAIOR entre agora e a
    validade atual (não perde dias já pagos). Escreve via _conn() (owner, ignora RLS).
    dias_extra: bônus calculado NO SERVIDOR (Pix anual), somado aos dias do plano."""
    dias = PLANOS[plano_id]["dias"] + max(0, int(dias_extra or 0))
    agora = datetime.now(timezone.utc)
    base = max(agora, _validade(conn, uid) or agora)
    nova = (base + timedelta(days=dias)).isoformat()
    if preapproval_id is not None:
        # cobrança (atrasada/reenviada) de uma assinatura que a pessoa JÁ cancelou: soma os dias
        # que ela pagou, mas não volta a dizer que renova sozinho
        conn.execute(
            "UPDATE profiles SET plano='assinante', plano_expira_em=?, ultimo_pagamento_em=?, "
            "mp_status=CASE WHEN mp_status='cancelled' AND mp_preapproval_id=? THEN mp_status ELSE ? END, "
            "mp_preapproval_id=?, atualizado_em=? WHERE id=?",
            (nova, agora.isoformat(), preapproval_id, mp_status, preapproval_id, agora.isoformat(), uid))
    else:
        # sem id de assinatura (Pix avulso, ou 1ª cobrança do cartão): quem tem cartão ativo
        # e paga um Pix extra continua 'authorized' (a assinatura dele segue valendo); cobrança
        # de cartão chegando pra quem já cancelou não volta a dizer que renova sozinho
        conn.execute(
            "UPDATE profiles SET plano='assinante', plano_expira_em=?, ultimo_pagamento_em=?, "
            "mp_status=CASE WHEN mp_status='authorized' THEN mp_status "
            "WHEN mp_status='cancelled' AND ?='authorized' THEN mp_status ELSE ? END, atualizado_em=? "
            "WHERE id=?",
            (nova, agora.isoformat(), mp_status, mp_status, agora.isoformat(), uid))
    return nova


# ===== FUNIL DE CONVERSÃO (Fase A1: medição própria; Fase A3: aviso ao Meta/Google) ============
# Cada etapa vira 1 linha em funil_eventos (chave única = idempotente) com a ORIGEM da pessoa copiada.
# Regra de ouro: a anotação NUNCA atrapalha o cadastro, o teste nem o pagamento — todo o SQL dela roda
# num SAVEPOINT dentro de try/except (um erro fora do savepoint, dentro da transação do webhook, faria o
# COMMIT do pagamento virar ROLLBACK). O aviso ao Meta/Google (api/conversoes.py) só sai DEPOIS do
# commit, só pra quem aceitou os cookies e só quando a linha do funil acabou de entrar.
_UTM_CAMPOS = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
_ORIGEM_CAMPOS = _UTM_CAMPOS + ("utm_em", "gclid", "fbclid")
_NAVEGADOR_CAMPOS = ("consentiu", "fbp", "fbc", "ga_client_id", "ga_session_id", "ip", "ua")
_RE_CLID = re.compile(r"^[A-Za-z0-9_.\-]{6,500}$")   # gclid/fbclid inteiros (cortado não casa na A3)
_RE_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_RE_ROBO = re.compile(r"googlebot|adsbot|bingbot|facebookexternalhit|crawler|spider|slurp|duckduckbot|"
                      r"yandex|baiduspider|petalbot|applebot|lighthouse|headlesschrome", re.I)
_RE_FB_COOKIE = re.compile(r"^fb\.[0-9]\.[0-9]{9,16}\.[A-Za-z0-9_.\-]{1,600}$")   # _fbp / _fbc
_RE_GA_CLIENT = re.compile(r"^[0-9]{1,20}\.[0-9]{1,20}$")                         # "x.y" do _ga
_RE_GA_SESSAO = re.compile(r"^[0-9]{1,20}$")
_CONTA_VISTA: set = set()   # uid já conferido nesta instância (não repete a consulta a cada abertura do app)


def _sqlite(conn) -> bool:
    return hasattr(conn, "create_function")   # só o sqlite3.Connection tem isso (igual a _conn())


def _texto_origem(v, n=100):
    """Texto de origem vindo do aparelho ou do cadastro: só string, sem caractere de controle, até n."""
    if not isinstance(v, str):
        return None
    v = "".join(c for c in v if c.isprintable()).strip()[:n]
    return v or None


def _utm_do_cadastro(conta) -> dict:
    """utm_* gravadas no cadastro (auth.users), já limpas. Vazio se não houver."""
    conta = conta or {}
    o = {k: _texto_origem(conta.get(k)) for k in _UTM_CAMPOS}
    o["utm_em"] = _texto_origem(conta.get("utm_em"), 30) if any(o.values()) else None
    return o


def _origem_do_corpo(b: dict) -> dict:
    """Origem que o app manda no /acesso: utm do 1º anúncio, último gclid/fbclid e clique=1 se esta
    abertura veio de link de anúncio. Valor fora do formato vira vazio (nunca erro)."""
    o = {k: _texto_origem(b.get(k)) for k in _UTM_CAMPOS}
    o["utm_em"] = _texto_origem(b.get("utm_em"), 30) if any(o.values()) else None
    # código do clique (gclid/fbclid) SÓ de quem tocou em "Aceitar" no aviso de cookies (Política de
    # Privacidade): sem consent == "aceito" no corpo, o código é descartado aqui
    aceitou = b.get("consent") == "aceito"
    for k in ("gclid", "fbclid"):
        v = b.get(k)
        o[k] = v if aceitou and isinstance(v, str) and _RE_CLID.match(v) else None
    o["clique"] = 1 if b.get("clique") in (1, True, "1") else 0
    return o


def _ip_do_pedido(request) -> str | None:
    """IP de quem fez o pedido: o 1º do x-forwarded-for (a Vercel põe o do aparelho), senão a conexão."""
    import ipaddress
    try:
        cand = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() \
            or (request.headers.get("x-real-ip") or "").strip() \
            or (request.client.host if request.client else "")
        return str(ipaddress.ip_address(cand)) if cand else None
    except Exception:  # noqa: BLE001
        return None


def _navegador_do_pedido(request, b: dict | None = None) -> dict:
    """Dados do navegador pra A3: escolha dos cookies e, SÓ se 'aceito', fbp/fbc/ids do Google, IP e
    navegador. Sem aceite, tudo vazio (nem IP nem navegador são guardados ou enviados)."""
    b = b if isinstance(b, dict) else {}
    esc = b.get("consent")
    d = dict.fromkeys(_NAVEGADOR_CAMPOS)
    d["consentiu"] = True if esc == "aceito" else (False if esc == "recusado" else None)
    if esc != "aceito":
        return d
    try:
        for k, rx in (("fbp", _RE_FB_COOKIE), ("fbc", _RE_FB_COOKIE), ("ga_client_id", _RE_GA_CLIENT),
                      ("ga_session_id", _RE_GA_SESSAO)):
            v = b.get(k)
            v = str(v).strip() if isinstance(v, (str, int)) and not isinstance(v, bool) else ""
            d[k] = v if rx.match(v) else None
        d["ip"] = _ip_do_pedido(request) if request is not None else None
        d["ua"] = _texto_origem(request.headers.get("user-agent"), 500) if request is not None else None
    except Exception:  # noqa: BLE001
        pass
    return d


def _event_id(chave: str) -> str:
    """Id do evento pra A3: sha256 da chave (32 letras). O navegador calcula o mesmo e o Meta não conta 2x."""
    return hashlib.sha256(chave.encode("utf-8")).hexdigest()[:32]


def _mp_id(v):
    return str(v)[:100] if v not in (None, "") else None


def _dados_conta(conn, uid):
    """Criação da conta, utm gravadas no cadastro e a escolha dos cookies (auth.users). À parte pra o
    teste trocar: auth.users tem o schema escrito, então tabela temporária não a esconde."""
    return conn.execute(
        "SELECT created_at, raw_user_meta_data->>'utm_source' AS utm_source, "
        "raw_user_meta_data->>'utm_medium' AS utm_medium, raw_user_meta_data->>'utm_campaign' AS utm_campaign, "
        "raw_user_meta_data->>'utm_content' AS utm_content, raw_user_meta_data->>'utm_term' AS utm_term, "
        "raw_user_meta_data->>'utm_em' AS utm_em, "
        "raw_user_meta_data->'consent'->>'escolha' AS consent, "
        "raw_user_meta_data->'consent'->>'em' AS consent_em FROM auth.users WHERE id = ?::uuid",
        (uid,)).fetchone()


def _origem_conta_nova(conn, uid, conta) -> dict:
    """Origem de quem ACABOU de criar a conta: a do cadastro; se vier vazia (o Google grava depois, em
    salvarOrigemContaNova), a que o aparelho dela mandou no /acesso. Clique: o mais recente dela."""
    o = _utm_do_cadastro(conta)
    if not any(o[k] for k in _UTM_CAMPOS):
        r = conn.execute(
            "SELECT utm_source, utm_medium, utm_campaign, utm_content, utm_term, utm_em FROM acessos "
            "WHERE user_id = ? AND COALESCE(utm_source, utm_medium, utm_campaign, utm_content, utm_term) IS NOT NULL "
            "ORDER BY dia, primeiro LIMIT 1", (uid,)).fetchone()
        if r:
            o = {k: r[k] for k in _UTM_CAMPOS + ("utm_em",)}
    c = conn.execute(
        "SELECT gclid, fbclid FROM acessos WHERE user_id = ? AND COALESCE(gclid, fbclid) IS NOT NULL "
        "ORDER BY dia DESC, ultimo DESC LIMIT 1", (uid,)).fetchone()
    o["gclid"], o["fbclid"] = (c["gclid"], c["fbclid"]) if c else (None, None)
    return o


def _origem_da_pessoa(conn, uid) -> dict:
    """Origem copiada nas outras etapas: a 'foto' tirada quando a conta entrou no funil; sem ela (conta
    de antes da A1), a do cadastro. Nunca mistura duas fontes."""
    r = conn.execute("SELECT utm_source, utm_medium, utm_campaign, utm_content, utm_term, utm_em, gclid, fbclid "
                     "FROM funil_eventos WHERE chave = ?", (f"conta_criada:{uid}",)).fetchone()
    if r:
        return dict(r)
    o = _utm_do_cadastro(_dados_conta(conn, uid))
    o["gclid"] = o["fbclid"] = None
    return o


def _funil_registra(conn, etapa, uid, chave, *, origem=None, quando=None, plano=None, forma=None,
                    com_cartao=None, valor=None, mp_pagamento_id=None, mp_assinatura_id=None,
                    mp_preferencia_id=None, via=None, navegador=None) -> str | None:
    """Anota 1 etapa. Idempotente pela chave. Roda num SAVEPOINT (ou numa transação curta, fora de uma)
    e NUNCA levanta erro. Devolve 'nova' (a linha entrou agora), 'ja' (já estava lá) ou None (falhou).
    navegador: dados da A3 (só na linha checkout_aberto e só de quem aceitou os cookies)."""
    if _sqlite(conn) or etapa not in database.ETAPAS_FUNIL or not _RE_UUID.match(str(uid or "")):
        return None
    nav = navegador or {}
    try:
        with _transacao(conn):
            o = origem if origem is not None else _origem_da_pessoa(conn, str(uid))
            cur = conn.execute(
                "INSERT INTO funil_eventos (event_id, chave, etapa, quando, user_id, plano, forma, com_cartao, "
                "valor, mp_pagamento_id, mp_assinatura_id, mp_preferencia_id, via, utm_source, utm_medium, "
                "utm_campaign, utm_content, utm_term, utm_em, gclid, fbclid, "
                "consentiu, fbp, fbc, ga_client_id, ga_session_id, ip, ua) "
                "VALUES (?, ?, ?, COALESCE(?::timestamptz, now()), ?::uuid, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (chave) DO NOTHING",
                (_event_id(chave), chave, etapa, quando, str(uid), plano, forma, com_cartao, valor,
                 _mp_id(mp_pagamento_id), _mp_id(mp_assinatura_id), _mp_id(mp_preferencia_id), via,
                 *(o.get(k) for k in _ORIGEM_CAMPOS), *(nav.get(k) for k in _NAVEGADOR_CAMPOS)))
        return "nova" if getattr(cur, "rowcount", 0) == 1 else "ja"
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("funil %s %s: não anotado (%s)", etapa, chave, e)
        return None


def _escolha_conta(conta) -> tuple[str | None, datetime | None]:
    """Escolha de cookies copiada na conta e quando foi feita. 'aceito' vale 12 meses (igual ao aparelho,
    que pergunta de novo depois disso); 'recusado' vale sempre. Sem escolha válida -> (None, None)."""
    try:
        esc = (conta or {}).get("consent")
        em = _dt_utc((conta or {}).get("consent_em"))
    except Exception:  # noqa: BLE001
        return None, None
    if esc == "recusado":
        return "recusado", em
    if esc == "aceito" and em and em >= datetime.now(timezone.utc) - timedelta(days=365):
        return "aceito", em
    return None, None


def _pode_avisar(conta, navegador=None) -> bool:
    """Regra única do aceite pros avisos do servidor (conta, teste, pagamento aberto). O aparelho de
    agora recusou -> não. A conta recusou -> não (na dúvida, vale a recusa). Aceitou neste aparelho, ou
    (aparelho sem escolha) a conta aceitou há menos de 12 meses -> sim; aí sem IP/navegador, que só
    vêm de um aparelho que aceitou (_navegador_do_pedido)."""
    disp = (navegador or {}).get("consentiu")
    esc, _ = _escolha_conta(conta)
    if disp is False or esc == "recusado":
        return False
    return disp is True or esc == "aceito"


def _avisa_meta(evento, chave, uid, navegador=None, custom_data=None, timeout=1.5) -> None:
    """Aviso de conversão ao Meta (A3), DEPOIS do commit. Quem chama já conferiu o aceite.
    timeout curto (1,5 s) por padrão: cadastro, teste e pagamento não podem esperar o Meta."""
    try:
        from api import conversoes
        nav = navegador or {}
        conversoes.enviar_meta(evento, _event_id(chave), time.time(),
                               {"external_id": conversoes.external_id(uid), "fbp": nav.get("fbp"),
                                "fbc": nav.get("fbc"), "client_ip_address": nav.get("ip"),
                                "client_user_agent": nav.get("ua")}, custom_data, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("conversoes %s: %s", evento, e)


def _funil_conta(conn, uid, via, navegador=None) -> None:
    """'Conta criada' (CompleteRegistration): 1 linha por conta, só pra conta criada nas últimas 48 h
    (as contas de antes da publicação não viram 'novas'). Horário = criação da conta. Se a linha
    entrou agora e o aceite vale (_pode_avisar: escolha deste aparelho + a da conta), avisa o Meta
    depois do commit. navegador: _navegador_do_pedido (IP/navegador só de aparelho que aceitou)."""
    if not uid or uid in _CONTA_VISTA or _sqlite(conn):
        return
    ok = aceitou = False
    res = None
    try:
        with _transacao(conn):
            conta = _dados_conta(conn, uid)
            criada = _dt_utc(conta["created_at"]) if conta else None
            if not criada or criada < datetime.now(timezone.utc) - timedelta(hours=48):
                ok = True   # conta antiga (ou não achada): nada a anotar
            else:
                aceitou = _pode_avisar(conta, navegador)
                res = _funil_registra(conn, "conta_criada", uid, f"conta_criada:{uid}", quando=criada, via=via,
                                      origem=_origem_conta_nova(conn, uid, conta))
                ok = res is not None
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("funil conta_criada: %s", e)
        ok, res = False, None
    if ok:   # só guarda quando deu certo: se falhou, tenta de novo na próxima abertura
        if len(_CONTA_VISTA) > 50000:
            _CONTA_VISTA.clear()
        _CONTA_VISTA.add(uid)
    if res == "nova" and aceitou:
        _avisa_meta("CompleteRegistration", f"conta_criada:{uid}", uid, navegador)


def _consent_da_conta(conn, uid, navegador=None) -> bool:
    """Pode avisar o Meta? Escolha deste aparelho (navegador) + a copiada pelo app em auth.users
    (_pode_avisar). Erro = não."""
    try:
        conta = _dados_conta(conn, uid)
        return bool(conta) and _pode_avisar(conta, navegador)
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("conversoes consent: %s", e)
        return False


def _funil_teste(conn, uid, navegador=None) -> None:
    """'Teste iniciado' (StartTrial). Garante antes a 'conta criada'. Nunca levanta erro."""
    try:
        _funil_conta(conn, uid, via="trial", navegador=navegador)
        res = _funil_registra(conn, "teste_iniciado", uid, f"teste_iniciado:{uid}", com_cartao=False, via="trial")
        if res == "nova" and _consent_da_conta(conn, uid, navegador):
            _avisa_meta("StartTrial", f"teste_iniciado:{uid}", uid, navegador, {"value": 0, "currency": "BRL"})
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("funil teste_iniciado: %s", e)


def _funil_novo(etapa, uid, ref, navegador=None, **dados) -> None:
    """Pagamento aberto: anota numa conexão própria (assinatura_criar não tem uma aberta). Garante antes
    a 'conta criada'. Os dados do navegador (A3) só vão na linha se a pessoa aceitou. Nunca levanta erro."""
    try:
        conn = _conn()
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("funil %s: sem conexão (%s)", etapa, e)
        return
    try:
        nav = navegador or {}
        _funil_conta(conn, uid, via="checkout", navegador=nav)   # recusa feita aqui também vale pro cadastro
        chave = f"{etapa}:{ref or secrets.token_hex(8)}"
        res = _funil_registra(conn, etapa, uid, chave, via="checkout", navegador=nav, **dados)
        if res == "nova" and _consent_da_conta(conn, uid, nav):
            _avisa_meta("InitiateCheckout", chave, uid, nav,
                        {"value": dados.get("valor"), "currency": "BRL", "content_name": dados.get("plano")})
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("funil %s: %s", etapa, e)
    finally:
        conn.close()


def _forma_pagamento(pay: dict, assinatura: bool) -> str:
    """cartao = assinatura que renova sozinha; pix; outro = Checkout Pro pago com cartão à vista, saldo…"""
    if assinatura:
        return "cartao"
    if pay.get("payment_method_id") == "pix" or pay.get("payment_type_id") == "bank_transfer":
        return "pix"
    return "outro"


def _funil_pagamento(conn, uid, plano_id, pagamento_id, **dados) -> dict | None:
    """'Assinatura paga' (Subscribe) = 1ª cobrança aprovada da PESSOA. É a 1ª se não existe OUTRA cobrança
    aprovada dela em mp_eventos (o COALESCE junta as faturas antigas, gravadas pela id da fatura).
    Renovação, 2ª compra no Pix e o 2º aviso da mesma cobrança não criam linha. Nunca levanta erro.
    Devolve os dados da compra SÓ quando a linha entrou agora (pra avisar o Meta/Google depois do commit)."""
    if _sqlite(conn) or not _RE_UUID.match(str(uid or "")):
        return None
    try:
        with _transacao(conn):
            outra = conn.execute(
                "SELECT 1 FROM mp_eventos WHERE uid = ?::uuid AND status = 'approved' "
                "AND COALESCE(raw->'payment'->>'id', payment_id) <> ? LIMIT 1",
                (uid, str(pagamento_id))).fetchone()
            if not outra:
                res = _funil_registra(conn, "assinatura_paga", uid, f"assinatura_paga:{uid}", plano=plano_id,
                                      mp_pagamento_id=pagamento_id, via="webhook", **dados)
                if res == "nova":
                    return {"uid": str(uid), "plano": plano_id, "valor": dados.get("valor")}
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("funil assinatura_paga: %s", e)
    return None


def _funil_limpa_navegador(conn, uid) -> None:
    """Apaga IP, navegador e códigos do Google/Meta das linhas 'pagamento aberto' da pessoa (já usados
    no aviso da compra) e de qualquer linha com mais de 90 dias. Fica só o consentiu. Nunca levanta erro."""
    if _sqlite(conn):
        return
    try:
        with _transacao(conn):
            conn.execute(
                "UPDATE funil_eventos SET fbp = NULL, fbc = NULL, ga_client_id = NULL, ga_session_id = NULL, "
                "ip = NULL, ua = NULL WHERE COALESCE(fbp, fbc, ga_client_id, ga_session_id, ip, ua) IS NOT NULL "
                "AND ((user_id = ?::uuid AND etapa = 'checkout_aberto') OR quando < now() - interval '90 days')",
                (str(uid),))
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("funil limpa navegador: %s", e)


def _avisa_compra(conn, compra) -> None:
    """Compra (1ª cobrança) -> Meta Subscribe + GA4 purchase, DEPOIS do commit. Aceite: o da linha
    'pagamento aberto' mais recente da pessoa (se ela escolheu ali) ou, sem escolha ali, o da conta.
    Recusa na conta DEPOIS de abrir o pagamento (ou sem aceite na linha) barra o aviso.
    Códigos do navegador, IP e navegador vêm dessa linha (o IP do aviso é o do Mercado Pago, não serve)
    e são apagados depois (_funil_limpa_navegador). GA4 só com client_id. Nunca levanta erro."""
    if not compra:
        return
    try:
        uid = compra["uid"]
        r = conn.execute(
            "SELECT consentiu, fbp, fbc, ga_client_id, ga_session_id, ip, ua, quando FROM funil_eventos "
            "WHERE user_id = ?::uuid AND etapa = 'checkout_aberto' ORDER BY quando DESC LIMIT 1",
            (uid,)).fetchone()
        nav = dict(r) if r else {}
        if nav.get("consentiu") is False:
            return
        esc, em = _escolha_conta(_dados_conta(conn, uid))
        if nav.get("consentiu") is True:
            aberto = _dt_utc(nav.get("quando"))
            if esc == "recusado" and not (em and aberto and em < aberto):
                return   # recusou na conta depois de abrir o pagamento (ou sem data pra comparar)
        else:
            if esc != "aceito":
                return
            nav = {}   # aceite só na conta: sem dados de navegador guardados
        valor = float(compra["valor"]) if compra.get("valor") is not None else None
        chave = f"assinatura_paga:{uid}"
        _avisa_meta("Subscribe", chave, uid, nav,
                    {"value": valor, "currency": "BRL", "content_name": compra.get("plano")}, timeout=3)
        if nav.get("ga_client_id"):
            from api import conversoes
            conversoes.enviar_ga4(nav["ga_client_id"], nav.get("ga_session_id"), [
                {"name": "purchase", "params": {"transaction_id": _event_id(chave), "value": valor,
                                                "currency": "BRL", "items": [{"item_id": compra.get("plano")}]}}])
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("conversoes compra: %s", e)
    finally:   # avisando ou não, IP/navegador/códigos não ficam guardados depois da compra
        _funil_limpa_navegador(conn, compra.get("uid"))


def _funil_cancelou(conn, uid, pre_id, via) -> None:
    """Cancelamento de quem JÁ PAGOU no cartão (assinatura que nunca cobrou — cartão recusado, checkout
    abandonado — não é cancelamento de assinante). 1 linha por assinatura do MP."""
    if not pre_id or _sqlite(conn) or not _RE_UUID.match(str(uid or "")):
        return
    try:
        with _transacao(conn):
            r = conn.execute(
                "SELECT plano_alvo FROM mp_eventos WHERE uid = ?::uuid AND status = 'approved' "
                "AND split_part(raw->>'external_reference', ':', 3) = 'cartao' "
                "ORDER BY processado_em DESC LIMIT 1", (uid,)).fetchone()
            if r:
                _funil_registra(conn, "cancelou", uid, f"cancelou:{pre_id}", plano=r["plano_alvo"],
                                forma="cartao", com_cartao=True, mp_assinatura_id=pre_id, via=via)
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("funil cancelou: %s", e)


# ===== INDIQUE E GANHE (programa de indicação) =============================================
# Regra (mão-dupla):
#   - INDICADO: quem se cadastra por um link ganha um TRIAL DOBRADO (7 dias em vez de 3),
#     logo no cadastro, sem precisar pagar (ver TRIAL_DIAS_* e trial_iniciar).
#   - PADRINHO: a cada 2 indicados que ASSINAREM (viram pagantes) ganha 1 mês grátis.
# Anti-fraude: o crédito do padrinho só conta indicado que PAGOU (não basta cadastrar);
# veta auto-indicação; tudo idempotente (a recorrência dispara o webhook todo mês).
REF_INDICADOS_POR_MES = 2      # a cada N indicados convertidos, o PADRINHO ganha 1 mês
REF_DIAS_MES = 30              # "1 mês grátis" = 30 dias
_REF_ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # sem 0/O/1/I/L (evita confusão ao digitar)
TRIAL_DIAS_PADRAO = 3          # reverse trial normal
TRIAL_DIAS_INDICADO = 7        # trial de quem chegou por indicação (o "dobro" — perk do indicado)


def _dar_dias(conn, uid, dias) -> None:
    """Concede `dias` de acesso PouPou+ a `uid`, estendendo a partir do MAIOR entre agora e a
    validade atual (não descarta dias já pagos). Vira 'assinante'. Usado nos bônus de indicação
    — NÃO mexe em mp_status/preapproval (não é pagamento, é cortesia)."""
    if not uid or dias <= 0:
        return
    agora = datetime.now(timezone.utc)
    base = max(agora, _validade(conn, uid) or agora)
    nova = (base + timedelta(days=int(dias))).isoformat()
    conn.execute(
        "UPDATE profiles SET plano='assinante', plano_expira_em=?, atualizado_em=? WHERE id=?",
        (nova, agora.isoformat(), uid))


def _gerar_ref_code(conn, uid) -> str | None:
    """Devolve o ref_code do usuário; cria um curto e único (6 chars) se ainda não tiver.
    Idempotente: a claim é o UPDATE ... WHERE ref_code IS NULL (rowcount==1 ganhou)."""
    if not uid:
        return None
    r = conn.execute("SELECT ref_code FROM profiles WHERE id = ?", (uid,)).fetchone()
    if r and r["ref_code"]:
        return r["ref_code"]
    for _ in range(8):
        code = "".join(secrets.choice(_REF_ALFABETO) for _ in range(6))
        try:
            cur = conn.execute(
                "UPDATE profiles SET ref_code = ? WHERE id = ? AND ref_code IS NULL", (code, uid))
            if getattr(cur, "rowcount", 0) == 1:
                return code
        except Exception:   # noqa: BLE001 — colisão no índice único: tenta outro código
            pass
        r = conn.execute("SELECT ref_code FROM profiles WHERE id = ?", (uid,)).fetchone()
        if r and r["ref_code"]:
            return r["ref_code"]
    return None


def _processar_indicacao(conn, uid) -> None:
    """Fecha a indicação quando `uid` vira pagante (chamado do webhook), UMA vez por indicado, e dá 1 mês ao padrinho a
    cada REF_INDICADOS_POR_MES convertidos. Tudo numa transação: se a conexão cair no meio, nada fica marcado e
    _conferir_indicacoes refaz depois. Nenhuma falha aqui pode derrubar a confirmação do pagamento."""
    if not uid:
        return
    ganhou = None
    try:
        with _transacao(conn):
            r = conn.execute("SELECT indicado_por, ref_creditado FROM profiles WHERE id = ?", (uid,)).fetchone()
            codigo = ((r["indicado_por"] if r else None) or "").strip()
            if not codigo or r["ref_creditado"]:
                return
            # a linha do padrinho fica travada até o fim: dois amigos pagando juntos não dão mês em dobro nem a menos
            pad = conn.execute("SELECT id FROM profiles WHERE ref_code = ? FOR UPDATE", (codigo,)).fetchone()
            cur = conn.execute("UPDATE profiles SET ref_creditado = true WHERE id = ? AND ref_creditado = false", (uid,))
            if getattr(cur, "rowcount", 0) != 1:
                return
            # link de um PARCEIRO: ele ganha em dinheiro (api/parceiros.py), não em meses. Código próprio ou que não
            # existe mais: não credita ninguém. (O indicado já ganhou no cadastro: teste de 7 dias, ver trial_iniciar)
            if parceiros.veio_de_parceiro(conn, uid) or not pad or str(pad["id"]) == str(uid):
                return
            convertidos = conn.execute("SELECT COUNT(*) AS n FROM profiles WHERE indicado_por = ? AND ref_creditado = true",
                                       (codigo,)).fetchone()["n"]
            merecidos = convertidos // REF_INDICADOS_POR_MES
            dados = conn.execute("SELECT ref_meses_dados FROM profiles WHERE id = ?", (pad["id"],)).fetchone()["ref_meses_dados"] or 0
            if merecidos > dados:
                _dar_dias(conn, pad["id"], REF_DIAS_MES * (merecidos - dados))
                conn.execute("UPDATE profiles SET ref_meses_dados = ? WHERE id = ?", (merecidos, pad["id"]))
                ganhou = pad["id"]
        if ganhou:   # só depois de gravado
            _enviar_push(conn, ganhou, "🎉 Você ganhou um mês grátis!",
                         "Suas indicações renderam — aproveite o PouPou+ por nossa conta.", "/")
    except Exception as e:   # noqa: BLE001
        logging.getLogger("api").warning("indicacao: falha ao processar uid=%s: %s", uid, e)


def _conferir_indicacoes(conn) -> None:
    """Rede de segurança do Indique e Ganhe: fecha a indicação de quem já pagou e ficou para trás porque a conexão caiu
    bem na hora. Roda a cada pagamento e quando a gestão abre. Nunca levanta erro."""
    try:
        for r in conn.execute(
                "SELECT p.id FROM profiles p WHERE p.indicado_por IS NOT NULL AND p.ref_creditado = false AND EXISTS ("
                "SELECT 1 FROM mp_eventos e WHERE e.uid = p.id AND e.status = 'approved' AND e.valor > 0 "
                "AND e.processado_em < now() - interval '2 minutes' "   # o aviso que acabou de chegar ainda está em andamento
                "AND NOT EXISTS (SELECT 1 FROM mp_eventos d WHERE d.payment_id = e.payment_id "
                "AND d.status IN ('refunded', 'charged_back')))").fetchall():
            _processar_indicacao(conn, r["id"])
    except Exception as e:   # noqa: BLE001
        logging.getLogger("api").warning("indicacao: conferência falhou: %s", e)


# Garante schema/migrações (tabelas links, lista) ao subir a API. RESILIENTE: se o banco
# não responder no boot (host novo/rede lenta), NÃO derruba a API — senão o uvicorn nem
# começa a servir e o proxy do host devolve 502 em TUDO (até no /, que nem toca o banco).
# Cada request reconecta por conta própria; o schema no Postgres já existe (init é no-op lá).
try:
    _boot = database.conectar(os.getenv("DB_PATH", "dados/precos.db"))
    database.inicializar(_boot)
    database.garantir_equivalentes(_boot)   # de/para de EANs do mesmo produto + view unificada
    database.garantir_acessos(_boot)        # acessos por dia (painel /gestao)
    database.garantir_painel(_boot)         # buscas e histórico da saúde (painel /gestao)
    try:   # origem do anúncio + funil (Fase A1/A3). Só muda o banco na publicação (ddl_liberado)
        database.garantir_funil(_boot)
    except Exception as _funil_err:  # noqa: BLE001
        logging.getLogger("api").warning("boot: funil não preparado, seguindo mesmo assim: %s", _funil_err)
    try:   # Programa de Parceiros: tabelas novas, só na publicação (ddl_liberado)
        database.garantir_parceiros(_boot)
    except Exception as _parc_err:  # noqa: BLE001
        logging.getLogger("api").warning("boot: parceiros não preparado, seguindo mesmo assim: %s", _parc_err)
    try:   # campanha dos motoqueiros: tabelas novas, só na publicação (ddl_liberado)
        database.garantir_recrutadores(_boot)
    except Exception as _rec_err:  # noqa: BLE001
        logging.getLogger("api").warning("boot: campanha não preparada, seguindo mesmo assim: %s", _rec_err)
    _boot.close()
except Exception as _boot_err:  # noqa: BLE001
    logging.getLogger("api").warning("boot: init do banco falhou, seguindo mesmo assim: %s", _boot_err)

# Memória curta das listas que são IGUAIS pra todo mundo (frescos, ofertas, cesta básica, ceia): o banco é
# consultado 1x a cada poucos minutos, não importa quanta gente esteja no app. A trava do PouPou+ nunca entra
# aqui: é aplicada a cada pedido, em cima de uma cópia.
_MEMO: dict = {}
_MEMO_TRAVA = threading.Lock()


def _memo(chave: str, segundos: float, monta):
    with _MEMO_TRAVA:
        g = _MEMO.setdefault(chave, {"em": 0.0, "v": None, "trava": threading.Lock()})
    if g["v"] is not None and time.monotonic() - g["em"] < segundos:
        return g["v"]
    if not g["trava"].acquire(blocking=g["v"] is None):   # outro pedido já está refazendo: usa a de antes
        return g["v"]
    try:
        if g["v"] is None or time.monotonic() - g["em"] >= segundos:
            try:
                g["v"], g["em"] = monta(), time.monotonic()
            except Exception:
                if g["v"] is None:
                    raise
                logging.getLogger("api").warning("memória '%s': não consegui refazer, segue a de antes", chave)
        return g["v"]
    finally:
        g["trava"].release()


_ROTULO = {"kg": "R$/kg", "l": "R$/L", "un": "R$/un"}
_SPARK_N = 12  # nº máximo de pontos na sparkline


def _conn():
    """Conexão por request via backend dual (Postgres se DATABASE_URL; senão SQLite).
    O `unaccent` é função custom no SQLite; no Postgres é a extensão nativa (via search_path)."""
    c = database.conectar_api(os.getenv("DB_PATH", "dados/precos.db"))
    if hasattr(c, "create_function"):   # só o sqlite3.Connection tem isso
        c.create_function("unaccent", 1, _unaccent, deterministic=True)
    return c


def _sparkline(conn: sqlite3.Connection, ean: str, mercado_id: int) -> list[float]:
    linhas = conn.execute(
        f"SELECT preco FROM {database.tabela_historico()} WHERE ean=? AND mercado_id=? ORDER BY coletado_em",
        (ean, mercado_id),
    ).fetchall()
    pts = [round(r["preco"], 2) for r in linhas]
    return pts[-_SPARK_N:]


def _tendencia(pts: list[float]) -> str:
    """'caindo' | 'subindo' | 'estavel' — compara o último ponto com o anterior."""
    if len(pts) < 2:
        return "estavel"
    if pts[-1] < pts[-2]:
        return "caindo"
    if pts[-1] > pts[-2]:
        return "subindo"
    return "estavel"


def _ref_historico(conn: sqlite3.Connection, ean: str, mercado_id: int, atual: float) -> float | None:
    """Preço típico recente (média dos últimos ~30 snapshots, excluindo o atual) para
    dar a sensação de 'quanto caiu vs. os dias anteriores'. None se histórico curto."""
    rows = conn.execute(
        f"SELECT preco FROM {database.tabela_historico()} WHERE ean=? AND mercado_id=? AND {database.SEM_PRECO_FALSO} "
        "ORDER BY coletado_em DESC LIMIT 30",
        (ean, mercado_id),
    ).fetchall()
    precos = [r["preco"] for r in rows]
    if len(precos) < 4:
        return None
    anteriores = precos[1:]  # exclui o mais recente (que é ~o preço atual)
    return sum(anteriores) / len(anteriores)


def _refs_historico(conn, pares: list[tuple[str, int]]) -> dict[tuple[str, int], float | None]:
    """_ref_historico de VÁRIOS (ean, mercado) numa ida só ao banco (mesma conta)."""
    if not pares:
        return {}
    if hasattr(conn, "create_function"):   # SQLite não tem LATERAL
        return {p: _ref_historico(conn, p[0], p[1], 0) for p in pares}
    precos: dict[tuple[str, int], list[float]] = {}
    for r in conn.execute(
            "SELECT v.ean, v.mid, h.preco FROM unnest(?::text[], ?::bigint[]) AS v(ean, mid) "
            "CROSS JOIN LATERAL (SELECT preco, coletado_em FROM precos_hist WHERE ean = v.ean AND mercado_id = v.mid "
            f"AND {database.SEM_PRECO_FALSO} "
            "ORDER BY coletado_em DESC LIMIT 30) h ORDER BY v.ean, v.mid, h.coletado_em DESC",
            ([p[0] for p in pares], [p[1] for p in pares])).fetchall():
        precos.setdefault((r["ean"], r["mid"]), []).append(r["preco"])
    return {p: (sum(v[1:]) / len(v[1:]) if len(v) >= 4 else None) for p, v in precos.items()}


# colunas do ranking (reusadas na versão por-1-ean e na versão EM LOTE)
_RANKING_COLS = """m.id AS mercado_id, m.nome AS mercado, m.slug AS mercado_slug,
               m.cor_badge, m.logo_url, m.loja_ref,
               pa.ean AS ean, pa.preco, pa.preco_por_unidade, pr.unidade, pa.origem, pa.coletado_em,
               pa.so_no_site, pa.preco_de, pa.desconto_pct, pa.oferta_tipo,
               lk.url AS url"""


def _linha_ranking(r, spark: list | None = None) -> dict:
    """Monta uma linha do ranking a partir da row do banco (mesma forma nas duas versões)."""
    spark = spark or []
    return {
        "mercado_id": r["mercado_id"],
        "mercado": r["mercado"],
        "mercado_slug": r["mercado_slug"],
        "cor_badge": r["cor_badge"],
        "logo_url": r["logo_url"],
        "loja_ref": r["loja_ref"],
        "preco": round(r["preco"], 2),
        "preco_por_unidade": r["preco_por_unidade"],
        "rotulo_unidade": _ROTULO.get(r["unidade"]),
        "origem": r["origem"],
        "coletado_em": r["coletado_em"],
        "url": r["url"],
        "so_no_site": bool(r["so_no_site"]),
        "preco_de": r["preco_de"],
        "desconto_pct": r["desconto_pct"],
        "oferta_tipo": r["oferta_tipo"] if "oferta_tipo" in r.keys() else None,
        "sparkline": spark,
        "tendencia": _tendencia(spark),
    }


def _ranking_enriquecido(conn: sqlite3.Connection, ean: str, com_sparkline: bool = True) -> list[dict]:
    # Lê da tabela quente precos_atual (1 linha por ean+mercado) — rápido mesmo com
    # milhões de snapshots no histórico. Sparkline (que varre o histórico) só sob demanda.
    # mesmo produto com EAN diferente em outro mercado entra junto (precos_atual_unif); um
    # EAN 'antigo' salvo numa lista é traduzido pro principal antes de buscar
    principal = database.principais(conn, [ean])[ean]
    linhas = conn.execute(
        f"""
        SELECT {_RANKING_COLS}, pa.ean_original
        FROM precos_atual_unif pa
        JOIN mercados m  ON m.id = pa.mercado_id
        JOIN produtos pr ON pr.ean = pa.ean
        LEFT JOIN links lk ON lk.ean = pa.ean_original AND lk.mercado_id = pa.mercado_id
        WHERE pa.ean = ? AND m.ativo = 1
        ORDER BY pa.preco ASC
        """,
        (principal,),
    ).fetchall()
    # sparkline pelo EAN que AQUELE mercado usa (o histórico fica no código original)
    return [
        _linha_ranking(r, _sparkline(conn, r["ean_original"], r["mercado_id"]) if com_sparkline else [])
        for r in linhas
    ]


def _rankings_lote(conn, eans: list[str]) -> dict[str, list[dict]]:
    """Ranking de VÁRIOS eans numa query só (evita o N+1 das listagens). Sem sparkline.
    Devolve {ean: [linhas ordenadas por preço]}. Uma query em vez de uma por produto —
    é o que derruba /categoria de ~60 idas ao banco pra 1."""
    if not eans:
        return {}
    # EANs equivalentes (mesmo produto, código diferente) viram o principal; o resultado
    # volta indexado pelo EAN que foi pedido
    prin = database.principais(conn, eans)
    alvo = sorted(set(prin.values()))
    ph = ",".join(["?"] * len(alvo))
    linhas = conn.execute(
        f"""
        SELECT {_RANKING_COLS}
        FROM precos_atual_unif pa
        JOIN mercados m  ON m.id = pa.mercado_id
        JOIN produtos pr ON pr.ean = pa.ean
        LEFT JOIN links lk ON lk.ean = pa.ean_original AND lk.mercado_id = pa.mercado_id
        WHERE pa.ean IN ({ph}) AND m.ativo = 1
        ORDER BY pa.ean, pa.preco ASC
        """,
        tuple(alvo),
    ).fetchall()
    por_principal: dict[str, list[dict]] = {}
    for r in linhas:
        por_principal.setdefault(r["ean"], []).append(_linha_ranking(r))
    return {e: por_principal[p] for e, p in prin.items() if p in por_principal}


def _produto_dict(conn: sqlite3.Connection, prod: sqlite3.Row, com_sparkline: bool = True,
                  ranking: list[dict] | None = None) -> dict:
    # ranking pré-calculado (via _rankings_lote) evita o N+1 nas listagens; senão busca só deste ean.
    if ranking is None:
        ranking = _ranking_enriquecido(conn, prod["ean"], com_sparkline=com_sparkline)
    menor = ranking[0]["preco"] if ranking else None
    qtd, unidade = normalizar.tamanho(prod["nome_canonico"], prod["qtd_embalagem"], prod["unidade"])
    return {
        "ean": prod["ean"],
        "nome": prod["nome_canonico"],
        "marca": prod["marca"],
        "categoria": prod["categoria"],
        "unidade": unidade,
        "qtd_embalagem": qtd,
        "por_medida": normalizar.por_medida(prod["nome_canonico"], menor,
                                            [(l["preco"], l["preco_por_unidade"]) for l in ranking]),
        "imagem_url": prod["imagem_url"],
        "n_mercados": len(ranking),
        "menor_preco": menor,
        "ranking": ranking,
    }


def _produtos_lote(conn, prods) -> list[dict]:
    """Monta uma lista de produtos com UMA query de ranking pro conjunto todo (sem N+1).
    Substitui o padrão antigo de 1 query por produto — é o que derruba /categoria de ~60
    idas ao banco pra ~2."""
    rk = _rankings_lote(conn, [p["ean"] for p in prods])
    return [_produto_dict(conn, p, com_sparkline=False, ranking=rk.get(p["ean"], [])) for p in prods]


# Cesta básica: staples do dia a dia. Pra cada termo, pega o produto presente no MAIOR número
# de mercados (comparável em quase todas) e mais barato — pronto pra montar a feira num toque.
CESTA_BASICA_TERMOS = [
    ("Arroz", "arroz"), ("Feijão", "feijao"), ("Óleo de soja", "oleo de soja"),
    ("Açúcar", "acucar refinado"), ("Café", "cafe"), ("Leite", "leite integral"),
    ("Macarrão", "macarrao"), ("Farinha de trigo", "farinha de trigo"),
    ("Sal", "sal refinado"), ("Margarina", "margarina"),
    ("Extrato de tomate", "extrato de tomate"), ("Biscoito", "biscoito"),
    ("Sabão em pó", "sabao em po"), ("Detergente", "detergente"),
    ("Papel higiênico", "papel higienico"),
]


@app.get("/cesta-basica")
def cesta_basica_itens(response: Response, authorization: str | None = Header(None)):
    """Itens de cesta básica: pra cada um, o produto presente em MAIS mercados (comparável em
    quase todas) e mais barato. Uma feira pronta com o essencial do dia a dia."""
    conn = _conn()
    try:
        # quem COMEÇA com o termo (Arroz... > Macarrão de Arroz), em MAIS mercados e mais barato
        escolha = _memo("cesta-basica", 600, lambda: _pega_por_termos(
            conn, [(f"%{b}%", f"{b}%", 1) for b in (database.normalizar_nome(x) for _, x in CESTA_BASICA_TERMOS)]))
        encontrados, vistos = [], set()
        for (rotulo, _), achados in zip(CESTA_BASICA_TERMOS, escolha):
            if achados and achados[0]["ean"] not in vistos:
                vistos.add(achados[0]["ean"])
                encontrados.append((rotulo, achados[0]))
        itens = _produtos_lote(conn, [r for _, r in encontrados])  # preço sempre da hora: 1 consulta pra todos
        premium = _premium_req(conn, authorization)
        for (rotulo, _r), d in zip(encontrados, itens):
            d["rotulo_basico"] = rotulo
            if not premium:
                d["ranking"] = _rk_publico(d["ranking"])
        _resposta_privada(response)
        return {"itens": itens, "n": len(itens), "premium": premium}
    finally:
        conn.close()


def _pega_por_termos(conn, termos: list[tuple[str, str, int]]) -> list[list[dict]]:
    """Pra cada (padrão, começo, quantos): os produtos cujo nome casa, com quem COMEÇA pelo termo na frente, depois
    em mais mercados e mais barato. Lê o catálogo UMA vez pra todos os termos (era uma leitura inteira por termo)."""
    partes, params = [], []
    for i, (padrao, inicio, n) in enumerate(termos):
        partes.append(f"SELECT * FROM (SELECT {i} AS i, ean, n_mercados AS m, menor_preco AS p, (nn LIKE ?) AS c FROM k "
                      f"WHERE (' ' || nn) LIKE ? ORDER BY c DESC, m DESC, p, ean LIMIT {int(n)}) t{i}")
        params += [inicio, padrao]
    achados = conn.execute(
        "WITH k AS (SELECT ean, n_mercados, menor_preco, lower(unaccent(nome_canonico)) AS nn FROM produtos "
        "WHERE n_mercados > 0 AND ean NOT IN (SELECT ean FROM produto_equivalente)) "   # só o principal
        + " UNION ALL ".join(partes), tuple(params)).fetchall()
    eans = sorted({r["ean"] for r in achados})
    prods = {r["ean"]: dict(r) for r in conn.execute(
        "SELECT ean, nome_canonico, marca, categoria, unidade, qtd_embalagem, imagem_url FROM produtos "
        f"WHERE ean IN ({','.join('?' * len(eans))})", tuple(eans)).fetchall()} if eans else {}
    saida: list[list[dict]] = [[] for _ in termos]
    for r in sorted(achados, key=lambda r: (r["i"], not r["c"], -r["m"], r["p"] or 0, r["ean"])):
        saida[r["i"]].append(prods[r["ean"]])
    return saida


# ===================== TEMA DE ÉPOCA (Natal, Ano Novo…) =====================
# Liga/desliga na /gestao. Fica na app_config (chave 'tema_sazonal'), sem tabela nova.
TEMAS_SAZONAIS = {"natal": "Natal"}


def _tema_atual(conn) -> str:
    try:
        r = conn.execute("SELECT valor FROM app_config WHERE chave = 'tema_sazonal'").fetchone()
    except Exception:
        return ""
    t = (r["valor"] if r else "") or ""
    return t if t in TEMAS_SAZONAIS else ""


@app.get("/tema")
def tema_app():
    conn = _conn()
    try:
        t = _tema_atual(conn)
    finally:
        conn.close()
    return Response(content=json.dumps({"tema": t}), media_type="application/json",
                    headers={"Cache-Control": "no-store"})


@app.get("/admin/tema")
def admin_tema(authorization: str | None = Header(None)):
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        return {"tema": _tema_atual(conn), "opcoes": TEMAS_SAZONAIS}
    finally:
        conn.close()


@app.post("/admin/tema")
def admin_tema_salvar(body: dict = Body(...), authorization: str | None = Header(None)):
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        if not isinstance((body or {}).get("tema"), str):   # pedido sem o campo não pode desligar o tema de todos
            raise HTTPException(status_code=400, detail="Faltou dizer qual tema")
        t = body["tema"]
        if t and t not in TEMAS_SAZONAIS:
            raise HTTPException(status_code=400, detail="Tema desconhecido")
        conn.execute(
            "INSERT INTO app_config (chave, valor) VALUES ('tema_sazonal', ?) "
            "ON CONFLICT (chave) DO UPDATE SET valor = excluded.valor", (t,))
        return {"ok": True, "tema": t}
    finally:
        conn.close()


# Especial de Natal: grupos de produtos da ceia. Pra cada termo, os que estão em MAIS mercados
# (dá pra comparar) e mais baratos. O termo casa no começo de uma palavra do nome
# ("peru" pega "Peru Seara", não "Peruano"); '%' no termo vale como "qualquer coisa".
NATAL_GRUPOS = [
    ("Panetones e chocotones", "natal_panetone", ["panetone", "chocotone"]),
    ("Carnes da ceia", "natal_peru", ["peru", "chester", "tender", "pernil"]),
    ("Bacalhau", "natal_peixe", ["bacalhau"]),
    ("Frutas secas e castanhas", "natal_castanha", ["uva passa", "castanha", "nozes", "ameixa seca", "damasco", "tamara", "fruta% cristalizada"]),
    ("Farofa e acompanhamentos", "natal_farofa", ["farofa", "lentilha", "azeitona", "champignon", "pessego em calda", "cereja em calda"]),
    ("Sobremesas", "natal_doce", ["leite condensado", "creme de leite", "bombom"]),
    ("Bebidas da festa", "natal_taca", ["espumante", "sidra"]),
]


@app.get("/natal")
def especial_natal(response: Response, authorization: str | None = Header(None)):
    conn = _conn()
    try:
        premium = _premium_req(conn, authorization)
        def monta():
            pedidos = []
            for _, _, termos in NATAL_GRUPOS:
                for termo in termos:
                    base = database.normalizar_nome(termo.replace("%", " ")).replace(" ", "%") if "%" in termo \
                        else database.normalizar_nome(termo)
                    pedidos.append((f"% {base}%", f"{base}%", max(2, 8 // len(termos))))
            return _pega_por_termos(conn, pedidos)
        escolha = iter(_memo("natal", 600, monta))
        grupos, vistos = [], set()
        for nome, icone, termos in NATAL_GRUPOS:
            linhas = []
            for _ in termos:
                for r in next(escolha):
                    if r["ean"] not in vistos:
                        vistos.add(r["ean"])
                        linhas.append(r)
            if not linhas:
                continue
            itens = _produtos_lote(conn, linhas)
            if not premium:
                for d in itens:
                    d["ranking"] = _rk_publico(d["ranking"])
            grupos.append({"nome": nome, "icone": icone, "itens": itens})
        _resposta_privada(response)
        return {"grupos": grupos, "premium": premium}
    finally:
        conn.close()


@app.get("/categorias")
def categorias():
    conn = _conn()
    try:
        linhas = conn.execute(
            "SELECT slug, nome, disponivel, ordem FROM categorias ORDER BY ordem"
        ).fetchall()
        return {"categorias": [
            {"slug": r["slug"], "nome": r["nome"],
             "disponivel": bool(r["disponivel"]), "ordem": r["ordem"]}
            for r in linhas
        ]}
    finally:
        conn.close()


CATEGORIA_MAX = 600   # até onde o "Ver mais" vai; dali em diante é a busca (ninguém leva o catálogo por aqui)


@app.get("/categoria/{slug}")
def categoria(slug: str, response: Response, limite: int = Query(60, ge=1, le=120),
              inicio: int = Query(0, ge=0, lt=CATEGORIA_MAX), authorization: str | None = Header(None)):
    conn = _conn()
    try:
        cat = conn.execute(
            "SELECT slug, nome, disponivel FROM categorias WHERE slug = ?", (slug,)
        ).fetchone()
        if not cat:
            raise HTTPException(status_code=404, detail=f"Categoria '{slug}' não existe")
        totais = _memo("categoria-totais", 600, lambda: {r["categoria"]: r["n"] for r in conn.execute(
            "SELECT categoria, COUNT(*) AS n FROM produtos WHERE n_mercados > 0 "
            "AND ean NOT IN (SELECT ean FROM produto_equivalente) GROUP BY categoria").fetchall()})
        limite = min(limite, CATEGORIA_MAX - inicio)
        prods = conn.execute(
            """
            SELECT pr.ean, pr.nome_canonico, pr.marca, pr.categoria, pr.unidade,
                   pr.qtd_embalagem, pr.imagem_url, pr.n_mercados
            FROM produtos pr
            WHERE pr.categoria = ? AND pr.n_mercados > 0
              AND pr.ean NOT IN (SELECT ean FROM produto_equivalente)   -- só o principal
            ORDER BY pr.n_mercados DESC, pr.nome_canonico, pr.ean       -- ordem fixa: o "Ver mais" não repete nem pula
            LIMIT ? OFFSET ?
            """,
            (slug, limite + 1, inicio),
        ).fetchall()
        tem_mais = len(prods) > limite and inicio + limite < CATEGORIA_MAX
        prods = prods[:limite]
        produtos = _produtos_lote(conn, prods)
        premium = _premium_req(conn, authorization)
        if not premium:   # a trava é no servidor: o "onde" nem sai daqui pra quem não tem PouPou+
            for p in produtos:
                p["ranking"] = _rk_publico(p["ranking"])
        _resposta_privada(response)
        return {
            "categoria": {"slug": cat["slug"], "nome": cat["nome"],
                          "disponivel": bool(cat["disponivel"])},
            "produtos": produtos,
            "inicio": inicio, "tem_mais": tem_mais, "total": totais.get(slug, 0),
            "premium": premium,
        }
    finally:
        conn.close()


# seções de frescos (perecíveis sem EAN) — nome de exibição + emoji por slug.
# 'carnes' e 'bandeja' são a MESMA categoria no banco (categoria='carnes'), separadas
# pela forma de venda: 'carnes' = vendida a peso (preço por kg); 'bandeja' = pacote/
# bandeja com gramatura fixa (preço do pacote). A separação é por `unidade` ('kg' vs não).
FRESCOS_META = {
    "carnes":     {"nome": "Carnes (por kg)", "emoji": "🥩"},
    "bandeja":    {"nome": "Bandeja e variados", "emoji": "🥩"},
    "hortifruti": {"nome": "Hortifrúti", "emoji": "🥬"},
    "peixes":     {"nome": "Peixes", "emoji": "🐟"},
    "frios":      {"nome": "Frios", "emoji": "🧀"},
    "padaria":    {"nome": "Padaria", "emoji": "🍞"},
    "ovos":       {"nome": "Ovos", "emoji": "🥚"},
    "outros":     {"nome": "Outros frescos", "emoji": "🧺"},
}

def _por_kg(unidade) -> bool:
    """True se o item é vendido A PESO (aba Carnes, não Bandeja)."""
    return bool(unidade) and str(unidade).strip().lower() == "kg"


def _preco_comparavel(preco: float, unidade, nome: str) -> tuple[float, str | None]:
    """Preço COMPARÁVEL entre lojas (R$/kg quando dá).

    Os coletores JÁ normalizam item vendido a peso para R$/kg (VTEX/SPM via measurementUnit;
    VIP via preco_original/peso). Então unidade 'kg' => o preço já É por kg e NÃO se divide
    de novo (senão vira o bug do 'contra filé R$15/kg'). Só pacote/bandeja (unidade 'un',
    'CXA', 'SCO'...) é preço TOTAL: divide pela gramatura do nome -> R$/kg."""
    if _por_kg(unidade):
        return round(preco, 2), "R$/kg"
    med = normalizar.extrair_medida(nome)
    ppu, rot = normalizar.preco_por_unidade(preco, med)
    if ppu is not None:
        return round(ppu, 2), rot
    u = (unidade or "").lower()
    return round(preco, 2), ("R$/kg" if u in ("kg", "g") else ("R$/un" if u in ("un", "und", "unidade") else None))


def _frescos(conn) -> list[dict]:
    """Todos os frescos dos mercados LIGADOS (uns 2.600), já com a chave de agrupamento e o preço comparável.
    Uma ida ao banco a cada 2 min serve as abas, a busca, a lista de compras e o gráfico."""
    def monta():
        saida = []
        for r in conn.execute(
                """SELECT p.mercado_id, p.cod_interno, p.nome, p.nome_norm, p.categoria, p.preco, p.unidade, p.url,
                          p.imagem_url, p.coletado_em, p.so_no_site, p.preco_de, p.desconto_pct, p.oferta_tipo,
                          m.nome AS mercado, m.slug AS mercado_slug, m.cor_badge
                   FROM pereciveis p JOIN mercados m ON m.id = p.mercado_id
                   WHERE m.ativo = 1 ORDER BY p.nome_norm, p.preco, p.mercado_id""").fetchall():
            d = dict(r)
            d["comp"], d["rotulo"] = _preco_comparavel(d["preco"], d["unidade"], d["nome"])
            d["chave"] = database.chave_fresco(d["nome"])
            saida.append(d)
        return saida
    return _memo("frescos", 120, monta)


def _na_secao(r: dict, secao: str) -> bool:
    if secao in ("carnes", "bandeja"):   # mesma categoria no banco: a peso x pacote de peso fixo
        return r["categoria"] == "carnes" and _por_kg(r["unidade"]) == (secao == "carnes")
    return r["categoria"] == secao


def _agrupar_pereciveis(rows) -> list[dict]:
    """Agrupa os frescos pela CHAVE (nome sem peso/embalagem/marca, corte/variedade preservados) — casa o mesmo
    item entre lojas mesmo quando o nome varia ('Abacate 900g' x 'Abacate Bandeja 800g'). 1 entrada por MERCADO
    (a mais barata dele), pra não repetir a mesma loja com vários SKUs."""
    grupos: dict[str, dict] = {}
    for r in rows:
        g = grupos.setdefault(r["chave"], {
            "chave": r["chave"], "nome": r["nome"], "unidade": r["unidade"],
            "imagem_url": r["imagem_url"], "coletado_em": None, "por_mercado": {}})
        if r["nome"] and len(r["nome"]) < len(g["nome"]):
            g["nome"] = r["nome"]   # nome mais curto = título mais limpo (menos ruído de peso)
        if r["imagem_url"] and not g["imagem_url"]:
            g["imagem_url"] = r["imagem_url"]
        if r["coletado_em"] and (g["coletado_em"] is None or r["coletado_em"] > g["coletado_em"]):
            g["coletado_em"] = r["coletado_em"]
        atual = g["por_mercado"].get(r["mercado_slug"])
        if atual is None or r["comp"] < atual["comp"]:
            g["por_mercado"][r["mercado_slug"]] = {
                "mercado": r["mercado"], "mercado_slug": r["mercado_slug"],
                "cor_badge": r["cor_badge"], "preco": r["preco"], "coletado_em": r["coletado_em"],
                "comp": round(r["comp"], 2), "rotulo": r["rotulo"], "url": r["url"],
                "so_no_site": bool(r["so_no_site"]), "preco_de": r["preco_de"],
                "desconto_pct": r["desconto_pct"], "oferta_tipo": r["oferta_tipo"]}
    saida = []
    for g in grupos.values():
        precos = sorted(g.pop("por_mercado").values(), key=lambda x: x["comp"])
        saida.append({**g, "precos": precos, "menor_preco": precos[0]["comp"],
                      "menor_pacote": min(p["preco"] for p in precos),
                      "rotulo": precos[0]["rotulo"], "n_mercados": len(precos)})
    return saida


def _buscar_pereciveis(conn: sqlite3.Connection, q: str, limite: int = 30) -> list[dict]:
    """Itens frescos/por peso (sem EAN) que casam com a busca, agrupados por nome
    (casamento APROXIMADO entre mercados)."""
    full = (database.normalizar_nome(q) or "").strip()
    tokens = [t for t in full.split() if t]
    if not tokens:
        return []
    # início de palavra ('arroz' não casa no meio de outra palavra) e só frescos de verdade
    grupos = _agrupar_pereciveis(r for r in _frescos(conn) if r["categoria"] != "outros"
                                 and all(f" {t}" in f" {r['nome_norm']}" for t in tokens))
    tok0 = f" {tokens[0]} "
    # relevância: começa com a busca > 1º token como palavra inteira > mais lojas
    def _rel(g):
        nn = database.normalizar_nome(g["nome"]) or ""
        return (nn.startswith(full), tok0 in f" {nn} ", g["n_mercados"])
    grupos.sort(key=lambda g: g["nome"])
    grupos.sort(key=_rel, reverse=True)
    return grupos[:limite]


def _busca_de_fresco(q: str, pereciveis: list[dict], embalados: list[dict]) -> bool:
    """Frescos na frente só quando a busca É de fresco ('picanha', 'banana', 'kiwi'). Em 'arroz', um prato pronto
    que começa com "Arroz" não pode passar na frente dos pacotes de arroz."""
    base = database.normalizar_nome(q) or ""
    comeca = lambda nome: (database.normalizar_nome(nome) or "").startswith(base)
    frescos = sum(comeca(g["nome"]) for g in pereciveis)
    return frescos >= 4 or (frescos >= 1 and sum(comeca(p["nome"]) for p in embalados) < 30)


@app.get("/frescos/categorias")
def frescos_categorias():
    """Seções de frescos que TÊM itens (pra montar as abas Carnes/Hortifrúti/…)."""
    conn = _conn()
    try:
        linhas = _frescos(conn)
        cont = {slug: sum(_na_secao(r, slug) for r in linhas) for slug in FRESCOS_META}
        return {"categorias": [{"slug": slug, "nome": m["nome"], "emoji": m["emoji"], "n": cont[slug]}
                               for slug, m in FRESCOS_META.items() if cont[slug]]}
    finally:
        conn.close()


@app.get("/frescos/{categoria}")
def frescos(categoria: str, limite: int = Query(200, ge=1, le=200), inicio: int = Query(0, ge=0),
            ordem: str = "rel"):
    """Itens de uma seção de frescos, agrupados por nome (aproximado entre lojas). ordem: 'rel' (em mais mercados
    primeiro), 'asc'/'desc' (pelo preço que aparece no card)."""
    conn = _conn()
    try:
        meta = FRESCOS_META.get(categoria, {"nome": categoria, "emoji": "🧺"})
        itens = _agrupar_pereciveis(r for r in _frescos(conn) if _na_secao(r, categoria))
        itens.sort(key=lambda g: database.normalizar_nome(g["nome"]) or "")
        campo = "menor_pacote" if categoria == "bandeja" else "menor_preco"
        if ordem in ("asc", "desc"):
            itens.sort(key=lambda g: g[campo], reverse=ordem == "desc")
        else:
            itens.sort(key=lambda g: -g["n_mercados"])
        return {"categoria": {"slug": categoria, "modo": "bandeja" if categoria == "bandeja" else "kg", **meta},
                "itens": itens[inicio:inicio + limite], "inicio": inicio, "total": len(itens)}
    finally:
        conn.close()


# o que NÃO é compra do dia a dia, embora a loja ponha junto da comida (planta, louça, papelaria, brinquedo…)
_RE_UTENSILIO = re.compile(
    r"^(planta|flor(es)?|vaso|jogo|kit|conjunto|aparelho|pote|copo|taca|caneca|xicara|jarra|bule|garrafa|panela|frigideira|"
    r"assadeira|forma|bandeja|prato|talher|faca|garfo|colher|tabua|escorredor|marmita|lancheira|squeeze|cooler|bolsa|"
    r"mochila|caneta|lapis|caderno|brinquedo|boneca|carrinho|bola|piscina|lampada|pilha|bateria|vela|cesto|cesta|lixeira|"
    r"balde|saco|sacola|organizador|tapete|toalha|pano|capa|cabide|varal|guarda|cadeira|mesa|ventilador|enfeite|arvore|"
    r"pisca|papel de presente|embalagem|isqueiro|carvao|acendedor|racao|coleira)\b|\b(tuia|poinsethia|orquidea|suculenta)\b")


def _peso_oferta(tipo: str, nome: str, categoria: str | None) -> int:
    """0 = comida, bebida e limpeza; 1 = higiene; 2 = o resto (planta, louça, papelaria…)."""
    if tipo == "fresco":
        return 0
    if _RE_UTENSILIO.search(database.normalizar_nome(nome) or ""):
        return 2
    if categoria in ("bebidas", "laticinios", "limpeza", "hortifruti"):
        return 0
    if categoria == "higiene":
        return 1
    med = normalizar.extrair_medida(nome)   # comida de pacote tem peso ou volume no nome
    return 0 if med and med.unidade in ("kg", "l") else 2


def _lista_ofertas(conn) -> list[dict]:
    itens = []
    for r in conn.execute(
            """SELECT 'produto' AS tipo, pr.nome_canonico AS nome, NULL AS unidade, pr.categoria, pr.imagem_url,
                      pa.preco, pa.preco_de, pa.desconto_pct, pa.oferta_tipo, pa.so_no_site,
                      m.nome AS mercado, m.slug AS mercado_slug, m.cor_badge, lk.url AS url
               FROM precos_atual pa
               JOIN produtos pr ON pr.ean = pa.ean
               JOIN mercados m  ON m.id = pa.mercado_id
               LEFT JOIN links lk ON lk.ean = pa.ean AND lk.mercado_id = pa.mercado_id
               WHERE pa.desconto_pct > 0 AND m.ativo = 1
                 AND (pa.oferta_tipo IS NULL OR pa.oferta_tipo = 'oferta')
               ORDER BY pa.desconto_pct DESC LIMIT 1500""").fetchall():
        itens.append(dict(r))
    itens += [{"tipo": "fresco", **{k: r[k] for k in (
        "nome", "unidade", "categoria", "imagem_url", "preco", "preco_de", "desconto_pct", "oferta_tipo", "so_no_site",
        "mercado", "mercado_slug", "cor_badge", "url")}} for r in _frescos(conn)
        if (r["desconto_pct"] or 0) > 0 and r["oferta_tipo"] in (None, "oferta")]
    itens.sort(key=lambda x: (_peso_oferta(x["tipo"], x["nome"], x["categoria"]), -x["desconto_pct"], x["nome"]))
    for x in itens:
        x.pop("categoria")
        x["preco"], x["so_no_site"] = round(x["preco"], 2), bool(x["so_no_site"])
    return itens


@app.get("/ofertas")
def ofertas(response: Response, limite: int = Query(120, ge=1, le=120), authorization: str | None = Header(None)):
    """Itens que estão EM DESCONTO no site (produtos com EAN + frescos): comida, bebida e limpeza primeiro, do maior
    % ao menor. Sem PouPou+, vai sem a loja: toda oferta listada é o menor preço do produto, então o
    mercado dela entregaria o "onde" que os cards trancam."""
    conn = _conn()
    try:
        todos = _memo("ofertas", 300, lambda: _lista_ofertas(conn))
        premium = _premium_req(conn, authorization)
        itens = [dict(it) for it in todos[:limite]]
        if not premium:
            for it in itens:
                it["mercado"] = it["mercado_slug"] = it["cor_badge"] = it["url"] = None
                it["oferta_tipo"] = None
        _resposta_privada(response)
        return {"itens": itens, "n": len(todos), "premium": premium}
    finally:
        conn.close()


@app.get("/clube")
def clube(response: Response, limite: int = Query(500, ge=1, le=500), authorization: str | None = Header(None)):
    """Ofertas de CLUBE/FIDELIDADE — o preço que SÓ vale com o programa do mercado (Viva,
    Fidelidade, etc.). Separado das ofertas comuns pra não misturar com o que é pra todos.
    Agrupa por mercado+programa: a pessoa escolhe o mercado cujo cartão ela tem e vê os itens."""
    conn = _conn()
    try:
        itens = []
        for r in conn.execute(
            """
            SELECT pr.nome_canonico AS nome, pr.imagem_url,
                   pa.preco, pa.preco_de, pa.desconto_pct, pa.oferta_tipo,
                   m.nome AS mercado, m.slug AS mercado_slug, m.cor_badge, lk.url AS url
            FROM precos_atual pa
            JOIN produtos pr ON pr.ean = pa.ean
            JOIN mercados m  ON m.id = pa.mercado_id
            LEFT JOIN links lk ON lk.ean = pa.ean AND lk.mercado_id = pa.mercado_id
            WHERE pa.oferta_tipo IS NOT NULL AND pa.oferta_tipo != 'oferta' AND m.ativo = 1
            ORDER BY pa.desconto_pct DESC LIMIT ?
            """,
            (limite,),
        ):
            itens.append({"tipo": "produto", "nome": r["nome"], "unidade": None,
                          "imagem_url": r["imagem_url"], "preco": round(r["preco"], 2),
                          "preco_de": r["preco_de"], "desconto_pct": r["desconto_pct"],
                          "oferta_tipo": r["oferta_tipo"], "mercado": r["mercado"],
                          "mercado_slug": r["mercado_slug"], "cor_badge": r["cor_badge"], "url": r["url"]})
        for r in conn.execute(
            """
            SELECT p.nome, p.preco, p.preco_de, p.desconto_pct, p.oferta_tipo,
                   p.imagem_url, p.unidade, p.url,
                   m.nome AS mercado, m.slug AS mercado_slug, m.cor_badge
            FROM pereciveis p JOIN mercados m ON m.id = p.mercado_id
            WHERE p.oferta_tipo IS NOT NULL AND p.oferta_tipo != 'oferta' AND m.ativo = 1
            ORDER BY p.desconto_pct DESC LIMIT ?
            """,
            (limite,),
        ):
            itens.append({"tipo": "fresco", "nome": r["nome"], "unidade": r["unidade"],
                          "imagem_url": r["imagem_url"], "preco": round(r["preco"], 2),
                          "preco_de": r["preco_de"], "desconto_pct": r["desconto_pct"],
                          "oferta_tipo": r["oferta_tipo"], "mercado": r["mercado"],
                          "mercado_slug": r["mercado_slug"], "cor_badge": r["cor_badge"], "url": r["url"]})
        # agrupa por mercado -> quais programas tem e quantos itens (pros chips de escolha)
        grupos: dict = {}
        for it in itens:
            g = grupos.setdefault(it["mercado_slug"], {
                "mercado_slug": it["mercado_slug"], "mercado": it["mercado"],
                "cor_badge": it["cor_badge"], "programas": set(), "n": 0})
            g["programas"].add(it["oferta_tipo"])
            g["n"] += 1
        mercados = sorted(
            ({"mercado_slug": g["mercado_slug"], "mercado": g["mercado"], "cor_badge": g["cor_badge"],
              "programa": " · ".join(sorted(g["programas"])), "n": g["n"]} for g in grupos.values()),
            key=lambda x: -x["n"])
        itens.sort(key=lambda x: -(x["desconto_pct"] or 0))
        premium = _premium_req(conn, authorization)
        _resposta_privada(response)
        if not premium:
            # a tela é POR MERCADO e o preço de clube costuma ser o menor do produto: sem
            # PouPou+ vão só os programas (quem tem e quantas ofertas), sem nenhum preço
            return {"mercados": mercados, "itens": [], "n": len(itens), "bloqueado": True,
                    "premium": False}
        return {"mercados": mercados, "itens": itens, "n": len(itens), "premium": True}
    finally:
        conn.close()


@app.get("/buscar")
def buscar(q: str, response: Response, tipo: str | None = None,
           authorization: str | None = Header(None)):
    q = (q or "").strip()
    if len(q) < 2:
        return {"q": q, "resultados": [], "pereciveis": [], "tipos": [], "frescos_primeiro": False}
    conn = _conn()
    try:
        # relevância + botões de tipo ('leite' -> condensado, longa vida, em pó...); `tipo` filtra
        achados, tipos = buscar_com_tipos(conn, q, limite=40, tipo=tipo or None)
        # busca os produtos completos + rankings EM LOTE (sem N+1: era 1 query de produto
        # + 1 de ranking por resultado ~= 80 idas; vira ~2).
        eans = [a["ean"] for a in achados]
        resultados = []
        if eans:
            ph = ",".join(["?"] * len(eans))
            prod_rows = conn.execute(
                "SELECT ean, nome_canonico, marca, categoria, unidade, qtd_embalagem, imagem_url "
                f"FROM produtos WHERE ean IN ({ph})", tuple(eans)
            ).fetchall()
            por_ean = {p["ean"]: p for p in prod_rows}
            rk = _rankings_lote(conn, eans)
            resultados = [
                _produto_dict(conn, por_ean[e], com_sparkline=False, ranking=rk.get(e, []))
                for e in eans if e in por_ean  # preserva a ordem de relevância
            ]
        pereciveis = [] if tipo else _buscar_pereciveis(conn, q)
        frescos_primeiro = _busca_de_fresco(q, pereciveis, resultados)
        premium = _premium_req(conn, authorization)
        if not premium:   # embalados: sem a loja. Frescos seguem livres (decisão de produto)
            for p in resultados:
                p["ranking"] = _rk_publico(p["ranking"])
        _resposta_privada(response)
        return {"q": q, "resultados": resultados, "pereciveis": pereciveis,
                "tipos": tipos, "frescos_primeiro": frescos_primeiro, "premium": premium}
    finally:
        conn.close()


@app.get("/produto/{ean}")
def produto(ean: str, response: Response, authorization: str | None = Header(None)):
    conn = _conn()
    try:
        prod = conn.execute(
            "SELECT ean, nome_canonico, marca, categoria, unidade, qtd_embalagem, imagem_url "
            "FROM produtos WHERE ean = ?", (ean,)
        ).fetchone()
        if not prod:
            raise HTTPException(status_code=404, detail=f"EAN {ean} não encontrado")
        premium = _premium_req(conn, authorization)
        d = _produto_dict(conn, prod, com_sparkline=premium)   # sparkline é por mercado
        if not premium:
            d["ranking"] = _rk_publico(d["ranking"])
        d["premium"] = premium
        _resposta_privada(response)
        return d
    finally:
        conn.close()


@app.get("/historico/{ean}")
def historico(ean: str, response: Response, authorization: str | None = Header(None)):
    conn = _conn()
    try:
        prod = conn.execute(
            "SELECT nome_canonico FROM produtos WHERE ean = ?", (ean,)
        ).fetchone()
        if not prod:
            raise HTTPException(status_code=404, detail=f"EAN {ean} não encontrado")
        # o histórico de cada mercado fica no EAN que ELE usa: junta todos os códigos do produto
        principal = database.principais(conn, [ean])[ean]
        grupo = [principal] + [r["ean"] for r in conn.execute(
            "SELECT ean FROM produto_equivalente WHERE ean_principal = ?", (principal,)).fetchall()]
        ph = ",".join("?" * len(grupo))
        linhas = conn.execute(
            f"""
            SELECT m.nome AS mercado, m.cor_badge, p.preco, p.preco_por_unidade, p.coletado_em
            FROM {database.tabela_historico()} p JOIN mercados m ON m.id = p.mercado_id
            WHERE p.ean IN ({ph}) AND {database.SEM_PRECO_FALSO}
            ORDER BY m.nome, p.coletado_em
            """,
            tuple(grupo),
        ).fetchall()
        series: dict[str, dict] = {}
        for r in linhas:
            s = series.setdefault(r["mercado"], {"mercado": r["mercado"],
                                                 "cor_badge": r["cor_badge"], "pontos": []})
            s["pontos"].append({"preco": round(r["preco"], 2), "coletado_em": r["coletado_em"]})
        # Âncora: como o histórico só guarda MUDANÇAS (dedup), junta o preço ATUAL como
        # último ponto — assim um preço estável ainda desenha uma linha até hoje.
        atuais: set[str] = set()   # mercados ATIVOS com preço hoje (base da linha agregada)
        for r in conn.execute(
            """SELECT m.nome AS mercado, m.cor_badge, m.ativo, pa.preco, pa.coletado_em
               FROM precos_atual_unif pa JOIN mercados m ON m.id = pa.mercado_id WHERE pa.ean = ?""",
            (principal,),
        ):
            if r["ativo"]:
                atuais.add(r["mercado"])
            s = series.setdefault(r["mercado"], {"mercado": r["mercado"],
                                                 "cor_badge": r["cor_badge"], "pontos": []})
            if not s["pontos"] or s["pontos"][-1]["coletado_em"] != r["coletado_em"]:
                s["pontos"].append({"preco": round(r["preco"], 2), "coletado_em": r["coletado_em"]})
        premium = _premium_req(conn, authorization)
        _resposta_privada(response)
        # mesma base do "menor preço hoje" da gaveta: só mercados ligados
        ativos = {r["nome"] for r in conn.execute("SELECT nome FROM mercados WHERE ativo = 1")}
        series = {m: v for m, v in series.items() if m in ativos}
        if not premium:
            # sem PouPou+: uma linha só ("menor preço do dia"), sem nome nem cor de loja
            return {"ean": ean, "nome": prod["nome_canonico"], "origem": "online", "premium": False,
                    "series": [{"mercado": None, "cor_badge": None, "agregado": "menor_do_dia",
                                "pontos": _historico_agregado(series, atuais)}]}
        return {"ean": ean, "nome": prod["nome_canonico"], "origem": "online", "premium": True,
                "series": list(series.values())}
    finally:
        conn.close()


@app.get("/historico-fresco/{chave}")
def historico_fresco(chave: str, secao: str | None = None):
    """Séries de preço (por mercado) de um item FRESCO, casado pela chave de agrupamento. Por mercado, segue o mesmo
    item do card (o mais barato pelo preço comparável). Cada ponto leva o preço comparável (R$/kg quando dá) e o do
    pacote. `secao` = aba de onde a pessoa veio: 'carnes' é só a peso; 'bandeja' é só pacote."""
    conn = _conn()
    try:
        por_mercado: dict[str, dict] = {}
        for r in _frescos(conn):
            if r["chave"] != chave or (secao in ("carnes", "bandeja") and not _na_secao(r, secao)):
                continue
            cur = por_mercado.get(r["mercado"])
            if cur is None or r["comp"] < cur["comp"]:
                por_mercado[r["mercado"]] = r
        series = []
        for merc, v in por_mercado.items():
            pontos = [dict(h) for h in conn.execute(
                "SELECT preco, coletado_em FROM pereciveis_hist WHERE mercado_id = ? AND cod_interno = ? "
                "ORDER BY coletado_em", (v["mercado_id"], v["cod_interno"])).fetchall()]
            # âncora: o histórico só guarda MUDANÇAS; junta o preço ATUAL como último ponto
            if not pontos or pontos[-1]["coletado_em"] != v["coletado_em"]:
                pontos.append({"preco": v["preco"], "coletado_em": v["coletado_em"]})
            fator = v["comp"] / v["preco"] if v["preco"] else 1   # pacote -> R$/kg (o peso é o do nome, não muda)
            series.append({"mercado": merc, "cor_badge": v["cor_badge"], "pontos": [
                {"preco": round(p["preco"] * fator, 2), "pacote": round(p["preco"], 2), "coletado_em": p["coletado_em"]}
                for p in pontos]})
        return {"chave": chave, "series": series}
    finally:
        conn.close()


FRESCO_PREFIX = "f:"  # chave sintética de item fresco na lista (não tem EAN)


def _eh_fresco_key(ean) -> bool:
    return isinstance(ean, str) and ean.startswith(FRESCO_PREFIX)


def _fresco_chave(ean: str) -> str:
    return ean[len(FRESCO_PREFIX):]


def _ranking_fresco(conn: sqlite3.Connection, chave: str) -> list[dict]:
    """Ranking (menor preço por mercado, em R$/kg quando dá) de um item FRESCO,
    casado pela chave de agrupamento. Espelha _ranking_enriquecido, mas p/ perecíveis."""
    por_mercado: dict[str, dict] = {}
    for r in _frescos(conn):
        if r["chave"] != chave:
            continue
        cur = por_mercado.get(r["mercado_slug"])
        if cur is None or r["comp"] < cur["preco"]:
            por_mercado[r["mercado_slug"]] = {
                "mercado_id": r["mercado_id"], "mercado_slug": r["mercado_slug"],
                "mercado": r["mercado"], "cor_badge": r["cor_badge"],
                "preco": round(r["comp"], 2), "rotulo": r["rotulo"], "url": r["url"]}
    return sorted(por_mercado.values(), key=lambda x: x["preco"])


# Rotas antigas da lista (GET/POST /lista, DELETE /lista/{ean}, GET /alertas) foram
# REMOVIDAS em nov/2026: eram da época do SQLite de um usuário só e ficaram públicas, sem
# login — o DELETE apagava o item da lista de TODOS os clientes e o GET mostrava as listas
# de todo mundo com o mercado mais barato. A lista hoje é lida/gravada direto no Supabase
# (RLS por dono) e comparada no GET /cesta, que tem a trava de PouPou+.


_RM_CAMPINAS = {  # municípios da Região Metropolitana de Campinas (compara com a cidade do ViaCEP)
    "campinas", "hortolandia", "sumare", "valinhos", "vinhedo", "paulinia", "indaiatuba",
    "americana", "santa barbara d'oeste", "nova odessa", "cosmopolis", "artur nogueira",
    "jaguariuna", "pedreira", "monte mor", "engenheiro coelho", "holambra",
    "santo antonio de posse", "morungaba",
}


def _sem_acento(s: str | None) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", s or "")
                   if not unicodedata.combining(c)).lower().strip()


@app.get("/cep/{cep}")
def cep_lookup(cep: str):
    """Consulta o CEP (ViaCEP) e sugere os mercados da REGIÃO da pessoa. Serve pra
    personalizar o cadastro ('digite o CEP → já marco seus mercados') e confirmar
    cobertura. Não guarda o CEP; é só uma consulta pública de localização."""
    digs = "".join(ch for ch in (cep or "") if ch.isdigit())
    if len(digs) != 8:
        return {"ok": False, "erro": "CEP inválido (precisa de 8 números)."}
    try:
        r = httpx.get(f"https://viacep.com.br/ws/{digs}/json/", timeout=8.0,
                      headers={"User-Agent": "PouPou/1.0"})
        j = r.json()
    except Exception:  # noqa: BLE001
        return {"ok": False, "erro": "Não consegui consultar o CEP agora."}
    if not isinstance(j, dict) or j.get("erro"):
        return {"ok": False, "erro": "CEP não encontrado."}
    cidade, uf, bairro = j.get("localidade") or "", j.get("uf") or "", j.get("bairro") or ""
    cnorm = _sem_acento(cidade)
    conn = _conn()
    try:
        mercados = conn.execute("SELECT slug, cidade FROM mercados WHERE ativo = 1").fetchall()
    finally:
        conn.close()
    if cnorm in _RM_CAMPINAS:
        sugeridos = [m["slug"] for m in mercados if "campinas" in _sem_acento(m["cidade"])]
        regiao = "Região de Campinas"
    elif cnorm == "sao paulo":
        sugeridos = [m["slug"] for m in mercados if "sao paulo" in _sem_acento(m["cidade"])]
        regiao = "São Paulo (capital)"
    else:
        sugeridos, regiao = [], None
    return {"ok": True, "cidade": cidade, "uf": uf, "bairro": bairro,
            "regiao": regiao, "coberto": bool(sugeridos), "mercados": sugeridos}


@app.get("/cesta")
def cesta(authorization: str | None = Header(None), mercados: str | None = None):
    """Compara o custo TOTAL da lista (do usuário logado) em cada mercado, com cobertura e a
    'melhor divisão' item a item. Grátis recebe só os NÚMEROS; o "onde" é trancado no servidor.

    `mercados` (slugs separados por vírgula) restringe TUDO a esses mercados — é o modo
    'Meus mercados': ranking, menor preço por item, divisão e economia passam a considerar
    só eles. Sem o parâmetro, compara todos (modo 'Todos')."""
    conn = _conn()
    try:
        uid = _uid_do_header(authorization)
        premium = _premium(conn, uid)
        # "Meus mercados" só pra PouPou+: com 1 mercado no filtro, o grátis comparava o preço
        # dele com o menor geral e descobria se aquela loja era a mais barata
        filtro_slugs = ({s.strip() for s in (mercados or "").split(",") if s.strip()} or None) if premium else None
        itens_lista = conn.execute(
            "SELECT ean, nome, quantidade, preco_alvo, comprado FROM lista "
            "WHERE user_id = ? ORDER BY criado_em DESC", (uid,)
        ).fetchall() if uid else []
        mercados = conn.execute(
            "SELECT id, slug, nome, cor_badge FROM mercados WHERE ativo = 1"
        ).fetchall()
        if filtro_slugs:   # modo "Meus mercados": só os favoritos do usuário entram
            mercados = [m for m in mercados if m["slug"] in filtro_slugs]
        n_itens = len(itens_lista)
        n_alertas = 0
        divisao: dict[str, dict] = {}  # estratégia "dividido": slug -> {itens, subtotal}

        # acumuladores por mercado
        acc = {m["id"]: {"slug": m["slug"], "nome": m["nome"], "cor_badge": m["cor_badge"],
                         "total": 0.0, "cobertura": 0, "faltantes": [], "completar_custo": 0.0,
                         "melhor_mesmos": 0.0}   # os MESMOS itens que a loja tem, pelo menor preço do PouPou
               for m in mercados}
        itens_out = []
        mix_total = 0.0
        mix_mercados = set()
        economia_mercados = 0.0   # vs. comprar cada item no mercado mais caro que o tem
        economia_dias = 0.0       # vs. o preço típico recente (queda de preço nos dias)

        # tudo que a lista precisa do banco, em poucas idas (eram 4 por item)
        eans_prod = list({it["ean"] for it in itens_lista if not _eh_fresco_key(it["ean"])})
        prods = {r["ean"]: r for r in conn.execute(
            f"SELECT ean, nome_canonico, marca, imagem_url FROM produtos WHERE ean IN ({','.join('?' * len(eans_prod))})",
            tuple(eans_prod)).fetchall()} if eans_prod else {}
        rankings = _rankings_lote(conn, eans_prod)
        for it in itens_lista:
            if _eh_fresco_key(it["ean"]) and it["ean"] not in rankings:
                rankings[it["ean"]] = _ranking_fresco(conn, _fresco_chave(it["ean"]))
        if filtro_slugs:   # modo "Meus mercados": só os favoritos entram na comparação do item
            rankings = {e: [r for r in rk if r["mercado_slug"] in filtro_slugs] for e, rk in rankings.items()}
        refs = _refs_historico(conn, [(e, rk[0]["mercado_id"]) for e, rk in rankings.items() if rk])

        for it in itens_lista:
            ean, qtd = it["ean"], (it["quantidade"] or 1)
            ranking = [dict(r) for r in rankings.get(ean, [])]
            if _eh_fresco_key(ean):
                prod = None
                nome_prod = (it["nome"] if "nome" in it.keys() else None) or _fresco_chave(ean)
                marca_prod = img_prod = None
            else:
                prod = prods.get(ean)
                nome_prod = prod["nome_canonico"] if prod else ean
                marca_prod = prod["marca"] if prod else None
                img_prod = prod["imagem_url"] if prod else None
            # total por mercado
            slugs_com = set()
            menor_i = min((r["preco"] for r in ranking), default=0.0)
            for r in ranking:
                # mapeia slug -> id
                mid = next((m["id"] for m in mercados if m["slug"] == r["mercado_slug"]), None)
                if mid is None:
                    continue
                acc[mid]["total"] += r["preco"] * qtd
                acc[mid]["melhor_mesmos"] += menor_i * qtd
                acc[mid]["cobertura"] += 1
                slugs_com.add(r["mercado_slug"])
            for m in mercados:
                if m["slug"] not in slugs_com:
                    acc[m["id"]]["faltantes"].append({"ean": ean, "nome": nome_prod})
            # melhor (estratégia "dividido": cada item no mercado mais barato)
            melhor = ranking[0] if ranking else None
            if melhor:
                mix_total += melhor["preco"] * qtd
                mix_mercados.add(melhor["mercado_slug"])
                dv = divisao.setdefault(melhor["mercado_slug"], {
                    "slug": melhor["mercado_slug"], "nome": melhor["mercado"],
                    "cor_badge": melhor["cor_badge"], "itens": [], "subtotal": 0.0})
                dv["itens"].append({"ean": ean, "nome": nome_prod, "quantidade": qtd,
                                    "preco": melhor["preco"], "subtotal": round(melhor["preco"] * qtd, 2),
                                    "url": melhor["url"]})
                dv["subtotal"] += melhor["preco"] * qtd
                # COMPARAÇÃO JUSTA: quem NÃO tem esse item "completa" pela ESTIMATIVA do preço
                # MÉDIO entre as lojas que o vendem (a loja não tem o item — é estimativa, não
                # preço real). Usar a MÉDIA (e não o menor) evita que lojas incompletas pareçam
                # baratas demais só por "emprestar" o preço de fundo de poço, deixa a comparação
                # da feira inteira mais fiel e as diferenças entre lojas mais visíveis/reais.
                precos_item = [r["preco"] for r in ranking]
                media_item = sum(precos_item) / len(precos_item)
                custo_falta_i = media_item * qtd
                for m in mercados:
                    if m["slug"] not in slugs_com:
                        acc[m["id"]]["completar_custo"] += custo_falta_i
            # ---- ECONOMIA (sensação de economia) ----
            eco_merc_item = eco_dias_item = 0.0
            ref_hist = None
            if melhor:
                precos_i = [r["preco"] for r in ranking]
                if len(precos_i) >= 2:                       # vs. mercado mais caro que tem o item
                    eco_merc_item = round((max(precos_i) - melhor["preco"]) * qtd, 2)
                    economia_mercados += eco_merc_item
                ref_hist = refs.get((ean, melhor["mercado_id"]))
                if ref_hist and ref_hist > melhor["preco"]:  # preço caiu vs. dias anteriores
                    eco_dias_item = round((ref_hist - melhor["preco"]) * qtd, 2)
                    economia_dias += eco_dias_item

            alvo = it["preco_alvo"]
            disparado = bool(melhor and alvo is not None and melhor["preco"] < alvo)
            if disparado:
                n_alertas += 1
            itens_out.append({
                "ean": ean, "nome": nome_prod,
                "tipo": "fresco" if _eh_fresco_key(ean) else "produto",
                "rotulo": (melhor.get("rotulo") if melhor else None),
                "marca": marca_prod, "imagem_url": img_prod,
                "quantidade": qtd, "preco_alvo": alvo, "disparado": disparado,
                "comprado": bool(it["comprado"]),
                "melhor": melhor,
                "preco_ref_dias": round(ref_hist, 2) if ref_hist else None,
                "economia_mercados_item": eco_merc_item,
                "economia_dias_item": eco_dias_item,
                "precos": [{"slug": r["mercado_slug"], "nome": r["mercado"],
                            "cor_badge": r["cor_badge"], "preco": r["preco"], "url": r["url"],
                            "rotulo": r.get("rotulo")} for r in ranking],
            })

        # loja "pra fazer a feira" = falta no máximo 4 itens OU 30% da lista (lista grande: nenhuma loja
        # tem tudo, e o limite fixo deixava só 1 loja no ranking, sem com quem comparar)
        LIMITE_FALTA = max(4, round(n_itens * 0.3))
        mercados_out = list(acc.values())
        for m in mercados_out:
            m["total"] = round(m["total"], 2)
            # quanto a loja cobra A MAIS pelos itens que ela tem vs. os mesmos itens pelo menor preço
            m["mais_caro_mesmos"] = round(max(0.0, m["total"] - m.pop("melhor_mesmos", 0.0)), 2)
            m["completo"] = (m["cobertura"] == n_itens and n_itens > 0)
            m["faltam"] = n_itens - m["cobertura"]
            # total da FEIRA INTEIRA nessa loja: o que ela tem + o que falta pelo menor preço fora
            m["completo_total"] = round(m["total"] + m["completar_custo"], 2)
            m["viavel"] = (m["cobertura"] > 0 and m["faltam"] <= LIMITE_FALTA)  # dá pra fazer a feira aqui
            m.pop("completar_custo", None)
        # ranking JUSTO: lojas viáveis primeiro, ordenadas pelo total da feira inteira (menor 1º)
        mercados_out.sort(key=lambda m: (not m["viavel"], m["completo_total"]))

        viaveis = [m for m in mercados_out if m["viavel"]]
        melhor_mercado = viaveis[0] if viaveis else (mercados_out[0] if mercados_out else None)
        # economia do ranking = feira inteira mais cara vs mais barata entre as lojas viáveis
        economia = None
        if len(viaveis) >= 2:
            economia = round(viaveis[-1]["completo_total"] - viaveis[0]["completo_total"], 2)

        # estratégia "dividido": divisão por mercado (maior subtotal primeiro)
        divisao_lst = sorted(divisao.values(), key=lambda d: -d["subtotal"])
        for d in divisao_lst:
            d["subtotal"] = round(d["subtotal"], 2)
        mix_total = round(mix_total, 2)

        # quanto o "dividido" (otimizado) economiza vs fazer a feira inteira na loja única mais barata
        economia_dividido = None
        if melhor_mercado:
            economia_dividido = round(melhor_mercado["completo_total"] - mix_total, 2)

        return _gate_cesta({
            "n_itens": n_itens,
            "n_alertas": n_alertas,
            "n_comprados": sum(1 for i in itens_out if i["comprado"]),
            "premium": premium,                        # o front sabe se destranca (bate com o servidor)
            "mercados": mercados_out,
            "melhor_mercado": melhor_mercado,          # Opção 1: comprar tudo numa loja só
            "economia_vs_pior": economia,              # loja única mais barata vs mais cara
            "mix": {"total": mix_total, "n_mercados": len(mix_mercados), "divisao": divisao_lst},  # Opção 2
            "economia_dividido_vs_loja": economia_dividido,  # quanto o dividido poupa vs a melhor loja única
            "economia_mercados": round(economia_mercados, 2),  # vs. comprar cada item no mercado mais caro
            "economia_dias": round(economia_dias, 2),          # vs. o preço típico recente (queda nos dias)
            "itens": itens_out,
        }, premium)
    finally:
        conn.close()


@app.get("/cesta/resumo")
def cesta_resumo(response: Response, authorization: str | None = Header(None)):
    """O que o topo do app mostra: quais itens estão na lista e quantos chegaram ao preço-alvo. É chamado a cada
    toque no "+", então não refaz a comparação inteira do /cesta."""
    _resposta_privada(response)
    conn = _conn()
    try:
        uid = _uid_do_header(authorization)
        itens = conn.execute("SELECT ean, preco_alvo FROM lista WHERE user_id = ? ORDER BY criado_em DESC", (uid,)).fetchall() if uid else []
        alvos = {it["ean"]: it["preco_alvo"] for it in itens if it["preco_alvo"] is not None}
        rk = _rankings_lote(conn, [e for e in alvos if not _eh_fresco_key(e)])
        menor = {e: (rk.get(e) or (_ranking_fresco(conn, _fresco_chave(e)) if _eh_fresco_key(e) else [])) for e in alvos}
        return {"itens": [it["ean"] for it in itens],
                "alertas": sum(1 for e, alvo in alvos.items() if menor[e] and menor[e][0]["preco"] < alvo)}
    finally:
        conn.close()


@app.get("/mercados")
def mercados_lista():
    """Mercados ativos com logo (quando temos o arquivo em front/logos/{slug}.png)."""
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT slug, nome, cor_badge FROM mercados WHERE ativo = 1 ORDER BY nome"
        ).fetchall()
        out = []
        for r in rows:
            tem_logo = (LOGOS_DIR / f"{r['slug']}.png").is_file()
            out.append({"slug": r["slug"], "nome": r["nome"], "cor_badge": r["cor_badge"],
                        "logo_url": f"/logos/{r['slug']}.png" if tem_logo else None})
        return {"mercados": out}
    finally:
        conn.close()


@app.get("/logos/{fname}")
def logo(fname: str):
    """Serve a logo de um mercado (arquivo estático simples, sem travessia de path)."""
    p = (LOGOS_DIR / fname).resolve()
    if p.parent != LOGOS_DIR.resolve() or not p.is_file():
        raise HTTPException(status_code=404, detail="logo não encontrada")
    return FileResponse(p, headers={"Cache-Control": "public, max-age=86400"})


# ============================ ADMIN (exige is_admin) ============================
@app.get("/admin/coleta")
def admin_coleta(authorization: str | None = Header(None)):
    """Saúde da coleta por mercado: produtos, % atualizado nas últimas 24h, última coleta."""
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        c24, c7d = _cutoff_horas(24), _cutoff_horas(24 * 7)
        # % sobre o catálogo VIVO (visto nos últimos 7 dias): produto que a loja tirou do
        # site nunca mais é revisto e travava a saúde em ~80-90% mesmo com coleta perfeita.
        rows = conn.execute(
            """SELECT m.slug, m.nome, m.plataforma, m.ativo,
                      COUNT(pa.ean) AS n_produtos,
                      SUM(CASE WHEN pa.coletado_em >= ? THEN 1 ELSE 0 END) AS frescos_24h,
                      SUM(CASE WHEN pa.coletado_em >= ? THEN 1 ELSE 0 END) AS vistos_7d,
                      MAX(pa.coletado_em) AS ultima
               FROM mercados m LEFT JOIN precos_atual pa ON pa.mercado_id = m.id
               GROUP BY m.id, m.slug, m.nome, m.plataforma, m.ativo""",
            (c24, c7d),
        ).fetchall()
        out = []
        for r in rows:
            n, f, v = (r["n_produtos"] or 0), (r["frescos_24h"] or 0), (r["vistos_7d"] or 0)
            out.append({"slug": r["slug"], "nome": r["nome"], "plataforma": r["plataforma"],
                        "ativo": bool(r["ativo"]), "n_produtos": n,
                        "pct_24h": round(100 * f / v) if v else 0, "ultima": r["ultima"]})
        out.sort(key=lambda x: (not x["ativo"], -x["n_produtos"]))
        return {"mercados": out}
    finally:
        conn.close()


_RE_VISITANTE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
_FUSO_BR = timezone(timedelta(hours=-3))   # dia de Brasília (sem horário de verão desde 2019)


def _coluna_inexistente(e: Exception) -> bool:
    """Erro de 'coluna não existe': psycopg UndefinedColumn (Postgres) ou o equivalente do SQLite (dev)."""
    try:
        from psycopg.errors import UndefinedColumn
        if isinstance(e, UndefinedColumn):
            return True
    except ImportError:
        pass
    return isinstance(e, sqlite3.OperationalError) and "no column named" in str(e).lower()


@app.post("/acesso", status_code=204)
def registrar_acesso(request: Request, body: dict = Body(...), authorization: str | None = Header(None),
                     user_agent: str | None = Header(None)):
    """O app chama ao abrir: 1 linha por aparelho por dia (n conta as aberturas). Com login, grava também
    QUEM é. Vem junto de onde o aparelho veio: utm do 1º anúncio (a 1ª do dia fica) e o código do último
    clique do Google/Meta (gclid/fbclid, que identificam o clique). clique=1: nesse dia o aparelho chegou
    por link de anúncio (robô não conta). Conta criada há pouco vira 'conta criada' no funil."""
    b = body if isinstance(body, dict) else {}
    vis = str(b.get("visitante") or "")
    if not _RE_VISITANTE.match(vis):
        raise HTTPException(status_code=400, detail="visitante inválido")
    o = _origem_do_corpo(b)
    if user_agent and _RE_ROBO.search(user_agent):
        o["clique"] = 0
    uid = _uid_do_header(authorization) if authorization else None
    agora = datetime.now(timezone.utc)
    dia = agora.astimezone(_FUSO_BR).date().isoformat()
    conn = _conn()
    try:
        try:
            conn.execute(
                "INSERT INTO acessos (dia, visitante, user_id, primeiro, ultimo, n, utm_source, utm_medium, "
                "utm_campaign, utm_content, utm_term, utm_em, gclid, fbclid, clique) "
                "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (dia, visitante) DO UPDATE SET ultimo = excluded.ultimo, n = acessos.n + 1, "
                "user_id = COALESCE(excluded.user_id, acessos.user_id), "
                "utm_source = COALESCE(acessos.utm_source, excluded.utm_source), "
                "utm_medium = COALESCE(acessos.utm_medium, excluded.utm_medium), "
                "utm_campaign = COALESCE(acessos.utm_campaign, excluded.utm_campaign), "
                "utm_content = COALESCE(acessos.utm_content, excluded.utm_content), "
                "utm_term = COALESCE(acessos.utm_term, excluded.utm_term), "
                "utm_em = COALESCE(acessos.utm_em, excluded.utm_em), "
                "gclid = COALESCE(excluded.gclid, acessos.gclid), "
                "fbclid = COALESCE(excluded.fbclid, acessos.fbclid), "
                "clique = CASE WHEN excluded.clique = 1 THEN 1 ELSE COALESCE(acessos.clique, excluded.clique) END",
                (dia, vis, uid, agora.isoformat(), agora.isoformat(),
                 *(o[k] for k in _UTM_CAMPOS), o["utm_em"], o["gclid"], o["fbclid"], o["clique"]))
        except Exception as e:  # noqa: BLE001
            # SÓ "coluna inexistente" (DDL da origem ainda não aplicada) cai no modo antigo; qualquer
            # outro erro sobe. O rollback é seguro: este INSERT é o 1º comando da conexão (nada antes
            # dele pra desfazer) e no Postgres a conexão é autocommit (o rollback não desfaz nada gravado).
            if not _coluna_inexistente(e):
                raise
            logging.getLogger("api").warning("acesso: origem não gravada, colunas novas ainda não existem (%s)", e)
            conn.rollback()
            conn.execute(
                "INSERT INTO acessos (dia, visitante, user_id, primeiro, ultimo, n) VALUES (?, ?, ?, ?, ?, 1) "
                "ON CONFLICT (dia, visitante) DO UPDATE SET ultimo = excluded.ultimo, n = acessos.n + 1, "
                "user_id = COALESCE(excluded.user_id, acessos.user_id)",
                (dia, vis, uid, agora.isoformat(), agora.isoformat()))
        conn.commit()
        if uid:   # nunca levanta erro; aviso ao Meta só com aceite (aparelho + conta); IP/navegador só se ESTE aparelho aceitou
            _funil_conta(conn, uid, via="acesso", navegador=_navegador_do_pedido(request, b))
    finally:
        conn.close()
    return Response(status_code=204)


# Foto de produto que não abriu no aparelho de alguém (o app avisa 1x por produto). O
# servidor CONFERE o endereço (não confia no aviso) e, se ele morreu de vez (404/410), apaga a
# foto: a próxima coleta de QUALQUER mercado que vende o produto põe uma nova. Sem isso, a foto
# de um mercado que parou de vender o item (ex.: a Ervilha Quero, do Savegnago) nunca trocava.
_FOTO_HTTP = httpx.Client(timeout=4, follow_redirects=True,
                          headers={"User-Agent": "Mozilla/5.0 (compatible; PouPou/1.0)"})
_FOTO_CONFERIDA: dict[str, float] = {}   # ean -> quando conferiu (no máx. 1x por dia)
_RE_EAN = re.compile(r"[0-9]{8,14}")


def _foto_morta(url: str) -> bool:
    """True só se o endereço responde 404/410 (HEAD e, pra confirmar, um GET de 1 byte).
    Erro de rede/DNS não conta: pode ser passageiro. Foto do Pague Menos não se confere daqui:
    o servidor nunca acessa os endereços dele (a coleta, que roda na nuvem, troca a foto)."""
    if re.search(r"paguemenos|convertiez", url):
        return False
    try:
        if _FOTO_HTTP.head(url).status_code not in (404, 410):
            return False
        return _FOTO_HTTP.get(url, headers={"Range": "bytes=0-0"}).status_code in (404, 410)
    except httpx.HTTPError:
        return False


@app.post("/foto-falhou", status_code=204)
def foto_falhou(ean: str = ""):
    ean = (ean or "").strip()
    if not _RE_EAN.fullmatch(ean):
        return Response(status_code=204)
    agora = time.time()
    if agora - _FOTO_CONFERIDA.get(ean, 0) < 86400:
        return Response(status_code=204)
    if len(_FOTO_CONFERIDA) > 50000:
        _FOTO_CONFERIDA.clear()
    _FOTO_CONFERIDA[ean] = agora
    conn = _conn()
    try:
        r = conn.execute("SELECT imagem_url FROM produtos WHERE ean = ?", (ean,)).fetchone()
        url = (r["imagem_url"] if r else None) or ""
        if url.startswith("https://") and _foto_morta(url):
            conn.execute("UPDATE produtos SET imagem_url = NULL WHERE ean = ? AND imagem_url = ?",
                         (ean, url))
            conn.commit()
    finally:
        conn.close()
    return Response(status_code=204)


@app.post("/busca-log", status_code=204)
def registrar_busca(body: dict = Body(...)):
    """O app avisa a busca que a pessoa FEZ (depois que parou de digitar) e quantos resultados
    vieram. 1 linha por termo por dia, sem quem buscou. Alimenta 'buscas sem resultado' do
    painel — o jeito de descobrir produto que o cliente procura e não acha (ex.: Coca Zero 2L)."""
    termo = " ".join((_unaccent(str((body or {}).get("q") or "")) or "").split())[:80]
    if len(termo) < 2:
        return Response(status_code=204)
    try:
        n = max(0, min(int((body or {}).get("n") or 0), 9999))
    except (TypeError, ValueError):
        n = 0
    agora = datetime.now(timezone.utc)
    dia = agora.astimezone(_FUSO_BR).date().isoformat()
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO buscas (dia, termo, n, resultados, ultimo) VALUES (?, ?, 1, ?, ?) "
            "ON CONFLICT (dia, termo) DO UPDATE SET n = buscas.n + 1, "
            "resultados = excluded.resultados, ultimo = excluded.ultimo",
            (dia, termo, n, agora.isoformat()))
        conn.commit()
    finally:
        conn.close()
    return Response(status_code=204)


@app.get("/admin/acessos")
def admin_acessos(dias: int = 30, authorization: str | None = Header(None)):
    """Fluxo de pessoas no app: por dia (aparelhos, logados, cadastros novos), totais de
    hoje/7/30 dias e, por usuário cadastrado, último acesso e em quantos dias usou."""
    dias = max(7, min(int(dias or 30), 120))
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        hoje = datetime.now(_FUSO_BR).date()
        inicio = (hoje - timedelta(days=dias - 1)).isoformat()
        por_dia = {r["dia"]: r for r in conn.execute(
            "SELECT dia, COUNT(*) AS aparelhos, COUNT(DISTINCT user_id) AS logados, SUM(n) AS aberturas "
            "FROM acessos WHERE dia >= ? GROUP BY dia", (inicio,)).fetchall()}
        cad: dict = {}
        for r in conn.execute("SELECT criado_em FROM profiles WHERE criado_em IS NOT NULL").fetchall():
            ce = r["criado_em"]
            ce = datetime.fromisoformat(ce) if isinstance(ce, str) else ce
            if ce.tzinfo is None:
                ce = ce.replace(tzinfo=timezone.utc)
            d = ce.astimezone(_FUSO_BR).date().isoformat()
            if d >= inicio:
                cad[d] = cad.get(d, 0) + 1
        serie = []
        for k in range(dias):
            d = (hoje - timedelta(days=dias - 1 - k)).isoformat()
            r = por_dia.get(d)
            serie.append({"dia": d, "aparelhos": (r["aparelhos"] if r else 0),
                          "logados": (r["logados"] if r else 0),
                          "aberturas": (r["aberturas"] if r else 0) or 0, "cadastros": cad.get(d, 0)})

        def unicos(desde: str) -> int:
            return conn.execute("SELECT COUNT(DISTINCT visitante) AS n FROM acessos WHERE dia >= ?",
                                (desde,)).fetchone()["n"]
        totais = {"hoje": unicos(hoje.isoformat()),
                  "dias_7": unicos((hoje - timedelta(days=6)).isoformat()),
                  "dias_30": unicos((hoje - timedelta(days=29)).isoformat()),
                  "desde": conn.execute("SELECT MIN(dia) AS d FROM acessos").fetchone()["d"]}

        ativos = {r["user_id"]: r for r in conn.execute(
            "SELECT user_id, MAX(ultimo) AS ultimo, COUNT(DISTINCT dia) AS dias_ativos "
            "FROM acessos WHERE user_id IS NOT NULL AND dia >= ? GROUP BY user_id", (inicio,)).fetchall()}
        usuarios = []
        for r in conn.execute(
                "SELECT p.id, u.email, p.nome, p.plano, p.criado_em, u.last_sign_in_at "
                "FROM profiles p LEFT JOIN auth.users u ON u.id = p.id").fetchall():
            a = ativos.get(str(r["id"]))
            ult = (a["ultimo"] if a else None) or r["last_sign_in_at"]
            usuarios.append({"id": str(r["id"]), "email": r["email"], "nome": r["nome"],
                             "plano": r["plano"] or "gratis", "criado_em": r["criado_em"],
                             "ultimo_acesso": ult, "dias_ativos": (a["dias_ativos"] if a else 0)})
        usuarios.sort(key=lambda u: str(u["ultimo_acesso"] or ""), reverse=True)
        return {"serie": serie, "totais": totais, "usuarios": usuarios, "dias": dias}
    finally:
        conn.close()


@app.get("/admin/acessos/dia")
def admin_acessos_dia(dia: str, authorization: str | None = Header(None)):
    """Quem entrou num dia (clique na barra do gráfico): logados com e-mail, plano, horário
    da 1ª e da última abertura e quantas vezes abriu; visitantes sem login só contados."""
    try:
        dia = datetime.strptime(dia, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail="dia inválido (use AAAA-MM-DD)")
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        rows = conn.execute(
            "SELECT a.user_id, MIN(a.primeiro) AS primeiro, MAX(a.ultimo) AS ultimo, SUM(a.n) AS aberturas, "
            "COUNT(*) AS aparelhos FROM acessos a WHERE a.dia = ? AND a.user_id IS NOT NULL "
            "GROUP BY a.user_id", (dia,)).fetchall()
        perfis = {}
        if rows:
            ph = ",".join("?" * len(rows))
            for r in conn.execute(
                    f"SELECT p.id, u.email, p.nome, p.plano FROM profiles p LEFT JOIN auth.users u ON u.id = p.id "
                    f"WHERE p.id::text IN ({ph})", tuple(r["user_id"] for r in rows)).fetchall():
                perfis[str(r["id"])] = r
        pessoas = []
        for r in rows:
            p = perfis.get(str(r["user_id"]))
            pessoas.append({"id": str(r["user_id"]), "email": p["email"] if p else None,
                            "nome": p["nome"] if p else None, "plano": (p["plano"] if p else None) or "gratis",
                            "primeiro": r["primeiro"], "ultimo": r["ultimo"],
                            "aberturas": r["aberturas"], "aparelhos": r["aparelhos"]})
        pessoas.sort(key=lambda x: str(x["primeiro"]))
        anon = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(n), 0) AS ab FROM acessos WHERE dia = ? AND user_id IS NULL",
            (dia,)).fetchone()
        return {"dia": dia, "pessoas": pessoas,
                "sem_login": {"aparelhos": anon["n"], "aberturas": anon["ab"]}}
    finally:
        conn.close()


@app.get("/admin/usuarios")
def admin_usuarios(authorization: str | None = Header(None)):
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        rows = conn.execute(
            """SELECT p.id, u.email, p.nome, p.plano, p.trial_ini, p.trial_dias, p.criado_em,
                      p.is_admin, p.plano_expira_em, p.mp_status, p.indicado_por, p.ref_code,
                      (SELECT MAX(a.dia) FROM acessos a WHERE a.user_id = p.id::text) AS ultimo_dia,
                      EXISTS (SELECT 1 FROM mp_eventos e WHERE e.uid = p.id AND e.status = 'approved'
                              AND e.processado_em > now() - CASE WHEN e.plano_alvo = 'anual'
                                  THEN interval '365 days' ELSE interval '30 days' END) AS pagou
               FROM profiles p LEFT JOIN auth.users u ON u.id = p.id
               ORDER BY p.criado_em DESC"""
        ).fetchall()
        usuarios, por_plano = [], {}
        for r in rows:
            plano = r["plano"] or "gratis"
            por_plano[plano] = por_plano.get(plano, 0) + 1
            usuarios.append({"id": r["id"], "email": r["email"], "nome": r["nome"],
                             "plano": plano, "trial_ini": r["trial_ini"], "trial_dias": r["trial_dias"],
                             "criado_em": r["criado_em"], "is_admin": bool(r["is_admin"]),
                             "plano_expira_em": r["plano_expira_em"], "mp_status": r["mp_status"],
                             "pagante": r["mp_status"] in ("approved", "authorized"),
                             "pagou": bool(r["pagou"]),
                             "indicado_por": r["indicado_por"], "ref_code": r["ref_code"],
                             "ultimo_dia": r["ultimo_dia"]})
        return {"usuarios": usuarios, "total": len(usuarios), "por_plano": por_plano}
    finally:
        conn.close()


@app.post("/assinatura/criar")
def assinatura_criar(request: Request, body: dict = Body(...), authorization: str | None = Header(None)):
    """Cria o pagamento no Mercado Pago e devolve o init_point pra redirecionar o usuário.
      - mensal + 'cartao'          -> assinatura recorrente (/preapproval); renova sozinho.
      - mensal + 'pix'             -> Checkout Pro só Pix, pagamento único; 30 dias, não renova.
      - anual  + 'pix'             -> Checkout Pro só Pix, pagamento único; 365 dias + bônus do Pix.
      - anual  + 'cartao'/'parcelado' -> Checkout Pro só cartão, à vista ou em até 12x; pagamento
                                       ÚNICO de 365 dias, não renova.
    O SERVIDOR escolhe o valor e o bônus pelo id do plano — o cliente NUNCA manda preço."""
    uid = _uid_do_header(authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="Não autenticado")
    if not MP_ACCESS_TOKEN:
        raise HTTPException(status_code=503, detail="Pagamento ainda não configurado")
    b = body or {}
    plano_id = b.get("plano")
    metodo = (b.get("metodo") or "pix").lower()
    if plano_id not in PLANOS:
        raise HTTPException(status_code=400, detail="plano inválido")
    if metodo not in ("pix", "cartao", "parcelado"):
        raise HTTPException(status_code=400, detail="forma de pagamento inválida")
    p = PLANOS[plano_id]
    nav = _navegador_do_pedido(request, b)
    if plano_id == "anual" and metodo in ("cartao", "parcelado"):
        # anual no cartão = pagamento ÚNICO parcelável (não é mais assinatura que renova)
        _sem_cartao_ativo(uid)   # quem tem assinatura no cartão ativa cancela antes (senão paga em dobro)
        res = _criar_preferencia(uid, plano_id, "parcelado")
        _funil_novo("checkout_aberto", uid, res.get("ref_id"), navegador=nav, plano=plano_id, forma="cartao",
                    com_cartao=True, valor=p["valor"], mp_preferencia_id=res.get("ref_id"))
        return res
    if metodo in ("cartao", "parcelado"):
        # mensal: assinatura recorrente no cartão (renova sozinho) — fluxo redirect (/preapproval)
        _sem_cartao_ativo(uid)   # não abre uma 2ª assinatura (seria cobrança em dobro)
        res = _criar_preapproval(uid, plano_id, _email_do_header(authorization))
        # funil (A1/A3): pagamento aberto; nunca levanta erro. Dados do navegador só com aceite
        _funil_novo("checkout_aberto", uid, res.get("ref_id"), navegador=nav,
                    plano=plano_id, forma="cartao", com_cartao=True, valor=p["valor"],
                    mp_assinatura_id=res.get("ref_id"))
        return res
    # ---- Pix: Checkout Pro só Pix (uma cobrança; libera N dias). O anual tem bônus ----
    if plano_id == "mensal":
        _sem_cartao_ativo(uid)   # mensal no cartão ativo + mensal no Pix = pagar 2x o mesmo mês
    res = _criar_preferencia(uid, plano_id, "pix")
    # funil (A1/A3): pagamento aberto (botão Pix); nunca levanta erro. Dados do navegador só com aceite
    _funil_novo("checkout_aberto", uid, res.get("ref_id"), navegador=nav,
                plano=plano_id, forma="pix", com_cartao=False, valor=p["valor"], mp_preferencia_id=res.get("ref_id"))
    return res


def _bonus_pix(plano_id) -> int:
    """Dias de bônus do Pix (só no anual). 0 = sem bônus."""
    return max(0, int(BONUS_PIX_ANUAL_DIAS or 0)) if plano_id == "anual" else 0


def _criar_preferencia(uid, plano_id, tipo) -> dict:
    """Pagamento ÚNICO no Checkout Pro. tipo:
      'pix'       -> só no Pix; o bônus prometido (só o anual tem) vai no 4º campo da ref (escrito
                     AQUI, no servidor; o aviso do MP honra esse valor, com teto BONUS_PIX_MAX_DIAS);
      'parcelado' -> anual só no cartão, à vista ou em até PARCELAS_MAX_ANUAL vezes; não renova."""
    p = PLANOS[plano_id]
    dias = p["dias"]
    ref = f"{uid}:{plano_id}:{tipo}"
    pagamento = None
    if tipo == "pix":
        bonus = _bonus_pix(plano_id)
        dias += bonus
        ref = f"{ref}:{bonus}"
        # só Pix: tira cartão, boleto, lotérica e Mercado Crédito (parcelado do MP) desta página
        # (Pix = bank_transfer no MP). Saldo do MP (account_money) o MP não deixa excluir: sem bônus.
        pagamento = {"excluded_payment_types": [{"id": "credit_card"}, {"id": "debit_card"},
                                                {"id": "prepaid_card"}, {"id": "ticket"}, {"id": "atm"},
                                                {"id": "digital_currency"}],
                     "installments": 1}
    elif tipo == "parcelado":
        # só cartão: tira Pix, boleto e lotérica; até N parcelas (o "sem juros" é ligado na conta do MP)
        pagamento = {"excluded_payment_types": [{"id": "bank_transfer"}, {"id": "ticket"}, {"id": "atm"},
                                                {"id": "digital_currency"}],
                     "installments": PARCELAS_MAX_ANUAL}
    pref = {
        "items": [{"id": f"poupou-{plano_id}", "title": p["titulo"],
                   "description": f"PouPou+ — acesso por {dias} dias" + (
                       " (pagamento único, não renova)" if tipo == "parcelado" or plano_id == "mensal" else ""),
                   "quantity": 1, "currency_id": "BRL", "unit_price": p["valor"]}],
        "external_reference": ref,
        "back_urls": {"success": f"{PUBLIC_BASE_URL}/?pagamento=sucesso",
                      "failure": f"{PUBLIC_BASE_URL}/?pagamento=falha",
                      "pending": f"{PUBLIC_BASE_URL}/?pagamento=pendente"},
        "auto_return": "approved",
        "notification_url": f"{PUBLIC_BASE_URL}/webhooks/mercadopago",
        "statement_descriptor": "POUPOU",
        "metadata": {"uid": uid, "plano": plano_id, "forma": tipo},
    }
    if pagamento:
        pref["payment_methods"] = pagamento
    try:
        res = _mp().preference().create(pref).get("response", {})
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("mp preference: %s", e)
        raise HTTPException(status_code=502, detail="Falha ao criar pagamento")
    init = res.get("init_point") or res.get("sandbox_init_point")
    if not init:
        raise HTTPException(status_code=502, detail="Falha ao criar pagamento")
    return {"init_point": init, "ref_id": res.get("id")}


@app.get("/assinatura/oferta")
def assinatura_oferta():
    """O que a tela de planos mostra (bônus do Pix, parcelas, "sem juros"). Público e sem dados de
    ninguém: assim, mudar uma constante aqui muda a tela e o servidor juntos."""
    a = PLANOS["anual"]
    return {"mensal": {"valor": PLANOS["mensal"]["valor"], "dias": PLANOS["mensal"]["dias"]},
            "anual": {"valor": a["valor"], "dias": a["dias"], "bonus_pix_dias": _bonus_pix("anual"),
                      "parcelas_max": PARCELAS_MAX_ANUAL, "parcelas_sem_juros": bool(PARCELAS_SEM_JUROS),
                      "valor_parcela": round(a["valor"] / PARCELAS_MAX_ANUAL + 0.004999, 2)}}


def _sem_cartao_ativo(uid) -> None:
    """409 se a pessoa JÁ tem assinatura no cartão ativa no MP: abrir outra faria o MP cobrar
    2x por mês (e o 'Cancelar renovação' só cancelaria uma). Confere SEMPRE no MP (o aviso pode
    ter atrasado ou se perdido): ativa lá -> 409; não ativa/inexistente lá -> grava e segue."""
    agora = datetime.now(timezone.utc).isoformat()
    conn = _conn()
    try:
        r = conn.execute("SELECT mp_preapproval_id, mp_status, plano, plano_expira_em FROM profiles WHERE id = ?",
                         (uid,)).fetchone()
        pid = r["mp_preapproval_id"] if r else None
        local = (r["mp_status"] if r else None) or ""
        if not pid or local == "cancelled":
            return
        cod, sub = _mp_get_cod(f"/preapproval/{pid}")
        st = sub.get("status") if cod == 200 else None
        if cod == 404 or (st and st != "authorized"):
            if local == "authorized":   # aqui constava ativa: grava o que o MP diz e segue
                conn.execute("UPDATE profiles SET mp_status=?, atualizado_em=? WHERE id=? AND mp_preapproval_id=?",
                             (st or "cancelled", agora, uid, pid))
            return
        if st is None and local != "authorized":
            return   # o MP não respondeu e aqui não consta ativa: não trava quem quer pagar
        if st == "authorized" and local != "authorized":   # o aviso de 'autorizada' atrasou
            conn.execute("UPDATE profiles SET mp_status='authorized', atualizado_em=? "
                         "WHERE id=? AND mp_preapproval_id=?", (agora, uid, pid))
        # período PAGO (igual ao assinanteAtivo do app): teste grátis não conta
        com_acesso = r["plano"] == "assinante" and _premium(conn, uid)
    finally:
        conn.close()
    if com_acesso:
        raise HTTPException(status_code=409, detail="Você já tem assinatura no cartão ativa — ela renova sozinha.")
    # texto neutro: daqui não dá pra saber se ESTA assinatura já cobrou (1ª cobrança em
    # processamento x renovação recusada), e o "cancelar" da conta cancela justamente ela
    raise HTTPException(status_code=409, detail=(
        "Sua assinatura no cartão está ativa no Mercado Pago, mas a cobrança ainda não entrou "
        "(pode estar em processamento ou ter sido recusada). Pra usar outro cartão ou pagar no "
        "Pix, cancele antes esta assinatura aqui na sua conta."))


def _criar_preapproval(uid, plano_id, email) -> dict:
    """Assinatura recorrente no cartão via REDIRECT: cria o preapproval 'pending' (o MP coleta
    o cartão na página dele) e devolve o init_point. O acesso só é liberado no webhook."""
    if not email:
        raise HTTPException(status_code=400, detail="E-mail do usuário indisponível")
    p = PLANOS[plano_id]
    body = {
        "reason": p["titulo"],
        "external_reference": f"{uid}:{plano_id}:cartao",
        "payer_email": email,
        "auto_recurring": {"frequency": p["meses"], "frequency_type": "months",
                           "transaction_amount": p["valor"], "currency_id": "BRL"},
        "back_url": f"{PUBLIC_BASE_URL}/?pagamento=sucesso",
        "status": "pending",
    }
    try:
        res = _mp().preapproval().create(body).get("response", {})
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("mp preapproval: %s", e)
        raise HTTPException(status_code=502, detail="Falha ao criar assinatura")
    init = res.get("init_point")
    pid = res.get("id")
    if not init:
        raise HTTPException(status_code=502, detail="Falha ao criar assinatura")
    if pid:   # guarda a assinatura pendente (pra cancelar depois); acesso só vem no webhook
        conn = _conn()
        try:
            # quem já paga (Pix 'approved') e só abriu o checkout do cartão fica como está até o
            # MP autorizar — antes, desistir no meio mostrava "renova sozinho" sem cartão nenhum
            conn.execute("UPDATE profiles SET mp_preapproval_id=?, mp_status=CASE WHEN mp_status IN "
                         "('approved','authorized') THEN mp_status ELSE 'pending' END, atualizado_em=? "
                         "WHERE id=?", (pid, datetime.now(timezone.utc).isoformat(), uid))
        finally:
            conn.close()
    return {"init_point": init, "ref_id": pid, "recorrente": True}


def _mp_get_cod(path: str) -> tuple[int, dict]:
    """GET cru na API do MP (recursos sem método no SDK Python, ex.: /authorized_payments/{id}).
    Devolve (código HTTP, json); código 0 = falha de rede."""
    try:
        r = httpx.get(f"https://api.mercadopago.com{path}",
                      headers={"Authorization": f"Bearer {MP_ACCESS_TOKEN}"}, timeout=15)
        return r.status_code, (r.json() if r.status_code == 200 else {})
    except Exception:  # noqa: BLE001
        return 0, {}


def _mp_get(path: str) -> dict:
    """Para os avisos do MP: 404 = não existe (segue sem fazer nada); qualquer outra falha
    LEVANTA erro, o aviso responde 500 e o MP reenvia (antes virava {} e o aviso se perdia)."""
    cod, js = _mp_get_cod(path)
    if cod not in (200, 404):
        raise RuntimeError(f"MP GET {path}: HTTP {cod}")
    return js


def _proc_payment(payment_id) -> None:
    """Confirma um pagamento avulso (Checkout Pro) e, se aprovado, estende o acesso."""
    if not payment_id:
        return
    res = _mp().payment().get(payment_id) or {}
    if res.get("status") not in (200, 404):   # o SDK não levanta erro em 4xx: falha -> 500 -> MP reenvia
        raise RuntimeError(f"MP payment {payment_id}: HTTP {res.get('status')}")
    pay = res.get("response") or {}
    status = pay.get("status")
    ext = (pay.get("external_reference") or "").split(":")
    uid = ext[0] if ext else ""
    plano_id = ext[1] if len(ext) > 1 else ""
    tipo = ext[2] if len(ext) > 2 else ""   # cartao | avulso (antigos) | pix | parcelado (nov/2026)
    if status == "approved" and uid and plano_id in PLANOS:
        # cobrança da ASSINATURA no cartão: o MP avisa a MESMA cobrança 2x — aqui (aviso
        # "payment") e em _proc_authorized_payment (aviso da fatura). Os dois gravam com a
        # chave = id do PAGAMENTO, então cada cobrança libera 30 dias uma vez só (antes, 60).
        md = pay.get("metadata") or {}
        assinatura = _e_assinatura(pay)
        forma = _forma_pagamento(pay, assinatura)
        parcelado = tipo == "parcelado"   # anual no cartão: pagamento único (à vista ou parcelado), não renova
        if parcelado:
            forma = "cartao"
        chave = str(pay.get("id") or payment_id)
        conn = _conn()
        try:
            with _transacao(conn):   # evento + dias juntos: se cair no meio, o reenvio credita
                novo = _registra_evento(conn, chave, "payment", status, uid, plano_id,
                                        pay.get("transaction_amount"), pay)
                if novo and assinatura:   # recorrente: o painel mostra "renova sozinho"
                    _estende_assinatura(conn, uid, plano_id, mp_status="authorized",
                                        preapproval_id=md.get("preapproval_id") or None)
                elif novo:   # Pix, à vista ou anual parcelado: 'approved' = não renova sozinho
                    _estende_assinatura(conn, uid, plano_id, mp_status="approved", dias_extra=_bonus_do_pagamento(pay, plano_id))
                # funil (A1): 1ª cobrança aprovada = "assinatura paga". SAVEPOINT próprio e sem levantar
                # erro: se a anotação falhar, o evento e os dias do pagamento seguem gravados
                compra = _funil_pagamento(conn, uid, plano_id, chave, valor=pay.get("transaction_amount"),
                                          forma=forma, com_cartao=assinatura or parcelado,
                                          mp_assinatura_id=md.get("preapproval_id") if assinatura else None)
            if novo:
                _processar_indicacao(conn, uid)
                # Programa de Parceiros: comissão de quem indicou (nunca levanta erro)
                parceiros.registrar_pagamento(conn, uid, chave, pay.get("transaction_amount"), plano_id, pay,
                                              pay.get("date_approved"))
                _conferir_indicacoes(conn)
            _avisa_compra(conn, compra)   # A3: Meta/Google depois do commit, só com aceite; nunca levanta erro
        finally:
            conn.close()
    elif status in ("refunded", "charged_back") and uid:
        # dinheiro devolvido ou contestado (Termos 8.1): acaba o acesso que ESSE pagamento deu, a renovação dele no
        # cartão para e a comissão do parceiro cai
        chave = str(pay.get("id") or payment_id)
        conn = _conn()
        try:
            agora = datetime.now(timezone.utc).isoformat()
            with _transacao(conn):   # aviso + dias juntos: se cair no meio, o reenvio desconta
                fim = _fim_sem(conn, uid, chave)   # antes de anotar a devolução: ainda enxerga os dias dele
                novo = _registra_evento(conn, chave, "payment", status, uid, plano_id,
                                        pay.get("transaction_amount"), pay)
                if novo and fim:
                    conn.execute("UPDATE profiles SET plano_expira_em = ?, atualizado_em = ? WHERE id = ?",
                                 (fim.isoformat(), agora, uid))
            if novo:
                parceiros.registrar_estorno(conn, chave, status)
            pre = _assinatura_do_pagamento(pay) if _e_assinatura(pay) else None
            if pre:
                _mp_cancela(pre)   # não deu certo: erro -> o Mercado Pago avisa de novo e tenta outra vez
                conn.execute("UPDATE profiles SET mp_status = 'cancelled', atualizado_em = ? "
                             "WHERE id = ? AND mp_preapproval_id = ? AND mp_status = 'authorized'", (agora, uid, pre))
        finally:
            conn.close()


def _proc_authorized_payment(ap_id) -> None:
    """Cada cobrança recorrente do cartão. Sucesso = status 'processed' + payment.status
    'approved'. O external_reference já vem no objeto -> identifica o usuário sem buscar o
    preapproval. Idempotente pelo id do PAGAMENTO da fatura: nem o reenvio nem o aviso
    "payment" da mesma cobrança (que também chega) estendem o acesso de novo."""
    if not ap_id:
        return
    ap = _mp_get(f"/authorized_payments/{ap_id}")
    ok = ap.get("status") == "processed" and (ap.get("payment") or {}).get("status") == "approved"
    if not ok:
        return
    ext = (ap.get("external_reference") or "").split(":")
    uid = ext[0] if ext else ""
    plano_id = ext[1] if len(ext) > 1 else ""
    pre_id = ap.get("preapproval_id")
    # chave = id do PAGAMENTO da fatura (o mesmo do aviso "payment"): a cobrança conta 1x só
    chave = str((ap.get("payment") or {}).get("id") or ap_id)
    if uid and plano_id in PLANOS:
        conn = _conn()
        try:
            with _transacao(conn):   # evento + dias juntos: se cair no meio, o reenvio credita
                novo = _registra_evento(conn, chave, "subscription_authorized_payment", "approved",
                                        uid, plano_id, ap.get("transaction_amount"), ap)
                if novo:
                    _estende_assinatura(conn, uid, plano_id, mp_status="authorized", preapproval_id=pre_id)
                # funil (A1): 1ª cobrança aprovada = "assinatura paga" (SAVEPOINT próprio, nunca levanta erro)
                compra = _funil_pagamento(conn, uid, plano_id, chave, valor=ap.get("transaction_amount"),
                                          forma="cartao", com_cartao=True, mp_assinatura_id=pre_id)
            _avisa_compra(conn, compra)   # A3: Meta/Google depois do commit, só com aceite; nunca levanta erro
            if novo:
                _processar_indicacao(conn, uid)
                # Programa de Parceiros: precisa do pagamento completo (cartão/pagador) pro anti-fraude
                _cod, pag = _mp_get_cod(f"/v1/payments/{chave}")
                parceiros.registrar_pagamento(conn, uid, chave, ap.get("transaction_amount"), plano_id,
                                              pag if _cod == 200 else ap,
                                              (pag or {}).get("date_approved") if _cod == 200 else None)
            elif pre_id:
                # a cobrança já entrou pelo aviso "payment" (não estende de novo). Se a conta ficou
                # como Pix ('approved') e a assinatura segue ATIVA no MP, marca como recorrente
                atual = conn.execute("SELECT mp_status FROM profiles WHERE id = ?", (uid,)).fetchone()
                if atual and atual["mp_status"] == "approved" and \
                        (_mp_get(f"/preapproval/{pre_id}") or {}).get("status") == "authorized":
                    conn.execute(
                        "UPDATE profiles SET mp_status='authorized', mp_preapproval_id=?, atualizado_em=? "
                        "WHERE id=? AND mp_status='approved'",
                        (pre_id, datetime.now(timezone.utc).isoformat(), uid))
        finally:
            conn.close()


def _proc_preapproval(pre_id) -> None:
    """Mudança de status da assinatura (pending/authorized/paused/cancelled). Só atualiza o
    mp_status; o acesso é estendido pelas cobranças. Cancelar NÃO tira o acesso já pago
    (mantém até plano_expira_em; só não renova)."""
    if not pre_id:
        return
    sub = _mp_get(f"/preapproval/{pre_id}")
    status = sub.get("status")
    ext = (sub.get("external_reference") or "").split(":")
    uid = ext[0] if ext else ""
    if uid and status:
        conn = _conn()
        try:
            # 'pending' (checkout do cartão aberto) não apaga o status de quem já paga; e aviso de
            # uma assinatura ANTIGA/abandonada não mexe na atual (só 'authorized' vira a atual)
            cur = conn.execute(
                "UPDATE profiles SET mp_status=CASE WHEN ?='pending' AND mp_status IN ('approved','authorized') "
                "THEN mp_status ELSE ? END, mp_preapproval_id=?, atualizado_em=? "
                "WHERE id=? AND (?='authorized' OR mp_preapproval_id IS NULL OR mp_preapproval_id=?)",
                (status, status, pre_id, datetime.now(timezone.utc).isoformat(), uid, status, pre_id))
            if status == "cancelled" and getattr(cur, "rowcount", 0) == 1:
                _funil_cancelou(conn, uid, pre_id, via="mp")   # cancelado no MP (pela pessoa ou falta de pagamento)
        finally:
            conn.close()


@app.post("/webhooks/mercadopago")
async def webhook_mp(request: Request):
    """Recebe notificações do Mercado Pago. Valida a assinatura (HMAC), consulta o status REAL
    na API do MP e só então mexe no plano (nunca confia no payload). Responde 200 rápido."""
    data_id = request.query_params.get("data.id") or request.query_params.get("id")
    if not _valida_assinatura_mp(request.headers.get("x-signature"),
                                 request.headers.get("x-request-id"), data_id):
        raise HTTPException(status_code=401, detail="assinatura inválida")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    topico = (body.get("type") or body.get("topic")
              or request.query_params.get("type") or request.query_params.get("topic"))
    try:
        if topico == "payment":
            await run_in_threadpool(_proc_payment, data_id)   # não trava os outros pedidos
        elif topico == "subscription_authorized_payment":   # cada cobrança recorrente do cartão
            await run_in_threadpool(_proc_authorized_payment, data_id)
        elif topico == "subscription_preapproval":           # status da assinatura (authorized/cancelled/…)
            await run_in_threadpool(_proc_preapproval, data_id)
    except Exception as e:  # noqa: BLE001
        logging.getLogger("api").warning("webhook mp %s/%s: %s", topico, data_id, e)
        # 500 pro MP reenviar (com 200 o pagamento podia ficar sem liberar pra sempre); a
        # chave em mp_eventos impede creditar 2x no reenvio
        return Response(status_code=500)
    return Response(status_code=200)


@app.get("/assinatura/status")
def assinatura_status(authorization: str | None = Header(None)):
    """Status da assinatura do usuário (o front confirma por aqui após voltar do checkout —
    a fonte da verdade é o profiles, atualizado pelo webhook, não a back_url)."""
    uid = _uid_do_header(authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="Não autenticado")
    conn = _conn()
    try:
        r = conn.execute(
            "SELECT plano, plano_expira_em, mp_preapproval_id, mp_status FROM profiles WHERE id = ?",
            (uid,)).fetchone()
        ativo = _premium(conn, uid)
        exp = r["plano_expira_em"] if r else None
        dias = None
        if exp:
            e = exp if not isinstance(exp, str) else datetime.fromisoformat(exp)
            if e.tzinfo is None:
                e = e.replace(tzinfo=timezone.utc)
            dias = max(0, (e - datetime.now(timezone.utc)).days)
        return {"plano": (r["plano"] if r else "gratis"), "ativo": ativo, "expira_em": exp,
                "dias_restantes": dias,
                "recorrente": bool(r and r["mp_preapproval_id"] and r["mp_status"] == "authorized"),
                "mp_status": (r["mp_status"] if r else None)}
    finally:
        conn.close()


@app.post("/assinatura/cancelar")
def assinatura_cancelar(authorization: str | None = Header(None)):
    """Cancela a assinatura recorrente no Mercado Pago. As cobranças param; o acesso já pago
    segue até plano_expira_em (sem reembolso do ciclo corrente)."""
    uid = _uid_do_header(authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="Não autenticado")
    if not MP_ACCESS_TOKEN:
        raise HTTPException(status_code=503, detail="Pagamento não configurado")
    conn = _conn()
    try:
        r = conn.execute("SELECT mp_preapproval_id FROM profiles WHERE id = ?", (uid,)).fetchone()
        pid = r["mp_preapproval_id"] if r else None
        if not pid:
            raise HTTPException(status_code=400, detail="Sem assinatura recorrente ativa")
        try:
            _mp_cancela(pid)
        except Exception as e:  # noqa: BLE001 — sem certeza de que parou, NÃO grava 'cancelado'
            logging.getLogger("api").warning("mp cancelar: %s", e)
            raise HTTPException(status_code=502, detail="Falha ao cancelar no Mercado Pago")
        conn.execute("UPDATE profiles SET mp_status='cancelled', atualizado_em=? WHERE id=?",
                     (datetime.now(timezone.utc).isoformat(), uid))
        _funil_cancelou(conn, uid, pid, via="app")   # funil (A1): só conta quem já pagou no cartão
        return {"ok": True, "status": "cancelled",
                "aviso": "As cobranças param. Seu acesso segue até o fim do período já pago."}
    finally:
        conn.close()


@app.post("/trial/iniciar")
def trial_iniciar(request: Request, response: Response, authorization: str | None = Header(None),
                  body: dict | None = Body(None)):
    """Começa o reverse trial no servidor (o cliente não escreve mais profiles). Só libera se
    ainda não usou o trial e está no grátis. Quem chegou por indicação (indicado_por setado)
    ganha o TRIAL DOBRADO (TRIAL_DIAS_INDICADO). Idempotente-ish: se já é assinante/trial,
    devolve o estado atual sem regredir."""
    uid = _uid_do_header(authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="Não autenticado")
    conn = _conn()
    try:
        r = conn.execute(
            "SELECT plano, trial_ini, trial_usado, indicado_por FROM profiles WHERE id = ?",
            (uid,)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="Perfil não encontrado")
        if r["plano"] == "assinante":
            return {"ok": True, "plano": "assinante", "ja": True}
        if r["trial_usado"] or r["plano"] == "trial":
            return {"ok": False, "plano": r["plano"], "trial_ini": r["trial_ini"],
                    "motivo": "trial_ja_usado"}
        if request.cookies.get(COOKIE_TESTE):   # outra conta já testou neste aparelho
            return {"ok": False, "plano": r["plano"], "motivo": "aparelho_ja_testou",
                    "msg": "Este aparelho já usou o teste grátis."}
        if _email_ja_testou(conn, uid):
            conn.execute("UPDATE profiles SET trial_usado = true WHERE id = ?", (uid,))
            return {"ok": False, "plano": r["plano"], "motivo": "email_ja_testou",
                    "msg": "Esse e-mail já usou o teste grátis."}
        dias = TRIAL_DIAS_INDICADO if (r["indicado_por"] or "").strip() else TRIAL_DIAS_PADRAO
        agora = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "UPDATE profiles SET plano = 'trial', trial_ini = ?, trial_usado = true, "
            "trial_dias = ?, atualizado_em = ? WHERE id = ?", (agora, dias, agora, uid))
        # funil (A1/A3): conta + teste; nunca levanta erro. Corpo opcional {consent, fbp, fbc}: a escolha
        # deste aparelho. Aviso ao Meta só com aceite (aparelho + conta); IP/navegador só se este aparelho aceitou
        _funil_teste(conn, uid, navegador=_navegador_do_pedido(request, body))
        response.set_cookie(COOKIE_TESTE, "1", max_age=2 * 365 * 86400, path="/", samesite="lax",
                            secure=PUBLIC_BASE_URL.startswith("https"))
        return {"ok": True, "plano": "trial", "trial_ini": agora, "trial_dias": dias}
    finally:
        conn.close()


COOKIE_TESTE = "pp_teste"   # marca o aparelho que já usou o teste grátis (está na lista da página de Privacidade)


def _email_ja_testou(conn, uid) -> bool:
    """O mesmo e-mail já usou o teste em outra conta? "+algo" cai na mesma caixa de entrada e, no Gmail, os pontos também:
    a.b+2@gmail.com é ab@gmail.com."""
    if _sqlite(conn):
        return False
    caixa = ("(CASE WHEN split_part(lower(u.email), '@', 2) IN ('gmail.com', 'googlemail.com') "
             "THEN replace(split_part(split_part(lower(u.email), '@', 1), '+', 1), '.', '') || '@gmail.com' "
             "ELSE split_part(split_part(lower(u.email), '@', 1), '+', 1) || '@' || split_part(lower(u.email), '@', 2) END)")
    return conn.execute(
        f"SELECT 1 FROM auth.users u JOIN profiles p ON p.id = u.id WHERE p.trial_usado AND u.id <> ?::uuid "
        f"AND {caixa} = (SELECT {caixa} FROM auth.users u WHERE u.id = ?::uuid) LIMIT 1", (uid, uid)).fetchone() is not None


@app.post("/conta/apagar")
def conta_apagar(body: dict = Body(...), authorization: str | None = Header(None)):
    """Apaga a conta de quem pediu (Privacidade, item 8). Antes, para a cobrança no cartão. Some tudo o que é da pessoa;
    ficam só os comprovantes de pagamento (mp_eventos e as comissões já geradas), pelo prazo da lei."""
    uid = _uid_do_header(authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="Entre na sua conta primeiro")
    if str((body or {}).get("confirma") or "").strip().upper() != "APAGAR":
        raise HTTPException(status_code=400, detail="Escreva APAGAR para confirmar")
    conn = _conn()
    try:
        r = conn.execute("SELECT is_admin, mp_preapproval_id, mp_status FROM profiles WHERE id = ?", (uid,)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="Conta não encontrada")
        if r["is_admin"]:
            raise HTTPException(status_code=409, detail="Esta é a conta da gestão. Ela não pode ser apagada pelo app.")
        if parceiros.e_parceiro(conn, uid):
            raise HTTPException(status_code=409, detail="Sua conta é de parceiro. Para apagar, escreva para "
                                "poupouaplicativo@gmail.com: antes a gente acerta o que você tem a receber.")
        if r["mp_preapproval_id"] and r["mp_status"] != "cancelled":   # até a que nem começou: não pode cobrar depois
            try:
                _mp_cancela(r["mp_preapproval_id"])
            except Exception as e:  # noqa: BLE001 — sem certeza de que a cobrança parou, NÃO apaga
                logging.getLogger("api").warning("apagar conta, cancelar no mp: %s", e)
                raise HTTPException(status_code=502, detail="Não consegui parar a cobrança do cartão agora, então não apaguei "
                                    "nada. Tente de novo em alguns minutos.")
            conn.execute("UPDATE profiles SET mp_status = 'cancelled' WHERE id = ?", (uid,))
        with _transacao(conn):   # tudo ou nada
            parceiros.cliente_saiu(conn, uid)
            for tabela in ("push_subs", "acessos", "funil_eventos"):
                conn.execute(f"DELETE FROM {tabela} WHERE user_id::text = ?", (uid,))
            conn.execute("DELETE FROM auth.users WHERE id = ?::uuid", (uid,))   # leva junto perfil, lista, favoritos e login
        _tok_cache.pop(authorization.split()[1], None)
        _email_cache.pop(authorization.split()[1], None)
        return {"ok": True}
    finally:
        conn.close()


@app.post("/admin/usuario/{uid}/plano")
def admin_set_plano(uid: str, body: dict = Body(...), authorization: str | None = Header(None)):
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        plano = (body or {}).get("plano")
        if plano not in ("gratis", "trial", "assinante"):
            raise HTTPException(status_code=400, detail="plano inválido")
        agora = datetime.now(timezone.utc).isoformat()
        if plano == "trial":
            conn.execute("UPDATE profiles SET plano = ?, trial_ini = ?, atualizado_em = ? WHERE id = ?",
                         (plano, agora, agora, uid))
        elif plano == "assinante":
            # Assinante dado à mão = sem validade (como os legados). Sem limpar, um
            # plano_expira_em antigo (assinatura/bônus vencido) fazia o _premium negar acesso.
            conn.execute("UPDATE profiles SET plano = ?, plano_expira_em = NULL, atualizado_em = ? WHERE id = ?",
                         (plano, agora, uid))
        else:
            conn.execute("UPDATE profiles SET plano = ?, atualizado_em = ? WHERE id = ?",
                         (plano, agora, uid))
        return {"ok": True, "id": uid, "plano": plano}
    finally:
        conn.close()


@app.get("/admin/mercados")
def admin_mercados(authorization: str | None = Header(None)):
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        rows = conn.execute(
            "SELECT slug, nome, plataforma, cidade, ativo, loja_ref, cor_badge FROM mercados ORDER BY ativo DESC, nome"
        ).fetchall()
        return {"mercados": [{"slug": r["slug"], "nome": r["nome"], "plataforma": r["plataforma"],
                              "cidade": r["cidade"], "ativo": bool(r["ativo"]), "loja_ref": r["loja_ref"],
                              "cor_badge": r["cor_badge"]}
                             for r in rows]}
    finally:
        conn.close()


@app.post("/admin/mercado/{slug}/ativo")
def admin_toggle_mercado(slug: str, body: dict = Body(...), authorization: str | None = Header(None)):
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        ativo = 1 if (body or {}).get("ativo") else 0
        conn.execute("UPDATE mercados SET ativo = ? WHERE slug = ?", (ativo, slug))
        database.rebuild_resumo(conn)   # "em N mercados" e o menor preço de cada produto mudam junto
        with _MEMO_TRAVA:
            _MEMO.clear()               # as listas guardadas ainda tinham o mercado de antes
        return {"ok": True, "slug": slug, "ativo": bool(ativo)}
    finally:
        conn.close()


@app.get("/admin/qualidade")
def admin_qualidade(authorization: str | None = Header(None)):
    """O último fiscal de cada mercado (fiscal.py) e os preços que a trava segurou (analise/trava.py)."""
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        if not database.tem_duvidas(conn):
            return {"fiscal": [], "duvidas": []}
        fiscal = conn.execute(
            "SELECT DISTINCT ON (f.mercado_id) m.slug, f.quando, f.conferidos, f.certos, f.erros "
            "FROM privado.fiscal_precos f JOIN mercados m ON m.id = f.mercado_id "
            "WHERE m.ativo = 1 ORDER BY f.mercado_id, f.dia DESC").fetchall()
        duvidas = conn.execute(
            "SELECT m.slug, d.ean, d.nome, d.preco, d.motivo, d.referencia, d.url, d.mostrar "
            "FROM privado.precos_duvida d JOIN mercados m ON m.id = d.mercado_id "
            "WHERE m.ativo = 1 ORDER BY d.mostrar, d.desde DESC, d.ean").fetchall()
        return {"fiscal": [{**dict(r), "quando": _iso(r["quando"])} for r in fiscal], "duvidas": [dict(r) for r in duvidas]}
    finally:
        conn.close()


@app.post("/admin/duvida")
def admin_duvida(body: dict = Body(...), authorization: str | None = Header(None)):
    """O dono decide sobre um preço que a trava segurou: mostra no app (enquanto a loja cobrar isso) ou não."""
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        ean, mostrar = str(body.get("ean") or ""), bool(body.get("mostrar"))
        d = database.tem_duvidas(conn) and conn.execute(
            "UPDATE privado.precos_duvida d SET mostrar = ? FROM mercados m WHERE m.id = d.mercado_id AND m.slug = ? "
            "AND d.ean = ? RETURNING d.mercado_id, d.preco, d.nome, d.url, d.visto_em",
            (mostrar, str(body.get("mercado") or ""), ean)).fetchone()
        if not d:
            raise HTTPException(status_code=404, detail="Esse preço não está mais em dúvida.")
        if mostrar:
            medida = normalizar.extrair_medida(d["nome"])
            item = {"ean": ean, "preco": d["preco"], "url": d["url"],
                    "preco_por_unidade": normalizar.preco_por_unidade(d["preco"], medida)[0]}
            if not conn.execute("SELECT 1 FROM produtos WHERE ean = ?", (ean,)).fetchone():
                item["produto"] = (d["nome"], None, None, medida and medida.unidade, medida and medida.qtd_base, None)
            database.gravar_lote_ean(conn, d["mercado_id"], [item], d["visto_em"].astimezone(timezone.utc).isoformat())
        else:
            database.tirar_esgotados(conn, d["mercado_id"], eans=[ean])
        database.rebuild_resumo(conn)
        with _MEMO_TRAVA:
            _MEMO.clear()
        return {"ok": True}
    finally:
        conn.close()


@app.get("/admin/metricas")
def admin_metricas(authorization: str | None = Header(None)):
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        def n(sql):
            return conn.execute(sql).fetchone()["n"]
        _conferir_indicacoes(conn)
        return {
            "usuarios": n("SELECT COUNT(*) n FROM profiles"),
            "assinantes": n("SELECT COUNT(*) n FROM profiles WHERE plano = 'assinante'"),
            "em_trial": n("SELECT COUNT(*) n FROM profiles WHERE plano = 'trial'"),
            "usuarios_com_lista": n("SELECT COUNT(DISTINCT user_id) n FROM lista"),
            "itens_em_listas": n("SELECT COUNT(*) n FROM lista"),
            "favoritos": n("SELECT COUNT(*) n FROM favoritos"),
            "produtos": n("SELECT COUNT(*) n FROM produtos"),
            "precos_atuais": n("SELECT COUNT(*) n FROM precos_atual"),
            "frescos": n("SELECT COUNT(*) n FROM pereciveis"),
            "mercados_ativos": n("SELECT COUNT(*) n FROM mercados WHERE ativo = 1"),
        }
    finally:
        conn.close()


def _iso(v):
    """datetime/str/None -> ISO string (o front formata)."""
    if v is None:
        return None
    return v.isoformat() if hasattr(v, "isoformat") else str(v)


def _dt_utc(v):
    """timestamp do banco (datetime ou texto ISO) -> datetime com fuso, ou None."""
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v)
        except ValueError:
            return None
    if v is not None and v.tzinfo is None:
        v = v.replace(tzinfo=timezone.utc)
    return v


# ===== ABA ANÚNCIOS do /gestao (Fase A1) =====
_TIPOS_ANUNCIO = ("anuncio", "google_sem_utm", "meta_sem_utm")
_ORDEM_TIPO = {"anuncio": 0, "google_sem_utm": 1, "meta_sem_utm": 2, "paginas": 3, "indicacao": 4, "sem_origem": 5, "teste": 6}
_PASSOS = ("visitas", "contas", "testes", "checkouts", "pagas")
_ETAPA_PASSO = {"conta_criada": "contas", "teste_iniciado": "testes", "checkout_aberto": "checkouts",
                "assinatura_paga": "pagas"}


def _segunda(d) -> str:
    """Segunda-feira (começo da semana) de 'AAAA-MM-DD' (acessos.dia) ou de um date."""
    if isinstance(d, str):
        d = datetime.strptime(d[:10], "%Y-%m-%d").date()
    return (d - timedelta(days=d.weekday())).isoformat()


def _rotulo_origem(o) -> tuple:
    """(chave do grupo, título, tipo) de uma linha de acessos ou funil_eventos."""
    u = {k: str(o.get(k) or "").strip() for k in _UTM_CAMPOS}
    if "teste" in (u["utm_source"].lower(), u["utm_campaign"].lower(), u["utm_content"].lower()):
        return "teste", "Teste (fora dos totais)", "teste"
    if u["utm_source"] == "paginas-de-preco":
        return "p", "Páginas de preço (busca do Google)", "paginas"
    if any(u.values()):
        f, c, a = u["utm_source"], u["utm_campaign"], u["utm_content"]
        return f"a|{f.lower()}|{c.lower()}|{a.lower()}", (a or c or f or "Anúncio sem nome"), "anuncio"
    if o.get("gclid"):
        return "g", "Google Ads (link sem utm)", "google_sem_utm"
    if o.get("fbclid"):
        return "f", "Instagram/Facebook (link sem utm, pode ser orgânico)", "meta_sem_utm"
    if o.get("indicado"):
        return "i", "Indicação de amigo", "indicacao"
    return "s", "Sem origem (direto, busca ou app instalado)", "sem_origem"


@app.get("/admin/anuncios")
def admin_anuncios(semanas: int = 8, authorization: str | None = Header(None)):
    """Aba Anúncios: por semana (segunda a domingo, horário de Brasília) e por anúncio — visitas -> contas ->
    testes -> pagamento aberto -> assinaturas pagas (cartão/Pix, mensal/anual) — e os cancelamentos do mês.
    Conta aparelhos/pessoas distintos. Fora dos totais: admins e links com 'teste' na utm."""
    semanas = max(1, min(int(semanas or 8), 26))
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        hoje = datetime.now(_FUSO_BR).date()
        inicio = hoje - timedelta(days=hoje.weekday() + 7 * (semanas - 1))   # segunda da 1ª semana
        lista = [(inicio + timedelta(weeks=i)).isoformat() for i in range(semanas)]
        mes_ini = hoje.replace(day=1)
        meia_noite = lambda d: datetime(d.year, d.month, d.day, tzinfo=_FUSO_BR)  # noqa: E731
        admins = {str(r["id"]) for r in conn.execute("SELECT id FROM profiles WHERE is_admin").fetchall()}
        grupos: dict = {}

        def grupo(o):
            ch, titulo, tipo = _rotulo_origem(o)
            if ch not in grupos:
                grupos[ch] = {"titulo": titulo, "tipo": tipo, "fonte": o.get("utm_source"),
                              "campanha": o.get("utm_campaign"), "anuncio": o.get("utm_content"),
                              **{p: set() for p in _PASSOS}, "receita": 0.0, "cancelou": 0,
                              "formas": {"cartao": 0, "pix": 0, "outro": 0}, "planos": {"mensal": 0, "anual": 0},
                              "sem": {s: {p: set() for p in _PASSOS} for s in lista}}
            return grupos[ch]

        # visitas: aparelhos que chegaram por link de anúncio (clique = 1; robô já sai no /acesso)
        for r in conn.execute(
                "SELECT dia, visitante, user_id, utm_source, utm_medium, utm_campaign, utm_content, utm_term, "
                "gclid, fbclid FROM acessos WHERE dia >= ? AND clique = 1", (inicio.isoformat(),)).fetchall():
            if r["user_id"] in admins:
                continue
            g, s = grupo(r), _segunda(r["dia"])
            g["visitas"].add(r["visitante"])
            if s in g["sem"]:
                g["sem"][s]["visitas"].add(r["visitante"])

        canc = {"mes": mes_ini.strftime("%Y-%m"), "n": 0, "pelo_app": 0, "no_mp": 0,
                "planos": {"mensal": 0, "anual": 0}}
        for r in conn.execute(
                "SELECT f.etapa, (f.quando AT TIME ZONE 'America/Sao_Paulo')::date AS dia, f.user_id::text AS uid, "
                "f.plano, f.forma, f.valor, f.via, f.utm_source, f.utm_medium, f.utm_campaign, f.utm_content, "
                "f.utm_term, f.gclid, f.fbclid, (p.indicado_por IS NOT NULL) AS indicado "
                "FROM funil_eventos f LEFT JOIN profiles p ON p.id = f.user_id WHERE f.quando >= ?",
                (meia_noite(min(inicio, mes_ini)),)).fetchall():
            if r["uid"] in admins:
                continue
            g = grupo(r)
            if r["etapa"] == "cancelou":
                if r["dia"] >= mes_ini and g["tipo"] != "teste":
                    canc["n"] += 1
                    canc["pelo_app" if r["via"] == "app" else "no_mp"] += 1
                    if r["plano"] in canc["planos"]:
                        canc["planos"][r["plano"]] += 1
                    g["cancelou"] += 1
                continue
            if r["dia"] < inicio:
                continue
            p, s = _ETAPA_PASSO[r["etapa"]], _segunda(r["dia"])
            g[p].add(r["uid"])
            if s in g["sem"]:
                g["sem"][s][p].add(r["uid"])
            if r["etapa"] == "assinatura_paga":
                g["receita"] += float(r["valor"] or 0)
                g["formas"][r["forma"] if r["forma"] in g["formas"] else "outro"] += 1
                if r["plano"] in g["planos"]:
                    g["planos"][r["plano"]] += 1

        def resumo(gs):
            tot = {p: set() for p in _PASSOS}
            sem = {s: {p: set() for p in _PASSOS} for s in lista}
            out = {"receita": 0.0, "cancelou": 0, "formas": {"cartao": 0, "pix": 0, "outro": 0},
                   "planos": {"mensal": 0, "anual": 0}}
            for g in gs:
                for p in _PASSOS:
                    tot[p] |= g[p]
                    for s in lista:
                        sem[s][p] |= g["sem"][s][p]
                out["receita"] += g["receita"]
                out["cancelou"] += g["cancelou"]
                for k in out["formas"]:
                    out["formas"][k] += g["formas"][k]
                for k in out["planos"]:
                    out["planos"][k] += g["planos"][k]
            out["receita"] = round(out["receita"], 2)
            return {**{p: len(v) for p, v in tot.items()}, **out,
                    "por_semana": [{"semana": s, **{p: len(sem[s][p]) for p in _PASSOS}} for s in reversed(lista)]}

        gs = sorted(grupos.values(), key=lambda g: (_ORDEM_TIPO[g["tipo"]], -len(g["pagas"]),
                                                     -len(g["contas"]), -len(g["visitas"])))
        pix_venceram = conn.execute(
            "SELECT COUNT(*) AS n FROM profiles WHERE plano = 'assinante' AND mp_status = 'approved' "
            "AND NOT is_admin AND plano_expira_em >= ? AND plano_expira_em < now()",
            (meia_noite(mes_ini),)).fetchone()["n"]
        desde = conn.execute("SELECT MIN(dia) AS d FROM acessos WHERE clique IS NOT NULL").fetchone()["d"]
        return {"semanas": lista, "desde": desde,
                "anuncios": resumo([g for g in gs if g["tipo"] in _TIPOS_ANUNCIO]),
                "fora": resumo([g for g in gs if g["tipo"] in ("paginas", "indicacao", "sem_origem")]),
                "tudo": resumo([g for g in gs if g["tipo"] != "teste"]),
                "grupos": [{"titulo": g["titulo"], "tipo": g["tipo"], "fonte": g["fonte"], "campanha": g["campanha"],
                            "anuncio": g["anuncio"], **resumo([g])} for g in gs],
                "cancelamentos": {**canc, "pix_venceram": pix_venceram}}
    finally:
        conn.close()


@app.get("/admin/dinheiro")
def admin_dinheiro(authorization: str | None = Header(None)):
    """Assinaturas e pagamentos: quanto entrou por mês (pagamentos aprovados do Mercado Pago),
    quem paga, quem é cortesia, quem vence nos próximos 7 dias e quem cancelou."""
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        agora = datetime.now(timezone.utc)
        pags = conn.execute(
            """SELECT e.uid, e.valor, e.plano_alvo, e.processado_em, u.email
               FROM mp_eventos e LEFT JOIN auth.users u ON u.id = e.uid
               WHERE e.status = 'approved'
                 AND NOT (e.topico = 'subscription_authorized_payment' AND EXISTS (
                      SELECT 1 FROM mp_eventos p WHERE p.status = 'approved' AND p.topico = 'payment'
                        AND p.payment_id = e.raw->'payment'->>'id'))
               ORDER BY e.processado_em DESC"""
        ).fetchall()
        por_mes: dict = {}
        plano_de: dict = {}   # plano (mensal/anual) de cada pagante = o do último pagamento
        ultimo_de: dict = {}  # quando foi o último pagamento aprovado de cada um
        for r in pags:
            quando = _dt_utc(r["processado_em"])
            mes = quando.astimezone(_FUSO_BR).strftime("%Y-%m") if quando else "?"
            m = por_mes.setdefault(mes, {"mes": mes, "valor": 0.0, "n": 0})
            m["valor"] += float(r["valor"] or 0)
            m["n"] += 1
            plano_de.setdefault(r["uid"], r["plano_alvo"])
            ultimo_de.setdefault(r["uid"], quando)
        meses = sorted(por_mes.values(), key=lambda x: x["mes"])[-12:]
        for m in meses:
            m["valor"] = round(m["valor"], 2)
        ultimos = [{"email": r["email"], "valor": float(r["valor"] or 0), "plano": r["plano_alvo"],
                    "quando": _iso(r["processado_em"])} for r in pags[:15]]
        def _cobre_hoje(uid) -> bool:
            """O último pagamento aprovado ainda cobre hoje (pagou o período de agora)."""
            ult = ultimo_de.get(uid)
            pl = PLANOS.get(plano_de.get(uid) or "mensal") or PLANOS["mensal"]
            return bool(ult) and ult + timedelta(days=pl["dias"]) > agora

        perfis = conn.execute(
            """SELECT p.id, u.email, p.plano, p.plano_expira_em, p.mp_status
               FROM profiles p LEFT JOIN auth.users u ON u.id = p.id
               WHERE p.plano = 'assinante' OR p.mp_status = 'cancelled'"""
        ).fetchall()
        pagantes, cortesia, vencendo, cancelados = [], [], [], []
        mrr = 0.0
        for r in perfis:
            exp = _dt_utc(r["plano_expira_em"])
            folga = FOLGA_CARTAO if r["mp_status"] == "authorized" else timedelta(0)
            ativo = r["plano"] == "assinante" and (exp is None or exp + folga > agora)
            item = {"id": r["id"], "email": r["email"], "expira_em": _iso(exp),
                    "plano": plano_de.get(r["id"]), "mp_status": r["mp_status"],
                    "recorrente": r["mp_status"] == "authorized"}
            if r["mp_status"] == "cancelled":
                cancelados.append(item)
            if not ativo:
                continue
            if r["mp_status"] in ("approved", "authorized"):
                pagantes.append(item)
                pl = PLANOS.get(plano_de.get(r["id"]) or "mensal") or PLANOS["mensal"]
                mrr += pl["valor"] / pl["meses"]
            elif _cobre_hoje(r["id"]):
                item["nao_renova"] = True   # pagou o período de agora e não renova: pagante até vencer, fora da receita/mês
                pagantes.append(item)
            else:
                cortesia.append(item)
            if exp is not None and exp - agora <= timedelta(days=7):
                vencendo.append(item)
        vencendo.sort(key=lambda x: x["expira_em"] or "")
        mes_atual = agora.astimezone(_FUSO_BR).strftime("%Y-%m")
        return {"meses": meses, "mes_atual": por_mes.get(mes_atual, {"mes": mes_atual, "valor": 0, "n": 0}),
                "total_recebido": round(sum(float(r["valor"] or 0) for r in pags), 2),
                "mrr": round(mrr, 2), "pagantes": pagantes, "cortesia": cortesia,
                "vencendo": vencendo, "cancelados": cancelados, "ultimos": ultimos}
    finally:
        conn.close()


@app.get("/admin/buscas")
def admin_buscas(dias: int = 7, authorization: str | None = Header(None)):
    """O que as pessoas buscam: mais buscadas, as que NÃO acharam nada, e os produtos que
    mais entram nas listas (e os mercados mais favoritados)."""
    dias = max(1, min(int(dias or 7), 90))
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        hoje = datetime.now(_FUSO_BR).date()
        desde = (hoje - timedelta(days=dias - 1)).isoformat()
        rows = conn.execute(
            """SELECT termo, SUM(n) AS n, MAX(ultimo) AS ultimo,
                      (ARRAY_AGG(resultados ORDER BY ultimo DESC))[1] AS resultados
               FROM buscas WHERE dia >= ? GROUP BY termo ORDER BY SUM(n) DESC""", (desde,)
        ).fetchall()
        termos = [{"termo": r["termo"], "n": r["n"], "resultados": r["resultados"],
                   "ultimo": r["ultimo"]} for r in rows]
        sem = [t for t in termos if not t["resultados"]]
        total = sum(t["n"] for t in termos)
        n_sem = sum(t["n"] for t in sem)
        sem_hoje = conn.execute(
            "SELECT COUNT(*) AS n FROM buscas WHERE dia = ? AND resultados = 0",
            (hoje.isoformat(),)).fetchone()["n"]
        listas = [dict(r) for r in conn.execute(
            """SELECT COALESCE(pr.nome_canonico, l.nome) AS nome, MAX(pr.imagem_url) AS imagem_url,
                      COUNT(DISTINCT l.user_id) AS pessoas, COUNT(*) AS vezes
               FROM lista l LEFT JOIN produtos pr ON pr.ean = l.ean
               GROUP BY COALESCE(pr.nome_canonico, l.nome)
               ORDER BY COUNT(DISTINCT l.user_id) DESC, COUNT(*) DESC LIMIT 15""")]
        favs = [dict(r) for r in conn.execute(
            """SELECT f.mercado_slug AS slug, COALESCE(m.nome, f.mercado_slug) AS nome,
                      m.cor_badge, COUNT(*) AS pessoas
               FROM favoritos f LEFT JOIN mercados m ON m.slug = f.mercado_slug
               GROUP BY f.mercado_slug, m.nome, m.cor_badge ORDER BY COUNT(*) DESC""")]
        desde_reg = conn.execute("SELECT MIN(dia) AS d FROM buscas").fetchone()["d"]
        return {"dias": dias, "total": total, "termos_distintos": len(termos),
                "pct_sem_resultado": round(100 * n_sem / total) if total else 0,
                "sem_resultado_hoje": sem_hoje, "mais_buscadas": termos[:30],
                "sem_resultado": sem[:30], "listas": listas, "favoritos": favs, "desde": desde_reg}
    finally:
        conn.close()


@app.get("/admin/indicacoes")
def admin_indicacoes(authorization: str | None = Header(None)):
    """Indique e ganhe: quem indicou quem, quantos assinaram e quantos meses grátis saíram."""
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        rows = conn.execute(
            """SELECT ui.email, i.criado_em, i.plano, i.ref_creditado,
                      pa.id AS pad_id, up.email AS pad_email, pa.ref_meses_dados
               FROM profiles i
               LEFT JOIN profiles pa ON pa.ref_code = i.indicado_por
               LEFT JOIN auth.users ui ON ui.id = i.id
               LEFT JOIN auth.users up ON up.id = pa.id
               WHERE i.indicado_por IS NOT NULL ORDER BY i.criado_em DESC"""
        ).fetchall()
        padrinhos: dict = {}
        indicados = []
        for r in rows:
            indicados.append({"email": r["email"], "quando": _iso(r["criado_em"]), "plano": r["plano"],
                              "assinou": bool(r["ref_creditado"]), "padrinho": r["pad_email"]})
            if r["pad_id"]:
                p = padrinhos.setdefault(r["pad_id"], {"email": r["pad_email"], "indicados": 0,
                                                       "assinaram": 0, "meses_ganhos": r["ref_meses_dados"] or 0})
                p["indicados"] += 1
                p["assinaram"] += 1 if r["ref_creditado"] else 0
        return {"indicados": indicados,
                "padrinhos": sorted(padrinhos.values(), key=lambda p: (-p["assinaram"], -p["indicados"])),
                "total": len(indicados), "assinaram": sum(1 for i in indicados if i["assinou"]),
                "por_mes": REF_INDICADOS_POR_MES}
    finally:
        conn.close()


@app.post("/admin/usuario/{uid}/dias")
def admin_dar_dias(uid: str, body: dict = Body(...), authorization: str | None = Header(None)):
    """Cortesia: dá N dias de PouPou+ a um cliente (ex.: reclamação). Soma a partir da validade
    atual, nunca tira dias já pagos. Não mexe na assinatura do Mercado Pago."""
    try:
        dias = int((body or {}).get("dias") or 0)
    except (TypeError, ValueError):
        dias = 0
    if not 1 <= dias <= 365:
        raise HTTPException(status_code=400, detail="dias deve ser de 1 a 365")
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        if not conn.execute("SELECT 1 FROM profiles WHERE id = ?", (uid,)).fetchone():
            raise HTTPException(status_code=404, detail="Usuário não encontrado")
        _dar_dias(conn, uid, dias)
        conn.commit()
        r = conn.execute("SELECT plano, plano_expira_em FROM profiles WHERE id = ?", (uid,)).fetchone()
        return {"ok": True, "plano": r["plano"], "plano_expira_em": _iso(r["plano_expira_em"])}
    finally:
        conn.close()


@app.get("/admin/coleta/historico")
def admin_coleta_historico(dias: int = 14, authorization: str | None = Header(None)):
    """Saúde de cada mercado dia a dia (o vigia checar_saude.py grava 1x/dia)."""
    dias = max(3, min(int(dias or 14), 60))
    conn = _conn()
    try:
        if not _admin_uid(conn, authorization):
            raise HTTPException(status_code=403, detail="Acesso restrito")
        hoje = datetime.now(_FUSO_BR).date()
        lista_dias = [(hoje - timedelta(days=i)).isoformat() for i in range(dias - 1, -1, -1)]
        rows = conn.execute(
            "SELECT dia, slug, pct, horas FROM saude_hist WHERE dia >= ? ORDER BY dia", (lista_dias[0],)
        ).fetchall()
        por: dict = {}
        for r in rows:
            por.setdefault(r["slug"], {})[r["dia"]] = {"pct": r["pct"], "horas": r["horas"]}
        copia = conn.execute("SELECT valor FROM app_config WHERE chave = 'copia_pc'").fetchone()   # arquivar_historico.py
        queda = None
        if not _sqlite(conn) and conn.execute("SELECT to_regclass('privado.site_vigia') AS t").fetchone()["t"]:
            q = conn.execute("SELECT fora_desde, voltou_em FROM privado.site_vigia").fetchone()   # vigia_site.sql
            queda = {"desde": _iso(q["fora_desde"]), "voltou": _iso(q["voltou_em"])} if q and q["fora_desde"] else None
        return {"dias": lista_dias, "mercados": por, "copia_pc": copia["valor"] if copia else None, "queda": queda}
    finally:
        conn.close()


@app.get("/gestao")
def gestao():
    """Página SEPARADA de administração (login próprio, sem link no app do cliente).
    A trava real continua nos endpoints /admin/* (checam is_admin); esta página é só a casca."""
    return FileResponse(RAIZ / "front" / "admin.html", headers={"Cache-Control": "no-cache"})


# ===================== PUSH (notificações no celular, mesmo com o app fechado) =====================
def _vapid_cfg(conn):
    rows = {r["chave"]: r["valor"] for r in conn.execute(
        "SELECT chave, valor FROM app_config WHERE chave IN "
        "('vapid_public','vapid_private','vapid_subject')")}
    return (rows.get("vapid_public"), rows.get("vapid_private"),
            rows.get("vapid_subject") or "mailto:poupouaplicativo@gmail.com")


# Só os serviços de notificação dos navegadores: sem esta lista, uma conta mal-intencionada cadastrava um endereço dela
# e deixava o servidor preso esperando uma resposta que nunca chega.
_PUSH_HOSTS = ("fcm.googleapis.com", "jmt17.google.com", "updates.push.services.mozilla.com", "web.push.apple.com")
_PUSH_MAX = 10       # aparelhos por conta (fica com os mais novos)
_PUSH_ESPERA = 5     # segundos por aparelho


def _push_endereco_ok(endpoint: str) -> bool:
    try:
        u = urlsplit(endpoint)
        return (len(endpoint) < 1000 and u.scheme == "https" and u.port in (None, 443) and not u.username
                and (u.hostname in _PUSH_HOSTS or (u.hostname or "").endswith(".notify.windows.com")))
    except ValueError:
        return False


def _enviar_push(conn, uid, titulo, corpo, url="/", solta=False, tag="poupou") -> int:
    """Manda a notificação para todos os aparelhos da pessoa e apaga os que não existem mais (404/410). Devolve quantos
    receberam. `solta`: fecha a conexão do banco antes de esperar os serviços de notificação (quem chamou não a usa mais).
    `tag`: uma notificação nova troca a anterior da mesma tag, em vez de empilhar."""
    from pywebpush import WebPushException, webpush
    try:
        _pub, priv, subject = _vapid_cfg(conn)
        subs = [s for s in conn.execute("SELECT endpoint, p256dh, auth FROM push_subs WHERE user_id = ? ORDER BY criado_em "
                                        "DESC LIMIT ?", (uid, _PUSH_MAX)).fetchall() if _push_endereco_ok(s["endpoint"])]
    finally:
        if solta:
            conn.close()
    if not (priv and subs):
        return 0
    dados = json.dumps({"title": titulo, "body": corpo, "url": url, "tag": tag, "icon": PUBLIC_BASE_URL + "/icons/icon-v2-192.png",
                        "badge": PUBLIC_BASE_URL + "/icons/badge.png"})

    def manda(s):
        try:
            webpush(subscription_info={"endpoint": s["endpoint"], "keys": {"p256dh": s["p256dh"], "auth": s["auth"]}},
                    data=dados, vapid_private_key=priv, vapid_claims={"sub": subject}, timeout=_PUSH_ESPERA, ttl=43200)
            return "ok"
        except WebPushException as e:
            return "morto" if getattr(getattr(e, "response", None), "status_code", None) in (404, 410) else ""
        except Exception:  # noqa: BLE001
            return ""
    with ThreadPoolExecutor(max_workers=min(5, len(subs))) as ex:
        res = list(ex.map(manda, subs))
    mortos = [s["endpoint"] for s, r in zip(subs, res) if r == "morto"]
    if mortos:
        c = _conn() if solta else conn
        try:
            c.execute(f"DELETE FROM push_subs WHERE endpoint IN ({','.join('?' * len(mortos))})", tuple(mortos))
        finally:
            if solta:
                c.close()
    return res.count("ok")


@app.get("/push/config")
def push_config():
    conn = _conn()
    try:
        pub, _priv, _sub = _vapid_cfg(conn)
        return {"publicKey": pub or ""}
    finally:
        conn.close()


@app.post("/push/subscribe")
def push_subscribe(sub: dict = Body(...), authorization: str | None = Header(None)):
    conn = _conn()
    try:
        uid = _uid_do_header(authorization)
        if not uid:
            raise HTTPException(status_code=401, detail="entre pra ativar notificações")
        endpoint = (sub.get("endpoint") or "").strip()
        keys = sub.get("keys") or {}
        p256dh, auth = keys.get("p256dh"), keys.get("auth")
        if not (_push_endereco_ok(endpoint) and isinstance(p256dh, str) and isinstance(auth, str)
                and 0 < len(p256dh) < 200 and 0 < len(auth) < 100):
            raise HTTPException(status_code=400, detail="assinatura inválida")
        conn.execute(
            "INSERT INTO push_subs (user_id, endpoint, p256dh, auth, criado_em) VALUES (?,?,?,?,?) "
            "ON CONFLICT (endpoint) DO UPDATE SET user_id=excluded.user_id, "
            "p256dh=excluded.p256dh, auth=excluded.auth",
            (uid, endpoint, p256dh, auth, datetime.now(timezone.utc).isoformat()))
        conn.execute("DELETE FROM push_subs WHERE user_id = ? AND endpoint NOT IN (SELECT endpoint FROM push_subs "
                     "WHERE user_id = ? ORDER BY criado_em DESC LIMIT ?)", (uid, uid, _PUSH_MAX))
        return {"ok": True}
    finally:
        conn.close()


@app.post("/push/unsubscribe")
def push_unsubscribe(sub: dict = Body(None), authorization: str | None = Header(None)):
    conn = _conn()
    try:
        uid = _uid_do_header(authorization)
        endpoint = ((sub or {}).get("endpoint") or "").strip()
        if uid and endpoint:
            conn.execute("DELETE FROM push_subs WHERE user_id=? AND endpoint=?", (uid, endpoint))
        return {"ok": True}
    finally:
        conn.close()


_PUSH_TESTES: dict = {}   # uid -> quando pediu o último teste


@app.post("/push/test")
def push_test(authorization: str | None = Header(None)):
    uid = _uid_do_header(authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="entre primeiro")
    agora = time.time()
    if agora - _PUSH_TESTES.get(uid, 0) < 10:
        raise HTTPException(status_code=429, detail="espere alguns segundos")
    if len(_PUSH_TESTES) > 1000:
        _PUSH_TESTES.clear()
    _PUSH_TESTES[uid] = agora
    n = _enviar_push(_conn(), uid, "PouPou 🛒", "Notificações ativadas! É assim que a gente vai te avisar de queda de preço.",
                     "/", solta=True)
    return {"ok": True, "enviados": n}


@app.get("/indicacao/status")
def indicacao_status(authorization: str | None = Header(None)):
    """Painel de indicação do usuário: o código/link pra compartilhar e o progresso
    (quantos indicou, quantos assinaram, quantos meses já ganhou e quanto falta pro próximo)."""
    uid = _uid_do_header(authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="Não autenticado")
    conn = _conn()
    try:
        code = _gerar_ref_code(conn, uid)
        indicados = convertidos = 0
        if code:
            indicados = conn.execute(
                "SELECT COUNT(*) AS n FROM profiles WHERE indicado_por = ?", (code,)).fetchone()["n"]
            convertidos = conn.execute(
                "SELECT COUNT(*) AS n FROM profiles WHERE indicado_por = ? AND ref_creditado = true",
                (code,)).fetchone()["n"]
        meses_ganhos = convertidos // REF_INDICADOS_POR_MES
        faltam = REF_INDICADOS_POR_MES - (convertidos % REF_INDICADOS_POR_MES)
        return {
            "code": code,
            "link": f"{PUBLIC_BASE_URL}/?ref={code}" if code else None,
            "indicados": indicados,
            "convertidos": convertidos,
            "meses_ganhos": meses_ganhos,
            "faltam_pro_proximo": faltam,
            "por_mes": REF_INDICADOS_POR_MES,
            "trial_indicado_dias": TRIAL_DIAS_INDICADO,   # o amigo ganha esse trial ao cadastrar
            "trial_padrao_dias": TRIAL_DIAS_PADRAO,
        }
    finally:
        conn.close()


@app.post("/indicacao/entrar")
def indicacao_entrar(body: dict = Body(...), authorization: str | None = Header(None)):
    """Vincula quem se cadastrou a um padrinho (uma vez só). O front chama isso logo após o
    cadastro, com o código capturado do link ?ref=CODE. Valida existência e veta auto-indicação;
    o crédito de verdade só acontece quando o indicado ASSINA (ver _processar_indicacao)."""
    uid = _uid_do_header(authorization)
    if not uid:
        raise HTTPException(status_code=401, detail="Não autenticado")
    code = (body.get("code") or "").strip().upper()
    if not code:
        raise HTTPException(status_code=400, detail="Código vazio")
    conn = _conn()
    try:
        r = conn.execute(
            "SELECT indicado_por, ref_code, plano FROM profiles WHERE id = ?", (uid,)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="Perfil não encontrado")
        if r["indicado_por"]:
            return {"ok": True, "ja": True}          # já tem padrinho: não troca
        # quem JÁ É assinante não pode entrar como "indicado" (fecharia a brecha de um pagante
        # se atribuir a um amigo e os dois ganharem crédito na próxima renovação).
        if r["plano"] == "assinante":
            return {"ok": False, "motivo": "ja_assinante"}
        if r["ref_code"] and r["ref_code"] == code:
            raise HTTPException(status_code=400, detail="Você não pode usar o próprio código")
        pad = conn.execute("SELECT id FROM profiles WHERE ref_code = ?", (code,)).fetchone()
        if not pad or pad["id"] == uid:
            raise HTTPException(status_code=400, detail="Código de indicação inválido")
        parceiro, recusa = parceiros.checar_vinculo(conn, uid, code)   # o código é de um parceiro?
        with _transacao(conn):   # padrinho e parceiro gravam JUNTOS: se cair no meio, o app tenta de novo
            # grava só se ainda estiver vazio (idempotente sob corrida)
            cur = conn.execute(
                "UPDATE profiles SET indicado_por = ? WHERE id = ? AND indicado_por IS NULL",
                (code, uid))
            novo = getattr(cur, "rowcount", 0) == 1
            if novo and parceiro and not recusa:
                parceiros.vincular(conn, uid, parceiro)
        if novo and recusa:
            parceiros._log(conn, "vinculo_recusado", parceiro, cliente=str(uid), motivo=recusa)
        return {"ok": True}
    finally:
        conn.close()


@app.get("/manifest.webmanifest")
def pwa_manifest():
    return FileResponse(RAIZ / "front" / "manifest.webmanifest",
                        media_type="application/manifest+json",
                        headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
def pwa_sw():
    # servido da raiz => escopo "/" (controla o app todo); no-cache pra atualizações pegarem
    return FileResponse(RAIZ / "front" / "sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/favicon.ico")
def favicon():
    return FileResponse(RAIZ / "front" / "icons" / "favicon.ico", headers={"Cache-Control": "public, max-age=604800"})


@app.get("/icons/{fname}")
def pwa_icon(fname: str):
    base = (RAIZ / "front" / "icons").resolve()
    p = (base / fname).resolve()
    if p.parent != base or not p.is_file():
        raise HTTPException(status_code=404, detail="ícone não encontrado")
    return FileResponse(p, headers={"Cache-Control": "public, max-age=604800"})


@app.get("/screenshots/{fname}")
def pwa_screenshot(fname: str):
    """Capturas de tela citadas no manifest (lojas/instalação mostram como prévia do app)."""
    base = (RAIZ / "front" / "screenshots").resolve()
    p = (base / fname).resolve()
    if p.parent != base or not p.is_file():
        raise HTTPException(status_code=404, detail="imagem não encontrada")
    return FileResponse(p, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/.well-known/assetlinks.json")
def assetlinks():
    """Digital Asset Links: prova pro Android que o app da Play Store (TWA br.app.poupou) é
    deste site — sem isso o app abre com barra de endereço. Lista as digitais SHA-256 da chave
    de upload e da chave de assinatura do Play (Play Console > Integridade do app)."""
    return FileResponse(RAIZ / "front" / "assetlinks.json",
                        media_type="application/json",
                        headers={"Cache-Control": "public, max-age=3600"})


@app.get("/vendor/{fname}")
def vendor(fname: str):
    """Libs de terceiros hospedadas no próprio app (ex.: supabase-js) — mesma origem, o SW
    cacheia, o PWA abre rápido e o login não quebra quando um CDN externo falha."""
    base = (RAIZ / "front" / "vendor").resolve()
    p = (base / fname).resolve()
    if p.parent != base or not p.is_file():
        raise HTTPException(status_code=404, detail="arquivo não encontrado")
    return FileResponse(p, headers={"Cache-Control": "public, max-age=604800"})


def _front_versao() -> tuple[str, str]:
    """(html, versão): a versão é um hash do próprio index.html — muda exatamente quando o
    app muda. Vai carimbada na página (<meta name="app-versao">) e em /versao; o app compara
    as duas pra avisar quem está com a versão antiga aberta no celular."""
    html = FRONT.read_text(encoding="utf-8")
    return html, hashlib.sha1(html.encode("utf-8")).hexdigest()[:10]


@app.get("/")
def home(request: Request):
    # no-cache no HTML: garante que atualizações (manifest/ícones/SW) sempre cheguem ao navegador
    html, versao = _front_versao()
    html = html.replace("</head>", f'<meta name="app-versao" content="{versao}"></head>', 1)
    return HTMLResponse(paginas.com_codigo(html, request, "ref"), headers={"Cache-Control": "no-cache"})


@app.get("/ajuda")
def ajuda():
    """Página pública "o app não abre?" — abre pelo link mesmo quando o ícone instalado falha
    (ex.: Android pedindo o Chrome). Estática e leve, não depende do app carregar."""
    return FileResponse(RAIZ / "front" / "ajuda.html", headers={"Cache-Control": "no-cache"})


def _pagina_legal(nome: str):
    """Página legal. Enquanto o texto ainda tem o quadro de RASCUNHO, vai sem cache e fora do Google
    (noindex), pra a versão revisada aparecer na hora; sem o quadro, cache de 1 h."""
    p = RAIZ / "front" / nome
    if not p.is_file():
        raise HTTPException(status_code=404, detail="página não encontrada")
    try:
        rascunho = "NÃO PUBLIQUE" in p.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        rascunho = True
    h = ({"Cache-Control": "no-cache", "X-Robots-Tag": "noindex"} if rascunho
         else {"Cache-Control": "public, max-age=3600"})
    return FileResponse(p, media_type="text/html; charset=utf-8", headers=h)


@app.get("/privacidade")
def privacidade():
    """Política de Privacidade (pública, estática). O aviso de cookies aponta pra /privacidade#cookies."""
    return _pagina_legal("privacidade.html")


@app.get("/termos")
def termos():
    """Termos de Uso (públicos, estáticos)."""
    return _pagina_legal("termos.html")


@app.get("/versao")
def versao_app():
    """Versão atual do app (o celular compara com a da página aberta e oferece atualizar)."""
    return Response(content=json.dumps({"versao": _front_versao()[1]}), media_type="application/json",
                    headers={"Cache-Control": "no-store"})


# ===================== PROGRAMA DE PARCEIROS (api/parceiros.py) =====================
parceiros.configurar(conn=lambda: _conn(), uid=_uid_do_header, email=_email_do_header, admin=_admin_uid,
                     ref_code=_gerar_ref_code, push=_enviar_push, site=PUBLIC_BASE_URL, raiz=RAIZ,
                     pagamento=lambda pid: _mp_get_cod(f"/v1/payments/{pid}")[1],
                     trial_indicado=TRIAL_DIAS_INDICADO,
                     preco_mensal=PLANOS["mensal"]["valor"], preco_anual=PLANOS["anual"]["valor"])
app.include_router(parceiros.router)
app.include_router(recrutadores.router)   # campanha dos motoqueiros (/parceiros?r=CODIGO)

# ===================== PÁGINAS DE PREÇO PARA O GOOGLE (api/paginas.py) =====================
paginas.configurar(conn=lambda: _conn(), memo=_memo, frescos=_frescos, agrupar=_agrupar_pereciveis, produto=produto,
                   historico=historico, site=PUBLIC_BASE_URL, raiz=RAIZ)
app.include_router(paginas.router)
