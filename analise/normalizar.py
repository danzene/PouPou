"""Normalização de embalagem -> preço por unidade (R$/kg, R$/L, R$/un).

A VTEX não entrega a gramatura limpa (measurementUnit costuma ser 'un'), então
extraímos do NOME do produto. É intencionalmente CONSERVADOR: quando o nome não
deixa a medida clara, devolvemos None e o preço/unidade fica NULL — melhor não ter
o dado do que exibir um R$/kg errado.

Base canônica: peso -> kg, volume -> L, contagem -> un.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

__all__ = ["Medida", "extrair_medida", "por_medida", "preco_por_unidade", "tamanho"]


@dataclass(frozen=True)
class Medida:
    qtd_base: float   # quantidade total na unidade base (kg, L ou un)
    unidade: str      # 'kg' | 'l' | 'un'
    rotulo: str       # 'R$/kg' | 'R$/L' | 'R$/un'


def _para_float(txt: str, unidade: str = "") -> float:
    """'1,5' -> 1.5 ; '500' -> 500.0. Em grama e ml, '1.150' e '1,010' são milhar: 1150 g, 1010 g (e '0,380 g' é 0,38 g)."""
    if unidade.lower() in _PESO_G | _VOL_ML and re.fullmatch(r"[1-9]\d{0,2}[.,]\d{3}", txt):
        return float(re.sub(r"[.,]", "", txt))
    return float(txt.replace(",", "."))


_NUM = r"(\d+(?:[.,]\d+)?)"

# 1) Multipack explícito: "6x350ml", "12 x 90g", "4X1L"
_RE_NXM = re.compile(rf"(\d+)\s*[xX]\s*{_NUM}\s*(kg|g|gr|ml|l)\b", re.IGNORECASE)
# 1b) Multipack com palavra de embalagem: "40 Sachês 5g", "10 cápsulas 10g", "12 sticks 2g"
#     (a palavra tem que ser de EMBALAGEM p/ não confundir com marca tipo "3 Corações")
_RE_NUNIT_M = re.compile(
    rf"(\d+)\s*(saches?|sach[eê]s?|saquinhos?|envelopes?|tabletes?|c[aá]psulas?|sticks?|"
    rf"por[cç][oõ]es?|unidades?)\s*(?:de\s*)?{_NUM}\s*(kg|g|gr|ml|l)\b",
    re.IGNORECASE,
)
# 2) Peso: 500g, 1kg, 1,02 kg
_RE_PESO = re.compile(rf"{_NUM}\s*(kgs?|kilos?|quilos?|g|gr|gramas?)\b", re.IGNORECASE)
# 3) Volume: 2l, 1,5 L, 350ml
_RE_VOL = re.compile(rf"{_NUM}\s*(litros?|lts?|ml|l)\b", re.IGNORECASE)
# 4) Contagem: "c/ 4", "com 12 unidades", "12 rolos", "leve 2" ("vela N.7 un" é o número 7, não 7 velas)
_RE_CONT = re.compile(
    rf"(?:com|c/|contém|contem|leve|caixa com|pacote com|cartela com)?\s*(?<![\d.,])(?<!\bn)(?<!\bn[.º° ])(?<!\bn[.º°] ){_NUM}\s*"
    r"(unidades?|und|unids?|un|rolos?|folhas?|saches?|sach[eê]s?|c[aá]psulas?|comprimidos?|"
    r"fraldas?|pe[cç]as?|guardanapos?|filtros?)\b",
    re.IGNORECASE,
)
# multiplicador de bundle sobre peso/volume: "leve 2", "kit 3", "c/ 6", "com 12" (nunca "com 20%" nem "leve 10,1kg")
_RE_MULT = re.compile(r"(?:leve|kit|pack|pacote com|caixa com|com|c/)\s*0*(\d+)\b(?![.,]\d|\s*(?:%|kg|g|gr|gramas?|ml|l|lts?|litros?)\b|\s*%)",
                      re.IGNORECASE)

_PESO_G = {"g", "gr", "grama", "gramas"}     # convertem para kg dividindo por 1000
_VOL_ML = {"ml"}                              # convertem para L dividindo por 1000
# "14g Protein", "3g de fibras": é o que tem no rótulo, não o peso da embalagem
_RE_NUTRIENTE = re.compile(r"\d+(?:[.,]\d+)?\s*g\s*(?:de\s*)?(?:prote[ií]n|carbo|fibra)\w*", re.IGNORECASE)


def extrair_medida(nome: str | None) -> Medida | None:
    if not nome:
        return None
    nome = _RE_NUTRIENTE.sub(" ", nome)

    # 1) Multipack N x M<unidade> — total = N * M, base pela unidade
    m = _RE_NXM.search(nome)
    if m:
        n = int(m.group(1))
        u = m.group(3).lower()
        q = _para_float(m.group(2), u)
        if u in _PESO_G or u in {"kg"}:
            base = n * (q / 1000 if u in _PESO_G else q)
            return Medida(round(base, 6), "kg", "R$/kg")
        base = n * (q / 1000 if u in _VOL_ML else q)  # ml/l
        return Medida(round(base, 6), "l", "R$/L")

    # 1b) "N <embalagem> M<unidade>" -> total = N * M
    m = _RE_NUNIT_M.search(nome)
    if m:
        n = int(m.group(1))
        u = m.group(4).lower()
        q = _para_float(m.group(3), u)
        if u in _PESO_G or u == "kg":
            base = n * (q / 1000 if u in _PESO_G else q)
            return Medida(round(base, 6), "kg", "R$/kg")
        base = n * (q / 1000 if u in _VOL_ML else q)
        return Medida(round(base, 6), "l", "R$/L")

    # 2) Peso
    m = _RE_PESO.search(nome)
    if m:
        u = m.group(2).lower()
        q = _para_float(m.group(1), u)
        kg = q / 1000 if u in _PESO_G else q
        kg *= _mult_bundle(nome)
        return Medida(round(kg, 6), "kg", "R$/kg")

    # 3) Volume
    m = _RE_VOL.search(nome)
    if m:
        u = m.group(2).lower()
        q = _para_float(m.group(1), u)
        litros = q / 1000 if u in _VOL_ML else q
        litros *= _mult_bundle(nome)
        return Medida(round(litros, 6), "l", "R$/L")

    # 4) Contagem
    m = _RE_CONT.search(nome)
    if m:
        n = _para_float(m.group(1))
        if n > 0:
            return Medida(n, "un", "R$/un")

    return None


def _mult_bundle(nome: str) -> int:
    """'Leve 2'/'Kit 3' vira multiplicador de embalagem (bundle). Padrão 1."""
    m = _RE_MULT.search(nome)
    if m:
        n = int(m.group(1))
        if 1 < n <= 24:  # sanidade: ignora números absurdos
            return n
    return 1


def preco_por_unidade(preco: float, medida: Medida | None) -> tuple[float | None, str | None]:
    """Devolve (valor_por_unidade_base, rótulo). (None, None) se não dá para normalizar."""
    if medida is None or medida.qtd_base <= 0:
        return None, None
    return round(preco / medida.qtd_base, 4), medida.rotulo


# ---- o que o CLIENTE vê: "500 g · R$ 11,98/kg". Regra mais dura: na dúvida, não mostra.
_RE_CONTEUDO = re.compile(r"(?<![\w.,])(\d{1,4}(?:[.,]\d{1,3})?)\s*(kgs?|quilos?|kilos?|g|gr|grs|gramas?|ml|l|lts?|litros?)(?![a-z0-9])")
# "com 6", "leve 3", "10 unidades", "6x350ml", "1kg + 200g": o peso escrito pode ser de cada um ou do pacote todo
_RE_DUVIDA = re.compile(
    r"\b(leve|pague|gratis|kit|pack|combo|fardo|display|cada)\b|\bcx\s*\d|\d\s*x\s*\d|\+|"
    r"(\bcom|\bc/|\bc)\s*\d+(?![\d.,]*\s*(?:%|(?:kg|g|gr|ml|l|lt|litros?)\b))|"
    r"(?<![\d.,])(?!0*1\s*un)\d+\s*(un|und|unids?|unidades?|sac?hes?|sachets?|saquinhos?|capsulas?|caps|tabletes?|envelopes?|sticks?|pecas?|pares|"
    r"rolos?|folhas?|comprimidos?|latas?|garrafas?|pacotes?|potes?|bisnagas?|barras?|pastilhas?|doses?|porcoes)\b")
# aqui litro e quilo são a capacidade ou o tamanho de quem usa, não o que vem dentro
_RE_NAO_COMPARA = re.compile(
    r"^(pote|porta|copo|taca|caneca|xicara|jarra|bule|garrafa|panela|frigideira|assadeira|forma|caldeirao|cacarola|leiteira|marmita|lancheira|squeeze|"
    r"cooler|caixa|conservador|bolsa|mochila|cesto|cesta|lixeira|balde|bacia|sacos?|sacola|conjunto|jogo|aparelho|forno|fritadeira|chaleira|cafeteira|"
    r"liquidificador|batedeira|balanca|piscina|vaso|fraldas?|absorventes?|papel|toalhas?|guardanapos?|planta|regador|borrifador|pulverizador|dispenser|"
    r"organizador|escorredor|bebedouro|comedouro|aquario|botijao|galao vazio|mamadeira|tupperware|tigela|travessa|refratario|recipiente|embalagem|"
    r"filme|rolo|aluminio|espeto|ventilador|umidificador|difusor|extintor|bomba|mangueira|suporte|carrinho|lapis|batom|delineador|corretivo|sombra|blush|"
    r"esmalte|gloss|lip|cola|tinta|coloracao|vela|pilha)\b|"
    r"\b(lixo|termic[ao]|hermetic[ao]|vazi[ao]|plasutil|plasvale|sanremo|jaguar|capacidade)\b")


def _limpo(nome: str | None) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", nome or "") if not unicodedata.combining(c)).lower()


def _no_nome(nome: str | None) -> tuple[float, str] | None:
    """O tamanho em kg ou litros, só quando o nome diz UM peso ou volume e nada sugere outra conta."""
    n = _RE_NUTRIENTE.sub(" ", _limpo(nome))
    if _RE_DUVIDA.search(n):
        return None
    achados = set()
    for txt, u in _RE_CONTEUDO.findall(n):
        pequena = "ml" if u == "ml" else "g" if u.startswith("g") else ""
        q = _para_float(txt, pequena)
        achados.add((round(q / 1000 if pequena else q, 6), "kg" if u.startswith(("k", "q", "g")) else "l"))
    return achados.pop() if len(achados) == 1 else None


def tamanho(nome: str | None, qtd: float | None, unidade: str | None) -> tuple[float | None, str | None]:
    """O tamanho que aparece embaixo do nome: o que o nome diz; se ele não é claro, o guardado, quando os dois combinam."""
    if m := _no_nome(nome):
        return m if .002 <= m[0] <= (30 if m[1] == "kg" else 1000) else (None, None)
    m = extrair_medida(nome)
    if m and m.unidade == "un":
        return (m.qtd_base, "un") if 1 <= m.qtd_base <= 1000 and m.qtd_base % 1 == 0 else (None, None)
    if qtd and unidade in ("kg", "l") and .002 <= qtd <= 30 and (not m or m.unidade == unidade):
        return qtd, unidade
    return None, None


def por_medida(nome: str | None, preco: float | None, nas_lojas=()) -> dict | None:
    """{"preco": 11.98, "un": "kg"} para comparar tamanhos diferentes. None quando não dá para confiar na conta: nome
    ambíguo, valor fora do comum ou uma loja (nas_lojas = [(preço, preço por unidade)]) que descreve outro tamanho."""
    m = _no_nome(nome)
    if not preco or not m or m[0] == 1 or not .05 <= m[0] <= 30 or _RE_NAO_COMPARA.search(_limpo(nome)):
        return None
    if any(p and u and abs(p / u - m[0]) > .03 * m[0] for p, u in nas_lojas):
        return None
    v = round(preco / m[0], 2)
    return {"preco": v, "un": "kg" if m[1] == "kg" else "L"} if .5 <= v <= 300 else None


if __name__ == "__main__":  # auto-teste rápido: python -m analise.normalizar
    casos = [
        "Café Torrado e Moído Extraforte Brasileiro 500g",
        "Refrigerante Coca-Cola 2L",
        "Leite Integral Italac 1,5 L",
        "Água Mineral 6x500ml",
        "Margarina Delícia 500g com sal Leve 02 unidade",
        "Toalha Papel Folha Dupla Kitchen Com 2 Rolos",
        "Azeite Português Vila Flor Extra Virgem 500ml",
        "Arroz Tio João 5kg",
        "Sabonete Dove 90g c/ 6",
        "Papel Higiênico Neve 30m",  # não deve normalizar (metros)
    ]
    for nome in casos:
        med = extrair_medida(nome)
        ppu, rot = preco_por_unidade(10.0, med)
        print(f"{nome:52} -> {med}  (R$10 => {ppu} {rot or ''})")
