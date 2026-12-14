-- ============================================================================
-- PouPou — Programa de Parceiros (motoboys e divulgadores que ganham por indicação)
-- IDEMPOTENTE: pode rodar várias vezes. Só cria tabelas NOVAS; não mexe em nenhuma existente.
-- Na API, roda sozinho só na publicação (db.database.garantir_parceiros + ddl_liberado).
--
-- Regra: cada cliente indicado que PAGA rende ao parceiro R$ 7 no 1º pagamento, R$ 4 no 2º e
-- R$ 4 no 3º (valores editáveis em app_config 'parceiros_cfg'). O plano anual paga as 3 de uma vez.
-- A comissão fica liberada 7 dias depois do pagamento, se não houver estorno. Pix a cada 15 dias.
-- Ver api/parceiros.py.
-- ============================================================================

-- quem é parceiro (1 conta = 1 parceiro; o código é o mesmo ref_code do "Indique e ganhe")
create table if not exists public.parceiros (
  uid               uuid primary key references public.profiles(id) on delete restrict,
  codigo            text not null unique,
  nome              text not null,
  cpf               text not null unique,          -- só os 11 dígitos
  pix_tipo          text not null,                 -- cpf | email | telefone | aleatoria
  pix_chave         text not null,
  status            text not null default 'ativo', -- ativo | em_analise | bloqueado
  motivo_status     text,
  termos_versao     text not null,
  aceitou_termos_em timestamptz not null default now(),
  pix_alterado_em   timestamptz,                   -- troca de chave segura o próximo Pix por 15 dias
  criado_em         timestamptz not null default now()
);

-- cada cliente tem UM parceiro só, gravado no cadastro (não troca depois)
create table if not exists public.parceiro_indicados (
  cliente_uid  uuid primary key references public.profiles(id) on delete cascade,
  parceiro_uid uuid not null references public.parceiros(uid),
  vinculado_em timestamptz not null default now()
);
create index if not exists ix_parceiro_indicados_parceiro on public.parceiro_indicados(parceiro_uid);

-- cada real devido ao parceiro, ligado ao pagamento do Mercado Pago que o gerou
create table if not exists public.parceiro_comissoes (
  id           bigserial primary key,
  parceiro_uid uuid not null references public.parceiros(uid),
  cliente_uid  uuid,
  payment_id   text not null,                 -- id do pagamento no Mercado Pago
  tipo         text not null default 'comissao', -- comissao | desconto (estorno depois do Pix)
  parcelas     smallint not null default 1,   -- quantas das 3 comissões esta linha cobre (anual = 3)
  parcela_ini  smallint,                      -- 1ª parcela coberta (1, 2 ou 3)
  valor        numeric(10,2) not null,        -- desconto = negativo
  pago_em      timestamptz not null,          -- quando o cliente pagou
  libera_em    timestamptz not null,          -- pago_em + dias de espera
  status       text not null default 'aguardando', -- aguardando | retida | em_repasse | paga | estornada | cancelada
  motivo       text,
  cartao       text,                          -- marca do cartão (6 primeiros+4 últimos+validade), nunca o número
  pagador_doc  text,                          -- resumo (hash) do CPF de quem pagou, nunca o CPF
  repasse_id   bigint,
  criado_em    timestamptz not null default now(),
  unique (payment_id, tipo)
);
create index if not exists ix_parceiro_comissoes_parceiro on public.parceiro_comissoes(parceiro_uid);
create index if not exists ix_parceiro_comissoes_cliente  on public.parceiro_comissoes(cliente_uid);

-- cada Pix feito (ou a fazer) para um parceiro no fechamento quinzenal
create table if not exists public.parceiro_repasses (
  id           bigserial primary key,
  parceiro_uid uuid not null references public.parceiros(uid),
  valor        numeric(10,2) not null,
  qtd          integer not null,
  nome         text, cpf text, pix_tipo text, pix_chave text,   -- cópia do cadastro no dia do fechamento
  status       text not null default 'a_pagar',  -- a_pagar | pago | cancelado
  codigo_pix   text,                              -- código da transação informado ao marcar pago
  fechamento   date not null,
  criado_em    timestamptz not null default now(),
  pago_em      timestamptz,
  pago_por     uuid
);
create index if not exists ix_parceiro_repasses_parceiro on public.parceiro_repasses(parceiro_uid);

-- tudo o que a gestão fez (bloquear, reter, fechar, marcar pago, mudar valores)
create table if not exists public.parceiro_log (
  id           bigserial primary key,
  quando       timestamptz not null default now(),
  quem         uuid,
  acao         text not null,
  parceiro_uid uuid,
  detalhe      jsonb
);
create index if not exists ix_parceiro_log_parceiro on public.parceiro_log(parceiro_uid);

-- SÓ o backend lê e escreve (CPF e chave Pix nunca passam pelo navegador de outra pessoa)
alter table public.parceiros          enable row level security;
alter table public.parceiro_indicados enable row level security;
alter table public.parceiro_comissoes enable row level security;
alter table public.parceiro_repasses  enable row level security;
alter table public.parceiro_log       enable row level security;
revoke all on public.parceiros, public.parceiro_indicados, public.parceiro_comissoes,
              public.parceiro_repasses, public.parceiro_log from anon, authenticated;
