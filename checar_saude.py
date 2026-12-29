"""Vigia da saúde da coleta: termina com ERRO se algum mercado ativo parou de atualizar.

Roda 1x/dia na nuvem (workflow saude-coleta.yml, disparado pelo pg_cron). Saindo com
erro, o GitHub marca a rodada como falha e manda e-mail pro dono do repositório — assim
um mercado nunca mais fica dias parado sem ninguém saber (o Pague Menos trocou de site
em out/2026 e ficou ~2 dias em 0% com todos os robôs dizendo "sucesso").

Alarme, por mercado ativo de config/mercados.json:
- nenhum preço no banco;
- última coleta há mais de MAX_HORAS (30h: toda coleta roda ao menos 1x/dia);
- banco passando de AVISO_MB (aviso antecipado do limite do Supabase);
- cópia de segurança no PC (arquivar_historico.py) parada há 3 dias ou mais: avisa a cada 3 dias;
- menos de MIN_PCT (50%) do catálogo vivo (visto em 7 dias) confirmado nas últimas 24h —
  a mesma conta da "saúde da coleta" do /gestao.

Uso:
    python checar_saude.py
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

from db import database

RAIZ = Path(__file__).resolve().parent
load_dotenv(RAIZ / ".env")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s | %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("saude")

MAX_HORAS = 30
MIN_PCT = 50
LIMITE_MB = 500   # plano grátis do Supabase (soma dos bancos da organização)
AVISO_MB = 380    # avisa muito antes de encostar no limite


def main() -> int:
    mercados = json.loads((RAIZ / "config" / "mercados.json").read_text(encoding="utf-8"))["mercados"]
    ativos = {m["slug"]: m["nome"] for m in mercados if m.get("ativo") and m.get("classe")}
    agora = datetime.now(timezone.utc)
    c24 = (agora - timedelta(hours=24)).isoformat()
    c7d = (agora - timedelta(days=7)).isoformat()

    conn = database.conectar()
    hist = []   # (dia, slug, pct, horas, n_no_site) -> histórico do painel /gestao
    dia = (agora - timedelta(hours=3)).date().isoformat()   # dia de Brasília
    rows = {r["slug"]: r for r in conn.execute(
        """SELECT m.slug,
                  SUM(CASE WHEN pa.coletado_em >= ? THEN 1 ELSE 0 END) AS frescos_24h,
                  SUM(CASE WHEN pa.coletado_em >= ? THEN 1 ELSE 0 END) AS vistos_7d,
                  MAX(pa.coletado_em) AS ultima
           FROM mercados m LEFT JOIN precos_atual pa ON pa.mercado_id = m.id
           GROUP BY m.slug""", (c24, c7d)).fetchall()}

    problemas = []
    for slug, nome in ativos.items():
        r = rows.get(slug)
        ultima = r["ultima"] if r else None
        if not ultima:
            problemas.append(f"{nome}: nenhum preço no banco")
            hist.append((dia, slug, 0, None, 0))
            continue
        horas = (agora - datetime.fromisoformat(str(ultima))).total_seconds() / 3600
        f, v = (r["frescos_24h"] or 0), (r["vistos_7d"] or 0)
        pct = round(100 * f / v) if v else 0
        log.info("%-18s %3d%% atualizado em 24h | última coleta há %.0fh", nome, pct, horas)
        hist.append((dia, slug, pct, round(horas, 1), v))
        if horas > MAX_HORAS:
            problemas.append(f"{nome}: sem coleta há {horas:.0f}h")
        elif pct < MIN_PCT:
            problemas.append(f"{nome}: só {pct}% atualizado em 24h")

    try:   # tamanho do banco: passar do limite faz o Supabase bloquear o app
        mb = round(conn.execute("SELECT sum(pg_database_size(datname)) / 1048576.0 AS mb FROM pg_database").fetchone()["mb"])
        log.info("banco: %d MB de %d MB", mb, LIMITE_MB)
        if mb >= AVISO_MB:
            problemas.append(f"Banco com {mb} MB (limite grátis: {LIMITE_MB} MB): reduzir ou planejar o plano pago")
    except Exception:  # noqa: BLE001
        log.exception("não consegui ver o tamanho do banco (segue)")

    try:
        r = conn.execute("SELECT valor FROM app_config WHERE chave = 'copia_pc'").fetchone()
        parada = (agora - datetime.fromisoformat(r["valor"])).days if r else 0
        log.info("cópia de segurança no PC: %s", r["valor"] if r else "ainda não começou")
        if parada >= 3 and parada % 3 == 0:
            problemas.append(f"Cópia de segurança no PC parada há {parada} dias (o PC está ligado e com internet?)")
    except Exception:  # noqa: BLE001
        log.exception("não consegui ver a cópia de segurança (segue)")

    try:
        database.garantir_painel(conn)
        conn.executemany(
            "INSERT INTO saude_hist (dia, slug, pct, horas, n_no_site) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (dia, slug) DO UPDATE SET pct = excluded.pct, horas = excluded.horas, "
            "n_no_site = excluded.n_no_site", hist)
        conn.commit()
    except Exception:  # noqa: BLE001 — histórico é extra; o alarme não pode depender dele
        log.exception("não consegui gravar o histórico da saúde (segue)")
    finally:
        conn.close()

    if problemas:
        for p in problemas:
            log.error("ALERTA — %s", p)
            print(f"::error::{p}")   # aparece em destaque no resumo da rodada do GitHub
        return 1
    log.info("Tudo certo: %d mercados ativos atualizados.", len(ativos))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
