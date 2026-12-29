-- O site caiu? O próprio banco confere a cada 3 min, de fora do PC (pg_cron + pg_net, como em agendador.sql).
-- Duas falhas seguidas disparam o workflow vigia-site.yml, que avisa o dono no celular e por e-mail (avisar_queda.py).
-- Repete com 3 h e a cada 12 h, e avisa quando volta. Idempotente: pode rodar de novo.

create table if not exists privado.site_vigia (
  unica      boolean primary key default true check (unica),   -- uma linha só
  pedido     bigint,                                           -- a pergunta feita na rodada anterior
  falhas     int not null default 0,                           -- seguidas
  caiu_em    timestamptz,                                      -- 1ª falha da sequência
  fora_desde timestamptz,                                      -- a última queda avisada
  voltou_em  timestamptz                                       -- quando ela acabou (vazio = ainda fora)
);
insert into privado.site_vigia default values on conflict do nothing;

create or replace function privado.vigiar_site() returns void
language plpgsql security definer set search_path = public, extensions as $$
declare
  v privado.site_vigia;
  resposta record;
begin
  select * into v from privado.site_vigia for update;
  select status_code, created into resposta from net._http_response where id = v.pedido;
  if found then   -- sem resposta guardada, quem falhou foi a pergunta, não o site: não conta
    if coalesce(resposta.status_code, 0) = 200 then
      if v.fora_desde is not null and v.voltou_em is null then
        v.voltou_em := resposta.created;
        perform privado.disparar_workflow('vigia-site.yml');
      end if;
      v.falhas := 0;
    else
      v.falhas := v.falhas + 1;
      if v.falhas = 1 then v.caiu_em := resposta.created; end if;
      if v.falhas = 2 then v.fora_desde := v.caiu_em; v.voltou_em := null; end if;
      if v.falhas in (2, 60) or v.falhas % 240 = 0 then
        perform privado.disparar_workflow('vigia-site.yml');
      end if;
    end if;
  end if;
  -- /categorias passa por tudo: Cloudflare, PC, servidor e banco
  update privado.site_vigia set falhas = v.falhas, caiu_em = v.caiu_em, fora_desde = v.fora_desde, voltou_em = v.voltou_em,
    pedido = net.http_get('https://poupouapp.com.br/categorias', timeout_milliseconds := 20000);
end;
$$;
revoke all on function privado.vigiar_site() from public, anon, authenticated;

select cron.schedule('poupou-vigia-site', '*/3 * * * *', $$select privado.vigiar_site()$$);
-- chamava o endereço antigo, da Vercel, que só responde erro desde dez/2026
select cron.unschedule(jobid) from cron.job where jobname = 'poupou-acordado';
-- o registro do agendador crescia sem fim: guarda 14 dias
select cron.schedule('poupou-faxina-agendador', '20 6 * * *',
  $$delete from cron.job_run_details where end_time < now() - interval '14 days'$$);
