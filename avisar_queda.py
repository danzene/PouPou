"""O site caiu ou voltou: avisa o dono no celular. Na queda termina com erro, e o GitHub manda um e-mail também.

Quem chama é o banco, que confere o site a cada 3 min (supabase/vigia_site.sql). Roda na nuvem (workflow vigia-site.yml),
então funciona com o PC desligado.
"""
from __future__ import annotations

from datetime import datetime, timezone

from api import main as app


def duracao(ini: datetime, fim: datetime) -> str:
    m = max(1, round((fim - ini).total_seconds() / 60))
    return f"{m} min" if m < 60 else f"{m // 60}h{m % 60:02d}" if m < 2880 else f"{m // 1440} dias"


def main() -> int:
    conn = app._conn()
    v = conn.execute("SELECT fora_desde, voltou_em FROM privado.site_vigia").fetchone()
    if not v or not v["fora_desde"]:
        print("Nenhuma queda anotada.")
        return 0
    ini, fim = v["fora_desde"], v["voltou_em"]
    desde = f"{ini.astimezone(app._FUSO_BR):%d/%m às %H:%M}"
    if fim:
        titulo, texto = "O PouPou voltou ao ar", f"Ficou fora {duracao(ini, fim)}, desde {desde}."
    else:
        titulo = "O PouPou está fora do ar"
        texto = f"Desde {desde} ({duracao(ini, datetime.now(timezone.utc))}). Veja se o PC está ligado e com internet."
    n = sum(app._enviar_push(conn, str(r["id"]), titulo, texto, url="/gestao", tag="site")
            for r in conn.execute("SELECT id FROM profiles WHERE is_admin").fetchall())
    conn.close()
    print(f"{'' if fim else '::error::'}{titulo}. {texto} Avisos no celular: {n}.")
    return 0 if fim else 1


if __name__ == "__main__":
    raise SystemExit(main())
