-- ============================================================================
-- PouPou — Campanha dos motoqueiros: quem cadastra motoqueiros (parceiros) por um link só seu
-- IDEMPOTENTE: pode rodar várias vezes. Só cria tabelas NOVAS; não mexe em nenhuma existente.
-- Na API, roda sozinho só na publicação (db.database.garantir_recrutadores + ddl_liberado).
--
-- Aqui fica só QUEM trouxe QUEM. Clientes e assinantes de cada motoqueiro são contados na hora,
-- das tabelas do Programa de Parceiros, para o número nunca ficar desencontrado.
-- Nada é apagado: encerrar um link só para de contar gente nova. Ver api/recrutadores.py.
-- ============================================================================

-- a pessoa que cadastra motoqueiros (criada na gestão); o código vai no link /parceiros?r=CODIGO
create table if not exists public.recrutadores (
  id         bigserial primary key,
  codigo     text not null unique,
  nome       text not null,
  ativo      boolean not null default true,       -- false = link encerrado
  criado_em  timestamptz not null default now(),
  criado_por uuid
);

-- cada motoqueiro que veio por ela: 1 linha por conta, para sempre (vale o primeiro link).
-- uid SEM chave estrangeira de propósito: apagar uma conta não apaga a contagem da campanha.
create table if not exists public.recrutador_motoqueiros (
  uid           uuid primary key,
  recrutador_id bigint not null references public.recrutadores(id) on delete restrict,
  entrou_em     timestamptz not null default now(),   -- entrou na conta pelo link
  cadastrado_em timestamptz,                          -- terminou o cadastro de parceiro (null = começou e parou)
  origem        text not null default 'link'          -- link | manual (colocado na gestão)
);
create index if not exists ix_recrutador_motoqueiros_rec on public.recrutador_motoqueiros(recrutador_id);

-- SÓ o backend lê e escreve
alter table public.recrutadores           enable row level security;
alter table public.recrutador_motoqueiros enable row level security;
revoke all on public.recrutadores, public.recrutador_motoqueiros from anon, authenticated;
