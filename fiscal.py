"""Fiscal dos preços: todo dia confere na loja uma amostra do que o app mostra.

A coleta lê a lista inteira de cada loja; o fiscal sorteia produtos DO APP e pergunta um por um, por outro
caminho (o método `perguntar` de cada coletor): no carrinho da loja de Campinas, na página do produto ou na
busca. Assim ele vê o que a coleta não vê de si mesma: loja errada, código trocado, preço velho, produto que
acabou. O que está errado é acertado na hora, e o resultado aparece na gestão.

Termina com ERRO (o GitHub manda e-mail) se um mercado ficar abaixo de META ou não responder.

Uso:
    python fiscal.py                 # todos os mercados ativos
    python fiscal.py savegnago       # só o(s) informado(s)
    python fiscal.py --so-ver        # não grava nem corrige nada
"""
from __future__ import annotations

import json
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from analise import normalizar, trava
from coletar import RAIZ, _carregar_json, _instanciar
from coletores.base import Alvo, ItemPerecivel
from db import database

log = logging.getLogger("fiscal")

AMOSTRA = 120          # produtos com código de barras por mercado
AMOSTRA_FRESCOS = 30
META = 95              # % certo; abaixo disso, avisa
MIN_RESPOSTAS = 0.5    # a loja respondeu menos da metade: o fiscal não viu nada, e isso também é problema
EXEMPLOS = 20
MERCADOS_JUNTOS = 4


def _sortear(conn, mercado_id: int) -> list[tuple[Alvo, float, str]]:
    """[(alvo, preço no app, visto em)]"""
    return [(Alvo(r["chave"], r["nome"], r["url"], fresco), float(r["preco"]), r["coletado_em"])
            for fresco, n in ((False, AMOSTRA), (True, AMOSTRA_FRESCOS))
            for r in database.itens_do_app(conn, mercado_id, fresco, "ORDER BY random() LIMIT ?", n)]


def _corrigir(conn, mercado_id: int, errados: list, sumidos: list[Alvo], agora: str) -> None:
    """Põe no app o que a loja acabou de responder, pela mesma porta da coleta (com a trava)."""
    frescos = [it for a, it in errados if isinstance(it, ItemPerecivel)]
    lote = []
    for a, it in errados:
        if isinstance(it, ItemPerecivel):
            continue
        ppu, _ = normalizar.preco_por_unidade(it.preco, normalizar.extrair_medida(it.nome))
        lote.append({"ean": a.chave, "preco": it.preco, "preco_por_unidade": ppu, "nome": it.nome, "url": it.url,
                     "so_no_site": it.so_no_site, "preco_de": it.preco_de, "desconto_pct": it.desconto_pct,
                     "oferta_tipo": it.oferta_tipo})
    database.gravar_lote_ean(conn, mercado_id, lote, agora)
    database.gravar_lote_pereciveis(conn, mercado_id, [
        {c: getattr(it, c) for c in ("cod_interno", "nome", "preco", "unidade", "imagem_url", "url", "so_no_site",
                                     "preco_de", "desconto_pct", "oferta_tipo")} for it in frescos], agora)
    database.tirar_esgotados(conn, mercado_id, eans=[a.chave for a in sumidos if not a.fresco],
                             cods=[a.chave for a in sumidos if a.fresco])


def conferir(cfg: dict, so_ver: bool) -> str | None:
    """Confere um mercado. Devolve o problema, ou None se está tudo certo."""
    conn = database.conectar()
    try:
        r = conn.execute("SELECT id FROM mercados WHERE slug = ? AND ativo = 1", (cfg["slug"],)).fetchone()
        sorteio = _sortear(conn, r["id"]) if r else []
        if not sorteio:
            return None      # desligado na gestão ou sem preço nenhum: quem avisa é o checar_saude.py
        coletor = _instanciar(cfg, delay=float(os.getenv("DELAY_FISCAL", "0.15")), timeout=30, max_por_termo=50,
                              contato=os.getenv("CONTATO", "contato@exemplo.com"))
        no_app = {a.chave: (preco, visto) for a, preco, visto in sorteio}
        certos, errados, sumidos, erros = 0, [], [], []
        agora = datetime.now(timezone.utc)
        respostas: dict[str, list] = {}
        for alvo, item in coletor.perguntar([a for a, _, _ in sorteio]):
            respostas.setdefault(alvo.chave, []).append((alvo, item))
        for anuncios in respostas.values():
            # o mesmo código pode estar em mais de um anúncio: vale o que tem o nome do produto (e o mais barato deles)
            alvo = anuncios[0][0]
            item = max((i for _, i in anuncios if i is not None), default=None,
                       key=lambda i: (round(trava.semelhanca(i.nome, alvo.nome), 2), -i.preco))
            preco, visto = no_app[alvo.chave]
            if item is not None and abs(item.preco - preco) <= 0.02:
                certos += 1
                continue
            sumidos.append(alvo) if item is None else errados.append((alvo, item))
            erros.append({"nome": alvo.nome, "app": preco, "loja": item and item.preco, "url": alvo.url,
                          "horas": round((agora - datetime.fromisoformat(visto)).total_seconds() / 3600, 1)})
        conferidos = certos + len(erros)
        pct = 100 * certos / conferidos if conferidos else 0
        log.info("%-18s %5.1f%% certo: %d de %d (%d com outro preço, %d que a loja não vende; %d sem resposta)",
                 cfg["nome"], pct, certos, conferidos, len(errados), len(sumidos), len(sorteio) - conferidos)
        for e in erros[:EXEMPLOS]:
            log.info("    %s | app %.2f | loja %s | visto há %.1f h", e["nome"][:60], e["app"],
                     "não vende" if e["loja"] is None else f"{e['loja']:.2f}", e["horas"])
        if not so_ver:
            conn.execute("""
                INSERT INTO privado.fiscal_precos (dia, mercado_id, conferidos, certos, nao_vende, sem_resposta, erros)
                VALUES (?, ?, ?, ?, ?, ?, ?::jsonb)
                ON CONFLICT (dia, mercado_id) DO UPDATE SET quando = now(), conferidos = excluded.conferidos,
                    certos = excluded.certos, nao_vende = excluded.nao_vende, sem_resposta = excluded.sem_resposta,
                    erros = excluded.erros""",
                ((agora - timedelta(hours=3)).date(), r["id"], conferidos, certos, len(sumidos),
                 len(sorteio) - conferidos, json.dumps(erros[:EXEMPLOS], ensure_ascii=False)))
            _corrigir(conn, r["id"], errados, sumidos, agora.isoformat())
        if conferidos < MIN_RESPOSTAS * len(sorteio):
            return f"{cfg['nome']}: a loja só respondeu {conferidos} de {len(sorteio)} perguntas do fiscal"
        return f"{cfg['nome']}: só {pct:.0f}% dos preços conferidos estavam certos" if pct < META else None
    except Exception:  # noqa: BLE001 — um mercado não derruba os outros
        log.exception("[%s] o fiscal falhou", cfg["slug"])
        return f"{cfg['nome']}: o fiscal falhou"
    finally:
        conn.close()


def main(argv: list[str]) -> int:
    so_ver = "--so-ver" in argv
    filtro = {a for a in argv[1:] if not a.startswith("-")}
    alvos = [m for m in _carregar_json(RAIZ / "config" / "mercados.json")["mercados"]
             if m.get("ativo") and m.get("classe") and (not filtro or m["slug"] in filtro)]
    with ThreadPoolExecutor(MERCADOS_JUNTOS) as pool:
        problemas = [p for p in pool.map(lambda m: conferir(m, so_ver), alvos) if p]
    if not so_ver:
        conn = database.conectar()
        database.rebuild_resumo(conn)
        conn.close()
    for p in problemas:
        log.error("ALERTA — %s", p)
        print(f"::error::{p}")   # aparece em destaque no resumo da rodada do GitHub
    return 1 if problemas else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
