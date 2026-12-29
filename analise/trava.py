"""Trava: preço sem sentido não entra no app. Vai para a lista "em dúvida" (privado.precos_duvida).

O preço da loja quase sempre está certo; o que engana é comparar coisas diferentes com o mesmo código
de barras. Em dez/2026, dos 71 mil preços das lojas de Campinas, os absurdos eram quase todos isto:
  caixa x unidade   Trident a R$ 3,85 ao lado da caixa com 21 a R$ 48,09
  outro produto     caldo Maggi cadastrado com o código de um aperitivo de R$ 15,99
  preço de enfeite  o Savegnago punha R$ 9,50 em tudo que acabava, até em uísque de R$ 799

Por isso o preço longe dos outros só fica em dúvida se o NOME ou o TAMANHO também não batem com o que o
app mostra: promoção de verdade, do mesmo produto, continua aparecendo por mais barata que esteja. Sem
explicação no nome, só o que está 5 vezes longe de todos e ninguém confirma. Mudança brusca num produto
que só um mercado vende espera ESPERA_HORAS e entra se o preço continuar igual.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from statistics import median

from analise import normalizar

LONGE = 2.5          # entre um preço e o seguinte há um buraco de mais de 2,5 vezes: são dois grupos
MUITO_LONGE = 5      # sozinho e tão longe assim, fica em dúvida mesmo com o nome igual
SALTO = 3.3          # o preço do próprio mercado mudou mais do que isso de uma vez
ESPERA_HORAS = 20    # e só entra se continuar igual na coleta do dia seguinte
ENFEITE_MIN = 60     # o mesmo valor em tantos produtos de uma lista que não pode ser preço
ENFEITE_PCT = 0.02
PALAVRAS_MIN = 0.34  # menos do que isso em comum: não é o mesmo produto
PACOTE_MAX = 200     # "Ref: 9099 un" não é um pacote com 9.099

_RUIDO = set("a o e de da do das dos com sem para em no na c p s un und unid unidade unidades pct pacote cx caixa "
             "display embalagem kg g gr ml l lt litro litros tipo sabor".split())
_MED = r"(?:g|gr|kg|ml|l|lt)\b"
_RE_QTD = re.compile(r"(\d+)\s*(?:unidades?|unids?|unds?|un|u)\b|\bc/?\s*(\d+)\b(?!\s*" + _MED + r")|"
                     r"\bcom\s+(\d+)\b(?!\s*(?:%|" + _MED + r"))|\b(\d+)\s*x\s*[\d.,]+\s*" + _MED + r"|"
                     r"\b(?:pack|kit|jogo|conjunto|fardo|leve|lv)\s*(?:com|c/|de)?\s*(\d+)\b")


@dataclass
class Duvida:
    motivo: str                 # 'caixa' | 'tamanho' | 'produto' | 'longe' | 'salto' | 'enfeite'
    referencia: float | None    # quanto os outros cobram (ou quanto este mercado cobrava)


@dataclass
class Contexto:
    """O que se sabe do código de barras fora desta coleta."""
    nome: str | None = None                               # nome que o app mostra
    outros: list[float] = field(default_factory=list)     # preço de hoje nos outros mercados
    parados: list[float] = field(default_factory=list)    # os que estão em dúvida só por estarem longe
    antes: float | None = None                            # último preço deste mercado
    espera: float = 0                                     # há quantas horas este preço já está em dúvida


def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9%/., ]", " ", normalizar._limpo(s))


def _vezes(a: float, b: float) -> float:
    return max(a, b) / max(min(a, b), 0.0001)


def pacote(nome: str | None) -> int:
    """'Caixa com 21 unidades' -> 21; 'Hambúrguer 36x90g' -> 36; sem indicação -> 1."""
    n = [int(next(g for g in m.groups() if g)) for m in _RE_QTD.finditer(_norm(nome))]
    return max([q for q in n if q <= PACOTE_MAX] + [1])


def _cada(nome: str | None) -> tuple[float, str] | None:
    """Tamanho de cada unidade: 'Hambúrguer 36x90g' -> (0.09, 'kg')."""
    nome = normalizar._RE_NUTRIENTE.sub(" ", nome or "")
    m = normalizar._RE_NXM.search(nome)
    q, u = (m.group(2), m.group(3)) if m else (None, None)
    if not m:
        m = normalizar._RE_PESO.search(nome) or normalizar._RE_VOL.search(nome)
        if not m:
            return None
        q, u = m.group(1), m.group(2)
    u = u.lower()
    pequena = u.startswith("g") or u == "ml"
    q = normalizar._para_float(q, u) / (1000 if pequena else 1)
    return (q, "kg" if u[0] in "gkq" else "l") if q > 0 else None


def _palavras(nome: str | None) -> set[str]:
    return {(w.rstrip("s") if len(w) > 3 else w)[:5]
            for w in re.findall(r"[a-z]{2,}", _norm(nome)) if w not in _RUIDO}


def _quantidade(a: str, b: str) -> tuple[str | None, list[float]]:
    """('caixa' | 'tamanho' | None, quantas vezes `a` tem mais que `b`: uma conta para cada leitura do nome)."""
    ca, cb, pa, pb = _cada(a), _cada(b), pacote(a), pacote(b)
    if not ca or not cb or ca[1] != cb[1]:
        return ("caixa", [pa / pb]) if _vezes(pa, pb) >= 2 and max(pa, pb) >= 3 else (None, [])
    a1, b1 = ca[0], cb[0]
    if _vezes(a1 * pa, b1 * pb) < 1.15 or (pa == pb and (
            _vezes(a1, b1) < 1.6 or _vezes(a1 * pa, b1) < 1.15 or _vezes(a1, b1 * pb) < 1.15)):
        return None, []         # 5x180g = 900g; "10x2,3g" = "10 saquinhos 23g"
    contas = [a1 / b1] if pa == pb else [a1 * pa / (b1 * pb), a1 * pa / b1, a1 / (b1 * pb)]
    return ("tamanho" if pa == pb else "caixa"), [q for q in contas if _vezes(q, 1) >= 1.6]


def conflito(nome_loja: str | None, nome_app: str | None, vezes: float) -> str | None:
    """O nome da loja e o do app são do mesmo produto? None = sim. `vezes`: quanto o preço da loja é o dos outros
    (0,1 = dez vezes mais barato). Quantidade só conta se explica o preço: quem tem menos tem que custar menos."""
    if not nome_loja or not nome_app:
        return None
    motivo, contas = _quantidade(nome_loja, nome_app)
    if any((q > 1) == (vezes > 1) and _vezes(vezes, 1) >= _vezes(q, 1) / 3 for q in contas):
        return motivo
    x, y = _palavras(nome_loja), _palavras(nome_app)
    if x and y and len(x & y) / len(x | y) < PALAVRAS_MIN and len(x & y) / min(len(x), len(y)) < 0.5:
        return "produto"
    return None


def semelhanca(a: str | None, b: str | None) -> float:
    """0 a 1: quanto dois anúncios parecem ser o mesmo produto (palavras em comum; tamanho diferente zera)."""
    x, y = _palavras(a), _palavras(b)
    if not x or not y or _quantidade(a, b)[1]:
        return 0.0
    return len(x & y) / len(x | y)


def grupos(preco: float, outros: list[float]) -> tuple[list[float], list[float]]:
    """(quem cobra parecido, quem está do outro lado de um buraco de preço)."""
    todos = sorted([preco, *outros])
    i = j = todos.index(preco)
    while i > 0 and todos[i] <= LONGE * todos[i - 1]:
        i -= 1
    while j < len(todos) - 1 and todos[j + 1] <= LONGE * todos[j]:
        j += 1
    perto = todos[i:j + 1]
    perto.remove(preco)
    return perto, todos[:i] + todos[j + 1:]


def enfeites(precos: list[float]) -> set[float]:
    """Valor repetido demais numa lista é aviso do mercado, não preço (R$ 9,50 em 800 produtos)."""
    comum = Counter(round(p, 2) for p in precos).most_common(8)
    if len(precos) < 500 or len(comum) < 8:
        return set()
    normal = comum[-1][1]       # o 8º mais repetido dá a medida do que é normal nesse mercado
    return {p for p, n in comum if n >= max(ENFEITE_MIN, ENFEITE_PCT * len(precos), 3 * normal)}


def avaliar(preco: float, nome_loja: str | None, ctx: Contexto, de_enfeite=frozenset()) -> Duvida | None:
    """None = pode entrar no app. Duvida = guarda na lista e não mostra."""
    perto, longe = grupos(preco, ctx.outros)
    if round(preco, 2) in de_enfeite and not perto and not (ctx.antes and _vezes(preco, ctx.antes) < 1.5):
        return Duvida("enfeite", ctx.antes or (median(longe) if longe else None))
    if longe:
        ref = median(longe)
        motivo = conflito(nome_loja, ctx.nome, preco / ref)
        # se alguém cobra parecido, nome diferente é só o jeito de escrever; caixa x unidade continua valendo
        # (dois vendem a unidade e dois vendem a caixa, todos com o mesmo código)
        if motivo and not (motivo == "produto" and perto):
            return Duvida(motivo, ref)
    todos = ctx.outros + ctx.parados
    if todos and min(_vezes(preco, p) for p in todos) >= MUITO_LONGE:
        return Duvida("longe", median(todos))
    if not ctx.outros and ctx.antes and _vezes(preco, ctx.antes) > SALTO and ctx.espera < ESPERA_HORAS:
        return Duvida("salto", ctx.antes)
    return None
