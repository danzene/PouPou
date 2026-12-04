-- Histórico de preços compacto (dez/2026). `precos` fica com os últimos 60 dias (e o último registro de cada
-- produto+mercado); o resto vai pra `precos_antigos`: MESMOS preços e datas, 1 linha por produto+mercado.
-- O app lê `precos_hist`, que junta os dois. Nada é perdido.
create table if not exists public.precos_antigos (
  ean text not null,
  mercado_id bigint not null,
  quando timestamptz[] not null,
  preco double precision[] not null,
  primary key (ean, mercado_id),
  check (cardinality(quando) = cardinality(preco))
);
alter table public.precos_antigos enable row level security;
revoke all on public.precos_antigos from anon, authenticated;

create or replace view public.precos_hist with (security_invoker = on) as
  select id, ean, mercado_id, preco, preco_por_unidade, origem, coletado_em from public.precos
  union all
  select null::bigint, a.ean, a.mercado_id, u.preco, null::double precision, 'online'::text,
         to_char(u.quando at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US') || '+00:00'
  from public.precos_antigos a, unnest(a.quando, a.preco) as u(quando, preco);
revoke all on public.precos_hist from anon, authenticated;

create or replace function privado.compactar_precos(p_dias int default 60) returns bigint
language plpgsql set search_path = public, pg_temp as $$
declare
  corte text := to_char((now() at time zone 'UTC') - make_interval(days => greatest(p_dias, 30)), 'YYYY-MM-DD');
  n0 bigint; s0 numeric; n1 bigint; s1 numeric; movidos bigint;
begin
  perform pg_advisory_xact_lock(hashtext('compactar_precos'));
  select count(*), coalesce(sum(preco::numeric), 0) into n0, s0 from precos_hist where coletado_em < corte;
  with alvo as (
    select id from (select id, coletado_em, row_number() over (partition by ean, mercado_id
                    order by coletado_em desc, id desc) rn from precos) t
    where rn > 1 and coletado_em < corte
  ), sai as (
    delete from precos p using alvo a where p.id = a.id
    returning p.id, p.ean, p.mercado_id, p.preco, p.coletado_em
  ), entra as (
    insert into precos_antigos as h (ean, mercado_id, quando, preco)
    select ean, mercado_id, array_agg(coletado_em::timestamptz order by coletado_em, id),
           array_agg(preco order by coletado_em, id) from sai group by 1, 2
    on conflict (ean, mercado_id) do update
      set quando = h.quando || excluded.quando, preco = h.preco || excluded.preco
    returning 1
  )
  select count(*) into movidos from sai;
  select count(*), coalesce(sum(preco::numeric), 0) into n1, s1 from precos_hist where coletado_em < corte;
  if n0 <> n1 or s0 <> s1 then
    raise exception 'histórico não bateu (% / % -> % / %): nada foi mudado', n0, s0, n1, s1;
  end if;
  return movidos;
end $$;
revoke all on function privado.compactar_precos(int) from public;
