"""Programa de Parceiros: quem divulga o PouPou (motoboys, sobretudo) ganha em dinheiro por cliente
indicado que PAGA. Separado do "Indique e ganhe" (que dá meses grátis a assinantes comuns).

Regras (valores editáveis na gestão, gravados em app_config 'parceiros_cfg'):
  - R$ 7 no 1º pagamento do cliente, R$ 4 no 2º e R$ 4 no 3º. Plano anual: as 3 de uma vez.
  - A comissão é liberada 7 dias depois do pagamento, se não houver estorno.
  - Pix a cada 15 dias (dias 5 e 20), a partir de R$ 10; saldo menor passa para a próxima data.
  - Estorno depois do Pix: o valor é descontado do próximo Pix do mesmo parceiro.
Anti-fraude: autoindicação (mesmo CPF ou cartão), cliente que já foi assinante, mesmo cartão ou
mesmo CPF pagador em várias contas (retém para análise), troca de chave Pix (segura 15 dias),
alertas na gestão. Toda comissão fica ligada ao id do pagamento do Mercado Pago.

Só funciona no Postgres (Supabase). Tudo aqui é best-effort quando chamado do webhook: uma falha
no programa NUNCA pode atrapalhar a liberação do plano do cliente.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from api.paginas import com_codigo

log = logging.getLogger("api.parceiros")
router = APIRouter()
FUSO_BR = ZoneInfo("America/Sao_Paulo")

TERMOS_VERSAO = "2026-12-v1"
DIAS_PIX = (5, 20)                 # datas do Pix quinzenal
DIAS_SEGURA_TROCA_PIX = 15         # troca de chave Pix segura o próximo Pix por 15 dias
ALERTA_PICO_24H = 10               # mais que isso de indicados em 24h vira alerta
CFG_PADRAO = {"ativo": True, "valores": [7.0, 4.0, 4.0], "dias_espera": 7, "minimo": 10.0}
STATUS_PARCEIRO = ("ativo", "em_analise", "bloqueado")

# ligados pelo main.py (evita import circular): conexão, quem está logado, admin, e-mail, site
_DEP: dict = {}


def configurar(**deps) -> None:
    _DEP.update(deps)


def _conn():
    return _DEP["conn"]()


def _pg(conn) -> bool:
    return hasattr(conn, "_c")   # _PgConn (Supabase); o SQLite de dev não tem o programa


def _agora() -> datetime:
    return datetime.now(timezone.utc)


def _dt(v):
    if v is None:
        return None
    if isinstance(v, str):
        v = datetime.fromisoformat(v)
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def _iso(v):
    v = _dt(v)
    return v.isoformat() if v else None


def _num(v) -> float:
    return round(float(v or 0), 2)


def _tabelas_ok(conn) -> bool:
    try:
        return conn.execute("SELECT to_regclass('public.parceiro_log') AS t").fetchone()["t"] is not None
    except Exception:  # noqa: BLE001
        return False


# ----------------------------------------------------------------------------- configuração
def cfg(conn) -> dict:
    c = dict(CFG_PADRAO)
    try:
        r = conn.execute("SELECT valor FROM app_config WHERE chave = 'parceiros_cfg'").fetchone()
        if r and r["valor"]:
            c.update({k: v for k, v in json.loads(r["valor"]).items() if k in CFG_PADRAO})
    except Exception:  # noqa: BLE001
        pass
    vals = [max(0.0, float(x)) for x in (c.get("valores") or CFG_PADRAO["valores"])][:3]
    c["valores"] = (vals + [0.0, 0.0, 0.0])[:3]
    c["dias_espera"] = max(0, int(c.get("dias_espera") or 0))
    c["minimo"] = max(0.0, float(c.get("minimo") or 0))
    c["ativo"] = bool(c.get("ativo"))
    return c


def _log(conn, acao, parceiro_uid=None, quem=None, **detalhe) -> None:
    try:
        conn.execute("INSERT INTO parceiro_log (quem, acao, parceiro_uid, detalhe) VALUES (?, ?, ?, ?::jsonb)",
                     (quem, acao, parceiro_uid, json.dumps(detalhe, default=str)))
    except Exception as e:  # noqa: BLE001
        log.warning("parceiros log %s: %s", acao, e)


# Clientes de cada parceiro, contando quem depois apagou a própria conta: a ligação some junto com o perfil, então
# cliente_saiu() guarda no registro (sem nome nem e-mail) para os números do parceiro e da campanha não diminuírem.
INDICADOS = ("(SELECT cliente_uid, parceiro_uid, vinculado_em FROM parceiro_indicados UNION ALL "
             "SELECT (detalhe->>'cliente')::uuid, parceiro_uid, (detalhe->>'vinculado_em')::timestamptz "
             "FROM parceiro_log WHERE acao = 'cliente_apagou_conta')")


def e_parceiro(conn, uid) -> bool:
    return _pg(conn) and _tabelas_ok(conn) and \
        conn.execute("SELECT 1 FROM parceiros WHERE uid = ?", (uid,)).fetchone() is not None


def cliente_saiu(conn, uid) -> None:
    """Dentro da transação que apaga a conta (erro sobe de propósito: ou grava e apaga, ou nada)."""
    if not (_pg(conn) and _tabelas_ok(conn)):
        return
    conn.execute("INSERT INTO parceiro_log (quem, acao, parceiro_uid, detalhe) SELECT NULL, 'cliente_apagou_conta', "
                 "parceiro_uid, jsonb_build_object('cliente', cliente_uid, 'vinculado_em', vinculado_em) "
                 "FROM parceiro_indicados WHERE cliente_uid = ?", (uid,))
    from api import recrutadores
    if recrutadores.tabelas_ok(conn):   # entrou pelo link da campanha e não virou parceiro
        conn.execute("DELETE FROM recrutador_motoqueiros WHERE uid = ?", (uid,))


# ----------------------------------------------------------------------------- validações
def cpf_valido(cpf: str) -> bool:
    d = re.sub(r"\D", "", cpf or "")
    if len(d) != 11 or d == d[0] * 11:
        return False
    for n in (9, 10):
        s = sum(int(d[i]) * (n + 1 - i) for i in range(n))
        if (s * 10 % 11) % 10 != int(d[n]):
            return False
    return True


def _mascara_cpf(cpf: str) -> str:
    return f"***.{cpf[3:6]}.{cpf[6:9]}-**" if cpf and len(cpf) == 11 else "—"


def _mascara_pix(tipo: str, chave: str) -> str:
    if not chave:
        return "—"
    if tipo == "cpf":
        return _mascara_cpf(chave)
    if tipo == "email":
        u, _, d = chave.partition("@")
        return (u[:2] + "***@" + d) if d else "***"
    if tipo == "telefone":
        return chave[:5] + "*****" + chave[-2:]
    return chave[:4] + "…" + chave[-4:]


# ----------------------------------------------------------------------------- impressão do pagamento
def _marca_pagamento(raw: dict | None) -> tuple[str | None, str | None]:
    """Do pagamento do MP: marca do cartão (6 primeiros + 4 últimos + validade; nunca o número) e
    resumo (hash) do CPF do pagador. Só servem para comparar; não dá para voltar ao dado original."""
    pay = raw or {}
    card = pay.get("card") or {}
    marca = None
    if card.get("first_six_digits") and card.get("last_four_digits"):
        marca = (f"{card.get('first_six_digits')}…{card.get('last_four_digits')}"
                 f"/{card.get('expiration_month') or ''}/{card.get('expiration_year') or ''}")
    doc = (((pay or {}).get("payer") or {}).get("identification") or {}).get("number")
    doc = re.sub(r"\D", "", str(doc or ""))
    return marca, (_hash_doc(doc) if len(doc) in (11, 14) else None)


def _hash_doc(doc: str) -> str:
    return hashlib.sha256(("poupou-parceiros:" + doc).encode()).hexdigest()[:32]


# ----------------------------------------------------------------------------- ganchos do app
def parceiro_do_codigo(conn, codigo: str):
    if not _pg(conn) or not codigo or not _tabelas_ok(conn):
        return None
    return conn.execute("SELECT uid, status FROM parceiros WHERE codigo = ?", (codigo,)).fetchone()


def veio_de_parceiro(conn, cliente_uid) -> bool:
    """O cliente chegou pelo link de um parceiro? Então o parceiro ganha dinheiro por ele, e não
    o mês grátis do "Indique e ganhe" (não paga duas vezes pela mesma indicação)."""
    if not _pg(conn) or not cliente_uid or not _tabelas_ok(conn):
        return False
    try:
        return conn.execute("SELECT 1 FROM parceiro_indicados WHERE cliente_uid = ?",
                            (cliente_uid,)).fetchone() is not None
    except Exception:  # noqa: BLE001
        return False


def checar_vinculo(conn, cliente_uid, codigo) -> tuple:
    """Alguém se cadastrou pelo link ?ref=CODIGO: (parceiro_uid, motivo da recusa). (None, None) = o
    código não é de parceiro. Recusa: campanha desligada, parceiro bloqueado ou cliente que já pagou
    o PouPou antes. Só lê: chame ANTES da transação que grava (erro engolido ali a desfaria calada)."""
    p = parceiro_do_codigo(conn, codigo)
    if not p or str(p["uid"]) == str(cliente_uid):   # ninguém indica a si mesmo
        return None, None
    if not cfg(conn)["ativo"]:
        return p["uid"], "campanha desligada"
    if p["status"] == "bloqueado":
        return p["uid"], "parceiro bloqueado"
    ja_pagou = conn.execute("SELECT 1 FROM mp_eventos WHERE uid = ?::uuid AND status = 'approved' LIMIT 1",
                            (str(cliente_uid),)).fetchone()
    return p["uid"], ("cliente já foi assinante" if ja_pagou else None)


def vincular(conn, cliente_uid, parceiro_uid) -> None:
    """Grava o parceiro do cliente (uma vez só, para sempre). Erro do banco SOBE de propósito: quem
    chama está numa transação, desfaz tudo, e o app (que ainda tem o código guardado) tenta de novo."""
    conn.execute("INSERT INTO parceiro_indicados (cliente_uid, parceiro_uid) VALUES (?, ?) "
                 "ON CONFLICT (cliente_uid) DO NOTHING", (cliente_uid, parceiro_uid))


def registrar_pagamento(conn, cliente_uid, payment_id, valor, plano_id, raw, quando=None) -> None:
    """Pagamento aprovado de um cliente (chamado pelo webhook, DEPOIS de liberar o plano). Cria a
    comissão do parceiro dele, se houver. Idempotente pelo id do pagamento. Nunca levanta erro."""
    if not _pg(conn) or not cliente_uid or not payment_id:
        return
    try:
        if not _tabelas_ok(conn):
            return
        v = conn.execute(
            "SELECT i.parceiro_uid, i.vinculado_em, p.status, p.cpf FROM parceiro_indicados i "
            "JOIN parceiros p ON p.uid = i.parceiro_uid WHERE i.cliente_uid = ?", (cliente_uid,)).fetchone()
        if not v or float(valor or 0) <= 0:
            return
        parceiro = v["parceiro_uid"]
        if conn.execute("SELECT 1 FROM parceiro_comissoes WHERE payment_id = ? AND tipo = 'comissao'",
                        (str(payment_id),)).fetchone():
            return   # o MP avisa a mesma cobrança 2x (payment + fatura): conta 1 vez
        feitas = conn.execute(
            "SELECT COALESCE(SUM(parcelas), 0) AS n FROM parceiro_comissoes "
            "WHERE cliente_uid = ? AND tipo = 'comissao'", (cliente_uid,)).fetchone()["n"]
        if int(feitas) >= 3:
            return   # já rendeu os 3 pagamentos
        c = cfg(conn)
        ini = int(feitas) + 1
        n = (3 - int(feitas)) if plano_id == "anual" else 1
        total = round(sum(c["valores"][ini - 1: ini - 1 + n]), 2)
        pago_em = _dt(quando) or _agora()
        marca, doc = _marca_pagamento(raw)
        status, motivo = "aguardando", None

        # 1) parceiro bloqueado: registra para auditoria, mas não paga
        if v["status"] == "bloqueado":
            status, motivo = "cancelada", "parceiro bloqueado"
        # 2) cliente já tinha pago o PouPou antes de chegar pelo link
        elif conn.execute("SELECT 1 FROM mp_eventos WHERE uid = ?::uuid AND status = 'approved' "
                          "AND processado_em < ? AND payment_id <> ? LIMIT 1",
                          (str(cliente_uid), v["vinculado_em"], str(payment_id))).fetchone():
            status, motivo = "cancelada", "cliente já era assinante antes da indicação"
        # 3) autoindicação: quem pagou tem o CPF do parceiro
        elif doc and v["cpf"] and doc == _hash_doc(v["cpf"]):
            status, motivo = "cancelada", "autoindicação: o CPF de quem pagou é o do parceiro"
        # 4) autoindicação: o cartão é o mesmo que o parceiro usou para pagar o próprio plano
        elif marca and _cartao_do_parceiro(conn, parceiro, marca):
            status, motivo = "cancelada", "autoindicação: o cartão é o mesmo do parceiro"
        else:
            # 5) mesmo cartão / mesmo CPF pagador em outra conta indicada pelo mesmo parceiro: retém
            rep = None
            if marca:
                rep = conn.execute("SELECT id FROM parceiro_comissoes WHERE parceiro_uid = ? AND cartao = ? "
                                   "AND cliente_uid <> ? AND tipo = 'comissao'", (parceiro, marca, cliente_uid)).fetchall()
                if rep:
                    motivo = "mesmo cartão usado em outra conta indicada"
            if not rep and doc:
                rep = conn.execute("SELECT id FROM parceiro_comissoes WHERE parceiro_uid = ? AND pagador_doc = ? "
                                   "AND cliente_uid <> ? AND tipo = 'comissao'", (parceiro, doc, cliente_uid)).fetchall()
                if rep:
                    motivo = "mesma pessoa pagando por outra conta indicada"
            if rep:
                status = "retida"
                for r in rep:   # a outra também fica parada até você olhar
                    conn.execute("UPDATE parceiro_comissoes SET status = 'retida', motivo = ? "
                                 "WHERE id = ? AND status = 'aguardando'", (motivo, r["id"]))
            elif v["status"] == "em_analise":
                status, motivo = "retida", "parceiro em análise"
        conn.execute(
            "INSERT INTO parceiro_comissoes (parceiro_uid, cliente_uid, payment_id, tipo, parcelas, parcela_ini, "
            "valor, pago_em, libera_em, status, motivo, cartao, pagador_doc) "
            "VALUES (?, ?, ?, 'comissao', ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (payment_id, tipo) DO NOTHING",
            (parceiro, cliente_uid, str(payment_id), n, ini, total, pago_em,
             pago_em + timedelta(days=c["dias_espera"]), status, motivo, marca, doc))
        if status != "aguardando":
            _log(conn, "comissao_" + status, parceiro, cliente=str(cliente_uid),
                 pagamento=str(payment_id), motivo=motivo)
    except Exception as e:  # noqa: BLE001
        log.warning("parceiros pagamento %s/%s: %s", cliente_uid, payment_id, e)


def _cartao_do_parceiro(conn, parceiro_uid, marca) -> bool:
    for r in conn.execute("SELECT raw FROM mp_eventos WHERE uid = ?::uuid AND status = 'approved'",
                          (str(parceiro_uid),)).fetchall():
        raw = r["raw"]
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                continue
        if _marca_pagamento(raw)[0] == marca:
            return True
    return False


def registrar_estorno(conn, payment_id, status_mp) -> None:
    """Pagamento devolvido (refunded) ou contestado no cartão (charged_back). Se a comissão ainda
    não foi paga, ela cai; se já foi paga, o valor vira desconto no próximo Pix. Nunca levanta erro."""
    if not _pg(conn) or not payment_id:
        return
    try:
        if not _tabelas_ok(conn):
            return
        r = conn.execute("SELECT * FROM parceiro_comissoes WHERE payment_id = ? AND tipo = 'comissao'",
                         (str(payment_id),)).fetchone()
        if not r or r["status"] in ("estornada", "cancelada"):
            return
        motivo = "pagamento contestado no cartão" if status_mp == "charged_back" else "pagamento devolvido ao cliente"
        if r["status"] == "paga":
            conn.execute(
                "INSERT INTO parceiro_comissoes (parceiro_uid, cliente_uid, payment_id, tipo, parcelas, parcela_ini, "
                "valor, pago_em, libera_em, status, motivo) VALUES (?, ?, ?, 'desconto', 0, ?, ?, ?, ?, 'aguardando', ?) "
                "ON CONFLICT (payment_id, tipo) DO NOTHING",
                (r["parceiro_uid"], r["cliente_uid"], str(payment_id), r["parcela_ini"], -float(r["valor"]),
                 _agora(), _agora(), motivo + " depois do Pix: descontado do próximo"))
        else:
            with _transacao(conn):
                conn.execute("UPDATE parceiro_comissoes SET status = 'estornada', motivo = ?, repasse_id = NULL "
                             "WHERE id = ?", (motivo, r["id"]))
                if r["status"] == "em_repasse" and r["repasse_id"]:
                    conn.execute("UPDATE parceiro_repasses SET valor = valor - ?, qtd = qtd - 1 "
                                 "WHERE id = ? AND status = 'a_pagar'", (r["valor"], r["repasse_id"]))
                    conn.execute("UPDATE parceiro_repasses SET status = 'cancelado' "
                                 "WHERE id = ? AND status = 'a_pagar' AND qtd <= 0", (r["repasse_id"],))
        _log(conn, "estorno", r["parceiro_uid"], pagamento=str(payment_id), status_mp=status_mp,
             comissao_status=r["status"], valor=_num(r["valor"]))
    except Exception as e:  # noqa: BLE001
        log.warning("parceiros estorno %s: %s", payment_id, e)


def conferir_pagamentos(conn) -> None:
    """Rede de segurança: se o banco cair entre liberar o cliente e anotar a comissão (ou a devolução), o
    Mercado Pago não avisa de novo. O pagamento está guardado em mp_eventos, então refaz só o que faltou.
    Roda quando a gestão abre a aba e antes do fechamento da quinzena. Nunca levanta erro."""
    try:
        faltam = conn.execute(
            "SELECT e.uid, e.payment_id, e.valor, e.plano_alvo, e.raw, i.parceiro_uid FROM mp_eventos e "
            "JOIN parceiro_indicados i ON i.cliente_uid = e.uid "
            "WHERE e.status = 'approved' AND e.valor > 0 AND e.processado_em >= i.vinculado_em "
            "AND e.processado_em < now() - interval '2 minutes' "   # o aviso que acabou de chegar ainda está em andamento
            "AND NOT EXISTS (SELECT 1 FROM parceiro_comissoes k WHERE k.payment_id = e.payment_id AND k.tipo = 'comissao') "
            "AND NOT EXISTS (SELECT 1 FROM mp_eventos d WHERE d.payment_id = e.payment_id "
            " AND d.status IN ('refunded', 'charged_back')) "
            "AND (SELECT COALESCE(SUM(k.parcelas), 0) FROM parceiro_comissoes k "
            " WHERE k.cliente_uid = e.uid AND k.tipo = 'comissao') < 3 ORDER BY e.processado_em").fetchall()
        for r in faltam:
            pay = json.loads(r["raw"]) if isinstance(r["raw"], str) else (r["raw"] or {})
            if not pay.get("payer"):   # fatura do cartão não diz quem pagou: sem isso o antifraude não funciona
                pay = _DEP["pagamento"](r["payment_id"])
                if not pay:
                    continue           # o Mercado Pago não respondeu: fica para a próxima vez
            registrar_pagamento(conn, r["uid"], r["payment_id"], r["valor"], r["plano_alvo"], pay, pay.get("date_approved"))
            if conn.execute("SELECT 1 FROM parceiro_comissoes WHERE payment_id = ? AND tipo = 'comissao'",
                            (r["payment_id"],)).fetchone():
                _log(conn, "comissao_recuperada", r["parceiro_uid"], cliente=str(r["uid"]), pagamento=r["payment_id"])
        for r in conn.execute(
                "SELECT d.payment_id, MIN(d.status) AS status FROM mp_eventos d "
                "JOIN parceiro_comissoes k ON k.payment_id = d.payment_id AND k.tipo = 'comissao' "
                "WHERE d.status IN ('refunded', 'charged_back') AND k.status NOT IN ('estornada', 'cancelada') "
                "AND d.processado_em < now() - interval '2 minutes' "
                "AND NOT EXISTS (SELECT 1 FROM parceiro_comissoes x WHERE x.payment_id = d.payment_id AND x.tipo = 'desconto') "
                "GROUP BY d.payment_id").fetchall():
            registrar_estorno(conn, r["payment_id"], r["status"])
    except Exception as e:  # noqa: BLE001
        log.warning("parceiros conferência: %s", e)


def _transacao(conn):
    from contextlib import nullcontext
    c = getattr(conn, "_c", None)
    return c.transaction() if c is not None and hasattr(c, "transaction") else nullcontext()


# ----------------------------------------------------------------------------- datas do Pix
def proximo_pix(hoje: date | None = None) -> date:
    hoje = hoje or _agora().astimezone(FUSO_BR).date()
    for d in DIAS_PIX:
        if hoje.day <= d:
            return hoje.replace(day=d)
    ano, mes = (hoje.year + 1, 1) if hoje.month == 12 else (hoje.year, hoje.month + 1)
    return date(ano, mes, DIAS_PIX[0])


def _saldo(conn, parceiro_uid) -> dict:
    return _soma_saldo(conn.execute("SELECT valor, status, libera_em FROM parceiro_comissoes WHERE parceiro_uid = ?",
                                    (parceiro_uid,)).fetchall())


def _saldos(conn) -> dict:
    """{uid: saldo} de todos os parceiros numa consulta só (a gestão abria uma por parceiro)."""
    por: dict = {}
    for r in conn.execute("SELECT parceiro_uid, valor, status, libera_em FROM parceiro_comissoes").fetchall():
        por.setdefault(str(r["parceiro_uid"]), []).append(r)
    return {uid: _soma_saldo(rows) for uid, rows in por.items()}


def _soma_saldo(rows) -> dict:
    agora = _agora()
    s = {"a_liberar": 0.0, "liberado": 0.0, "retido": 0.0, "em_repasse": 0.0, "pago": 0.0}
    for r in rows:
        v = float(r["valor"])
        if r["status"] == "aguardando":
            s["liberado" if _dt(r["libera_em"]) <= agora else "a_liberar"] += v
        elif r["status"] == "retida":
            s["retido"] += v
        elif r["status"] == "em_repasse":
            s["em_repasse"] += v
        elif r["status"] == "paga":
            s["pago"] += v
    return {k: round(v, 2) for k, v in s.items()}


# ----------------------------------------------------------------------------- área do parceiro
def _uid(authorization):
    uid = _DEP["uid"](authorization)
    if not uid:
        raise HTTPException(401, "Entre com a sua conta para continuar.")
    return uid


def _sem_programa():
    raise HTTPException(503, "O programa de parceiros ainda não está disponível.")


@router.get("/parceiros")
def pagina_parceiros(request: Request):
    html = (_DEP["raiz"] / "front" / "parceiros.html").read_text(encoding="utf-8")
    return HTMLResponse(com_codigo(html, request, "r"), headers={"Cache-Control": "no-cache"})


@router.get("/parceiros/info")
def parceiros_info():
    """Público (página de apresentação): campanha ligada? quanto paga? quando paga?"""
    conn = _conn()
    try:
        c = cfg(conn) if _pg(conn) else dict(CFG_PADRAO)
        disponivel = _pg(conn) and _tabelas_ok(conn)
        return {"ativo": bool(c["ativo"] and disponivel), "valores": c["valores"],
                "total_por_cliente": round(sum(c["valores"]), 2), "dias_espera": c["dias_espera"],
                "minimo": c["minimo"], "dias_pix": list(DIAS_PIX), "proximo_pix": proximo_pix().isoformat(),
                "termos_versao": TERMOS_VERSAO, "trial_indicado_dias": _DEP.get("trial_indicado", 7),
                "preco_mensal": _DEP.get("preco_mensal"), "preco_anual": _DEP.get("preco_anual")}
    finally:
        conn.close()


@router.get("/parceiros/eu")
def parceiros_eu(authorization: str | None = Header(None)):
    """Painel do parceiro logado (ou {parceiro: null} se ele ainda não se cadastrou)."""
    uid = _uid(authorization)
    conn = _conn()
    try:
        if not _pg(conn) or not _tabelas_ok(conn):
            _sem_programa()
        p = conn.execute("SELECT * FROM parceiros WHERE uid = ?", (uid,)).fetchone()
        if not p:
            return {"parceiro": None, "email": _DEP["email"](authorization)}
        c = cfg(conn)
        base = _DEP["site"]
        # clientes: só números e situação; nunca nome ou e-mail de quem foi indicado (privacidade)
        cli = conn.execute(
            "SELECT i.cliente_uid, i.vinculado_em, pr.plano, pr.plano_expira_em, pr.trial_ini, pr.trial_dias, "
            "(SELECT COALESCE(SUM(parcelas),0) FROM parceiro_comissoes k WHERE k.cliente_uid = i.cliente_uid "
            " AND k.tipo = 'comissao' AND k.status NOT IN ('estornada','cancelada')) AS pagos "
            f"FROM {INDICADOS} i LEFT JOIN profiles pr ON pr.id = i.cliente_uid WHERE i.parceiro_uid = ?",
            (uid,)).fetchall()
        agora = _agora()
        cont = {"indicados": len(cli), "testando": 0, "pagando": 0, "pararam": 0, "so_cadastro": 0}
        for r in cli:
            exp = _dt(r["plano_expira_em"])
            if int(r["pagos"]) > 0:
                cont["pagando" if (r["plano"] == "assinante" and exp and exp > agora) else "pararam"] += 1
            elif r["plano"] == "trial" and r["trial_ini"] and \
                    agora - _dt(r["trial_ini"]) < timedelta(days=int(r["trial_dias"] or 3)):
                cont["testando"] += 1
            else:
                cont["so_cadastro"] += 1
        com = conn.execute(
            "SELECT id, tipo, parcelas, parcela_ini, valor, pago_em, libera_em, status, motivo, cliente_uid "
            "FROM parceiro_comissoes WHERE parceiro_uid = ? ORDER BY pago_em DESC LIMIT 200", (uid,)).fetchall()
        num_cli: dict = {}
        for r in sorted(cli, key=lambda x: _dt(x["vinculado_em"])):
            num_cli[str(r["cliente_uid"])] = len(num_cli) + 1
        rep = conn.execute("SELECT id, valor, qtd, status, fechamento, pago_em, codigo_pix FROM parceiro_repasses "
                           "WHERE parceiro_uid = ? AND status <> 'cancelado' ORDER BY fechamento DESC LIMIT 50",
                           (uid,)).fetchall()
        saldo = _saldo(conn, uid)
        segura = None
        if p["pix_alterado_em"] and _dt(p["pix_alterado_em"]) + timedelta(days=DIAS_SEGURA_TROCA_PIX) > agora:
            segura = (_dt(p["pix_alterado_em"]) + timedelta(days=DIAS_SEGURA_TROCA_PIX)).isoformat()
        return {
            "parceiro": {"nome": p["nome"], "codigo": p["codigo"], "status": p["status"],
                         "motivo_status": p["motivo_status"] if p["status"] != "ativo" else None,
                         "cpf": _mascara_cpf(p["cpf"]), "pix_tipo": p["pix_tipo"],
                         "pix": _mascara_pix(p["pix_tipo"], p["pix_chave"]), "pix_segurado_ate": segura,
                         "desde": _iso(p["criado_em"])},
            "link": f"{base}/?ref={p['codigo']}",
            "qr": f"/parceiros/qr.svg?c={p['codigo']}",
            "clientes": cont, "saldo": saldo,
            "proximo_pix": {"data": proximo_pix().isoformat(), "valor": saldo["liberado"],
                            "minimo": c["minimo"], "vai_receber": saldo["liberado"] >= c["minimo"] and p["status"] == "ativo"
                            and not segura},
            "comissoes": [{"cliente": num_cli.get(str(r["cliente_uid"])), "tipo": r["tipo"],
                           "pagamento": (f"{r['parcela_ini']}º" if r["parcelas"] == 1 else
                                         f"{r['parcela_ini']}º ao 3º (anual)") if r["tipo"] == "comissao" else "desconto",
                           "valor": _num(r["valor"]), "pago_em": _iso(r["pago_em"]), "libera_em": _iso(r["libera_em"]),
                           "status": r["status"], "motivo": r["motivo"]} for r in com],
            "repasses": [{"valor": _num(r["valor"]), "qtd": r["qtd"], "status": r["status"],
                          "fechamento": r["fechamento"].isoformat() if hasattr(r["fechamento"], "isoformat") else r["fechamento"],
                          "pago_em": _iso(r["pago_em"])} for r in rep],
            "regras": {"valores": c["valores"], "dias_espera": c["dias_espera"], "minimo": c["minimo"],
                       "campanha_ativa": c["ativo"]},
        }
    finally:
        conn.close()


@router.post("/parceiros/cadastro")
def parceiros_cadastro(body: dict = Body(...), authorization: str | None = Header(None)):
    uid = _uid(authorization)
    nome = re.sub(r"\s+", " ", str(body.get("nome") or "")).strip()[:120]
    cpf = re.sub(r"\D", "", str(body.get("cpf") or ""))
    tipo = "cpf"   # o Pix é sempre na chave CPF do próprio parceiro (anti-fraude)
    if len(nome) < 5 or " " not in nome:
        raise HTTPException(400, "Escreva o seu nome completo, igual ao do banco.")
    if not cpf_valido(cpf):
        raise HTTPException(400, "CPF inválido. Confira os números.")
    chave = cpf
    if body.get("aceito") is not True or body.get("termos_versao") != TERMOS_VERSAO:
        raise HTTPException(400, "Para entrar, leia e aceite as regras do programa.")
    conn = _conn()
    try:
        if not _pg(conn) or not _tabelas_ok(conn):
            _sem_programa()
        if not cfg(conn)["ativo"]:
            raise HTTPException(409, "O programa não está aceitando parceiros novos agora.")
        if conn.execute("SELECT 1 FROM parceiros WHERE uid = ?", (uid,)).fetchone():
            return {"ok": True, "ja": True}
        codigo = _DEP["ref_code"](conn, uid)
        if not codigo:
            raise HTTPException(500, "Não consegui criar o seu código. Tente de novo.")
        from api import recrutadores   # tarde de propósito: recrutadores importa este módulo
        campanha, veio = recrutadores.tabelas_ok(conn), None
        with _transacao(conn):   # o parceiro e quem trouxe ele gravam JUNTOS: ou os dois, ou nenhum
            conn.execute("SELECT 1 FROM profiles WHERE id = ? FOR UPDATE", (uid,))   # toques juntos: um de cada vez
            if conn.execute("SELECT 1 FROM parceiros WHERE uid = ?", (uid,)).fetchone():
                return {"ok": True, "ja": True}
            novo = conn.execute("INSERT INTO parceiros (uid, codigo, nome, cpf, pix_tipo, pix_chave, termos_versao) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (cpf) DO NOTHING",
                                (uid, codigo, nome, cpf, tipo, chave, TERMOS_VERSAO))
            if novo.rowcount == 0:
                raise HTTPException(409, "Este CPF já está cadastrado em outra conta. Fale com o PouPou.")
            if campanha:
                veio = recrutadores.concluir(conn, uid, body.get("recrutador"))
        _log(conn, "cadastro", uid, quem=uid, termos=TERMOS_VERSAO, pix_tipo=tipo)
        if veio:
            _log(conn, veio.pop("acao"), uid, quem=uid, **veio)
        return {"ok": True}
    finally:
        conn.close()


@router.post("/parceiros/pix")
def parceiros_trocar_pix(authorization: str | None = Header(None)):
    """A chave Pix é sempre o CPF do cadastro: não dá para trocar (evita desvio do dinheiro)."""
    _uid(authorization)
    raise HTTPException(400, "O Pix vai sempre para a chave CPF do seu cadastro. Não dá para trocar.")


@router.get("/parceiros/qr.svg")
def parceiros_qr(c: str = ""):
    """QR Code do link do parceiro (para o baú da moto, o capacete ou o celular)."""
    codigo = re.sub(r"[^A-Z0-9]", "", (c or "").upper())[:12]
    if not codigo:
        raise HTTPException(404, "código vazio")
    import segno
    buf = io.BytesIO()
    segno.make(f"{_DEP['site']}/?ref={codigo}", error="m").save(buf, kind="svg", scale=8, border=2,
                                                                     dark="#0d3b2a", xmldecl=False)
    return Response(buf.getvalue(), media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=86400",
                             "Content-Disposition": f'inline; filename="poupou-{codigo}.svg"'})


# ----------------------------------------------------------------------------- gestão (só admin)
def _admin(conn, authorization):
    quem = _DEP["admin"](conn, authorization)
    if not quem:
        raise HTTPException(403, "Acesso restrito")
    if not _pg(conn) or not _tabelas_ok(conn):
        _sem_programa()
    return quem


def _alertas(conn, parceiros: list) -> list:
    """Uma consulta por tipo de alerta, não por parceiro: com muitos parceiros a aba travava."""
    out = []
    agora = _agora()
    conta = lambda sql: {str(r["parceiro_uid"]): r["n"] for r in conn.execute(sql).fetchall()}   # noqa: E731
    em_24h = conta("SELECT parceiro_uid, COUNT(*) AS n FROM parceiro_indicados "
                   "WHERE vinculado_em > now() - interval '24 hours' GROUP BY parceiro_uid")
    estornos = conta("SELECT parceiro_uid, COUNT(*) AS n FROM parceiro_comissoes "
                     "WHERE status = 'estornada' OR tipo = 'desconto' GROUP BY parceiro_uid")
    retidas = conta("SELECT parceiro_uid, COUNT(*) AS n FROM parceiro_comissoes "
                    "WHERE status = 'retida' GROUP BY parceiro_uid")
    pagaram: dict = {}
    for r in conn.execute("SELECT parceiro_uid, SUM(parcelas) AS n, MAX(pago_em) AS ult FROM parceiro_comissoes "
                          "WHERE tipo = 'comissao' GROUP BY parceiro_uid, cliente_uid").fetchall():
        pagaram.setdefault(str(r["parceiro_uid"]), []).append(r)
    for p in parceiros:
        uid, nome = p["uid"], p["nome"]
        n24 = em_24h.get(str(uid), 0)
        if n24 >= ALERTA_PICO_24H:
            out.append({"n": "warn", "uid": uid, "t": f"{nome}: {n24} cadastros pelo link em 24h",
                        "s": "Pode ser só um dia bom. Vale olhar se os cadastros parecem de gente de verdade."})
        est = estornos.get(str(uid), 0)
        if est >= 2:
            out.append({"n": "bad", "uid": uid, "t": f"{nome}: {est} estornos",
                        "s": "Clientes dele pediram o dinheiro de volta ou contestaram o cartão."})
        ret = retidas.get(str(uid), 0)
        if ret:
            out.append({"n": "bad", "uid": uid, "t": f"{nome}: {ret} comissão(ões) retida(s) para análise",
                        "s": "Abra a ficha e decida: liberar ou cancelar."})
        # cancelam logo depois do 1º mês: pagaram 1 vez, não pagaram de novo e já passou da renovação
        cli = pagaram.get(str(uid), [])
        so1 = sum(1 for r in cli if int(r["n"]) == 1 and _dt(r["ult"]) < agora - timedelta(days=40))
        if so1 >= 3 and so1 * 2 >= len(cli):
            out.append({"n": "warn", "uid": uid, "t": f"{nome}: {so1} de {len(cli)} clientes pararam no 1º mês",
                        "s": "Pode ser gente assinando só para gerar comissão."})
        if p["pix_alterado_em"] and _dt(p["pix_alterado_em"]) + timedelta(days=DIAS_SEGURA_TROCA_PIX) > agora:
            out.append({"n": "info", "uid": uid, "t": f"{nome} trocou a chave Pix",
                        "s": f"Por segurança, o próximo Pix fica segurado até {(_dt(p['pix_alterado_em']) + timedelta(days=DIAS_SEGURA_TROCA_PIX)).astimezone(FUSO_BR):%d/%m}."})
    return out


@router.get("/admin/parceiros")
def admin_parceiros(authorization: str | None = Header(None)):
    conn = _conn()
    try:
        _admin(conn, authorization)
        conferir_pagamentos(conn)
        c = cfg(conn)
        ps = conn.execute(
            "SELECT p.*, u.email, "
            f"(SELECT COUNT(*) FROM {INDICADOS} i WHERE i.parceiro_uid = p.uid) AS indicados, "
            "(SELECT COUNT(DISTINCT cliente_uid) FROM parceiro_comissoes k WHERE k.parceiro_uid = p.uid "
            " AND k.tipo = 'comissao' AND k.status NOT IN ('estornada','cancelada')) AS pagantes "
            "FROM parceiros p LEFT JOIN auth.users u ON u.id = p.uid ORDER BY p.criado_em DESC").fetchall()
        lista, saldos = [], _saldos(conn)
        tot = {"a_liberar": 0.0, "liberado": 0.0, "retido": 0.0, "em_repasse": 0.0, "pago": 0.0}
        for p in ps:
            s = saldos.get(str(p["uid"])) or _soma_saldo([])
            for k in tot:   # saldo negativo (desconto de estorno) de um não abate o que é devido a outro
                tot[k] += max(0.0, s[k]) if k == "liberado" else s[k]
            lista.append({"uid": str(p["uid"]), "nome": p["nome"], "email": p["email"], "codigo": p["codigo"],
                          "status": p["status"], "motivo_status": p["motivo_status"],
                          "indicados": p["indicados"], "pagantes": p["pagantes"], "saldo": s,
                          "desde": _iso(p["criado_em"]),
                          "pix_segurado": bool(p["pix_alterado_em"] and _dt(p["pix_alterado_em"])
                                               + timedelta(days=DIAS_SEGURA_TROCA_PIX) > _agora())})
        rep = conn.execute(
            "SELECT r.*, p.nome AS nome_atual FROM parceiro_repasses r JOIN parceiros p ON p.uid = r.parceiro_uid "
            "WHERE r.status = 'a_pagar' OR r.criado_em > now() - interval '60 days' ORDER BY r.criado_em DESC"
        ).fetchall()
        return {"cfg": c, "parceiros": lista, "totais": {k: round(v, 2) for k, v in tot.items()},
                "alertas": _alertas(conn, ps), "proximo_pix": proximo_pix().isoformat(),
                "repasses": [_repasse_json(r) for r in rep], "campanha": _campanha(conn)}
    finally:
        conn.close()


def _campanha(conn) -> dict | None:
    """A campanha dos motoqueiros, no fim da aba. None = falhou (a aba avisa; o resto segue abrindo)."""
    from api import recrutadores
    try:
        return recrutadores.painel(conn)
    except Exception as e:  # noqa: BLE001
        log.warning("campanha dos motoqueiros: %s", e)
        return None


def _repasse_json(r) -> dict:
    return {"id": r["id"], "parceiro_uid": str(r["parceiro_uid"]), "nome": r["nome"], "cpf": r["cpf"],
            "pix_tipo": r["pix_tipo"], "pix_chave": r["pix_chave"], "valor": _num(r["valor"]), "qtd": r["qtd"],
            "status": r["status"], "codigo_pix": r["codigo_pix"],
            "fechamento": r["fechamento"].isoformat() if hasattr(r["fechamento"], "isoformat") else r["fechamento"],
            "criado_em": _iso(r["criado_em"]), "pago_em": _iso(r["pago_em"])}


@router.get("/admin/parceiros/{uid}")
def admin_parceiro_ficha(uid: str, authorization: str | None = Header(None)):
    conn = _conn()
    try:
        _admin(conn, authorization)
        p = conn.execute("SELECT p.*, u.email FROM parceiros p LEFT JOIN auth.users u ON u.id = p.uid "
                         "WHERE p.uid = ?::uuid", (uid,)).fetchone()
        if not p:
            raise HTTPException(404, "Parceiro não encontrado")
        cli = conn.execute(
            "SELECT i.cliente_uid, i.vinculado_em, u.email, pr.plano, pr.plano_expira_em, pr.mp_status "
            f"FROM {INDICADOS} i LEFT JOIN auth.users u ON u.id = i.cliente_uid "
            "LEFT JOIN profiles pr ON pr.id = i.cliente_uid WHERE i.parceiro_uid = ?::uuid "
            "ORDER BY i.vinculado_em DESC", (uid,)).fetchall()
        com = conn.execute(
            "SELECT k.*, u.email FROM parceiro_comissoes k LEFT JOIN auth.users u ON u.id = k.cliente_uid "
            "WHERE k.parceiro_uid = ?::uuid ORDER BY k.pago_em DESC", (uid,)).fetchall()
        rep = conn.execute("SELECT * FROM parceiro_repasses WHERE parceiro_uid = ?::uuid ORDER BY criado_em DESC",
                           (uid,)).fetchall()
        lg = conn.execute("SELECT l.quando, l.acao, l.detalhe, u.email AS quem FROM parceiro_log l "
                          "LEFT JOIN auth.users u ON u.id = l.quem WHERE l.parceiro_uid = ?::uuid "
                          "ORDER BY l.quando DESC LIMIT 100", (uid,)).fetchall()
        return {
            "parceiro": {"uid": str(p["uid"]), "nome": p["nome"], "email": p["email"], "codigo": p["codigo"],
                         "cpf": p["cpf"], "pix_tipo": p["pix_tipo"], "pix_chave": p["pix_chave"],
                         "status": p["status"], "motivo_status": p["motivo_status"], "termos": p["termos_versao"],
                         "aceitou_em": _iso(p["aceitou_termos_em"]), "desde": _iso(p["criado_em"]),
                         "pix_alterado_em": _iso(p["pix_alterado_em"])},
            "saldo": _saldo(conn, p["uid"]),
            "clientes": [{"email": r["email"], "vinculado_em": _iso(r["vinculado_em"]), "plano": r["plano"],
                          "expira": _iso(r["plano_expira_em"]), "mp_status": r["mp_status"]} for r in cli],
            "comissoes": [{"id": r["id"], "email": r["email"], "tipo": r["tipo"], "parcelas": r["parcelas"],
                           "parcela_ini": r["parcela_ini"], "valor": _num(r["valor"]), "pago_em": _iso(r["pago_em"]),
                           "libera_em": _iso(r["libera_em"]), "status": r["status"], "motivo": r["motivo"],
                           "payment_id": r["payment_id"], "repasse_id": r["repasse_id"]} for r in com],
            "repasses": [_repasse_json(r) for r in rep],
            "log": [{"quando": _iso(r["quando"]), "acao": r["acao"], "quem": r["quem"],
                     "detalhe": r["detalhe"] if isinstance(r["detalhe"], dict) else json.loads(r["detalhe"] or "{}")}
                    for r in lg],
        }
    finally:
        conn.close()


@router.post("/admin/parceiros/config")
def admin_parceiros_config(body: dict = Body(...), authorization: str | None = Header(None)):
    conn = _conn()
    try:
        quem = _admin(conn, authorization)
        atual = cfg(conn)
        novo = dict(atual)
        if "ativo" in body:
            novo["ativo"] = bool(body["ativo"])
        if "valores" in body:
            vals = [round(float(x), 2) for x in body["valores"]][:3]
            if len(vals) != 3 or any(v < 0 or v > 100 for v in vals):
                raise HTTPException(400, "Valores inválidos (de R$ 0 a R$ 100 cada).")
            novo["valores"] = vals
        if "dias_espera" in body:
            d = int(body["dias_espera"])
            if not 7 <= d <= 60:
                raise HTTPException(400, "A espera precisa ficar entre 7 e 60 dias (o prazo de arrependimento é 7).")
            novo["dias_espera"] = d
        if "minimo" in body:
            m = round(float(body["minimo"]), 2)
            if not 0 <= m <= 500:
                raise HTTPException(400, "Mínimo inválido.")
            novo["minimo"] = m
        conn.execute("INSERT INTO app_config (chave, valor) VALUES ('parceiros_cfg', ?) "
                     "ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor", (json.dumps(novo),))
        _log(conn, "config", None, quem=quem, de=atual, para=novo)
        return {"ok": True, "cfg": novo}
    finally:
        conn.close()


@router.post("/admin/parceiros/{uid}/status")
def admin_parceiro_status(uid: str, body: dict = Body(...), authorization: str | None = Header(None)):
    st = body.get("status")
    if st not in STATUS_PARCEIRO:
        raise HTTPException(400, "Situação inválida")
    motivo = str(body.get("motivo") or "").strip()[:300] or None
    if st != "ativo" and not motivo:
        raise HTTPException(400, "Escreva o motivo (o parceiro vê esse texto).")
    conn = _conn()
    try:
        quem = _admin(conn, authorization)
        cur = conn.execute("UPDATE parceiros SET status = ?, motivo_status = ? WHERE uid = ?::uuid",
                           (st, motivo if st != "ativo" else None, uid))
        if not getattr(cur, "rowcount", 0):
            raise HTTPException(404, "Parceiro não encontrado")
        _log(conn, "status_" + st, uid, quem=quem, motivo=motivo)
        return {"ok": True}
    finally:
        conn.close()


@router.post("/admin/parceiros/comissao/{cid}")
def admin_comissao(cid: int, body: dict = Body(...), authorization: str | None = Header(None)):
    """reter | liberar | cancelar uma comissão que ainda não foi para um Pix."""
    acao = body.get("acao")
    motivo = str(body.get("motivo") or "").strip()[:300] or None
    para = {"reter": "retida", "liberar": "aguardando", "cancelar": "cancelada"}.get(acao)
    if not para:
        raise HTTPException(400, "Ação inválida")
    if acao in ("reter", "cancelar") and not motivo:
        raise HTTPException(400, "Escreva o motivo.")
    conn = _conn()
    try:
        quem = _admin(conn, authorization)
        r = conn.execute("SELECT parceiro_uid, status FROM parceiro_comissoes WHERE id = ?", (cid,)).fetchone()
        if not r:
            raise HTTPException(404, "Comissão não encontrada")
        if r["status"] not in ("aguardando", "retida"):
            raise HTTPException(409, "Essa comissão já está num Pix ou já foi encerrada.")
        conn.execute("UPDATE parceiro_comissoes SET status = ?, motivo = ? WHERE id = ?",
                     (para, motivo if acao != "liberar" else "liberada na gestão", cid))
        _log(conn, "comissao_" + acao, r["parceiro_uid"], quem=quem, comissao=cid, motivo=motivo)
        return {"ok": True}
    finally:
        conn.close()


@router.post("/admin/parceiros/fechamento")
def admin_fechamento(authorization: str | None = Header(None)):
    """Monta os Pix da quinzena: para cada parceiro ATIVO e sem troca de Pix recente, junta as
    comissões liberadas (7 dias sem estorno) e os descontos. Abaixo do mínimo, fica para a próxima."""
    conn = _conn()
    try:
        quem = _admin(conn, authorization)
        conferir_pagamentos(conn)
        c = cfg(conn)
        hoje = _agora().astimezone(FUSO_BR).date()
        criados, pulados = [], []
        ps = conn.execute("SELECT * FROM parceiros ORDER BY nome").fetchall()
        for p in ps:
            if p["status"] != "ativo":
                continue
            if p["pix_alterado_em"] and _dt(p["pix_alterado_em"]) + timedelta(days=DIAS_SEGURA_TROCA_PIX) > _agora():
                pulados.append({"nome": p["nome"], "motivo": "trocou a chave Pix há menos de 15 dias"})
                continue
            if conn.execute("SELECT 1 FROM parceiro_repasses WHERE parceiro_uid = ? AND status = 'a_pagar'",
                            (p["uid"],)).fetchone():
                pulados.append({"nome": p["nome"], "motivo": "já tem um Pix esperando para ser feito"})
                continue
            with _transacao(conn):
                itens = conn.execute(
                    "SELECT id, valor FROM parceiro_comissoes WHERE parceiro_uid = ? AND status = 'aguardando' "
                    "AND libera_em <= now() FOR UPDATE", (p["uid"],)).fetchall()
                total = round(sum(float(r["valor"]) for r in itens), 2)
                if not itens or total < max(c["minimo"], 0.01):
                    if itens:
                        brl = f"R$ {abs(total):.2f}".replace(".", ",")
                        pulados.append({"nome": p["nome"], "motivo": (f"desconto de estorno de {brl} a compensar"
                                        if total < 0 else f"saldo de {brl}, abaixo do mínimo")})
                    continue
                rid = conn.execute(
                    "INSERT INTO parceiro_repasses (parceiro_uid, valor, qtd, nome, cpf, pix_tipo, pix_chave, fechamento) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (p["uid"], total, len(itens), p["nome"], p["cpf"], "cpf", p["cpf"], hoje)
                ).fetchone()["id"]
                conn.execute("UPDATE parceiro_comissoes SET status = 'em_repasse', repasse_id = ? "
                             "WHERE id = ANY(?)", (rid, [r["id"] for r in itens]))
            _log(conn, "fechamento", p["uid"], quem=quem, repasse=rid, valor=total, qtd=len(itens))
            criados.append({"nome": p["nome"], "valor": total, "qtd": len(itens)})
        return {"ok": True, "criados": criados, "pulados": pulados,
                "total": round(sum(x["valor"] for x in criados), 2)}
    finally:
        conn.close()


@router.post("/admin/parceiros/repasse/{rid}/pago")
def admin_repasse_pago(rid: int, body: dict = Body(...), authorization: str | None = Header(None)):
    codigo = re.sub(r"\s+", "", str(body.get("codigo") or ""))[:80]
    if len(codigo) < 6:
        raise HTTPException(400, "Cole o código da transação do Pix (aparece no comprovante).")
    conn = _conn()
    try:
        quem = _admin(conn, authorization)
        with _transacao(conn):
            r = conn.execute("SELECT parceiro_uid, valor, status FROM parceiro_repasses WHERE id = ? FOR UPDATE",
                             (rid,)).fetchone()
            if not r:
                raise HTTPException(404, "Pix não encontrado")
            if r["status"] != "a_pagar":
                raise HTTPException(409, "Esse Pix já foi marcado.")
            conn.execute("UPDATE parceiro_repasses SET status = 'pago', codigo_pix = ?, pago_em = now(), pago_por = ? "
                         "WHERE id = ?", (codigo, quem, rid))
            conn.execute("UPDATE parceiro_comissoes SET status = 'paga' WHERE repasse_id = ? AND status = 'em_repasse'",
                         (rid,))
        _log(conn, "pix_pago", r["parceiro_uid"], quem=quem, repasse=rid, valor=_num(r["valor"]), codigo=codigo)
        try:
            _DEP["push"](conn, r["parceiro_uid"], "💸 Seu Pix do PouPou caiu!",
                         f"R$ {float(r['valor']):.2f} das suas indicações. Obrigado por divulgar!", "/parceiros")
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True}
    finally:
        conn.close()


@router.post("/admin/parceiros/repasse/{rid}/cancelar")
def admin_repasse_cancelar(rid: int, body: dict = Body(None), authorization: str | None = Header(None)):
    """Desfaz um Pix ainda não feito: as comissões voltam a esperar o próximo fechamento."""
    conn = _conn()
    try:
        quem = _admin(conn, authorization)
        with _transacao(conn):
            r = conn.execute("SELECT parceiro_uid, status FROM parceiro_repasses WHERE id = ? FOR UPDATE",
                             (rid,)).fetchone()
            if not r:
                raise HTTPException(404, "Pix não encontrado")
            if r["status"] != "a_pagar":
                raise HTTPException(409, "Só dá para desfazer um Pix que ainda não foi feito.")
            conn.execute("UPDATE parceiro_repasses SET status = 'cancelado' WHERE id = ?", (rid,))
            conn.execute("UPDATE parceiro_comissoes SET status = 'aguardando', repasse_id = NULL "
                         "WHERE repasse_id = ? AND status = 'em_repasse'", (rid,))
        _log(conn, "pix_desfeito", r["parceiro_uid"], quem=quem, repasse=rid,
             motivo=str((body or {}).get("motivo") or "")[:300] or None)
        return {"ok": True}
    finally:
        conn.close()
