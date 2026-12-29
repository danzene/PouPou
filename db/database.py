"""Conexão e helpers de acesso ao SQLite.

Regras de ouro:
- `produtos` é upsert por EAN (nome canônico = o mais longo/completo observado).
- `mercados` é upsert por slug.
- `precos` é APPEND-ONLY: cada coleta grava um novo snapshot; nunca sobrescreve.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path

from analise import trava

RAIZ = Path(__file__).resolve().parent.parent
SCHEMA_SQL = Path(__file__).resolve().parent / "schema.sql"


def _pg_dsn() -> str:
    """Se DATABASE_URL estiver setada, o app usa Postgres (Supabase); senão, SQLite local."""
    return os.getenv("DATABASE_URL", "").strip()


def tabela_historico() -> str:
    """De onde ler o histórico de preços: no Postgres, precos_hist junta os recentes com os antigos compactados."""
    return "precos_hist" if _pg_dsn() else "precos"


# Ficam guardados no histórico, mas não entram em gráfico nem em média:
# - o Savegnago põe R$ 9,50 em tudo que acabou, até em uísque de R$ 799 (29/12/2026: 808 dos 810 produtos a esse preço
#   estavam sem estoque na loja);
# - até SPANI_DE_CAMPINAS, os preços do Spani eram os da loja de Volta Redonda (RJ), para quem leva 6.
SPANI_DE_CAMPINAS = "2026-12-29T12"
SEM_PRECO_FALSO = (
    "NOT (preco = 9.5 AND mercado_id = (SELECT id FROM mercados WHERE slug = 'savegnago')) AND "
    f"NOT (coletado_em < '{SPANI_DE_CAMPINAS}' AND mercado_id = (SELECT id FROM mercados WHERE slug = 'spani'))")


class _PgConn:
    """Deixa o código que fala 'SQLite' (placeholders '?', row['coluna'], conn.execute)
    rodar sobre Postgres/Supabase SEM reescrever as queries. Traduz '?'->'%s' (escapando
    '%' literais antes) e devolve linhas como dict. autocommit=True: robusto pros coletores
    (um erro num item não envenena a transação dos próximos)."""

    def __init__(self, dsn: str) -> None:
        import psycopg
        from psycopg.rows import dict_row
        # prepare_threshold=None: compatível com o pooler de transação do Supabase (pgbouncer).
        # connect_timeout: falha rápido (10s) em vez de pendurar o request/boot indefinidamente
        # se o banco não responder (ex.: rede do host novo ainda não resolveu a rota).
        self._c = psycopg.connect(dsn, autocommit=True, row_factory=dict_row,
                                  prepare_threshold=None, connect_timeout=10,
                                  keepalives_idle=30, keepalives_interval=10, keepalives_count=3)
        # inclui 'extensions' no path pra achar unaccent() (Supabase instala extensões lá).
        try:
            self._c.execute("SET search_path TO public, extensions")
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _q(sql: str) -> str:
        return sql.replace("%", "%%").replace("?", "%s")

    @staticmethod
    def _insiste(faz):
        """Duas coletas mexendo nos mesmos produtos podem se travar: o Postgres desfaz uma delas, que tenta de novo."""
        from psycopg.errors import DeadlockDetected
        for vez in range(3):
            try:
                return faz()
            except DeadlockDetected:
                if vez == 2:
                    raise
                time.sleep(1 + vez)

    def execute(self, sql, params=()):
        return self._insiste(lambda: self._c.execute(self._q(sql), params))

    def executemany(self, sql, seq):
        linhas = list(seq)
        cur = self._c.cursor()
        self._insiste(lambda: cur.executemany(self._q(sql), linhas))
        return cur

    def commit(self):
        pass  # autocommit=True já efetiva cada statement

    def rollback(self):
        try:
            self._c.rollback()
        except Exception:  # noqa: BLE001
            pass

    def cursor(self):
        return self._c.cursor()

    def close(self):
        try:
            self._c.close()
        except Exception:  # noqa: BLE001
            pass


class _PgConnReusada(_PgConn):
    """Conexão emprestada do estoque da API: o close() DEVOLVE em vez de desligar. Abrir uma conexão
    nova custa ~8 idas ao banco (perto de 1 s com o servidor fora do Brasil). Cada pedido recebe um
    objeto novo, então um close() repetido não devolve a mesma conexão duas vezes."""
    _livres: list = []          # [(conexão, quando foi devolvida)]
    _trava = threading.Lock()
    MAX_LIVRES = 4              # o pooler do Supabase divide as vagas com os coletores
    _vagas = threading.BoundedSemaphore(8)   # o pooler recusa a 16ª conexão: melhor esperar a vez
    ESPERA_S = 15
    CONFERE_S = 20              # parada há mais que isso: testa antes de usar
    VENCE_S = 240               # parada há mais que isso: descarta

    def __init__(self, dsn: str) -> None:
        self._c = None
        self._tem_vaga = self._vagas.acquire(timeout=self.ESPERA_S)   # sem vaga a tempo: tenta assim mesmo
        try:
            self._pega(dsn)
        except BaseException:
            self._solta_vaga()
            raise

    def _solta_vaga(self) -> None:
        if self._tem_vaga:
            self._tem_vaga = False
            self._vagas.release()

    def _pega(self, dsn: str) -> None:
        while True:
            with self._trava:
                item = self._livres.pop() if self._livres else None
            if item is None:
                _PgConn.__init__(self, dsn)
                return
            c, quando = item
            parada = time.monotonic() - quando
            try:
                if parada < self.VENCE_S:
                    if parada > self.CONFERE_S:
                        c.execute("SELECT 1")
                    self._c = c
                    return
            except Exception:  # noqa: BLE001
                pass
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass

    def close(self):
        c, self._c = self._c, None
        if c is None:
            return
        try:
            from psycopg.pq import TransactionStatus
            if not c.closed and c.info.transaction_status == TransactionStatus.IDLE:
                with self._trava:
                    if len(self._livres) < self.MAX_LIVRES:
                        self._livres.append((c, time.monotonic()))
                        return
            c.close()
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._solta_vaga()


def conectar_api(db_path: str | Path = "dados/precos.db"):
    """Como conectar(), mas no Postgres reaproveita conexões abertas. Só a API usa."""
    dsn = _pg_dsn()
    return _PgConnReusada(dsn) if dsn else conectar(db_path)


def conectar(db_path: str | Path = "dados/precos.db"):
    """Postgres (Supabase) se DATABASE_URL estiver setada; senão, SQLite local (dev)."""
    dsn = _pg_dsn()
    if dsn:
        return _PgConn(dsn)
    db_path = Path(db_path)
    if not db_path.is_absolute():
        db_path = RAIZ / db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")     # leitor não trava durante a coleta
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def inicializar(conn) -> None:
    """Cria tabelas/índices e migra colunas (SQLite). No Postgres o schema já foi aplicado
    via supabase/*.sql, então aqui é no-op."""
    if _pg_dsn():
        return
    conn.executescript(SCHEMA_SQL.read_text(encoding="utf-8"))
    _migrar(conn)
    conn.commit()


def _migrar(conn: sqlite3.Connection) -> None:
    """Adiciona colunas novas a bancos antigos (idempotente). CREATE TABLE IF NOT
    EXISTS não altera tabelas já criadas, então garantimos as colunas aqui."""
    faltantes = {
        "mercados": {"logo_url": "TEXT", "cor_badge": "TEXT", "loja_ref": "TEXT"},
        "produtos": {"categoria": "TEXT", "n_mercados": "INTEGER DEFAULT 0", "menor_preco": "REAL"},
        "lista": {"quantidade": "REAL DEFAULT 1", "comprado": "INTEGER DEFAULT 0",
                  "nome": "TEXT"},
        "pereciveis": {"categoria": "TEXT", "so_no_site": "INTEGER DEFAULT 0",
                       "preco_de": "REAL", "desconto_pct": "INTEGER", "oferta_tipo": "TEXT"},
        "precos_atual": {"so_no_site": "INTEGER DEFAULT 0", "preco_de": "REAL",
                         "desconto_pct": "INTEGER", "oferta_tipo": "TEXT"},
    }
    for tabela, colunas in faltantes.items():
        existentes = {r["name"] for r in conn.execute(f"PRAGMA table_info({tabela})")}
        if not existentes:
            continue  # tabela ainda não existe (schema.sql já a cria com a coluna)
        for col, tipo in colunas.items():
            if col not in existentes:
                conn.execute(f"ALTER TABLE {tabela} ADD COLUMN {col} {tipo}")
    # índices que dependem de colunas garantidas acima (criados só após o ALTER)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_produtos_cat_nmerc ON produtos(categoria, n_mercados)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pereciveis_cat ON pereciveis(categoria)")


def upsert_categoria(
    conn: sqlite3.Connection, *, slug: str, nome: str, disponivel: bool, ordem: int
) -> None:
    conn.execute(
        """
        INSERT INTO categorias (slug, nome, disponivel, ordem)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(slug) DO UPDATE SET
            nome = excluded.nome, disponivel = excluded.disponivel, ordem = excluded.ordem
        """,
        (slug, nome, 1 if disponivel else 0, ordem),
    )


def upsert_mercado(
    conn: sqlite3.Connection,
    *,
    slug: str,
    nome: str,
    url_base: str,
    plataforma: str | None,
    cidade: str | None,
    ativo: bool = True,
    logo_url: str | None = None,
    cor_badge: str | None = None,
    loja_ref: str | None = None,
) -> int:
    """Insere/atualiza um mercado e devolve seu id. `ativo` só vale na criação: depois quem
    liga e desliga é a gestão (a coleta religava o mercado que o dono tinha desligado)."""
    conn.execute(
        """
        INSERT INTO mercados (slug, nome, url_base, plataforma, cidade, ativo,
                              logo_url, cor_badge, loja_ref)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(slug) DO UPDATE SET
            nome = excluded.nome,
            url_base = excluded.url_base,
            plataforma = excluded.plataforma,
            cidade = excluded.cidade,
            logo_url = excluded.logo_url,
            cor_badge = excluded.cor_badge,
            loja_ref = excluded.loja_ref
        """,
        (slug, nome, url_base, plataforma, cidade, 1 if ativo else 0,
         logo_url, cor_badge, loja_ref),
    )
    conn.commit()
    row = conn.execute("SELECT id FROM mercados WHERE slug = ?", (slug,)).fetchone()
    return int(row["id"])


def _prefixo_foto(url: str | None) -> str:
    """'https://host/' + '%' da foto (pra regra 'mesmo mercado mandou foto nova' do upsert)."""
    m = re.match(r"^(https?://[^/]+/)", url or "")
    return (m.group(1) + "%") if m else ""


# SQL compartilhado entre a gravação item a item e a gravação EM LOTE (gravar_lote_*).
_SQL_UPSERT_PRODUTO = """
        INSERT INTO produtos (ean, nome_canonico, marca, categoria, unidade, qtd_embalagem, imagem_url)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(ean) DO UPDATE SET
            nome_canonico = CASE
                WHEN excluded.nome_canonico IS NOT NULL
                     AND length(COALESCE(excluded.nome_canonico, '')) > length(COALESCE(produtos.nome_canonico, ''))
                THEN excluded.nome_canonico
                ELSE produtos.nome_canonico
            END,
            marca         = COALESCE(produtos.marca, excluded.marca),
            categoria     = COALESCE(produtos.categoria, excluded.categoria),
            -- unidade e quantidade andam juntas (a de um mercado com a do outro dava "10 kg" em caixa de 10 cápsulas)
            unidade       = CASE WHEN produtos.qtd_embalagem IS NULL THEN COALESCE(excluded.unidade, produtos.unidade)
                                 ELSE COALESCE(produtos.unidade, excluded.unidade) END,
            qtd_embalagem = COALESCE(produtos.qtd_embalagem, excluded.qtd_embalagem),
            imagem_url    = CASE
                -- o MESMO mercado mandou foto nova (ele troca/apaga a antiga: a do Savegnago
                -- dava 404 desde out/2026) -> fica a nova. Foto de outro mercado não troca.
                WHEN excluded.imagem_url IS NOT NULL AND (produtos.imagem_url LIKE ?
                     OR produtos.imagem_url LIKE 'https://static-images.gpa.digital/%'   -- host antigo do GPA, saiu do ar
                     OR produtos.imagem_url LIKE 'https://io.convertiez.com.br/%'        -- site antigo do Pague Menos
                     OR produtos.imagem_url LIKE '%/None')                              -- Convertiez sem foto (Pague Menos antigo)
                THEN excluded.imagem_url
                ELSE COALESCE(produtos.imagem_url, excluded.imagem_url)
            END
        """
_SQL_INSERT_PRECO_HIST = """
            INSERT INTO precos (ean, mercado_id, preco, preco_por_unidade, origem, coletado_em)
            VALUES (?, ?, ?, ?, ?, ?)
            """
_SQL_UPSERT_PRECO_ATUAL = """
        INSERT INTO precos_atual (ean, mercado_id, preco, preco_por_unidade, origem,
                                  coletado_em, so_no_site, preco_de, desconto_pct, oferta_tipo)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(ean, mercado_id) DO UPDATE SET
            preco = excluded.preco,
            preco_por_unidade = excluded.preco_por_unidade,
            origem = excluded.origem,
            coletado_em = excluded.coletado_em,
            so_no_site = excluded.so_no_site,
            preco_de = excluded.preco_de,
            desconto_pct = excluded.desconto_pct,
            oferta_tipo = excluded.oferta_tipo
        """
_SQL_UPSERT_PERECIVEL = """
        INSERT INTO pereciveis (mercado_id, cod_interno, nome, nome_norm, categoria, preco,
                                unidade, imagem_url, url, coletado_em,
                                so_no_site, preco_de, desconto_pct, oferta_tipo)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(mercado_id, cod_interno) DO UPDATE SET
            nome = excluded.nome,
            nome_norm = excluded.nome_norm,
            categoria = excluded.categoria,
            preco = excluded.preco,
            unidade = COALESCE(excluded.unidade, pereciveis.unidade),
            imagem_url = COALESCE(excluded.imagem_url, pereciveis.imagem_url),
            url = COALESCE(excluded.url, pereciveis.url),
            coletado_em = excluded.coletado_em,
            so_no_site = excluded.so_no_site,
            preco_de = excluded.preco_de,
            desconto_pct = excluded.desconto_pct,
            oferta_tipo = excluded.oferta_tipo
        """
_SQL_UPSERT_LINK = """
        INSERT INTO links (ean, mercado_id, url, atualizado_em)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(ean, mercado_id) DO UPDATE SET
            url = excluded.url, atualizado_em = excluded.atualizado_em
        """
_SQL_INSERT_PERECIVEL_HIST = ("INSERT INTO pereciveis_hist (mercado_id, cod_interno, nome_norm, preco, coletado_em) "
    "VALUES (?, ?, ?, ?, ?)")


# o histórico só guarda MUDANÇAS: antes de tirar um item do preço de hoje, grava o último dia em que ele foi
# visto. Sem isso, os dias em que o preço ficou parado sumiam do gráfico quando o produto acabava na loja.
_ULTIMO_VISTO = {
    "precos_atual": """INSERT INTO precos (ean, mercado_id, preco, preco_por_unidade, origem, coletado_em)
        SELECT a.ean, a.mercado_id, a.preco, a.preco_por_unidade, a.origem, a.coletado_em FROM precos_atual a
        WHERE {cond} AND NOT EXISTS (SELECT 1 FROM precos h WHERE h.ean = a.ean AND h.mercado_id = a.mercado_id
                                     AND h.coletado_em >= substr(a.coletado_em, 1, 10))""",
    "pereciveis": """INSERT INTO pereciveis_hist (mercado_id, cod_interno, nome_norm, preco, coletado_em)
        SELECT a.mercado_id, a.cod_interno, a.nome_norm, a.preco, a.coletado_em FROM pereciveis a
        WHERE {cond} AND NOT EXISTS (SELECT 1 FROM pereciveis_hist h WHERE h.mercado_id = a.mercado_id
                                     AND h.cod_interno = a.cod_interno AND h.coletado_em >= substr(a.coletado_em, 1, 10))""",
}


def tirar_do_app(conn: sqlite3.Connection, tabela: str, cond: str, params=()) -> int:
    """Tira itens do preço de hoje (`precos_atual` ou `pereciveis`); o histórico só ganha o último dia visto."""
    conn.execute(_ULTIMO_VISTO[tabela].format(cond=cond), params)
    return conn.execute(f"DELETE FROM {tabela} WHERE {cond}", params).rowcount or 0


def tirar_esgotados(conn: sqlite3.Connection, mercado_id: int, eans=(), cods=()) -> int:
    """A loja disse que acabou: sai do app agora (e volta sozinho quando tiver de novo)."""
    n = 0
    for tabela, campo, chaves in (("precos_atual", "ean", list(eans)), ("pereciveis", "cod_interno", list(cods))):
        for i in range(0, len(chaves), 500):
            lote = chaves[i:i + 500]
            n += tirar_do_app(conn, tabela, f"mercado_id = ? AND {campo} IN ({','.join('?' * len(lote))})",
                              (mercado_id, *lote))
    conn.commit()
    return n


def itens_do_app(conn, mercado_id: int, fresco: bool, resto: str, *params) -> list:
    """O que o app mostra de um mercado (chave, nome, preco, url, coletado_em), para perguntar à loja."""
    sql = ("SELECT cod_interno AS chave, nome, preco, url, coletado_em FROM pereciveis WHERE mercado_id = ? " if fresco else
           "SELECT pa.ean AS chave, p.nome_canonico AS nome, pa.preco, l.url, pa.coletado_em FROM precos_atual pa "
           "JOIN produtos p ON p.ean = pa.ean LEFT JOIN links l ON l.ean = pa.ean AND l.mercado_id = pa.mercado_id "
           "WHERE pa.mercado_id = ? ")
    return conn.execute(sql + resto, (mercado_id, *params)).fetchall()


def tirar_nao_vistos(conn: sqlite3.Connection, mercado_id: int, desde: str) -> int:
    """A loja acabou de dizer tudo o que vende: o que ela não confirmou sai do app."""
    n = sum(tirar_do_app(conn, tabela, "mercado_id = ? AND coletado_em < ?", (mercado_id, desde))
            for tabela in ("precos_atual", "pereciveis"))
    if tem_duvidas(conn):
        conn.execute("DELETE FROM privado.precos_duvida WHERE mercado_id = ? AND visto_em < ?::timestamptz",
                     (mercado_id, desde))
    conn.commit()
    return n


def rebuild_resumo(conn: sqlite3.Connection) -> None:
    """Recomputa produtos.n_mercados e produtos.menor_preco a partir de precos_atual.
    Chamar ao fim de cada coleta. No Postgres só grava o produto que mudou."""
    if isinstance(conn, _PgConn):
        conn.execute("""
            UPDATE produtos p SET n_mercados = r.n, menor_preco = r.menor
            FROM (SELECT p2.ean, COUNT(m.id) AS n, MIN(pa.preco) FILTER (WHERE m.id IS NOT NULL) AS menor
                  FROM produtos p2 LEFT JOIN precos_atual pa ON pa.ean = p2.ean
                  LEFT JOIN mercados m ON m.id = pa.mercado_id AND m.ativo = 1 GROUP BY p2.ean) r
            WHERE r.ean = p.ean AND (p.n_mercados IS DISTINCT FROM r.n OR p.menor_preco IS DISTINCT FROM r.menor)""")
        return
    conn.execute(
        """
        UPDATE produtos SET
            n_mercados  = (SELECT COUNT(*)   FROM precos_atual pa JOIN mercados m ON m.id = pa.mercado_id
                            WHERE pa.ean = produtos.ean AND m.ativo = 1),
            menor_preco = (SELECT MIN(preco) FROM precos_atual pa JOIN mercados m ON m.id = pa.mercado_id
                            WHERE pa.ean = produtos.ean AND m.ativo = 1)
        """
    )
    conn.commit()


def podar_historico(conn: sqlite3.Connection, manter_dias: int = 90) -> dict:
    """Limita o histórico append-only pra o banco não crescer pra sempre:
      1) mantém no MÁXIMO 1 snapshot por (ean, mercado, dia) — o último do dia;
      2) descarta snapshots mais antigos que `manter_dias` dias.
    `precos_atual` (tabela quente) e o snapshot mais recente de cada par são sempre
    preservados. Devolve a contagem antes/depois. NÃO roda VACUUM (ver manutencao.py).
    Só no SQLite local: no Supabase o histórico nunca é apagado (privado.compactar_precos)."""
    if _pg_dsn():
        raise RuntimeError("no Supabase o histórico não é apagado: use privado.compactar_precos()")
    from datetime import datetime, timedelta, timezone
    antes = int(conn.execute("SELECT COUNT(*) AS n FROM precos").fetchone()["n"])
    # 1) colapsa intra-dia: por (ean, mercado, dia) sobra só o id mais alto (= mais recente).
    # substr(coletado_em,1,10) = o dia (YYYY-MM-DD); funciona igual no SQLite e no Postgres.
    conn.execute(
        """
        DELETE FROM precos
        WHERE id NOT IN (
            SELECT MAX(id) FROM precos
            GROUP BY ean, mercado_id, substr(coletado_em, 1, 10)
        )
        """
    )
    # 2) corta histórico antigo, mas nunca o último snapshot de cada par. Corte por STRING ISO
    # (coletado_em é ISO 8601 UTC, que ordena lexicograficamente = cronologicamente) — sem
    # julianday, roda nos dois bancos.
    corte = (datetime.now(timezone.utc) - timedelta(days=manter_dias)).isoformat()
    conn.execute(
        """
        DELETE FROM precos
        WHERE coletado_em < ?
          AND id NOT IN (SELECT MAX(id) FROM precos GROUP BY ean, mercado_id)
        """,
        (corte,),
    )
    conn.commit()
    depois = int(conn.execute("SELECT COUNT(*) AS n FROM precos").fetchone()["n"])
    return {"antes": antes, "depois": depois, "removidos": antes - depois}


def normalizar_nome(s: str | None) -> str | None:
    """Remove acento e baixa caixa: 'Filé Mignon' -> 'file mignon'. Mesma regra da
    busca (analise.ranking._unaccent), pra casar perecível por nome de forma tolerante."""
    if s is None:
        return None
    nfkd = unicodedata.normalize("NFKD", s)
    return " ".join("".join(c for c in nfkd if not unicodedata.combining(c)).lower().split())


# Palavras-chave p/ classificar um item fresco (sem EAN) numa "seção de mercado".
# Ordem importa: o 1º grupo que casar vence. 'peixes' antes de 'carnes' (p/ "filé de
# peixe" não virar carne); 'frios' ANTES de 'carnes' (p/ "peito de peru"/"lombo
# canadense" venceram "peru"/"lombo" de carnes). Casamento é por PALAVRA INTEIRA
# (fronteira \w), então "asa" não casa "lasanha" nem "maca" casa "macarrao".
_CLASSES_PERECIVEL = [
    ("peixes", ("peixe", "tilapia", "salmao", "merluza", "bacalhau", "pescada",
                "camarao", "sardinha fresca", "file de peixe", "posta", "lula", "polvo")),
    ("frios",   ("queijo", "mussarela", "mucarela", "presunto", "mortadela", "salame",
                 "frios", "apresuntado", "peito de peru", "provolone", "parmesao",
                 "prato lanche", "copa", "lombo canadense", "salaminho", "requeijao")),
    ("carnes", ("carne", "bovin", "boi", "acem", "alcatra", "patinho", "coxao", "musculo",
                "picanha", "fraldinha", "maminha", "costela", "cupim", "file",
                "lombo", "pernil", "suino", "porco", "frango", "coxa", "sobrecoxa", "peito de frango",
                "asa", "linguica", "bisteca", "moida", "carne seca",
                "contra file", "capa de file", "paleta", "figado", "coracao",
                "hamburguer", "chester", "peru", "bacon", "carre",
                "panceta", "ossobuco", "osso buco", "rabo", "pele suina", "orelha",
                "ponta de peito", "peito bovino", "lagarto", "costelinha", "toucinho")),
    ("padaria", ("pao", "paes", "bisnaga", "baguete", "sonho", "croissant",
                 "rosca", "bolo", "torta", "folhado", "padaria", "brioche", "focaccia",
                 "pudim", "rocambole", "pastel", "muffin", "panetone", "queijadinha")),
    ("ovos",    ("ovo", "ovos", "duzia de ovo", "ovo caipira")),
    ("hortifruti", ("abacaxi", "abacate", "abobora", "abobrinha", "acelga", "alface", "banana",
                    "tomate", "cebola", "batata", "cenoura", "maca", "laranja", "limao",
                    "mamao", "manga", "melancia", "melao", "uva", "pera", "morango", "alho",
                    "pimentao", "couve", "brocolis", "repolho", "beterraba", "mandioca", "inhame",
                    "chuchu", "quiabo", "vagem", "espinafre", "rucula", "salsa", "cebolinha",
                    "coentro", "gengibre", "pepino", "berinjela", "milho verde", "verdura",
                    "legume", "fruta", "hortalica", "mexerica", "tangerina", "kiwi", "goiaba",
                    "maracuja", "caqui", "figo", "ameixa", "nectarina", "pessego",
                    "rabanete", "nabo", "aipim", "mandioquinha", "escarola", "almeirao", "agriao",
                    "pinhao", "pitaia", "pitaya", "roma", "lichia", "carambola", "jabuticaba",
                    "moranga", "cabotia", "kabotia")),
]
# Pré-compila 1 regex por classe (alternância com fronteira de palavra), com as
# chaves já sem acento (mesma normalização do nome), pra casar palavra inteira.
_CLASSES_RE = [
    (slug, re.compile(r"(?<!\w)(?:%s)(?!\w)" % "|".join(
        sorted((re.escape(normalizar_nome(c)) for c in chaves), key=len, reverse=True))))
    for slug, chaves in _CLASSES_PERECIVEL
]


# ---------------------------------------------------------------------------
# VETO de não-frescos + CHAVE de agrupamento cruzado entre lojas.
# As listas de regex foram construídas analisando os nomes REAIS de ~950 itens
# (ver docs/frescos-regras). Casam contra o nome já normalizado (minúsculo, sem
# acento, espaço simples). Ajustes sobre a análise: 'cerveja/vinho' não vetam
# marinada ('frango na cerveja', 'file ao vinho'); 'tempero' saiu do veto (falso-
# vetava cheiro-verde/frango temperado); 'macarrao' não veta 'vagem macarrao'.
# ---------------------------------------------------------------------------
_NEGATIVOS_FRESCO = [
    r"\bracao\b|pedigree|whiskas|alimento para (caes|gatos)",
    r"phalaenopsis|\bvaso\b|\bbonsai\b|hibisq",
    r"\bsalgadinho\b", r"\bamendoim\b",
    r"\bchips\b|batata palha|yokitos|tostitos", r"\btorresmo\b", r"milho espanhol",
    r"\blimpeza\b|mr\.? ?musculo",
    r"\bdetergente\b|lava louc|\bsabonete\b|\bremovedor\b|\blapisera\b",
    r"\bacendedor(es)?\b|\bisqueir[oa]s?\b", r"papel toalha|\braid\b|bronze",
    r"proteina\s+(de\s+)?soja",
    r"\brefrigerante\b", r"\brefresco\b", r"\bsuco\b",
    r"\b(bebida|isotonico|energetico|coquetel|espumante|prosecco)\b",
    r"(?<!na )(?<!ao )(?<!no )\b(cerveja|vinho)\b",   # não veta marinada
    r"cabernet|chardonnay|sauvignon", r"saborizad", r"\btwinings\b|\bcha\b",
    r"\b(sorvete|gelatina|geleia|manjar)\b", r"\bchocolat",
    r"\biogurte\b|petit suisse|danoninho|leite fermentado",
    r"uva passa", r"desidr", r"cristalizad", r"\bem po\b", r"\balho frito\b",
    r"\bmolho\b|passata|extrato de tomate|polpa de (fruta|tomate)",
    r"em conserva", r"\bsardinha\b",
    r"\bfarinha\b|\bfibra de\b|\bgnocchi\b|\bvinagre\b", r"\bpate\b",
    r"(?<!vagem )\bmacarr(ao|oes)\b",
    r"\bovomaltine\b|\bachocol\w*", r"^semente\b",
    r"marmitex|\bsopa\b|salpicao|esfiha|croissant|sanduiche|rondelli|\bempanadas?\b|embutido|mini coxinha",
    r"\bpizza\b", r"\bpao de queijo\b", r"\bbolinha\b", r"\blanche no pao\b",
    r"pao.*hamburg", r"\bbauducco\b|\bmelhor bocado\b",
    r"\b(hossomaki|uramaki|temaki|niguiri|nigiri|sashimi|sushi|combinado)\b",
    r"kit combinacao", r"strogonoff de|estrogonofe|(^|exec\.?\s*)strogonoff", r"\bbatata palito\b",
    # vistos na busca em 15/10/2026: cosmético/higiene ('Des Dove Rollon ... Pessego E Leite
    # Arroz' virava hortifrúti), comida de bebê, snack de marca, limpeza e kit de produtos
    # diferentes somados com '+' (esponja + detergente virava hortifrúti)
    r"\bdes\b|desodor|roll ?on|antitransp|shampoo|condicionador|hidratante|\blocao\b",
    r"\bpapinha|\bsopinha|papapa", r"\binstantaneo\b|\bknorr\b|cup noodles|\bmiojo\b",
    r"\blays\b|\bruffles\b|\bdoritos\b|\bcheetos\b|\bpringles\b|\bsnacks?\b",
    r"\besponja|scotch.?brite|\bdesinfetante\b|\bamaciante\b",
    r"\bkit\b.*\+",
]
_NEG_FRESCO_RE = re.compile("|".join(f"(?:{p})" for p in _NEGATIVOS_FRESCO))

# Ruído removido para formar a chave de grupo (peso/embalagem/estado/marca/marketing).
# Preserva palavras de variedade/corte (não fundir 'abobora menina' x 'moranga' etc.).
_RUIDO_FRESCO = [re.compile(p) for p in [
    r"\d+[.,]?\d*\s?(kg|mg|ml|gr|g|l)\b", r"\b(kg|quilo|kilo|gr|g|ml|l)\b",
    r"\d+\s?(un|und|unid|unidades?|duzia)\b", r"\d+\s*a\s*\d+\s*(un|und|unidades?)?",
    r"\b(un|und|unid|unidade|unidades|duzia)\b", r"\d{1,3}\s?x\s?\d{1,3}",
    r"\b(bandeja|bd|bdja|caixa|cx|pacote|pct|pote|cumbuca|redinha|saco|sache|peca|pca|pedaco|pdco|ped|vacuo|vac|granel|manta|mantinha|balcao|embalad[oa]|bisnaga|forma|forminha|fracionad[oa]|maco|vidro|lata|pet|garrafa|emb|embalagem|porcao|porcoes|ring|palito|nozinho|bola|meia lua)\b",
    r"\b(congelad[oa]|cong|resfriad[oa]|resf|refrige\w*|fresc[oa]|inteir[oa]|porcionad[oa]|higienizad[oa]|descascad[oa]|picad[oa]|ralad[oa]|cortad[oa]|cristalizad[oa]s?|eviscerad[oa]|limp[oa])\b",
    r"sem caroco|com caroco|sem semente", r"(peso\s+)?aprox\w*\.?|~",
    r"\b(friboi|maturatta|better\s?beef|beter\s?beef|bassi|minerva|seara|sadia|perdigao|aurora|copacol|big\s?frango|itabom|nho\s?bento|frinni|cataby|soft\s?pig|marchiori|ceratti|marba|braganca|pul|tortuguita|origem|enxuto|frimesa|combacon|congelatto|leve\s?mais)\b",
    r"\b(tirolez|vigor|scala|quata|ipanema|parlak|crioulo|piracanjuba|president|aviacao|polenghi|reliquia|bandeira|verde campo|sol brilhante|dona vaca|forno de minas|cheese bits|campo lindo|bom destino|nacon|la serenissima|laserenissima|faixa azul|porto alegre|letti|atilatte|montanhes|alpes minas|davaca|levitare|celebrar|qualycon|pague menos)\b",
    r"\b(dterra|dalben|bonfim|boa roca|fresh1|vpj|bom peixe|gold boys|daucy)\b",
    r"\b(balcao|tp|tipo|gourmet|longo|cry|pas|pt|pta|def)\b",
    r"\b(nobre|extra|reserva|premium|primeira|selecionad[oa]|fracionado|exportacao|grauda)\b",
    r"\bkit\b|\bcombo\b",
    r"na\s+brasa|churrasco|p\s?chur\w*|para\s+churrasco|grill|assa\s?facil|para\s+assar",
    r"\([^)]*\)", r"\bc\b|\bp\b|\+", r"leve\s+\d+.*pague\s+\d+",
    r"\bbovin[oa]\b|\bbov\b|\bboi\b",   # qualificador default de carne vermelha
]]
# Conectivos/artigos que, isolados, só atrapalham o casamento (não carregam corte).
_FILLER_FRESCO = re.compile(r"\b(a|ao|as|os|o|de|da|do|das|dos|e|em|no|na|para)\b")


# "Preço por quilo (na peça/bandeja)", "Abacate Quilo", "Contra Filé Kg": vendido por kg e o
# preço JÁ é R$/kg. "1 KG"/"500g" (com número antes) é tamanho de pacote, não entra aqui.
_RE_POR_QUILO = re.compile(r"preco por quilo|\bquilo\b|\bpor kg\b|\bkg\b")
_RE_PESO_FIXO = re.compile(r"\d[\d.,]*\s*kg\b")


def unidade_perecivel(nome: str | None, unidade: str | None) -> str | None:
    """Unidade de venda corrigida pelo nome: o Atacadão manda 'Preço por quilo na peça'
    com unidade 'un' (392 itens), e aí o app comparava R$/kg com preço de bandeja."""
    n = normalizar_nome(nome) or ""
    if unidade != "kg" and _RE_POR_QUILO.search(n) and not _RE_PESO_FIXO.search(n):
        return "kg"
    return unidade


def eh_falso_fresco(nome: str | None) -> bool:
    """True se o nome é claramente NÃO-fresco (ração, flor, bebida, industrializado,
    limpeza, prato pronto...) — não deve entrar nas seções de frescos."""
    return bool(_NEG_FRESCO_RE.search(normalizar_nome(nome) or ""))


def chave_fresco(nome: str | None) -> str:
    """Chave de agrupamento CRUZADO entre lojas: tira peso/embalagem/estado/marca do
    nome e mantém o corte/variedade, pra 'Abacate 900g'/'Abacate Bandeja 800g' virarem
    o mesmo grupo mas 'Abóbora Menina'/'Abóbora Moranga' ficarem separados."""
    s = normalizar_nome(nome) or ""
    s = re.sub(r"[-–—/&]", " ", s)            # hífen/barra viram espaço (manga-palmer)
    s = re.sub(r"\b(mu[cs]+arela|mo[cz]+arela|muzzarela)\b", "mussarela", s)  # grafias do mesmo queijo
    for rx in _RUIDO_FRESCO:
        s = rx.sub(" ", s)
    s = _FILLER_FRESCO.sub(" ", s)
    s = re.sub(r"[.,;:]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s or (normalizar_nome(nome) or "")


def classificar_perecivel(nome: str | None) -> str:
    """Classifica um item fresco numa seção (carnes/hortifruti/padaria/frios/peixes/ovos).
    Casa por palavra inteira no nome sem acento; 'outros' quando nada casa. Aproximado.
    Itens claramente NÃO-frescos (ver eh_falso_fresco) caem em 'outros'."""
    n = normalizar_nome(nome) or ""
    if _NEG_FRESCO_RE.search(n):
        return "outros"
    for slug, rx in _CLASSES_RE:
        if rx.search(n):
            return slug
    return "outros"


def contar(conn: sqlite3.Connection, tabela: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) AS n FROM {tabela}").fetchone()["n"])


# ---------------------------------------------------------------------------
# Gravação EM LOTE. Item a item são 3-5 idas ao banco por produto; da nuvem (GitHub,
# nos EUA) até o Supabase (São Paulo) cada ida custa ~130 ms, então um mercado de 12 mil
# produtos levava horas. Em lote: 1 SELECT pros preços anteriores + executemany (que o
# psycopg 3 manda em pipeline).
# ---------------------------------------------------------------------------
def _em_blocos(seq: list, n: int = 500):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def tem_duvidas(conn) -> bool:
    """A tabela da trava (supabase/qualidade.sql) existe? Sem ela, a trava fica desligada."""
    if not isinstance(conn, _PgConn):
        return False
    if not hasattr(conn, "tem_duvidas"):
        conn.tem_duvidas = conn.execute("SELECT to_regclass('privado.precos_duvida') AS t").fetchone()["t"] is not None
    return conn.tem_duvidas


# A conta é feita no banco e só volta quem precisa ser olhado (uns 300 de 95 mil preços): trazer o preço de
# todos os mercados a cada coleta passaria do limite de tráfego do plano grátis.
_SQL_SUSPEITOS = f"""
    WITH novo AS (
        SELECT n.ean, n.preco, COALESCE(e.ean_principal, n.ean) AS principal
        FROM unnest(?::text[], ?::float8[]) AS n(ean, preco) LEFT JOIN produto_equivalente e ON e.ean = n.ean
    ), fora AS (
        SELECT n.ean, pa.mercado_id, pa.preco FROM novo n JOIN precos_atual pa ON pa.ean = n.principal
        UNION
        SELECT n.ean, pa.mercado_id, pa.preco FROM novo n JOIN produto_equivalente g ON g.ean_principal = n.principal
        JOIN precos_atual pa ON pa.ean = g.ean
    ), juntos AS (
        SELECT f.ean, array_agg(f.preco) AS outros FROM fora f JOIN mercados m ON m.id = f.mercado_id AND m.ativo = 1
        WHERE f.mercado_id <> ? GROUP BY f.ean
    ), parados AS (
        SELECT d.ean, array_agg(d.preco) AS parados FROM privado.precos_duvida d
        WHERE d.motivo = 'longe' AND d.mercado_id <> ? GROUP BY d.ean
    )
    SELECT n.ean, p.nome_canonico AS nome, j.outros, x.parados, pa.preco AS antes, d.preco AS d_preco, d.motivo,
           d.referencia, d.mostrar, extract(epoch FROM now() - d.desde)::float8 / 3600 AS espera
    FROM novo n
    LEFT JOIN juntos j ON j.ean = n.ean
    LEFT JOIN parados x ON x.ean = n.ean
    LEFT JOIN precos_atual pa ON pa.ean = n.ean AND pa.mercado_id = ?
    LEFT JOIN produtos p ON p.ean = n.principal
    LEFT JOIN privado.precos_duvida d ON d.ean = n.ean AND d.mercado_id = ?
    WHERE d.ean IS NOT NULL OR x.ean IS NOT NULL OR n.preco = ANY(?::float8[])
       OR EXISTS (SELECT 1 FROM unnest(j.outros) o WHERE greatest(o, n.preco) > {trava.LONGE} * least(o, n.preco))
       OR (j.ean IS NULL AND greatest(pa.preco, n.preco) > {trava.SALTO} * least(pa.preco, n.preco))
"""


def segurar_duvidas(conn, mercado_id: int, itens: list[dict], de_enfeite=frozenset()) -> list[dict]:
    """Passa os itens pela trava (analise/trava.py) e devolve só os que podem entrar no app. O resto sai do app e
    fica em privado.precos_duvida, para o dono ver na gestão; se ele mandar mostrar, vale enquanto o preço for esse."""
    if not itens or not tem_duvidas(conn):
        return itens
    por_ean = {it["ean"]: it for it in itens}
    fora: dict[str, tuple] = {}
    limpos: list[str] = []
    liberados: list[str] = []
    for r in conn.execute(_SQL_SUSPEITOS, (list(por_ean), [float(it["preco"]) for it in por_ean.values()], mercado_id,
                                           mercado_id, mercado_id, mercado_id, list(de_enfeite))).fetchall():
        it = por_ean[r["ean"]]
        nome = it.get("nome") or (it.get("produto") or [None])[0]
        igual = r["d_preco"] is not None and abs(r["d_preco"] - it["preco"]) <= 0.1 * r["d_preco"]
        if igual and r["mostrar"]:
            liberados.append(r["ean"])
            continue
        d = trava.avaliar(it["preco"], nome, trava.Contexto(
            nome=r["nome"], outros=r["outros"] or [], parados=r["parados"] or [],
            antes=r["antes"] or (r["referencia"] if r["motivo"] == "salto" else None),
            espera=r["espera"] if igual else 0), de_enfeite)
        if d:
            fora[r["ean"]] = (mercado_id, r["ean"], it["preco"], nome, it.get("url"), d.motivo, d.referencia)
        elif r["d_preco"] is not None:
            limpos.append(r["ean"])
    if fora:
        conn.executemany("""
            INSERT INTO privado.precos_duvida AS d (mercado_id, ean, preco, nome, url, motivo, referencia)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (mercado_id, ean) DO UPDATE SET
                desde = CASE WHEN abs(d.preco - excluded.preco) <= 0.1 * d.preco THEN d.desde ELSE now() END,
                mostrar = d.mostrar AND abs(d.preco - excluded.preco) <= 0.1 * d.preco,
                preco = excluded.preco, nome = excluded.nome, url = COALESCE(excluded.url, d.url),
                motivo = excluded.motivo, referencia = excluded.referencia, visto_em = now()""", list(fora.values()))
        tirar_do_app(conn, "precos_atual", "mercado_id = ? AND ean = ANY(?)", (mercado_id, list(fora)))
    if limpos:
        conn.execute("DELETE FROM privado.precos_duvida WHERE mercado_id = ? AND ean = ANY(?)", (mercado_id, limpos))
    if liberados:
        conn.execute("UPDATE privado.precos_duvida SET visto_em = now() WHERE mercado_id = ? AND ean = ANY(?)",
                     (mercado_id, liberados))
    return [it for it in itens if it["ean"] not in fora]


_CAMPOS_PRECO = (("ean", "text"), ("preco", "float8"), ("so_no_site", "int"), ("preco_de", "float8"),
                 ("desconto_pct", "int"), ("oferta_tipo", "text"))


def _vistos_de_novo(conn, mercado_id: int, itens: list[dict], coletado_em: str) -> set[str]:
    """Preço e oferta iguais aos que já estão no app: só acerta a data, tudo de uma vez."""
    colunas = [[it["ean"] for it in itens], [float(it["preco"]) for it in itens],
               [1 if it.get("so_no_site") else 0 for it in itens], [it.get("preco_de") for it in itens],
               [it.get("desconto_pct") for it in itens],
               [it.get("oferta_tipo") or ("oferta" if it.get("desconto_pct") else None) for it in itens]]
    linhas = conn.execute(
        "UPDATE precos_atual pa SET coletado_em = ? FROM unnest("
        + ", ".join(f"?::{t}[]" for _, t in _CAMPOS_PRECO) + ") AS n(" + ", ".join(c for c, _ in _CAMPOS_PRECO) + ") "
        "WHERE pa.mercado_id = ? AND pa.ean = n.ean AND abs(pa.preco - n.preco) <= 0.005 "
        "AND pa.so_no_site = n.so_no_site AND pa.preco_de IS NOT DISTINCT FROM n.preco_de "
        "AND pa.desconto_pct IS NOT DISTINCT FROM n.desconto_pct AND pa.oferta_tipo IS NOT DISTINCT FROM n.oferta_tipo "
        "RETURNING pa.ean", (coletado_em, *colunas, mercado_id)).fetchall()
    return {r["ean"] for r in linhas}


def gravar_lote_ean(conn, mercado_id: int, itens: list[dict], coletado_em: str,
                    origem: str = "online", leve: bool = False, de_enfeite=frozenset()) -> int:
    """Grava produtos com EAN de um mercado de uma vez. Cada item: ean, preco,
    preco_por_unidade, so_no_site, preco_de, desconto_pct, oferta_tipo e, opcionais,
    produto=(nome, marca, categoria, unidade, qtd_embalagem, imagem_url), nome (o da loja) e url.
    Histórico só quando o preço muda. Tudo passa pela trava; devolve quantos entraram no app.
    `leve`: produto com o mesmo preço só ganha a data nova (nome, foto e link ficam como estão)."""
    # sempre na mesma ordem: dois mercados gravando os mesmos produtos ao mesmo tempo não se travam
    itens = sorted(segurar_duvidas(conn, mercado_id, itens, de_enfeite), key=lambda it: it["ean"])
    entraram = len(itens)
    if leve and itens and isinstance(conn, _PgConn):
        iguais = _vistos_de_novo(conn, mercado_id, itens, coletado_em)
        itens = [it for it in itens if it["ean"] not in iguais]
    if not itens:
        return entraram
    ant: dict[str, float | None] = {}
    for bloco in _em_blocos([it["ean"] for it in itens]):
        marcas = ",".join("?" * len(bloco))
        for r in conn.execute(
            f"SELECT ean, preco FROM precos_atual WHERE mercado_id = ? AND ean IN ({marcas})",
            (mercado_id, *bloco)).fetchall():
            ant[r["ean"]] = r["preco"]

    produtos, hist, atual, links = [], [], [], []
    for it in itens:
        ean, preco = it["ean"], it["preco"]
        oferta_tipo = it.get("oferta_tipo")
        if oferta_tipo is None and it.get("desconto_pct"):
            oferta_tipo = "oferta"   # aberta a todos: só o coletor sabe se o preço exige clube
        if it.get("produto"):
            produtos.append((ean, *it["produto"], _prefixo_foto(it["produto"][5])))
        a = ant.get(ean)
        if a is None or abs(float(a) - float(preco)) > 0.005:
            hist.append((ean, mercado_id, preco, it.get("preco_por_unidade"), origem, coletado_em))
        atual.append((ean, mercado_id, preco, it.get("preco_por_unidade"), origem, coletado_em,
                      1 if it.get("so_no_site") else 0, it.get("preco_de"),
                      it.get("desconto_pct"), oferta_tipo))
        if it.get("url"):
            links.append((ean, mercado_id, it["url"], coletado_em))

    # produto antes do preço (precos/precos_atual referenciam produtos.ean)
    for sql, linhas in ((_SQL_UPSERT_PRODUTO, produtos), (_SQL_INSERT_PRECO_HIST, hist),
                        (_SQL_UPSERT_PRECO_ATUAL, atual), (_SQL_UPSERT_LINK, links)):
        if linhas:
            conn.executemany(sql, linhas)
    return entraram


def gravar_lote_pereciveis(conn, mercado_id: int, itens: list[dict], coletado_em: str) -> int:
    """O mesmo para os frescos (sem código de barras). O que não é fresco (ração, bebida, sacola...) fica de fora.
    Cada item: cod_interno, nome, preco, unidade, imagem_url, url, so_no_site, preco_de,
    desconto_pct, oferta_tipo."""
    # veto de não-fresco OU sem seção de fresco (pilha, sacola de Natal...) não entra
    itens = [it for it in itens if classificar_perecivel(it["nome"]) != "outros"]
    if not itens:
        return 0
    ant: dict[str, float | None] = {}
    for bloco in _em_blocos([it["cod_interno"] for it in itens]):
        marcas = ",".join("?" * len(bloco))
        for r in conn.execute(
            f"SELECT cod_interno, preco FROM pereciveis WHERE mercado_id = ? AND cod_interno IN ({marcas})",
            (mercado_id, *bloco)).fetchall():
            ant[r["cod_interno"]] = r["preco"]

    hist, linhas = [], []
    for it in itens:
        nome, preco = it["nome"], it["preco"]
        oferta_tipo = it.get("oferta_tipo")
        if oferta_tipo is None and it.get("desconto_pct"):
            oferta_tipo = "oferta"
        nnorm = normalizar_nome(nome)
        a = ant.get(it["cod_interno"])
        if a is None or abs(float(a) - float(preco)) > 0.005:
            hist.append((mercado_id, it["cod_interno"], nnorm, preco, coletado_em))
        linhas.append((mercado_id, it["cod_interno"], nome, nnorm, classificar_perecivel(nome), preco,
                       unidade_perecivel(nome, it.get("unidade")), it.get("imagem_url"), it.get("url"), coletado_em,
                       1 if it.get("so_no_site") else 0, it.get("preco_de"),
                       it.get("desconto_pct"), oferta_tipo))
    if hist:
        conn.executemany(_SQL_INSERT_PERECIVEL_HIST, hist)
    conn.executemany(_SQL_UPSERT_PERECIVEL, linhas)
    return len(itens)


# ---------------------------------------------------------------------------
# Mesmo produto com EANs diferentes entre mercados (ver agrupar_equivalentes.py).
# `produto_equivalente` é só um de/para (ean -> ean_principal); a view
# `precos_atual_unif` devolve os preços com o EAN já trocado pelo principal (e o
# original em ean_original, pra achar o link da loja). Nada em precos_atual muda.
# ---------------------------------------------------------------------------
_SQL_VIEW_UNIF = """
    SELECT COALESCE(e.ean_principal, pa.ean) AS ean, pa.ean AS ean_original,
           pa.mercado_id, pa.preco, pa.preco_por_unidade, pa.origem, pa.coletado_em,
           pa.so_no_site, pa.preco_de, pa.desconto_pct, pa.oferta_tipo
    FROM precos_atual pa LEFT JOIN produto_equivalente e ON e.ean = pa.ean
"""


def garantir_equivalentes(conn) -> None:
    """Cria (idempotente) a tabela de/para e a view unificada."""
    conn.execute("CREATE TABLE IF NOT EXISTS produto_equivalente ("
                 "ean TEXT PRIMARY KEY, ean_principal TEXT NOT NULL)")
    if isinstance(conn, _PgConn):
        # security_invoker: quem consulta a view usa as PRÓPRIAS permissões (o anon do site
        # não lê as tabelas de preço, que têm RLS). Sem isso a view rodava como o dono
        # (postgres, ignora RLS) e a chave pública do site lia TODOS os preços com o
        # mercado — furava a trava do "onde" (nov/2026). Tem que ir em todo CREATE OR
        # REPLACE: sem o WITH, o Postgres zera a opção. O backend conecta como postgres.
        conn.execute("CREATE OR REPLACE VIEW precos_atual_unif WITH (security_invoker = true) AS "
                     + _SQL_VIEW_UNIF)
        conn.execute("REVOKE ALL ON precos_atual_unif FROM anon, authenticated")
        # tabela nova no Supabase: RLS ligado e sem policy = só o backend lê (igual às da coleta)
        conn.execute("ALTER TABLE produto_equivalente ENABLE ROW LEVEL SECURITY")
    else:
        conn.execute("CREATE VIEW IF NOT EXISTS precos_atual_unif AS " + _SQL_VIEW_UNIF)
    conn.commit()


def principais(conn, eans: list[str]) -> dict[str, str]:
    """{ean: ean_principal} pros EANs pedidos (quem não tem equivalente aponta pra si mesmo)."""
    out = {e: e for e in eans}
    if not eans:
        return out
    for bloco in _em_blocos(list(eans)):
        ph = ",".join("?" * len(bloco))
        for r in conn.execute(
                f"SELECT ean, ean_principal FROM produto_equivalente WHERE ean IN ({ph})",
                tuple(bloco)).fetchall():
            out[r["ean"]] = r["ean_principal"]
    return out


# ---------------------------------------------------------------------------
# Acessos ao app (painel /gestao): 1 linha por aparelho por dia. 'visitante' é um id
# aleatório que o próprio app gera e guarda no aparelho (sem nome, IP ou e-mail);
# user_id só vem quando a pessoa está logada. Desde a Fase A1 a linha guarda também de onde
# o aparelho veio (utm do 1º anúncio) e o código do último clique do Google/Meta (gclid/fbclid),
# que identificam o clique no anúncio (colunas em garantir_funil).
# ---------------------------------------------------------------------------
def garantir_acessos(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS acessos ("
                 "dia TEXT NOT NULL, visitante TEXT NOT NULL, user_id TEXT, "
                 "primeiro TEXT NOT NULL, ultimo TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 1, "
                 "PRIMARY KEY (dia, visitante))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_acessos_user ON acessos(user_id, dia)")
    if isinstance(conn, _PgConn):
        conn.execute("ALTER TABLE acessos ENABLE ROW LEVEL SECURITY")   # só o backend lê/grava
    conn.commit()


# ---------------------------------------------------------------------------
# Fase A1 (medição própria): de onde o aparelho veio (utm do 1º anúncio, código do último
# clique gclid/fbclid, clique=1 no dia em que chegou por link de anúncio) e o funil conta -> teste ->
# pagamento aberto -> assinatura paga -> cancelou, com a origem copiada em cada linha. gclid/fbclid
# identificam o clique: só o backend lê.
# Fase A3: a linha 'checkout_aberto' guarda também, SÓ de quem aceitou os cookies, os códigos do
# navegador (fbp/fbc do Meta, client_id/session_id do Google), o IP e o navegador da pessoa, pra o
# servidor avisar a compra ao Meta/Google depois (api/conversoes.py).
# A DDL SÓ roda na publicação (Vercel produção) ou com PERMITIR_DDL=1: rodar a API no computador
# (preview, iniciar.bat, testes) NÃO muda o banco de produção.
# ---------------------------------------------------------------------------
COLS_ORIGEM = {"utm_source": "TEXT", "utm_medium": "TEXT", "utm_campaign": "TEXT", "utm_content": "TEXT",
               "utm_term": "TEXT", "utm_em": "TEXT", "gclid": "TEXT", "fbclid": "TEXT", "clique": "INTEGER"}
ETAPAS_FUNIL = ("conta_criada", "teste_iniciado", "checkout_aberto", "assinatura_paga", "cancelou")
COLS_FUNIL_A3 = {"consentiu": "boolean", "fbp": "text", "fbc": "text", "ga_client_id": "text",
                 "ga_session_id": "text", "ip": "text", "ua": "text"}
FUNIL_COLUNAS = (   # usada também pelos testes (tabela temporária idêntica)
    "id uuid PRIMARY KEY DEFAULT gen_random_uuid(), event_id text NOT NULL UNIQUE, chave text NOT NULL UNIQUE, "
    "etapa text NOT NULL CHECK (etapa IN (" + ", ".join(f"'{e}'" for e in ETAPAS_FUNIL) + ")), "
    "quando timestamptz NOT NULL DEFAULT now(), registrado_em timestamptz NOT NULL DEFAULT now(), "
    "user_id uuid, plano text, forma text, com_cartao boolean, valor numeric(10,2), "
    "mp_pagamento_id text, mp_assinatura_id text, mp_preferencia_id text, via text, "
    "utm_source text, utm_medium text, utm_campaign text, utm_content text, utm_term text, utm_em text, "
    "gclid text, fbclid text, " + ", ".join(f"{c} {t}" for c, t in COLS_FUNIL_A3.items()))


def ddl_liberado() -> bool:
    """A DDL nova só roda na publicação: Vercel produção ou PERMITIR_DDL=1 (comando explícito)."""
    return os.getenv("VERCEL_ENV") == "production" or os.getenv("PERMITIR_DDL") == "1"


def garantir_funil(conn) -> None:
    """Origem do anúncio em `acessos` + tabela `funil_eventos` (Fases A1 e A3). Idempotente. No
    Postgres confere antes e só altera o que FALTA (sem travar `acessos` a cada partida a frio)."""
    if not isinstance(conn, _PgConn):   # SQLite (dev): só as colunas de acessos; o funil é só Postgres
        existentes = {r["name"] for r in conn.execute("PRAGMA table_info(acessos)")}
        for col, tipo in COLS_ORIGEM.items():
            if existentes and col not in existentes:
                conn.execute(f"ALTER TABLE acessos ADD COLUMN {col} {tipo}")
        conn.commit()
        return
    if not ddl_liberado():
        return
    tem = {r["column_name"] for r in conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'acessos'").fetchall()}
    faltam = [c for c in COLS_ORIGEM if c not in tem]
    if faltam:
        # toda DDL numa transação com lock_timeout curto: se `acessos` estiver ocupada, desiste em 5s
        # (erro na partida, tenta de novo na próxima) em vez de enfileirar e travar quem usa a tabela
        with conn._c.transaction():
            conn.execute("SET LOCAL lock_timeout = '5s'")
            conn.execute("ALTER TABLE public.acessos " + ", ".join(
                f"ADD COLUMN IF NOT EXISTS {c} {COLS_ORIGEM[c]}" for c in faltam))
    if conn.execute("SELECT to_regclass('public.funil_eventos') AS t").fetchone()["t"] is None:
        with conn._c.transaction():   # tabela + RLS + REVOKE juntos
            conn.execute("SET LOCAL lock_timeout = '5s'")
            conn.execute("CREATE TABLE IF NOT EXISTS public.funil_eventos (" + FUNIL_COLUNAS + ")")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_funil_etapa_quando ON public.funil_eventos (etapa, quando)")
            conn.execute("ALTER TABLE public.funil_eventos ENABLE ROW LEVEL SECURITY")
            conn.execute("REVOKE ALL ON public.funil_eventos FROM anon, authenticated")
        return
    # tabela já existe (criada antes da A3): só acrescenta as colunas da A3 que faltarem
    tem = {r["column_name"] for r in conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'funil_eventos'").fetchall()}
    faltam = [c for c in COLS_FUNIL_A3 if c not in tem]
    if faltam:
        with conn._c.transaction():
            conn.execute("SET LOCAL lock_timeout = '5s'")
            conn.execute("ALTER TABLE public.funil_eventos " + ", ".join(
                f"ADD COLUMN IF NOT EXISTS {c} {COLS_FUNIL_A3[c]}" for c in faltam))


PARCEIROS_SQL = Path(__file__).resolve().parent.parent / "supabase" / "parceiros.sql"


def garantir_parceiros(conn) -> None:
    """Tabelas do Programa de Parceiros (supabase/parceiros.sql). Só Postgres e só na publicação
    (ddl_liberado). Só cria tabelas NOVAS; confere antes pra não rodar DDL a cada partida."""
    if not isinstance(conn, _PgConn) or not ddl_liberado():
        return
    if conn.execute("SELECT to_regclass('public.parceiro_log') AS t").fetchone()["t"] is not None:
        return
    with conn._c.transaction():   # tudo junto: tabelas + RLS + REVOKE
        conn.execute("SET LOCAL lock_timeout = '5s'")
        conn._c.execute(PARCEIROS_SQL.read_text(encoding="utf-8"))


def garantir_recrutadores(conn) -> None:
    """Tabelas da campanha dos motoqueiros (supabase/recrutadores.sql): só Postgres, só na publicação
    (ddl_liberado) e só se ainda não existirem."""
    if not isinstance(conn, _PgConn) or not ddl_liberado():
        return
    if conn.execute("SELECT to_regclass('public.recrutador_motoqueiros') AS t").fetchone()["t"] is not None:
        return
    with conn._c.transaction():   # tudo junto: tabelas + RLS + REVOKE
        conn.execute("SET LOCAL lock_timeout = '5s'")
        conn._c.execute(PARCEIROS_SQL.with_name("recrutadores.sql").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Painel /gestao: o que as pessoas buscam (termo + quantos resultados vieram, 1 linha por
# termo por dia — sem quem buscou) e a saúde de cada mercado por dia (o checar_saude.py
# grava 1x/dia), pra ver tendência e não só as últimas 24h.
# ---------------------------------------------------------------------------
def garantir_painel(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS buscas ("
                 "dia TEXT NOT NULL, termo TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 1, "
                 "resultados INTEGER NOT NULL DEFAULT 0, ultimo TEXT NOT NULL, "
                 "PRIMARY KEY (dia, termo))")
    conn.execute("CREATE TABLE IF NOT EXISTS saude_hist ("
                 "dia TEXT NOT NULL, slug TEXT NOT NULL, pct INTEGER NOT NULL, "
                 "horas REAL, n_no_site INTEGER, PRIMARY KEY (dia, slug))")
    if isinstance(conn, _PgConn):
        conn.execute("ALTER TABLE buscas ENABLE ROW LEVEL SECURITY")
        conn.execute("ALTER TABLE saude_hist ENABLE ROW LEVEL SECURITY")
    conn.commit()
