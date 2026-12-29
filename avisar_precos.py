"""Avisa no celular quando algo da lista baixou ou chegou no preço do alerta. No máximo 1 aviso por pessoa por dia.

Roda na nuvem 1x por dia, depois da coleta da manhã (workflow avisos-precos.yml). Só recebe quem ligou as notificações.
Baixou = QUEDA ou mais abaixo do MENOR preço que o app mostrou nos últimos DIAS dias (assim, promoção que vai e volta não
repete o aviso). Esses preços ficam em app_config (avisos_precos): {dia: {item da lista: menor preço}}.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from api import main as app

QUEDA, MIN_REAIS, DIAS = 0.08, 0.30, 7
ERRO_DE_PRECO = 0.70   # "queda" maior que isso é quase sempre erro do site do mercado: não avisa


def menores(conn, itens: list[str]) -> dict[str, float]:
    """O mesmo "menor preço" que a pessoa vê na lista."""
    embalados, out = [e for e in itens if not app._eh_fresco_key(e)], {}
    for i in range(0, len(embalados), 2000):
        out.update({e: rk[0]["preco"] for e, rk in app._rankings_lote(conn, embalados[i:i + 2000]).items() if rk})
    for e in itens:
        if app._eh_fresco_key(e) and (rk := app._ranking_fresco(conn, app._fresco_chave(e))):
            out[e] = rk[0]["preco"]
    return out


def baixou(preco: float, antes: float | None) -> bool:
    return antes is not None and antes * (1 - ERRO_DE_PRECO) <= preco <= antes * (1 - QUEDA) and antes - preco >= MIN_REAIS


def mensagem(itens: list[dict]) -> tuple[str, str, str]:
    """(título, texto, link). Sem dizer o mercado: isso é do PouPou+."""
    brl = lambda v: f"R$ {v:.2f}".replace(".", ",")   # noqa: E731
    itens = sorted(itens, key=lambda i: (not i["alerta"], i["preco"] / (i["antes"] or i["preco"])))
    alertas = sum(i["alerta"] for i in itens)
    titulo = "Chegou no preço que você queria" if alertas else \
        "Baixou na sua lista" if len(itens) == 1 else f"{len(itens)} itens da sua lista baixaram"
    linhas = [f"{i['nome']}: {brl(i['preco'])}" + ("" if i["alerta"] else f" (era {brl(i['antes'])})") for i in itens[:3]]
    if len(itens) > 3:
        linhas.append(f"e mais {len(itens) - 3}")
    so_um = itens[0]["ean"] if len(itens) == 1 and not app._eh_fresco_key(itens[0]["ean"]) else None
    return titulo, "\n".join(linhas), f"/?produto={so_um}" if so_um else "/?lista=1"


def curto(nome: str | None, n: int = 42) -> str:
    nome = " ".join((nome or "Um item").split())
    return nome if len(nome) <= n else nome[:n].rsplit(" ", 1)[0] + "…"


def main(hoje: date | None = None) -> int:
    hoje = hoje or datetime.now(app._FUSO_BR).date()
    conn = app._conn()
    try:
        if conn.execute("SELECT to_regclass('privado.site_vigia') AS t").fetchone()["t"] and \
                conn.execute("SELECT falhas FROM privado.site_vigia").fetchone()["falhas"] >= 2:
            print("Site fora do ar: fica para amanhã.")
            return 0
        r = conn.execute("SELECT valor FROM app_config WHERE chave = 'avisos_precos'").fetchone()
        dias = {d: v for d, v in (json.loads(r["valor"]) if r else {}).items() if d >= (hoje - timedelta(days=DIAS)).isoformat()}
        if hoje.isoformat() in dias:
            print("O aviso de hoje já saiu.")
            return 0
        linhas = conn.execute(
            "SELECT l.user_id::text AS uid, l.ean, COALESCE(p.nome_canonico, l.nome) AS nome, l.preco_alvo, l.alertado_em "
            "FROM lista l LEFT JOIN produtos p ON p.ean = l.ean "
            "WHERE NOT l.comprado AND l.user_id IN (SELECT user_id FROM push_subs) ORDER BY l.user_id, l.criado_em").fetchall()
        antes: dict[str, float] = {}
        for precos in dias.values():
            for e, p in precos.items():
                antes[e] = min(p, antes.get(e, p))
        agora = menores(conn, sorted({ln["ean"] for ln in linhas}))
        avisos: dict[str, list[dict]] = {}
        marcar, soltar = [], []
        for ln in linhas:
            preco, alvo = agora.get(ln["ean"]), ln["preco_alvo"]
            if preco is None:
                continue
            chegou = alvo is not None and preco < alvo
            if chegou and not ln["alertado_em"]:
                marcar.append((ln["uid"], ln["ean"]))
            elif not baixou(preco, antes.get(ln["ean"])):
                if alvo is not None and not chegou and ln["alertado_em"]:
                    soltar.append((ln["uid"], ln["ean"]))   # subiu de novo: da próxima vez que chegar, avisa
                continue
            avisos.setdefault(ln["uid"], []).append({"ean": ln["ean"], "nome": curto(ln["nome"]), "preco": preco,
                                                     "antes": antes.get(ln["ean"]),
                                                     "alerta": chegou and not ln["alertado_em"]})
        dias[hoje.isoformat()] = agora
        with app._transacao(conn):   # anota ANTES de mandar: se cair no meio, ninguém recebe duas vezes
            conn.execute("INSERT INTO app_config (chave, valor) VALUES ('avisos_precos', ?) "
                         "ON CONFLICT (chave) DO UPDATE SET valor = excluded.valor", (json.dumps(dias),))
            for quando, pares in (("now()", marcar), ("NULL", soltar)):
                for uid, ean in pares:
                    conn.execute(f"UPDATE lista SET alertado_em = {quando} WHERE user_id = ? AND ean = ?", (uid, ean))
        pessoas = 0
        for uid, itens in avisos.items():
            titulo, texto, link = mensagem(itens)
            pessoas += app._enviar_push(conn, uid, titulo, texto, url=link, tag="precos") > 0
        print(f"{len(linhas)} itens conferidos, {len(avisos)} pessoas com novidade, {pessoas} avisadas.")   # registro é público
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
