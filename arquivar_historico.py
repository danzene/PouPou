"""Guarda o histórico de preços em arquivos (1 por mês) e confere a cópia com o banco. Não apaga nada do banco.

Uso:  python arquivar_historico.py [pasta]        (padrão: Documentos/PouPou - historico de precos)

Cada precos-AAAA-MM.csv.gz abre no Excel e traz tudo: produto, código de barras, marca, categoria, mercado,
cidade, preço e data. Não há nenhum dado de cliente.
Mês já fechado e conferido não é refeito; o mês atual é refeito a cada vez.

Também guarda uma cópia por dia, em OUTRAS duas pastas, porque têm nome e e-mail de gente e nunca vão junto com os preços:
- Documentos/PouPou - copia dos parceiros: quem cada parceiro e cada motoqueiro da campanha trouxe;
- Documentos/PouPou - copia dos clientes: contas, listas, favoritos e pagamentos dos últimos 30 dias (o plano grátis do
  Supabase não faz cópia). Sem senha, sem CPF e sem dados do cartão.

O vigia dos sites chama isto 1x por dia. Se a internet cair, tenta de novo sozinho por umas 10 horas. Quando tudo dá certo,
anota a hora no banco: a gestão mostra, e checar_saude.py avisa por e-mail se a cópia parar.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import psycopg
from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent
PADRAO = Path.home() / "Documents" / "PouPou - historico de precos"

PRECOS = """SELECT p.id, p.coletado_em AS data, p.ean AS codigo_de_barras, pr.nome_canonico AS produto, pr.marca,
 pr.categoria, pr.unidade, pr.qtd_embalagem AS quantidade, m.nome AS mercado, m.cidade, p.preco,
 p.preco_por_unidade, p.origem, p.mercado_id
 FROM precos_hist p LEFT JOIN produtos pr ON pr.ean = p.ean LEFT JOIN mercados m ON m.id = p.mercado_id
 WHERE p.coletado_em >= '{ini}' AND p.coletado_em < '{fim}' ORDER BY p.coletado_em, p.ean, p.mercado_id"""
FRESCOS = """SELECT h.coletado_em AS data, h.cod_interno AS codigo, h.nome_norm AS produto, m.nome AS mercado, m.cidade,
 h.preco, h.mercado_id FROM pereciveis_hist h LEFT JOIN mercados m ON m.id = h.mercado_id
 WHERE h.coletado_em >= '{ini}' AND h.coletado_em < '{fim}' ORDER BY h.coletado_em, h.mercado_id, h.cod_interno"""
TABELAS = {"precos": ("precos_hist", PRECOS), "frescos": ("pereciveis_hist", FRESCOS)}

# as cópias não levam CPF nem chave Pix de propósito: não são precisos para refazer as contas
PASTA_PARCEIROS = Path.home() / "Documents" / "PouPou - copia dos parceiros"
PARCEIROS = {
    "recrutadores": "SELECT * FROM recrutadores ORDER BY id",
    "recrutador_motoqueiros": "SELECT m.*, u.email FROM recrutador_motoqueiros m LEFT JOIN auth.users u ON u.id = m.uid "
                              "ORDER BY m.entrou_em, m.uid",
    "parceiros": "SELECT p.uid, p.codigo, p.nome, u.email, p.status, p.motivo_status, p.termos_versao, p.aceitou_termos_em, "
                 "p.criado_em FROM parceiros p LEFT JOIN auth.users u ON u.id = p.uid ORDER BY p.criado_em, p.uid",
    "parceiro_indicados": "SELECT * FROM parceiro_indicados ORDER BY vinculado_em, cliente_uid",
    "parceiro_log": "SELECT id, quando, quem, acao, parceiro_uid, detalhe FROM parceiro_log ORDER BY id",
    "parceiro_comissoes": "SELECT id, parceiro_uid, cliente_uid, payment_id, tipo, parcelas, parcela_ini, valor, pago_em, "
                          "libera_em, status, motivo, repasse_id, criado_em FROM parceiro_comissoes ORDER BY id",
    "parceiro_repasses": "SELECT id, parceiro_uid, nome, valor, qtd, status, codigo_pix, fechamento, criado_em, pago_em "
                         "FROM parceiro_repasses ORDER BY id",
    "pagamentos": "SELECT e.payment_id, e.topico, e.status, e.uid, e.plano_alvo, e.valor, e.processado_em FROM mp_eventos e "
                  "WHERE e.uid IN (SELECT cliente_uid FROM parceiro_indicados UNION SELECT cliente_uid FROM parceiro_comissoes) "
                  "ORDER BY e.id",
}

PASTA_CLIENTES = Path.home() / "Documents" / "PouPou - copia dos clientes"
DIAS_CLIENTES = 30   # quem apaga a conta some das cópias nesse prazo (está na página de Privacidade)
CLIENTES = {
    "contas": "SELECT u.email, u.created_at AS conta_criada_em, u.last_sign_in_at AS ultima_entrada, "
              "u.raw_app_meta_data->>'providers' AS entra_com, p.* FROM auth.users u LEFT JOIN profiles p ON p.id = u.id "
              "ORDER BY u.created_at, u.id",
    "listas": "SELECT * FROM lista ORDER BY user_id, criado_em, ean",
    "favoritos": "SELECT * FROM favoritos ORDER BY user_id, ordem, mercado_slug",
    "pagamentos": "SELECT id, payment_id, topico, status, uid, plano_alvo, valor, processado_em FROM mp_eventos ORDER BY id",
}


def copia_dia(conn, pasta, prefixo, tabelas, dias=None):
    """Um .zip por dia com uma planilha por tabela. Lê de volta e confere com o banco antes de valer.
    Com `dias`, apaga da pasta as cópias mais velhas que isso, e só depois de a de hoje estar pronta."""
    pasta.mkdir(parents=True, exist_ok=True)
    final = pasta / f"{prefixo}-{datetime.now():%Y-%m-%d}.zip"
    parcial, n = final.with_suffix(".parcial"), {}
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        with zipfile.ZipFile(parcial, "w", zipfile.ZIP_DEFLATED) as z:
            for nome, sql in tabelas.items():
                if nome.startswith(("parceiro", "recrutador")) and \
                        conn.execute("SELECT to_regclass(%s)", (f"public.{nome}",)).fetchone()[0] is None:
                    continue   # tabela ainda não criada
                n[nome] = conn.execute(f"SELECT count(*) FROM ({sql}) t").fetchone()[0]
                with conn.cursor().copy(f"COPY ({sql}) TO STDOUT WITH (FORMAT csv, HEADER, DELIMITER ';')") as c:
                    z.writestr(f"{nome}.csv", b"\xef\xbb\xbf" + b"".join(bytes(b) for b in c))
    with zipfile.ZipFile(parcial) as z:
        lido = {nome: sum(1 for _ in csv.DictReader(io.TextIOWrapper(z.open(f"{nome}.csv"), "utf-8-sig", newline=""), delimiter=";"))
                for nome in n}
    if lido != n:
        parcial.unlink()
        raise RuntimeError(f"banco {n}, arquivo {lido}")
    os.replace(parcial, final)
    print(f"{final.name}: {n}, conferido")
    if dias:
        corte = f"{prefixo}-{datetime.now() - timedelta(days=dias):%Y-%m-%d}.zip"
        for velha in pasta.glob(f"{prefixo}-????-??-??.zip"):
            if velha.name < corte:
                velha.unlink()


def meses(conn, tabela):
    return [r[0] for r in conn.execute(
        f"SELECT DISTINCT substr(coletado_em, 1, 7) FROM {tabela} ORDER BY 1").fetchall()]


def prox(mes):
    a, m = map(int, mes.split("-"))
    return f"{a + m // 12}-{m % 12 + 1:02d}"


def le_arquivo(arq):
    """(registros, soma dos preços) lidos de volta do arquivo: prova que ele abre e está inteiro."""
    n, soma = 0, Decimal(0)
    with gzip.open(arq, "rt", encoding="utf-8-sig", newline="") as f:
        for linha in csv.DictReader(f, delimiter=";"):
            n += 1
            soma += Decimal(linha["preco"])
    return n, soma


def arquiva(conn, nome, mes, pasta):
    tabela, sql = TABELAS[nome]
    faixa = dict(ini=mes, fim=prox(mes))
    final = pasta / f"{nome}-{mes}.csv.gz"
    parcial = final.with_suffix(".parcial")
    with conn.transaction():   # o arquivo e a conferência enxergam o banco no mesmo instante
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        n, soma = conn.execute(f"SELECT count(*), coalesce(sum(preco::text::numeric), 0) FROM {tabela} "
                               f"WHERE coletado_em >= '{mes}' AND coletado_em < '{prox(mes)}'").fetchone()
        with gzip.open(parcial, "wb", compresslevel=9) as f:
            f.write(b"\xef\xbb\xbf")   # o Excel reconhece os acentos
            with conn.cursor().copy(f"COPY ({sql.format(**faixa)}) TO STDOUT WITH (FORMAT csv, HEADER, DELIMITER ';')") as c:
                for bloco in c:
                    f.write(bloco)
    lido = le_arquivo(parcial)
    if lido != (n, soma):
        parcial.unlink()
        raise RuntimeError(f"{nome} {mes}: banco {n}/{soma}, arquivo {lido}. Nada foi trocado")
    os.replace(parcial, final)
    return {"registros": n, "soma": str(soma), "sha256": hashlib.sha256(final.read_bytes()).hexdigest(),
            "conferido_em": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def main(esperas=(0, 10, 30, 60, 180, 360)):   # minutos
    load_dotenv(RAIZ / ".env")
    sys.stdout.reconfigure(encoding="utf-8")
    for i, espera in enumerate(esperas):
        time.sleep(espera * 60)
        try:
            copia_tudo()
            return 0
        except Exception as e:  # noqa: BLE001 — internet caiu, banco fora do ar, disco cheio…
            falta = f"tento de novo em {esperas[i + 1]} min" if i + 1 < len(esperas) else "fica para amanhã"
            print(f"ERRO {datetime.now():%d/%m %H:%M}: {e}. {falta}", flush=True)
    return 1


def copia_tudo():
    pasta = Path(sys.argv[1]) if len(sys.argv) > 1 else PADRAO
    pasta.mkdir(parents=True, exist_ok=True)
    indice = pasta / "conferencia.json"
    feito = json.loads(indice.read_text("utf-8")) if indice.exists() else {}
    agora = datetime.now(timezone.utc).strftime("%Y-%m")
    conn, erros = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, prepare_threshold=None), []
    for destino, prefixo, tabelas, dias in ((PASTA_PARCEIROS, "parceiros", PARCEIROS, None),
                                            (PASTA_CLIENTES, "clientes", CLIENTES, DIAS_CLIENTES)):
        try:
            copia_dia(conn, destino, prefixo, tabelas, dias)
        except Exception as e:  # noqa: BLE001 — as outras cópias seguem de qualquer jeito
            erros.append(f"cópia de {prefixo}: {e}")
    for nome, (tabela, _) in TABELAS.items():
        for mes in meses(conn, tabela):
            chave, arq = f"{nome}-{mes}", pasta / f"{nome}-{mes}.csv.gz"
            # fechado = copiado depois que o mês acabou. Nunca refaz: depois da limpeza o banco tem menos que o arquivo
            if chave in feito and feito[chave]["conferido_em"][:7] > mes and arq.exists():
                continue
            feito[chave] = arquiva(conn, nome, mes, pasta)
            indice.write_text(json.dumps(feito, indent=1, ensure_ascii=False), "utf-8")
            print(f"{arq.name}: {feito[chave]['registros']} registros, {arq.stat().st_size / 1e6:.1f} MB, conferido")
    if not erros:
        conn.execute("INSERT INTO app_config (chave, valor) VALUES ('copia_pc', %s) ON CONFLICT (chave) DO UPDATE SET "
                     "valor = EXCLUDED.valor", (datetime.now(timezone.utc).isoformat(timespec="seconds"),))
    conn.close()
    if erros:
        raise RuntimeError("; ".join(erros))


if __name__ == "__main__":
    sys.exit(main())
