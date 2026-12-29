"""Refresh RÁPIDO de preços (só os produtos que JÁ estão no banco) do mercado que não dá a lista por loja.

Hoje é só o Pague Menos: os outros mandam a lista inteira das lojas de Campinas, e quem os
atualiza de 3 em 3 horas é o `coletar.py --leve`. Este reconsulta em LOTE os EANs já
conhecidos — via `fq=alternateIds_Ean` (~40 por requisição) — em poucos minutos, entre as
varreduras completas (`coletar.py superpaguemenos`), que descobrem os produtos novos.

Uso:
    python refrescar.py                    # todo mercado VTEX ativo com "por_loja": false
    python refrescar.py superpaguemenos    # só o(s) slug(s) informados

Robusto: retry+backoff e disjuntor (MercadoIndisponivel) já vêm do coletor VTEX; um
mercado rate-limitado é abortado rápido (mantém o preço antigo, que o app marca como
'há X dias') sem travar os outros.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import load_dotenv

from analise import normalizar
from coletores.base import ItemColeta, MercadoIndisponivel
from coletores.vtex import ESGOTADOS_MAX, ColetorVTEX, _headers
from db import database

RAIZ = Path(__file__).resolve().parent
load_dotenv(RAIZ / ".env")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s | %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("refrescar")

LOTE = 40  # EANs por requisição (janela _to da VTEX é 50)


def refrescar_vtex(conn, cfg: dict, delay: float, contato: str) -> int:
    slug, base = cfg["slug"], cfg["url_base"].rstrip("/")
    row = conn.execute("SELECT id FROM mercados WHERE slug = ?", (slug,)).fetchone()
    if not row:
        return 0
    mid = row["id"]
    eans = [r["ean"] for r in conn.execute("SELECT ean FROM precos_atual WHERE mercado_id = ?", (mid,))]
    if not eans:
        log.info("[%s] sem EANs conhecidos ainda (rode coletar.py antes).", slug)
        return 0
    col = ColetorVTEX(slug=slug, nome=cfg["nome"], url_base=base, delay=delay, contato=contato,
                      **cfg.get("params", {}))
    agora = datetime.now(timezone.utc).isoformat()
    n = 0
    vendendo: set[str] = set()
    esgotados: set[str] = set()
    try:
        with httpx.Client(headers=_headers(contato), timeout=col.timeout, follow_redirects=True) as client:
            for i in range(0, len(eans), LOTE):
                fq = "&".join(f"fq=alternateIds_Ean:{e}" for e in eans[i:i + LOTE])
                r = col._get(client, f"{base}/api/catalog_system/pub/products/search?{fq}&_from=0&_to=49")
                time.sleep(delay)
                if r is None:
                    continue
                try:
                    prods = r.json()
                except ValueError:
                    continue
                lote = []
                for prod in prods:
                    item = col._parse_produto(prod)
                    if not isinstance(item, ItemColeta):
                        continue  # refresh é por EAN conhecido; ignora perecível eventual
                    if item.esgotado:
                        esgotados.add(item.ean)
                        continue
                    vendendo.add(item.ean)
                    medida = normalizar.extrair_medida(item.nome)
                    ppu, _ = normalizar.preco_por_unidade(item.preco, medida)
                    lote.append({"ean": item.ean, "nome": item.nome, "url": item.url,
                                 "preco": item.preco, "preco_por_unidade": ppu,
                                 "so_no_site": item.so_no_site, "preco_de": item.preco_de,
                                 "desconto_pct": item.desconto_pct, "oferta_tipo": item.oferta_tipo})
                # em lote: da nuvem (EUA -> banco em SP) item a item custava ~3 idas por produto
                n += database.gravar_lote_ean(conn, mid, lote, agora)
                if (i // LOTE) % 10 == 0:
                    conn.commit()
        conn.commit()
        esgotados -= vendendo
        if len(esgotados) <= ESGOTADOS_MAX * (len(vendendo) + len(esgotados)):
            fora = database.tirar_esgotados(conn, mid, eans=esgotados)
            if fora:
                log.info("[%s] %d produtos esgotados tirados do app.", slug, fora)
        elif esgotados:
            log.warning("[%s] %d de %d marcados sem estoque: sinal não confiável, não tiro nada.",
                        slug, len(esgotados), len(vendendo) + len(esgotados))
        log.info("[%s] OK: %d de %d preços atualizados.", slug, n, len(eans))
    except MercadoIndisponivel as exc:
        conn.commit()
        log.warning("[%s] abortado (rate-limit) após %d atualizados: %s", slug, n, exc)
    return n


# plataforma -> função de refresh rápido (só os produtos já conhecidos)
REFRESHERS = {
    "vtex": refrescar_vtex,
}


def main(argv: list[str]) -> int:
    delay = float(os.getenv("DELAY_REFRESH", "0.4"))
    contato = os.getenv("CONTATO", "contato@exemplo.com")
    db_path = os.getenv("DB_PATH", "dados/precos.db")
    mercados = json.loads((RAIZ / "config" / "mercados.json").read_text(encoding="utf-8"))["mercados"]

    filtro = set(argv[1:])
    alvos = [m for m in mercados if m.get("ativo") and m.get("plataforma") in REFRESHERS
             and not m.get("params", {}).get("por_loja", True)
             and (not filtro or m["slug"] in filtro)]
    if not alvos:
        log.error("Nenhum mercado com refresh disponível (filtro=%s). Plataformas: %s",
                  filtro or "—", ", ".join(REFRESHERS))
        return 1

    conn = database.conectar(db_path)
    database.inicializar(conn)
    log.info("Refresh rápido de %d mercado(s): %s", len(alvos), ", ".join(m["slug"] for m in alvos))
    total = 0
    vazios: list[str] = []   # mercado com EANs conhecidos mas 0 atualizados -> termina com erro
    for cfg in alvos:
        fn = REFRESHERS[cfg["plataforma"]]
        try:
            n = fn(conn, cfg, delay, contato)
            total += n
            if n == 0:
                log.error("[%s] refresh VAZIO: 0 preços atualizados. Site mudou ou bloqueou?", cfg["slug"])
                vazios.append(cfg["slug"])
        except MercadoIndisponivel as exc:
            conn.commit()
            log.warning("[%s] abortado (rate-limit): %s", cfg["slug"], exc)
        except Exception:  # noqa: BLE001 — um mercado não derruba os outros
            log.exception("[%s] FALHOU no refresh — seguindo.", cfg["slug"])
            vazios.append(cfg["slug"])
    database.rebuild_resumo(conn)
    conn.commit()
    conn.close()
    log.info("Fim do refresh. %d preços atualizados no total.", total)
    if vazios:   # erro => GitHub marca a rodada como falha e avisa por e-mail
        log.error("ATENÇÃO: refresh sem resultado em: %s", ", ".join(vazios))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
