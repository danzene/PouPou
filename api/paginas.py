"""Páginas de preço para quem chega pelo Google: /precos (índice), /precos/arroz (assunto), /preco/nome-EAN (produto),
/sitemap.xml e /robots.txt. Feitas no servidor e abertas a todos.

Trava do PouPou+: de produto embalado sai só o que o visitante já vê no app (o menor preço, o maior e em quantos mercados),
NUNCA em qual mercado. Fresco mostra o mercado, como no app. Leve no banco: cada assunto e os frescos ficam 4 h na memória; o
mapa do site, 12 h.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import wraps
from html import escape
from threading import BoundedSemaphore
from typing import NamedTuple
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

from analise import normalizar
from db import database

router = APIRouter()
FUSO_BR = ZoneInfo("America/Sao_Paulo")
MIN_MERCADOS = 3        # produto em menos mercados não tem o que comparar: a página existe, mas fica fora do Google
DIAS_GRAFICO = 60
GUARDAR = {"Cache-Control": "public, max-age=300, s-maxage=3600"}

# de onde a pessoa veio, para a gestão (aba Anúncios) contar quantas viram conta e assinatura
ORIGEM = "utm_source=paginas-de-preco&utm_medium=organic"
NO_APP = ' rel="nofollow"'      # para o Google, os links do app são todos a mesma página

# "do arroz" vira o título "Preço do arroz". Depois do "=" vem a regra do nome (sem acento, com um espaço em cada ponta),
# quando não basta o nome do produto COMEÇAR com a palavra: "maçã" não é "macarrão", "leite" não é "leite condensado".
_LISTA = {
    "Mercearia": """do arroz=^ arroz (?!doce)
        do feijão; do açúcar; do café; do óleo de soja=^ oleo (de )?soja
        do azeite=^ azeite (?!.*dende)
        do macarrão=^ macarrao (?!instantaneo)
        do macarrão instantâneo=^ (macarrao instantaneo|lamen|miojo)
        da farinha de trigo; do molho de tomate; do extrato de tomate; do sal=^ sal (?!de )
        do vinagre; da maionese; do ketchup=^ (ketchup|catchup)
        do milho verde; da sardinha; do atum; do leite condensado; do creme de leite; do leite em pó=^ leite (em )?po
        do achocolatado; do biscoito=^ (biscoito|bolacha)s?
        do chocolate=^ (barra de )?chocolate
        da farofa; do fubá; da aveia; da granola; do amendoim; da gelatina; da pipoca=^ (pipoca|milho (de |para )?pipoca)
        do mel; da azeitona; do palmito; do pão de forma=^ pao (de )?forma
        do pão de queijo""",
    "Bebidas": """da cerveja; do refrigerante; da Coca-Cola=^ (refrigerante )?coca cola
        do guaraná=^ (refrigerante .*)?guarana
        da água mineral; da água de coco; do suco de uva=^ suco (.* )?uva
        do suco de laranja=^ suco (.* )?laranja
        do energético=^ (bebida )?energetic[oa]
        do vinho; do whisky=^ (whisky|whiskey|uisque)
        da vodka""",
    "Laticínios e frios": """do leite=^ leite (?!(de|em|po|condensado|ferment[a-z]*|corporal|hidratante) )(?!.* (po|condensado|fermentado|corporal) )
        da manteiga=^ manteiga (?!de )
        da margarina; do requeijão; do queijo mussarela=^ (queijo )?(tipo )?m[uo][scz]+arela
        do queijo prato=^ queijo (tipo )?prato
        do queijo ralado=^ queijo (.* )?ralado
        do iogurte; do presunto; da mortadela; do cream cheese""",
    "Carnes e peixes": """da carne moída=^ (carne (bovina )?moida|(acem|patinho|coxao (mole|duro)|musculo|fraldinha|contra ?file) (bovin[oa] )?moid[oa])
        da picanha; da alcatra; do contra filé=^ (bife (de )?|file (de )?)?contra ?file
        do patinho; do acém; do coxão mole; do coxão duro; do músculo; da fraldinha; da maminha; do cupim
        da costela=^ costel(a|inha)
        do frango; do peito de frango=^ (file (de |do )?)?peito (de )?frango
        da coxa de frango=^ (sobre)?coxas? (.* )?frango
        da asa de frango=^ (coxinha da |meio da )?asas? (.* )?frango
        da linguiça; do bacon; da salsicha; do hambúrguer; da bisteca; da tilápia=^ (file (de )?|posta (de )?)?tilapia
        do salmão=^ (file (de )?|posta (de )?)?salmao
        do camarão; do bacalhau""",
    "Hortifrúti e ovos": """do ovo=^ ovos? (?!de )
        da banana=^ banana (?!(chips|passa|desidratada) )
        da maçã; da laranja; do limão; da uva=^ uva (?!passa)
        do mamão; do abacate; do abacaxi; da manga; da melancia; do melão; do morango; da pera; do maracujá; do kiwi
        do tomate=^ tomate (?!(seco|pelado) )
        da batata=^ batata (?!(frita|palha|doce|palito|chips|congelada) )
        da batata doce; da cebola; do alho=^ alho (?!poro)
        da alface; da cenoura; da abobrinha; do pimentão; do brócolis; do pepino; do chuchu; da beterraba; do repolho
        da mandioca=^ (mandioca|aipim)""",
    "Congelados": """da pizza; da lasanha; do açaí; do sorvete; da batata congelada=^ batata (.* )?(congelada|pre frita|palito|mccain)
        dos nuggets=^ (nuggets?|empanados? (de )?frango)""",
    "Limpeza": """do sabão em pó=^ (sabao|lava roupas?) (em )?po
        do sabão líquido=^ (sabao liquido|lava roupas? (.* )?liquido)
        do amaciante; do detergente=^ (detergente (?!em po)|lava loucas? )
        da água sanitária; do desinfetante; do papel toalha=^ (papel toalha|toalha de papel)
        da esponja; do saco de lixo=^ sacos? (de |para )?lixo""",
    "Higiene e bebê": """do papel higiênico; do shampoo=^ (shampoo|xampu)
        do condicionador; do sabonete; da pasta de dente=^ (creme|pasta|gel) (dental|de dente)
        do desodorante; do absorvente; da fralda; do lenço umedecido=^ (lenco|toalha)s? umedecid[oa]s?""",
    "Pet": """da ração para cachorro=^ racao (.* )?(cao|caes|cachorros?)
        da ração para gato=^ racao (.* )?gatos?""",
}
_FRESCAS = ("Carnes e peixes", "Hortifrúti e ovos")   # aqui o item a peso é o que a pessoa procura


class Assunto(NamedTuple):
    slug: str
    nome: str     # "Arroz"
    de: str       # "do arroz"
    secao: str
    regra: str    # vale igual no Postgres e no Python


def _norm(s: str | None) -> str:
    return " " + " ".join(re.sub(r"[-/]", " ", database.normalizar_nome(s) or "").split()) + " "


def _slug(s: str | None, n: int = 70) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", _norm(s)).strip("-")
    return s if len(s) <= n else s[:n].rsplit("-", 1)[0]


def _le_lista() -> dict[str, Assunto]:
    out = {}
    for secao, texto in _LISTA.items():
        for it in re.split(r"\n\s*|;\s*", texto):
            de, _, regra = it.partition("=")
            nome = de.split(" ", 1)[1]
            regra = regra or f"^{_norm(nome).rstrip()}s?"
            regra = regra if "(?!" in regra else regra + " "      # palavra inteira (a regra com exceção já vem completa)
            out[_slug(nome)] = Assunto(_slug(nome), nome[0].upper() + nome[1:], de, secao, regra)
    return out


ASSUNTOS = _le_lista()

# ligados pelo main.py (evita import circular)
_DEP: dict = {}


def configurar(**deps) -> None:
    _DEP.update(deps)


def com_codigo(html: str, request, param: str) -> str:
    """Página aberta pelo link de um parceiro (?ref= ou ?r=): o endereço que o WhatsApp e o Facebook leem leva o código junto,
    para a indicação nunca se perder quando alguém compartilha."""
    cod = re.sub(r"[^A-Za-z0-9]", "", request.query_params.get(param, ""))[:20]
    return re.sub(r'(property="og:url" content="[^"?]+)"', rf'\1?{param}={cod}"', html, count=1) if cod else html


_FILA, _VEZ = BoundedSemaphore(8), BoundedSemaphore(2)


def _sem_pressa(fn):
    """Robô lendo milhares de páginas nunca toma o banco dos clientes: 2 páginas por vez, 6 esperando, e o resto volta depois
    (o Google entende o 503 e diminui o ritmo)."""
    @wraps(fn)
    def dentro(*args, **kw):
        if not _FILA.acquire(blocking=False):
            return PlainTextResponse("Muita gente ao mesmo tempo. Tente de novo em alguns segundos.", 503,
                                     headers={"Retry-After": "20", "Cache-Control": "no-store"})
        try:
            with _VEZ:
                return fn(*args, **kw)
        finally:
            _FILA.release()
    return dentro


def _com_conn(fn):
    conn = _DEP["conn"]()
    try:
        return fn(conn)
    finally:
        conn.close()


def _hoje() -> date:
    return datetime.now(FUSO_BR).date()


def brl(v: float) -> str:
    return "R$ " + f"{v:,.2f}".replace(",", "x").replace(".", ",").replace("x", ".")


def _tamanho(qtd, unidade) -> str:
    """5.0 kg -> "5 kg"; 0.9 l -> "900 ml"; 12 un -> "12 unidades"."""
    if not qtd:
        return ""
    un = {"kg": "kg", "l": "litros", "un": "unidades", "unid": "unidades"}.get((unidade or "").lower())
    if not un:
        return ""
    if un in ("kg", "litros") and qtd < 1:
        qtd, un = qtd * 1000, "g" if un == "kg" else "ml"
    txt = f"{round(qtd, 2):g}".replace(".", ",")
    return f"{txt} {un}" if txt != "1" else {"litros": "1 litro", "unidades": "1 unidade"}.get(un, f"1 {un}")


# ---------------------------------------------------------------- dados
def _n_mercados() -> int:
    return _DEP["memo"]("paginas-mercados", 4 * 3600, lambda: _com_conn(
        lambda c: c.execute("SELECT count(*) AS n FROM mercados WHERE ativo = 1").fetchone()["n"]))


def _dados(a: Assunto) -> dict:
    """{"produtos": [...], "frescos": [...]} do assunto, dos vendidos em mais mercados para os vendidos em menos."""
    def busca(conn):
        frescos = _DEP["memo"]("paginas-frescos", 4 * 3600, lambda: _DEP["frescos"](conn))
        grupos = _DEP["agrupar"](r for r in frescos if r["categoria"] != "outros" and re.search(a.regra, _norm(r["nome"])))
        grupos.sort(key=lambda g: (-g["n_mercados"], len(g["nome"]), g["menor_preco"]))   # nome curto = o mais comum
        # carne e fruta: a pessoa procura o que é por peso; embalado, só o que dá para comparar
        minimo = 2 if a.secao in _FRESCAS and len(grupos) >= 4 else 1
        produtos = [dict(r) for r in conn.execute(
            """WITH p AS (SELECT ean, nome_canonico AS nome, unidade, qtd_embalagem AS qtd, imagem_url AS foto FROM produtos
                          WHERE n_mercados >= ? AND ean NOT IN (SELECT ean FROM produto_equivalente)
                            AND ' ' || replace(replace(lower(unaccent(nome_canonico)), '-', ' '), '/', ' ') || ' ' ~ ?
                          ORDER BY n_mercados DESC, nome_canonico, ean LIMIT 250)
               SELECT p.ean, p.nome, p.unidade, p.qtd, p.foto, min(pa.preco) AS menor, max(pa.preco) AS maior,
                      count(DISTINCT pa.mercado_id) AS n
               FROM p JOIN precos_atual_unif pa ON pa.ean = p.ean JOIN mercados m ON m.id = pa.mercado_id AND m.ativo = 1
               GROUP BY p.ean, p.nome, p.unidade, p.qtd, p.foto ORDER BY n DESC, p.nome, p.ean""", (minimo, a.regra)).fetchall()]
        for p in produtos:
            p["qtd"], p["unidade"] = normalizar.tamanho(p["nome"], p["qtd"], p["unidade"])
        return {"produtos": produtos, "frescos": grupos}
    return _DEP["memo"](f"pagina:{a.slug}", 4 * 3600, lambda: _com_conn(busca))


def _por(medida: dict | None) -> str:
    """{"preco": 4.38, "un": "kg"} -> " <i>R$ 4,38/kg</i>"."""
    return f' <i>{brl(medida["preco"])}/{medida["un"]}</i>' if medida else ""


def _tamanhos(produtos: list[dict]) -> list[dict]:
    """Até 4 tamanhos mais comuns (4 produtos ou mais), do menor para o maior: o mais barato e o preço médio."""
    grupos = defaultdict(list)
    for p in produtos:
        if t := _tamanho(p["qtd"], p["unidade"]):
            grupos[t].append(p)
    out = []
    for t, ps in sorted(grupos.items(), key=lambda g: -len(g[1]))[:4]:
        meio = sorted(p["menor"] for p in ps)[len(ps) // 2]
        ps = [p for p in ps if .4 * meio <= p["menor"] <= 4 * meio]   # medida ou preço errado no site do mercado não vira "o mais barato"
        if len(ps) >= 4:
            out.append({"tamanho": t, "qtd": ps[0]["qtd"], "n": len(ps), "barato": min(ps, key=lambda p: p["menor"]),
                        "medio": sum(p["menor"] for p in ps) / len(ps)})
    return sorted(out, key=lambda g: g["qtd"])


def _caminho(p: dict) -> str:
    return f"/preco/{_slug(p['nome'])}-{p['ean']}"


# ---------------------------------------------------------------- telas
def _pagina(titulo: str, descricao: str, caminho: str, corpo: str, trilha: list[tuple[str, str]], foto: str | None = None,
            ld: dict | None = None, indexar: bool = True) -> HTMLResponse:
    site = _DEP["site"]
    passos = [("PouPou", "/"), *trilha]
    dados = [{"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i, "name": n, "item": site + c} for i, (n, c) in enumerate(passos, 1)]}]
    if ld:
        dados.append({"@context": "https://schema.org", **ld})
    troca = {
        "titulo": escape(titulo), "descricao": escape(descricao), "endereco": escape(site + caminho),
        "foto": escape(foto or f"{site}/icons/compartilhar.jpg"),
        "robos": "" if indexar else '<meta name="robots" content="noindex">',
        "dados": json.dumps(dados, ensure_ascii=False).replace("<", "\\u003c"),
        "trilha": " <i>›</i> ".join(f'<a href="{escape(c)}">{escape(n)}</a>' for n, c in passos[:-1]),
        "corpo": corpo,
    }
    html = (_DEP["raiz"] / "front" / "precos.html").read_text(encoding="utf-8")
    return HTMLResponse(re.sub(r"\{\{(\w+)\}\}", lambda m: troca[m[1]], html), headers=GUARDAR)


def _foto(url: str | None, classe: str = "", px: int = 300) -> str:
    u = url if str(url or "").startswith("https://") else ""
    u = re.sub(r"(vteximg\.com\.br/arquivos/ids/\d+)/", rf"\1-{px}-{px}/", u)
    img = f'<img src="{escape(u)}" alt="" width="{px}" height="{px}" loading="lazy" decoding="async" onerror="this.remove()">' if u else ""
    return f'<span class="foto {classe}">{img}</span>'


def _linha(href: str, foto: str | None, nome: str, preco: str, *detalhes: str) -> str:
    return (f'<li><a href="{escape(href)}"{NO_APP if href.startswith("/?") else ""}>{_foto(foto)}<span class="n">{escape(nome)}</span>'
            f'<span class="p"><b>{escape(preco)}</b>{"".join(f"<small>{escape(d)}</small>" for d in detalhes if d)}</span></a></li>')


def _quantos(n: int) -> str:
    return f"{n} mercado{'s' if n > 1 else ''}"


def _linha_produto(p: dict) -> str:
    ate = f"até {brl(p['maior'])}" if p["maior"] - p["menor"] >= .01 else ""
    return _linha(_caminho(p), p["foto"], p["nome"], brl(p["menor"]), ate, _quantos(p["n"]))


def _fresco(g: dict) -> tuple[str, str]:
    """(nome, preço): por quilo, o peso da caixa e o "Preço por quilo na peça" que alguns mercados põem no nome só atrapalham."""
    nome = re.sub(r"\s+Preço por quilo.*$", "", g["nome"], flags=re.I)
    if g["rotulo"] != "R$/kg":
        return nome, brl(g["menor_pacote"])
    return re.sub(r"\s+(\d+([.,]\d+)?\s*(kg|g)|kg|quilo)\.?$", "", nome, flags=re.I), brl(g["menor_preco"]) + "/kg"


def _linha_fresco(g: dict) -> str:
    mais = f"e mais {_quantos(g['n_mercados'] - 1)}" if g["n_mercados"] > 1 else ""
    return _linha(f"/?busca={_slug(g['chave']).replace('-', '+')}&{ORIGEM}", g["imagem_url"], *_fresco(g),
                  g["precos"][0]["mercado"], mais)


def _fichas(itens: list[Assunto]) -> str:
    return '<div class="fichas">' + "".join(f'<a href="/precos/{a.slug}">{escape(a.nome)}</a>' for a in itens) + "</div>"


@router.get("/precos")
def indice():
    secoes = defaultdict(list)
    for a in ASSUNTOS.values():
        secoes[a.secao].append(a)
    corpo = "<h1>Preços de supermercado em Campinas</h1>" + "".join(
        f"<section><h2>{escape(s)}</h2>{_fichas(itens)}</section>" for s, itens in secoes.items())
    return _pagina("Preços de supermercado em Campinas hoje | PouPou",
                   f"Quanto custam arroz, café, leite, carne, frutas e mais de 100 outros itens em {_n_mercados()} supermercados "
                   "de Campinas e região. Preços de hoje.", "/precos", corpo, [("Preços", "/precos")])


@router.get("/precos/{slug}")
@_sem_pressa
def assunto(slug: str):
    a = ASSUNTOS.get(slug)
    if not a:
        raise HTTPException(status_code=404, detail="página não encontrada")
    d = _dados(a)
    produtos, frescos, tamanhos = d["produtos"], d["frescos"], _tamanhos(d["produtos"])
    if not produtos and not frescos:
        raise HTTPException(status_code=404, detail="sem preço hoje")
    n, hoje = _n_mercados(), _hoje()
    if frescos and a.secao in _FRESCAS:
        resumo = ", ".join("{}: {}".format(*_fresco(g)) for g in frescos[:3])
    elif tamanhos:
        comuns = sorted(tamanhos, key=lambda t: -t["n"])[:2]
        resumo = f"{a.nome} " + " e ".join(f"de {t['tamanho']} a partir de {brl(t['barato']['menor'])}" for t in comuns)
    else:
        resumo = f"{a.nome} a partir de {brl(min(p['menor'] for p in produtos[:40]))}"
    tabela = "" if not tamanhos else (
        '<table><thead><tr><th scope="col">Tamanho</th><th scope="col">Mais barato</th><th scope="col">Preço médio</th></tr></thead><tbody>'
        + "".join(f'<tr><th scope="row">{escape(t["tamanho"])}</th><td><a href="{escape(_caminho(t["barato"]))}"><b>{brl(t["barato"]["menor"])}</b>{_por(normalizar.por_medida(t["barato"]["nome"], t["barato"]["menor"]))}'
                  f'<small>{escape(t["barato"]["nome"])}</small></a></td><td>{brl(t["medio"])}</td></tr>' for t in tamanhos) + "</tbody></table>")
    lista_f = f'<ul class="itens">{"".join(map(_linha_fresco, frescos[:24]))}</ul>' if frescos else ""
    lista_p = f'<ul class="itens">{"".join(map(_linha_produto, produtos[:40]))}</ul>' if produtos else ""
    if lista_f and lista_p:
        lista_f, lista_p = f"<h2>Por peso</h2>{lista_f}", f"<h2>Embalados</h2>{lista_p}"
    vizinhos = [x for x in ASSUNTOS.values() if x.secao == a.secao and x.slug != a.slug]
    corpo = (f"<h1>Preço {escape(a.de)} em Campinas hoje</h1>"
             f'<p class="sub">{hoje:%d/%m/%Y} · {n} supermercados de Campinas e região</p>{tabela}'
             f'<a class="ir"{NO_APP} href="/?busca={_slug(a.nome).replace("-", "+")}&amp;{escape(ORIGEM)}">Ver onde está mais barato</a>'
             + (lista_f + lista_p if a.secao in _FRESCAS or "frios" in a.secao else lista_p + lista_f)
             + f"<section><h2>Outros preços</h2>{_fichas(vizinhos)}</section>")
    return _pagina(f"Preço {a.de} em Campinas hoje | PouPou", f"{resumo}. Compare os preços {a.de} em {n} supermercados de Campinas e região.",
                   f"/precos/{a.slug}", corpo, [("Preços", "/precos"), (a.nome, f"/precos/{a.slug}")])


def _grafico(pontos: list[dict], hoje: date) -> str:
    """O menor preço de cada dia, em uma linha só. Texto em HTML (o SVG estica)."""
    mudou = {str(p["coletado_em"])[:10]: p["preco"] for p in pontos}
    if not mudou:
        return ""
    dia, serie, atual = date.fromisoformat(min(mudou)), [], None
    while dia <= hoje:
        atual = mudou.get(dia.isoformat(), atual)
        serie.append((dia, atual))
        dia += timedelta(days=1)
    serie = serie[-DIAS_GRAFICO:]
    if len(serie) < 7:
        return ""
    precos = [v for _, v in serie]
    mn, mx = min(precos), max(precos)
    folga = max((mx - mn) * .15, mn * .03, .05)
    base, topo, w, h = max(0, mn - folga), mx + folga, 1000, 150
    y = lambda v: round(h - (v - base) / (topo - base) * h, 1)   # noqa: E731
    linha = " ".join(f"{i / (len(serie) - 1) * w:.1f},{y(v)}" for i, v in enumerate(precos))
    marcas = [mn] if mx - mn < .02 else [mx, mn]
    i_min = max(i for i, v in enumerate(precos) if v == mn)
    quando = "hoje" if serie[i_min][0] == hoje else f"em {serie[i_min][0]:%d/%m}"
    dias = escape(json.dumps([[f"{d:%d/%m}", brl(v)] for d, v in serie], ensure_ascii=False))
    return (f'<section><h2>Menor preço por dia</h2><p class="sub">O menor em {len(serie)} dias foi <b>{brl(mn)}</b>, {quando}</p>'
            f'<div class="graf"><div class="eixo" aria-hidden="true">'
            + "".join(f'<span style="top:{y(v) / h * 100:.1f}%">{brl(v)}</span>' for v in marcas)
            + f'</div><div class="area" role="img" aria-label="Menor preço de cada dia, de {brl(mn)} a {brl(mx)}" data-dias="{dias}">'
            f'<svg viewBox="0 0 {w} {h}" preserveAspectRatio="none" aria-hidden="true">'
            + "".join(f'<line x1="0" x2="{w}" y1="{y(v)}" y2="{y(v)}"/>' for v in marcas)
            + f'<polyline points="{linha}"/></svg><span class="ponto" style="top:{y(precos[-1]) / h * 100:.1f}%"></span>'
            f'<span class="fio" hidden></span><span class="dica" hidden></span></div></div>'
            f'<div class="datas" aria-hidden="true"><span>{serie[0][0]:%d/%m}</span><span>hoje</span></div></section>')


@router.get("/preco/{caminho}")
@_sem_pressa
def produto(caminho: str):
    m = re.fullmatch(r"(?:.*-)?(\d{8,14})", caminho)
    if not m:
        raise HTTPException(status_code=404, detail="página não encontrada")
    ean = _com_conn(lambda c: database.principais(c, [m[1]])[m[1]])   # outro código do mesmo produto: vai para o principal
    p = _DEP["produto"](ean, None, None)      # sem login = o que o visitante vê (já sem os mercados)
    precos = [r["preco"] for r in p["ranking"]]
    if not precos:
        raise HTTPException(status_code=404, detail="sem preço hoje")
    p = {"ean": ean, "nome": p["nome"], "marca": p["marca"], "foto": p["imagem_url"], "qtd": p["qtd_embalagem"],
         "unidade": p["unidade"], "por": p["por_medida"], "menor": min(precos), "maior": max(precos), "n": len(precos)}
    if _caminho(p) != f"/preco/{caminho}":
        return RedirectResponse(_caminho(p), status_code=301)
    series = _DEP["historico"](ean, None, None)["series"]
    nome = _norm(p["nome"])
    a = max((x for x in ASSUNTOS.values() if re.search(x.regra, nome)), key=lambda x: len(x.regra), default=None)
    outros = sorted((o for o in _dados(a)["produtos"] if o["ean"] != ean),
                    key=lambda o: ((o["qtd"], o["unidade"]) != (p["qtd"], p["unidade"]), -o["n"]))[:8] if a else []
    varia = p["maior"] - p["menor"] >= .01
    faixa = f"de {brl(p['menor'])} a {brl(p['maior'])}" if varia else brl(p["menor"])
    corpo = (f'<div class="topo">{_foto(p["foto"], "grande", 500)}<div><h1>{escape(p["nome"])}</h1>'
             f'<p class="rot">Menor preço hoje em Campinas</p><p class="valor">{brl(p["menor"])}{_por(p["por"])}</p>'
             + (f'<p class="sub">Até {brl(p["maior"])} em outro mercado. Vendido em {_quantos(p["n"])}.</p>' if varia else
                f'<p class="sub">Vendido em {_quantos(p["n"])}.</p>')
             + f'<a class="ir"{NO_APP} href="/?produto={ean}&amp;{escape(ORIGEM)}">Ver onde está mais barato</a></div></div>'
             + _grafico(series[0]["pontos"] if series else [], _hoje())
             + (f'<section><h2>Compare com outros</h2><ul class="itens">{"".join(map(_linha_produto, outros))}</ul></section>' if outros else ""))
    foto = p["foto"] if str(p["foto"] or "").startswith("https://") else None
    ld = {"@type": "Product", "name": p["nome"], "gtin": ean, **({"image": foto} if foto else {}),
          **({"brand": {"@type": "Brand", "name": p["marca"]}} if p["marca"] else {}),
          "offers": {"@type": "AggregateOffer", "priceCurrency": "BRL", "lowPrice": f"{p['menor']:.2f}",
                     "highPrice": f"{p['maior']:.2f}", "offerCount": p["n"], "availability": "https://schema.org/InStock"}}
    return _pagina(f"{p['nome']}: preço em Campinas | PouPou",
                   f"{p['nome']}: {faixa} em {_quantos(p['n'])} de Campinas e região. "
                   "Veja o histórico de preço e onde está mais barato.", _caminho(p), corpo,
                   [("Preços", "/precos"), *([(a.nome, f"/precos/{a.slug}")] if a else []), (p["nome"], _caminho(p))],
                   foto=foto, ld=ld, indexar=p["n"] >= MIN_MERCADOS)


# ---------------------------------------------------------------- para os robôs dos buscadores
@router.get("/sitemap.xml")
def mapa():
    def monta(conn):
        prods = conn.execute("SELECT ean, nome_canonico AS nome FROM produtos WHERE n_mercados >= ? "
                             "AND ean NOT IN (SELECT ean FROM produto_equivalente) ORDER BY n_mercados DESC, ean LIMIT 45000",
                             (MIN_MERCADOS,)).fetchall()
        return ["/", "/precos", *(f"/precos/{s}" for s in ASSUNTOS), *(_caminho(p) for p in prods)]
    ends = _DEP["memo"]("mapa-do-site", 12 * 3600, lambda: _com_conn(monta))
    xml = "".join(f"<url><loc>{escape(_DEP['site'] + e)}</loc></url>" for e in ends)
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{xml}</urlset>',
                    media_type="application/xml", headers=GUARDAR)


@router.get("/robots.txt")
def robos():
    """Aberto aos buscadores. Fora: robôs de ferramentas de marketing, que leriam milhares de páginas sem trazer cliente."""
    fora = "".join(f"User-agent: {r}\n" for r in ("AhrefsBot", "SemrushBot", "MJ12bot", "DotBot", "BLEXBot", "DataForSeoBot"))
    return PlainTextResponse(f"User-agent: *\nAllow: /\n\n{fora}Disallow: /\n\nSitemap: {_DEP['site']}/sitemap.xml\n",
                             headers={"Cache-Control": "public, max-age=3600"})
