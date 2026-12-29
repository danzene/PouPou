"""Entrypoint da coleta.

Uso:
    python coletar.py                 # roda todos os mercados ativos
    python coletar.py savegnago       # roda só o(s) slug(s) informados
    python coletar.py --listas        # os que mandam a lista inteira das lojas de Campinas (todos menos o Pague Menos)
    python coletar.py --leve          # os mesmos, de 3 em 3 horas: nome, foto e link só do que é novo ou mudou de preço

Garantias:
- Um mercado que falhar (timeout, layout mudou) é logado e NÃO derruba os outros.
- O preço é o das lojas de Campinas, e o que saiu da lista da loja sai do app na mesma rodada.
- Preço sem sentido não entra: fica na lista "em dúvida" da gestão (analise/trava.py).
- `precos` guarda só as mudanças de preço; nada do histórico se apaga.
"""
from __future__ import annotations

import importlib
import json
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from analise import normalizar, trava
from coletores.base import Alvo, Coletor, ItemPerecivel
from db import database

RAIZ = Path(__file__).resolve().parent
load_dotenv(RAIZ / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("coletar")

JUNTOS = int(os.getenv("JUNTOS", "3"))   # mercados coletados ao mesmo tempo
MINIMO_VISTO = 0.7   # lista com menos do que isso do que o app mostrava: algo falhou lá, não tira nada do app


def _carregar_json(caminho: Path) -> dict:
    return json.loads(caminho.read_text(encoding="utf-8"))


def _instanciar(cfg: dict, *, delay: float, timeout: float, max_por_termo: int, contato: str) -> Coletor:
    """Importa a classe de 'modulo:Classe' e instancia com os params do JSON."""
    modulo_nome, _, classe_nome = cfg["classe"].partition(":")
    modulo = importlib.import_module(modulo_nome)
    classe = getattr(modulo, classe_nome)
    return classe(
        slug=cfg["slug"],
        nome=cfg["nome"],
        url_base=cfg["url_base"],
        cidade=cfg.get("cidade"),
        delay=delay,
        timeout=timeout,
        max_por_termo=max_por_termo,
        contato=contato,
        **cfg.get("params", {}),
    )


def _catalogo_ou_sementes(coletor: Coletor, sementes: list[tuple[str, str]], slug: str):
    """Catálogo completo; se não vier NADA (ex.: a árvore de categorias do Tenda dando
    504 do lado deles), cai pros termos-semente — cobre menos produtos, mas o mercado
    não fica dias sem atualizar."""
    vazio = True
    for item in coletor.coletar_catalogo():
        vazio = False
        yield item
    if vazio and not getattr(coletor, "por_loja", False):   # na VTEX, a busca por termo só tem o preço geral, não o daqui
        log.warning("[%s] catálogo completo veio vazio -> caindo pros termos-semente", slug)
        yield from coletor.coletar(sementes)


def _um_por_codigo(conn, itens: list, slug: str) -> list:
    """O mesmo código de barras em anúncios com preços diferentes: fica o anúncio do produto que o app mostra (o Oba
    usa 7891030000000 em Activia, YoPRO e Corpus). Sem nenhum parecido, o código fica de fora."""
    por_ean: dict[str, list] = {}
    for i in itens:
        if not isinstance(i, ItemPerecivel):
            por_ean.setdefault(i.ean, []).append(i)
    repetidos = {e: v for e, v in por_ean.items() if len({round(i.preco, 2) for i in v}) > 1}
    if not repetidos:
        return itens
    nomes = {r["ean"]: r["nome_canonico"] for r in conn.execute(
        f"SELECT ean, nome_canonico FROM produtos WHERE ean IN ({','.join('?' * len(repetidos))})", tuple(repetidos))}
    fora: set[int] = set()
    for ean, anuncios in repetidos.items():
        nota = {id(i): trava.semelhanca(i.nome, nomes.get(ean) or anuncios[0].nome) for i in anuncios}
        melhor = max(nota.values())
        bons = [i for i in anuncios if nota[id(i)] == melhor >= 0.5]
        fica = min(bons, key=lambda i: i.preco) if bons else None
        fora.update(id(i) for i in anuncios if i is not fica)
    log.info("[%s] %d códigos em mais de um anúncio: %d anúncios deixados de fora.", slug, len(repetidos), len(fora))
    return [i for i in itens if id(i) not in fora]


def coletar_mercado(conn, cfg: dict, sementes: list[str], leve: bool = False, **opts) -> tuple[int, int, str | None]:
    """Coleta um mercado. Devolve (produtos vistos, preços que entraram no app, problema ou None)."""
    mercado_id = database.upsert_mercado(
        conn,
        slug=cfg["slug"],
        nome=cfg["nome"],
        url_base=cfg["url_base"],
        plataforma=cfg.get("plataforma"),
        cidade=cfg.get("cidade"),
        ativo=cfg.get("ativo", True),
        logo_url=cfg.get("logo_url"),
        cor_badge=cfg.get("cor_badge"),
        loja_ref=cfg.get("loja_ref"),
    )
    coletor = _instanciar(cfg, **opts)
    coletor.leve = leve
    if hasattr(coletor, "carregar_cache_ean"):   # GPA: EAN dos produtos já conhecidos
        coletor.carregar_cache_ean(conn, mercado_id)
    agora = datetime.now(timezone.utc).isoformat()
    antes = sum(conn.execute(f"SELECT COUNT(*) AS n FROM {t} WHERE mercado_id = ?", (mercado_id,)).fetchone()["n"]
                for t in ("precos_atual", "pereciveis"))

    # Engine de CATÁLOGO COMPLETO (varredura por categoria) quando o coletor suporta;
    # senão, cai no modo antigo por termos-semente. A categoria vem do próprio item.
    if hasattr(coletor, "coletar_catalogo"):
        log.info("[%s] modo: catálogo completo (varredura por categoria)", cfg["slug"])
        fonte = _catalogo_ou_sementes(coletor, sementes, cfg["slug"])
    else:
        log.info("[%s] modo: termos-semente", cfg["slug"])
        fonte = coletor.coletar(sementes)
    de_enfeite: set[float] = set()
    if coletor.lista_inteira:
        fonte = _um_por_codigo(conn, list(fonte), cfg["slug"])
        de_enfeite = trava.enfeites([i.preco for i in fonte])
        if de_enfeite:
            log.warning("[%s] valor repetido demais para ser preço: %s", cfg["slug"], sorted(de_enfeite))

    vistos: set[str] = set()
    vistos_per: set[str] = set()
    n_snapshots = 0
    n_pereciveis = 0
    # Grava EM LOTE (database.gravar_lote_*): item a item eram 3-5 idas ao banco por produto,
    # o que da nuvem (EUA -> Supabase em SP) transformava minutos em horas.
    LOTE = 1000 if coletor.lista_inteira else 200   # a lista já veio toda; por página, grava mais vezes
    buf_ean: list[dict] = []
    buf_per: list[dict] = []

    def descarregar() -> None:
        nonlocal n_snapshots
        n_snapshots += database.gravar_lote_ean(conn, mercado_id, buf_ean, agora, leve=leve, de_enfeite=de_enfeite)
        database.gravar_lote_pereciveis(conn, mercado_id, buf_per, agora)
        buf_ean.clear()
        buf_per.clear()

    def guardar(itens) -> None:
        nonlocal n_pereciveis
        try:
            for item in itens:
                # Item fresco/por peso SEM EAN: vai pra tabela `pereciveis` (cruza por nome).
                if isinstance(item, ItemPerecivel):
                    if item.cod_interno in vistos_per:
                        continue
                    vistos_per.add(item.cod_interno)
                    buf_per.append({
                        "cod_interno": item.cod_interno, "nome": item.nome, "preco": item.preco,
                        "unidade": item.unidade, "imagem_url": item.imagem_url, "url": item.url,
                        "so_no_site": item.so_no_site, "preco_de": item.preco_de,
                        "desconto_pct": item.desconto_pct, "oferta_tipo": item.oferta_tipo,
                    })
                    n_pereciveis += 1
                else:
                    if item.ean in vistos:
                        continue  # 1 snapshot por EAN por rodada
                    vistos.add(item.ean)

                    # Normalização: extrai gramatura do nome -> R$/kg, R$/L ou R$/un.
                    medida = normalizar.extrair_medida(item.nome)
                    ppu, _ = normalizar.preco_por_unidade(item.preco, medida)
                    buf_ean.append({
                        "ean": item.ean, "preco": item.preco, "preco_por_unidade": ppu,
                        "so_no_site": item.so_no_site, "preco_de": item.preco_de,
                        "desconto_pct": item.desconto_pct, "oferta_tipo": item.oferta_tipo,
                        "url": item.url,
                        "produto": (item.nome, item.marca, item.categoria,
                                    medida.unidade if medida else item.unidade,
                                    medida.qtd_base if medida else None, item.imagem_url),
                    })
                if len(buf_ean) + len(buf_per) >= LOTE:
                    descarregar()
        finally:
            descarregar()   # nada do lote se perde se o coletor quebrar no meio
        conn.commit()

    guardar(fonte)
    # o que a loja não vende mais sai do app agora (o histórico fica); volta sozinho quando tiver de novo
    problema = coletor.problema
    fora = getattr(coletor, "esgotados", {}).values()
    eans = {i.ean for i in fora if not isinstance(i, ItemPerecivel)}
    cods = {i.cod_interno for i in fora if isinstance(i, ItemPerecivel)}
    vieram = len(vistos) + len(vistos_per)
    if coletor.completo and vieram >= MINIMO_VISTO * antes:
        sumidos = [Alvo(r["chave"], r["nome"], r["url"], fresco)
                   for fresco, sei in ((False, eans | vistos), (True, cods | vistos_per))
                   for r in database.itens_do_app(conn, mercado_id, fresco, "AND coletado_em < ?", agora)
                   if r["chave"] not in sei]
        respostas = list(coletor.perguntar(sumidos)) if sumidos else []
        ainda = _um_por_codigo(conn, [i for _, i in respostas if i is not None], cfg["slug"])
        if sumidos:
            log.info("[%s] %d itens do app não vieram na lista: a loja confirmou que ainda vende %d.",
                     cfg["slug"], len(sumidos), len(ainda))
        guardar(ainda)
        eans |= {a.chave for a, i in respostas if i is None and not a.fresco}
        cods |= {a.chave for a, i in respostas if i is None and a.fresco}
    elif coletor.completo:
        problema = f"só {vieram} itens à venda, e o app mostrava {antes}"
        coletor.completo = False
    if coletor.completo:
        n_fora = database.tirar_nao_vistos(conn, mercado_id, agora)
    else:
        if coletor.lista_inteira:
            log.warning("[%s] a loja não respondeu tudo (%d itens; o app mostrava %d): só tiro o que ela disse que "
                        "acabou.", cfg["slug"], vieram, antes)
        n_fora = database.tirar_esgotados(conn, mercado_id, eans=eans - vistos, cods=cods - vistos_per)
    if n_fora:
        log.info("[%s] %d itens que a loja não vende mais tirados do app.", cfg["slug"], n_fora)
    if len(vistos) > n_snapshots:
        log.info("[%s] %d preços em dúvida (a gestão mostra).", cfg["slug"], len(vistos) - n_snapshots)
    if n_pereciveis:
        log.info("[%s] + %d perecíveis (frescos/por peso, sem EAN) na tabela à parte.",
                 cfg["slug"], n_pereciveis)
    return len(vistos), n_snapshots, problema


def main(argv: list[str]) -> int:
    delay = float(os.getenv("DELAY_SEGUNDOS", "1.2"))
    timeout = float(os.getenv("TIMEOUT_SEGUNDOS", "20"))
    max_por_termo = int(os.getenv("MAX_POR_TERMO", "50"))
    contato = os.getenv("CONTATO", "contato@exemplo.com")
    db_path = os.getenv("DB_PATH", "dados/precos.db")

    mercados = _carregar_json(RAIZ / "config" / "mercados.json")["mercados"]
    categorias = _carregar_json(RAIZ / "config" / "categorias.json")["categorias"]

    # Semeia a tabela de categorias e monta os pares (termo, categoria_slug).
    # Só categorias disponíveis são coletadas; as "em breve" ficam no banco p/ o front.
    sementes: list[tuple[str, str]] = []
    for cat in categorias:
        if cat.get("disponivel", 1):
            sementes.extend((termo, cat["slug"]) for termo in cat.get("termos", []))

    leve = "--leve" in argv
    filtro = {a for a in argv[1:] if not a.startswith("-")}
    alvos = [
        m for m in mercados
        if m.get("ativo") and m.get("classe") and (not filtro or m["slug"] in filtro)
    ]
    if leve or "--listas" in argv:
        alvos = [m for m in alvos if _instanciar(m, delay=delay, timeout=timeout, max_por_termo=max_por_termo,
                                                 contato=contato).lista_inteira]
    if not alvos:
        log.error("Nenhum mercado ativo/coletável (filtro=%s). Veja config/mercados.json.", filtro or "—")
        return 1

    conn = database.conectar(db_path)
    database.inicializar(conn)
    for cat in categorias:
        database.upsert_categoria(
            conn, slug=cat["slug"], nome=cat["nome"],
            disponivel=bool(cat.get("disponivel", 1)), ordem=cat.get("ordem", 0),
        )
    conn.commit()

    log.info("Coletando %d mercado(s): %s", len(alvos), ", ".join(m["slug"] for m in alvos))
    log.info("%d termos-semente | delay=%.1fs | max/termo=%d", len(sementes), delay, max_por_termo)

    def um(cfg: dict) -> tuple[int, str | None]:
        """Um mercado, com a conexão dele. Devolve (preços no app, problema ou None)."""
        log.info("── %s (%s) ──", cfg["nome"], cfg["plataforma"])
        sua = database.conectar(db_path)
        try:
            n_prod, n_snap, problema = coletar_mercado(
                sua, cfg, sementes, leve=leve,
                delay=delay, timeout=timeout, max_por_termo=max_por_termo, contato=contato,
            )
            log.info("[%s] OK: %d EANs, %d preços no app.", cfg["slug"], n_prod, n_snap)
            return n_snap, "veio vazio: o site mudou ou bloqueou?" if n_prod == 0 else problema
        except Exception:  # noqa: BLE001 — isolamento: um mercado não derruba os outros
            log.exception("[%s] FALHOU — os outros mercados seguem.", cfg["slug"])
            return 0, "falhou"
        finally:
            sua.close()

    # cada mercado é um site diferente: 3 de cada vez não pesa em nenhum. No SQLite (dev), um por vez.
    with ThreadPoolExecutor(JUNTOS if database._pg_dsn() else 1) as pool:
        feitos = list(pool.map(um, alvos))
    total_snap = sum(n for n, _ in feitos)
    problemas = [f"{cfg['slug']}: {p}" for cfg, (_, p) in zip(alvos, feitos) if p]

    database.rebuild_resumo(conn)  # atualiza n_mercados/menor_preco por produto (listagem rápida)
    log.info("Fim. produtos=%d | precos=%d | snapshots nesta rodada=%d",
             database.contar(conn, "produtos"), database.contar(conn, "precos"), total_snap)
    conn.close()
    if problemas:
        # sair com erro faz o GitHub marcar a rodada como FALHA e mandar e-mail pro dono.
        # (O Pague Menos ficou 2 dias sem coletar com o robô dizendo "sucesso" — out/2026.)
        for p in problemas:
            log.error("ATENÇÃO — %s", p)
            print(f"::error::{p}")   # aparece em destaque no resumo da rodada do GitHub
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
