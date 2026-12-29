-- Qualidade dos preços: a trava (analise/trava.py) e o fiscal diário (fiscal.py). Schema privado: só o servidor lê.
-- Rodar ANTES de publicar o código novo. Idempotente: pode rodar de novo.

-- preço que a trava segurou: não aparece no app. O dono vê na gestão e pode mandar mostrar.
create table if not exists privado.precos_duvida (
  mercado_id bigint not null,
  ean        text not null,
  preco      double precision not null,
  nome       text,                                  -- o nome que a loja usa
  url        text,
  motivo     text not null,                         -- caixa | tamanho | produto | longe | salto | enfeite
  referencia double precision,                      -- quanto os outros cobram (ou quanto este mercado cobrava)
  desde      timestamptz not null default now(),    -- desde quando está a esse preço
  visto_em   timestamptz not null default now(),
  mostrar    boolean not null default false,        -- o dono mandou mostrar; vale enquanto o preço for esse
  primary key (mercado_id, ean)
);

-- todo dia, uma amostra do que o app mostra é conferida na loja por outro caminho
create table if not exists privado.fiscal_precos (
  dia          date not null,                       -- de Brasília
  mercado_id   bigint not null,
  quando       timestamptz not null default now(),
  conferidos   int not null,                        -- os que a loja respondeu
  certos       int not null,
  nao_vende    int not null,                        -- o app mostrava e a loja não vende agora
  sem_resposta int not null,
  erros        jsonb not null default '[]',         -- os primeiros: nome, preço no app, preço na loja
  primary key (dia, mercado_id)
);

alter table privado.precos_duvida enable row level security;
alter table privado.fiscal_precos enable row level security;
revoke all on privado.precos_duvida, privado.fiscal_precos from public, anon, authenticated;
