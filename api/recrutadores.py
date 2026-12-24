"""Campanha dos motoqueiros: uma pessoa escolhida na gestão cadastra motoqueiros (parceiros) por um
link só dela, /parceiros?r=CODIGO. A gestão mostra quantos ela cadastrou, quantos clientes esses
motoqueiros trouxeram e quantos viraram assinantes.

Regras:
  - vale o PRIMEIRO link: quem já está ligado a uma pessoa não troca;
  - quem já era parceiro antes de abrir o link não entra na conta (a gestão pode colocar à mão);
  - a marca é feita no login, antes do CPF, e confirmada na MESMA transação do cadastro;
  - código errado ou link encerrado nunca impede ninguém de virar parceiro;
  - nada é apagado, e tudo fica no parceiro_log.
Não calcula pagamento para essa pessoa: o valor é decidido por quem administra.
"""
from __future__ import annotations

import re
import secrets
import unicodedata

from fastapi import APIRouter, Body, Header, HTTPException

from api import parceiros as P

router = APIRouter()
_ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # sem letras e números que se confundem (I, L, O, 0, 1)


def tabelas_ok(conn) -> bool:
    try:
        return P._pg(conn) and conn.execute(
            "SELECT to_regclass('public.recrutador_motoqueiros') AS t").fetchone()["t"] is not None
    except Exception:  # noqa: BLE001
        return False


def _limpa(codigo) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(codigo or "").upper())[:20]


def _nome(body: dict) -> str:
    nome = re.sub(r"\s+", " ", str(body.get("nome") or "")).strip()[:80]
    if len(nome) < 2:
        raise HTTPException(400, "Escreva o nome da pessoa.")
    return nome


# ----------------------------------------------------------------------------- cadastro do motoqueiro
@router.post("/parceiros/convite")
def parceiros_convite(body: dict = Body(...), authorization: str | None = Header(None)):
    """A página /parceiros chama assim que a pessoa entra na conta: guarda por qual link ela veio,
    mesmo que ela feche a página antes de escrever o CPF."""
    uid = P._uid(authorization)
    codigo = _limpa(body.get("codigo"))
    conn = P._conn()
    try:
        if not codigo or not tabelas_ok(conn) or \
                conn.execute("SELECT 1 FROM parceiros WHERE uid = ?", (uid,)).fetchone():
            return {"ok": True}
        r = conn.execute("SELECT id FROM recrutadores WHERE codigo = ? AND ativo", (codigo,)).fetchone()
        if r and conn.execute("INSERT INTO recrutador_motoqueiros (uid, recrutador_id) VALUES (?, ?) "
                              "ON CONFLICT (uid) DO NOTHING", (uid, r["id"])).rowcount:
            P._log(conn, "recrutador_entrou", uid, quem=uid, recrutador=r["id"], codigo=codigo)
        return {"ok": True}
    finally:
        conn.close()


def concluir(conn, uid, codigo) -> dict | None:
    """Dentro da transação do cadastro do parceiro: confirma quem trouxe. Devolve o que anotar no
    parceiro_log DEPOIS de gravar. Erro do banco sobe de propósito: desfaz o cadastro junto e a
    pessoa tenta de novo, em vez de entrar sem a marca de quem trouxe."""
    if conn.execute("UPDATE recrutador_motoqueiros SET cadastrado_em = COALESCE(cadastrado_em, now()) "
                    "WHERE uid = ?", (uid,)).rowcount:
        return None   # já estava marcado desde o login
    codigo = _limpa(codigo)
    if not codigo:   # criou a conta por e-mail pelo link e terminou em outro aparelho: o código está na conta
        r = conn.execute("SELECT raw_user_meta_data->>'recrutador' AS c FROM auth.users WHERE id = ?",
                         (uid,)).fetchone()
        codigo = _limpa(r["c"] if r else "")
    if not codigo:
        return None
    r = conn.execute("SELECT id, ativo FROM recrutadores WHERE codigo = ?", (codigo,)).fetchone()
    if not r or not r["ativo"]:
        return {"acao": "recrutador_recusado", "codigo": codigo,
                "motivo": "link encerrado" if r else "código não existe"}
    if conn.execute("INSERT INTO recrutador_motoqueiros (uid, recrutador_id, cadastrado_em) VALUES (?, ?, now()) "
                    "ON CONFLICT (uid) DO NOTHING", (uid, r["id"])).rowcount:
        return {"acao": "recrutador_entrou", "recrutador": r["id"], "codigo": codigo}
    return None


# ----------------------------------------------------------------------------- gestão (só admin)
# assinante = tem comissão que vale. Se a comissão faltar por alguma falha, o próprio pagamento conta.
_ASSINANTES = """
  WITH ass AS (
    SELECT k.parceiro_uid, k.cliente_uid FROM parceiro_comissoes k
      JOIN recrutador_motoqueiros m ON m.uid = k.parceiro_uid
     WHERE k.tipo = 'comissao' AND k.status NOT IN ('estornada', 'cancelada')
    UNION
    SELECT i.parceiro_uid, i.cliente_uid FROM parceiro_indicados i
      JOIN recrutador_motoqueiros m ON m.uid = i.parceiro_uid
      JOIN mp_eventos e ON e.uid = i.cliente_uid AND e.status = 'approved'
     WHERE NOT EXISTS (SELECT 1 FROM parceiro_comissoes k WHERE k.cliente_uid = i.cliente_uid AND k.tipo = 'comissao')
       AND NOT EXISTS (SELECT 1 FROM mp_eventos x WHERE x.payment_id = e.payment_id
                        AND x.status IN ('refunded', 'charged_back'))
  )"""


def painel(conn) -> dict:
    """Tudo o que a gestão mostra da campanha, em poucas consultas (não uma por motoqueiro)."""
    if not tabelas_ok(conn):
        return {"disponivel": False, "recrutadores": []}
    clientes = {str(r["uid"]): int(r["n"]) for r in conn.execute(
        _ASSINANTES + " SELECT parceiro_uid AS uid, COUNT(*) AS n FROM (SELECT parceiro_uid, cliente_uid FROM ass "
        "UNION SELECT i.parceiro_uid, i.cliente_uid FROM parceiro_indicados i "
        "JOIN recrutador_motoqueiros m ON m.uid = i.parceiro_uid) t GROUP BY parceiro_uid").fetchall()}
    assinantes = {str(r["uid"]): r for r in conn.execute(
        _ASSINANTES + " SELECT a.parceiro_uid AS uid, COUNT(*) AS n, "
        "COUNT(*) FILTER (WHERE p.plano = 'assinante' AND p.plano_expira_em > now()) AS ativos, "
        "COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM parceiro_comissoes k WHERE k.cliente_uid = a.cliente_uid "
        " AND k.status = 'retida')) AS em_analise, "
        "COALESCE(SUM((SELECT SUM(e.valor) FROM mp_eventos e WHERE e.uid = a.cliente_uid AND e.status = 'approved' "
        " AND NOT EXISTS (SELECT 1 FROM mp_eventos x WHERE x.payment_id = e.payment_id "
        " AND x.status IN ('refunded', 'charged_back')) "
        # cobrança antiga do cartão foi gravada 2 vezes (fatura e pagamento): conta uma, igual à aba Dinheiro
        " AND NOT (e.topico = 'subscription_authorized_payment' AND EXISTS (SELECT 1 FROM mp_eventos p2 "
        "  WHERE p2.status = 'approved' AND p2.topico = 'payment' AND p2.payment_id = e.raw->'payment'->>'id')))), 0) AS pago "
        "FROM ass a LEFT JOIN profiles p ON p.id = a.cliente_uid GROUP BY a.parceiro_uid").fetchall()}
    por: dict = {}
    for m in conn.execute(
            "SELECT m.uid, m.recrutador_id, m.origem, m.entrou_em, COALESCE(m.cadastrado_em, p.criado_em) AS cadastrado_em, "
            "p.nome, p.status, u.email FROM recrutador_motoqueiros m "
            "LEFT JOIN parceiros p ON p.uid = m.uid LEFT JOIN auth.users u ON u.id = m.uid "
            "ORDER BY COALESCE(m.cadastrado_em, p.criado_em, m.entrou_em) DESC").fetchall():
        uid, a = str(m["uid"]), assinantes.get(str(m["uid"]))
        por.setdefault(m["recrutador_id"], []).append({
            "uid": uid, "nome": m["nome"], "email": m["email"], "status": m["status"], "origem": m["origem"],
            "entrou_em": P._iso(m["entrou_em"]), "cadastrado_em": P._iso(m["cadastrado_em"]),
            "clientes": clientes.get(uid, 0), "assinantes": int(a["n"]) if a else 0,
            "ativos": int(a["ativos"]) if a else 0, "em_analise": int(a["em_analise"]) if a else 0,
            "pago": P._num(a["pago"]) if a else 0.0})
    out = []
    for r in conn.execute("SELECT * FROM recrutadores ORDER BY ativo DESC, criado_em DESC").fetchall():
        todos = por.get(r["id"], [])
        mot = sorted((m for m in todos if m["cadastrado_em"]), key=lambda m: (-m["assinantes"], -m["clientes"]))
        soma = lambda k: sum(m[k] for m in mot)   # noqa: E731
        out.append({
            "id": r["id"], "nome": r["nome"], "codigo": r["codigo"], "ativo": bool(r["ativo"]),
            "link": f"{P._DEP['site']}/parceiros?r={r['codigo']}", "criado_em": P._iso(r["criado_em"]),
            "motoqueiros": mot, "nao_terminaram": [m for m in todos if not m["cadastrado_em"]],
            "total": {"motoqueiros": len(mot), "trouxeram": sum(1 for m in mot if m["clientes"]),
                      "clientes": soma("clientes"), "assinantes": soma("assinantes"), "ativos": soma("ativos"),
                      "em_analise": soma("em_analise"), "pago": round(soma("pago"), 2)}})
    return {"disponivel": True, "recrutadores": out}


def _gestao(conn, authorization):
    quem = P._admin(conn, authorization)
    if not tabelas_ok(conn):
        raise HTTPException(503, "A campanha ainda não foi criada no banco.")
    return quem


@router.post("/admin/recrutadores")
def admin_recrutador_criar(body: dict = Body(...), authorization: str | None = Header(None)):
    """Cria a pessoa e o link dela. O começo do código é o nome, para você reconhecer o link."""
    conn = P._conn()
    try:
        quem, nome = _gestao(conn, authorization), _nome(body)
        base = _limpa(unicodedata.normalize("NFKD", nome.split(" ")[0]).encode("ascii", "ignore").decode())[:8]
        for _ in range(8):
            codigo = base + "".join(secrets.choice(_ALFABETO) for _ in range(4))
            r = conn.execute("INSERT INTO recrutadores (codigo, nome, criado_por) VALUES (?, ?, ?) "
                             "ON CONFLICT (codigo) DO NOTHING RETURNING id", (codigo, nome, quem)).fetchone()
            if r:
                P._log(conn, "recrutador_criado", None, quem=quem, recrutador=r["id"], codigo=codigo, nome=nome)
                return {"ok": True, "id": r["id"], "codigo": codigo}
        raise HTTPException(500, "Não consegui criar o link. Tente de novo.")
    finally:
        conn.close()


@router.post("/admin/recrutadores/{rid}")
def admin_recrutador_mudar(rid: int, body: dict = Body(...), authorization: str | None = Header(None)):
    """Troca o nome ou encerra/reabre o link. O código nunca muda: o link já enviado continua valendo."""
    conn = P._conn()
    try:
        quem = _gestao(conn, authorization)
        r = conn.execute("SELECT nome, ativo FROM recrutadores WHERE id = ?", (rid,)).fetchone()
        if not r:
            raise HTTPException(404, "Pessoa não encontrada")
        nome = _nome(body) if "nome" in body else r["nome"]
        ativo = bool(body["ativo"]) if "ativo" in body else bool(r["ativo"])
        conn.execute("UPDATE recrutadores SET nome = ?, ativo = ? WHERE id = ?", (nome, ativo, rid))
        P._log(conn, "recrutador_mudou", None, quem=quem, recrutador=rid,
               antes={"nome": r["nome"], "ativo": bool(r["ativo"])}, depois={"nome": nome, "ativo": ativo})
        return {"ok": True}
    finally:
        conn.close()


@router.post("/admin/recrutadores/{rid}/motoqueiro")
def admin_recrutador_por_motoqueiro(rid: int, body: dict = Body(...), authorization: str | None = Header(None)):
    """Coloca à mão um parceiro que veio por essa pessoa mas não pelo link. Quem já está com alguém
    não troca. {uid, tirar: true} desfaz, só para quem foi colocado à mão."""
    uid = str(body.get("uid") or "")
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", uid):
        raise HTTPException(400, "Escolha o motoqueiro.")
    conn = P._conn()
    try:
        quem = _gestao(conn, authorization)
        if body.get("tirar"):
            if not conn.execute("DELETE FROM recrutador_motoqueiros WHERE uid = ?::uuid AND recrutador_id = ? "
                                "AND origem = 'manual'", (uid, rid)).rowcount:
                raise HTTPException(409, "Só dá para tirar quem foi colocado à mão.")
            P._log(conn, "recrutador_tirado", uid, quem=quem, recrutador=rid)
            return {"ok": True}
        if not conn.execute("SELECT 1 FROM recrutadores WHERE id = ?", (rid,)).fetchone():
            raise HTTPException(404, "Pessoa não encontrada")
        # quem entrou pelo link de outra pessoa e parou no meio também já tem dono
        if not conn.execute(
                "INSERT INTO recrutador_motoqueiros (uid, recrutador_id, entrou_em, cadastrado_em, origem) "
                "SELECT uid, ?, criado_em, criado_em, 'manual' FROM parceiros WHERE uid = ?::uuid "
                "ON CONFLICT (uid) DO NOTHING", (rid, uid)).rowcount:
            raise HTTPException(409, "Esse motoqueiro já está com outra pessoa ou ainda não é parceiro.")
        P._log(conn, "recrutador_manual", uid, quem=quem, recrutador=rid)
        return {"ok": True}
    finally:
        conn.close()
