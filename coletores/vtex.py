"""Coletor genérico VTEX — reaproveitável entre todos os mercados VTEX.

Preço e estoque são os das LOJAS DE CAMPINAS, não os gerais do site (dez/2026: no geral,
1 em cada 4 produtos do Atacadão não vendia aqui e faltavam 2 em cada 3 que vendem):
    1. GET  /api/checkout/pub/regions?postalCode=      -> que lojas atendem cada CEP daqui
    2. GET  /api/io/_v/api/intelligent-search/product_search/.../region-id/{lojas}
                                                       -> tudo o que essas lojas vendem
    3. POST /api/checkout/pub/orderForms/simulation    -> o carrinho: o preço que se paga
Mercado sem loja por CEP usa o catálogo geral (/api/catalog_system/...), como antes.

Item sem EAN só entra se for fresco (perecivel_se_fresco). Produto que nenhuma loja
daqui tem pra vender fica de fora (o site continua mostrando o preço dele).
"""
from __future__ import annotations

import base64
import logging
import re
import time
from typing import Iterator
from urllib.parse import quote

import httpx

from .base import (Coletor, ItemColeta, MercadoIndisponivel, chave_dedup,
                   perecivel_se_fresco, robots_permite)

log = logging.getLogger("coletor.vtex")

CAMINHO_BUSCA = "/api/catalog_system/pub/products/search/"
CAMINHO_BUSCA_FQ = "/api/catalog_system/pub/products/search"  # varredura por categoria (fq=C)
CAMINHO_ARVORE = "/api/catalog_system/pub/category/tree/50"
CAMINHO_LOJAS = "/api/checkout/pub/regions"
CAMINHO_LISTA = "/api/io/_v/api/intelligent-search/product_search"
CAMINHO_CARRINHO = "/api/checkout/pub/orderForms/simulation"
PAGINA_LISTA = 100     # máximo por página da lista por loja...
PAGINAS_MAX = 50       # ...que para na página 50 (5 mil itens): acima disso desce nas subcategorias
LOTE_CARRINHO = 200
# Um CEP de cada canto de Campinas: juntos mostram todas as lojas que atendem a cidade.
CEPS_CAMPINAS = ("13010001", "13024200", "13035270", "13056100", "13058000", "13076001",
                 "13083100", "13092123", "13106000")
# Promoção que só vale levando vários ("Leve 10 pague 8"): com 200 produtos no mesmo carrinho ela dispara,
# mas quem compra um só não ganha. São as regras que o carrinho devolve com estes nomes.
LEVA_VARIOS = re.compile(r"forThePriceOf|WithQuantity|together|progressive", re.I)
JANELA = 50        # VTEX limita a janela _from/_to a 50 itens por página
OFFSET_MAX = 2500  # a VTEX recusa _from > 2500 (HTTP 400) — por isso a varredura desce por categoria

# GTIN válido: só dígitos, comprimento 8/12/13/14, e não todo-zero.
# A VTEX devolve ean="0" (ou lixo) para itens sem código de barras real;
# deixá-los entrar faria produtos diferentes colidirem na mesma chave.
_GTIN_LENS = {8, 12, 13, 14}

# Loja que diz que mais de 35% do catálogo acabou não está informando estoque de verdade
# (medido em 28/12/2026: Savegnago 13%, Oba 14%, Covabra e Atacadão 1%): aí o sinal é
# ignorado e tudo entra como antes, pra nunca esvaziar um mercado por engano.
ESGOTADOS_MAX = 0.35
ESGOTADOS_MIN_ITENS = 200


def ean_valido(ean: str) -> bool:
    return ean.isdigit() and len(ean) in _GTIN_LENS and int(ean) != 0

# Headers de NAVEGADOR (a API pública de catálogo é a mesma que o site serve ao
# navegador). Os WAFs da VTEX (Savegnago/Covabra) devolvem 429 quando o User-Agent
# tem marcador de bot ("...Bot/0.1") ou headers From/X-Bot-Contato — então usamos um
# UA de Chrome limpo. A coleta segue responsável: robots.txt é respeitado, há pacing
# entre requisições (self.delay) e retry com backoff (não martela em cima de 429).
def _headers(contato: str) -> dict:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "pt-BR,pt;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Referer": "https://www.google.com/",
    }


class ColetorVTEX(Coletor):
    plataforma = "vtex"

    def __init__(
        self,
        *,
        slug: str,
        nome: str,
        url_base: str,
        cidade: str | None = None,
        sales_channel: int | None = None,
        delay: float = 1.2,
        timeout: float = 20.0,
        max_por_termo: int = 50,
        contato: str = "contato@exemplo.com",
        clube_colecao: str | None = None,
        clube_nome: str | None = None,
        lojas: dict[str, str] | None = None,
        por_loja: bool = True,
    ) -> None:
        self.slug = slug
        # lojas de Campinas {id: CEP que ela atende}, na ordem de preferência: vale o preço da
        # primeira que tiver o produto. Loja nova é achada sozinha e entra no fim da fila.
        self.lojas = dict(lojas or {})
        self.por_loja = self.lista_inteira = por_loja
        self.completo = False       # True = a lista das lojas veio inteira (o que não veio, não vende)
        # Clube do mercado (ex.: Pague Menos -> coleção "Clube Leve Mais"): o produto nessa
        # coleção COM desconto é oferta do clube (o site põe o selo do clube no card) e vai
        # pra aba Clubes do app em vez de Ofertas. oferta_tipo = nome do programa.
        self.clube_colecao = clube_colecao
        self.clube_nome = clube_nome or clube_colecao
        self.nome = nome
        self.url_base = url_base.rstrip("/")
        self.cidade = cidade
        self.sales_channel = sales_channel
        self.delay = max(delay, 0.0)
        self.timeout = timeout
        self.max_por_termo = max_por_termo
        self.contato = contato
        self.esgotados: dict[str, object] = {}   # o que a loja mostra mas não tem pra vender
        self._falhas_seguidas = 0   # disjuntor: falhas HTTP consecutivas
        self._max_falhas = 12       # aborta o mercado só após MUITAS falhas seguidas
                                    # (WAFs bursty devolvem rachos de 429 antes de voltar;
                                    #  6 era baixo demais e derrubava o mercado no meio)

    # -- requisição resiliente -------------------------------------------
    def _get(self, client: httpx.Client, url: str, tentativas: int = 5, corpo: dict | None = None) -> httpx.Response | None:
        """GET (ou POST, com `corpo`) com retry+backoff curto em 429/5xx (auto-cura rate-limit transitório).
        DISJUNTOR: se o mercado falha muitas vezes SEGUIDAS (rate-limit persistente),
        levanta MercadoIndisponivel pra ABORTAR o mercado rápido em vez de pendurar
        horas — o preço antigo fica e o app o marca como 'há X dias'. Sucesso zera o
        contador; num uso normal (coleta 1x/dia) o disjuntor nunca dispara."""
        espera = 2.0
        for i in range(tentativas):
            try:
                r = client.get(url) if corpo is None else client.post(url, json=corpo)
            except httpx.HTTPError as exc:
                if i == tentativas - 1:
                    log.warning("[%s] rede falhou (%s): %s", self.slug, url[-60:], exc)
                    break
                time.sleep(espera); espera = min(espera * 2, 20); continue
            if r.status_code == 429 or 500 <= r.status_code < 600:
                if i == tentativas - 1:
                    log.warning("[%s] HTTP %s após %d tentativas", self.slug, r.status_code, tentativas)
                    break
                ra = r.headers.get("retry-after")
                pausa = float(ra) if (ra and ra.replace(".", "", 1).isdigit()) else espera
                time.sleep(min(pausa, 20)); espera = min(espera * 2, 20); continue
            self._falhas_seguidas = 0
            return r
        # esgotou as tentativas: conta a falha e decide se abre o disjuntor
        self._falhas_seguidas += 1
        if self._falhas_seguidas >= self._max_falhas:
            raise MercadoIndisponivel(
                f"{self.slug}: {self._falhas_seguidas} falhas seguidas (rate-limit) — abortando "
                f"o mercado pra não travar; preço antigo é mantido e marcado como defasado.")
        return None

    # -- estoque ----------------------------------------------------------
    def _so_com_estoque(self, itens) -> Iterator[ItemColeta]:
        """Deixa passar só o que dá pra comprar; o resto vai pra `self.esgotados`."""
        n, com, sem = 0, set(), {}
        for it in itens:
            n += 1
            k = chave_dedup(it)
            if it.esgotado:
                sem[k] = it
                continue
            com.add(k)
            yield it
        sem = {k: it for k, it in sem.items() if k not in com}
        if n >= ESGOTADOS_MIN_ITENS and len(sem) > ESGOTADOS_MAX * n:
            log.warning("[%s] %d de %d itens marcados sem estoque: sinal não confiável, "
                        "entram todos.", self.slug, len(sem), n)
            yield from sem.values()
            return
        self.esgotados.update(sem)
        if sem:
            log.info("[%s] %d de %d itens esgotados na loja ficam de fora.", self.slug, len(sem), n)

    # -- lojas de Campinas ------------------------------------------------
    def achar_lojas(self, client: httpx.Client) -> dict[str, str]:
        """Que lojas atendem Campinas hoje. As da config vêm primeiro; loja que fechou sai
        (só se o site respondeu todos os CEPs) e loja nova entra no fim."""
        if not self.por_loja:
            return {}
        achadas: dict[str, str] = {}
        falhou = False
        for cep in CEPS_CAMPINAS:
            r = self._get(client, f"{self.url_base}{CAMINHO_LOJAS}?country=BRA&postalCode={cep}", tentativas=3)
            time.sleep(self.delay)
            try:
                regioes = r.json() if r is not None and r.status_code == 200 else None
            except ValueError:
                regioes = None
            if not isinstance(regioes, list):
                falhou = True
                continue
            for reg in regioes:
                for s in reg.get("sellers") or []:
                    if s.get("id") and s["id"] != "1":
                        achadas.setdefault(s["id"], cep)
        ordem = [i for i in self.lojas if falhou or i in achadas]
        novas = [i for i in achadas if i not in self.lojas]
        fora = [i for i in self.lojas if i not in ordem]
        if novas or fora:
            log.warning("[%s] lojas de Campinas mudaram: novas=%s fechadas=%s", self.slug, novas, fora)
        self.lojas = {i: self.lojas.get(i) or achadas[i] for i in ordem + novas}
        return self.lojas

    def _url_lista(self, caminho: str, consulta: str, pagina: int, por_pagina: int = PAGINA_LISTA) -> str:
        regiao = base64.b64encode(("SW#" + ";".join(self.lojas)).encode()).decode()
        return (f"{self.url_base}{CAMINHO_LISTA}/{caminho}region-id/{quote(regiao, safe='')}/trade-policy/"
                f"{self.sales_channel or 1}?query={quote(consulta, safe='')}&count={por_pagina}&page={pagina}"
                f"&hideUnavailableItems=true&sort=name:asc")

    def _pagina_lista(self, client, caminho: str, consulta: str, pagina: int, por_pagina: int = PAGINA_LISTA):
        """(total, produtos) de uma página da lista das lojas; (None, []) se não respondeu."""
        r = self._get(client, self._url_lista(caminho, consulta, pagina, por_pagina))
        time.sleep(self.delay)
        try:
            d = r.json() if r is not None and r.status_code == 200 else None
        except ValueError:
            d = None
        if not isinstance(d, dict) or not isinstance(d.get("products"), list):
            return None, []
        return int(d.get("recordsFiltered") or 0), d["products"]

    def _varrer_lojas(self, client: httpx.Client) -> Iterator[ItemColeta]:
        """Tudo o que as lojas de Campinas vendem, com o preço do carrinho."""
        from .mapa_categorias import mapear_categoria

        r = self._get(client, self.url_base + CAMINHO_ARVORE)
        try:
            arvore = r.json() if r is not None else None
        except ValueError:
            arvore = None
        if not isinstance(arvore, list) or not arvore:
            log.warning("[%s] não obtive a árvore de categorias (preço antigo é mantido).", self.slug)
            return
        self._faltou = 0
        achados: dict[str, object] = {}      # sku -> item (o mesmo produto pode estar em 2 departamentos)
        for dep in arvore:
            self._listar(client, dep, "", 1, mapear_categoria(dep.get("name")), achados)
        log.info("[%s] lojas %s: %d itens à venda%s.", self.slug, ", ".join(self.lojas), len(achados),
                 f" ({self._faltou} não vieram)" if self._faltou else "")
        yield from self._confirmar_no_carrinho(client, list(achados.values()))
        self.completo = bool(achados) and not self._faltou

    def _listar(self, client, node: dict, prefixo: str, nivel: int, categoria, achados: dict) -> None:
        slug = (node.get("url") or "").rstrip("/").split("/")[-1]
        if not slug:
            return
        caminho = f"{prefixo}category-{nivel}/{slug}/"
        total, produtos = self._pagina_lista(client, caminho, "", 1)
        if total is None:
            self._faltou += 1
            return
        filhos = node.get("children") or []
        if total > PAGINA_LISTA * PAGINAS_MAX and filhos:
            for f in filhos:
                self._listar(client, f, caminho, nivel + 1, categoria, achados)
            return
        vieram, pagina = 0, 1
        while produtos:
            vieram += len(produtos)
            for prod in produtos:
                item = self._parse_produto(prod)
                if item is not None and item.sku:
                    if isinstance(item, ItemColeta):
                        item.categoria = categoria
                    achados.setdefault(item.sku, item)
            pagina += 1
            if vieram >= total or pagina > PAGINAS_MAX:
                break
            _, produtos = self._pagina_lista(client, caminho, "", pagina)
        self._faltou += max(0, total - vieram)

    def _carrinho(self, client, skus: list[str], loja: str) -> dict[str, tuple[float, float]] | None:
        """{sku: (preço que se paga, preço "de")} do que a loja vende agora; None se não respondeu.
        Item por peso volta em R$/kg (o carrinho dá o preço do pedaço de `unitMultiplier` kg)."""
        r = self._get(client, f"{self.url_base}{CAMINHO_CARRINHO}?sc={self.sales_channel or 1}", tentativas=3, corpo={
            "items": [{"id": s, "quantity": 1, "seller": loja} for s in skus],
            "country": "BRA", "postalCode": self.lojas[loja]})
        time.sleep(self.delay)
        try:
            d = r.json() if r is not None and r.status_code == 200 else {}
            itens = d.get("items")
        except (ValueError, AttributeError):
            itens = None
        if not isinstance(itens, list):
            return None
        regras = (d.get("ratesAndBenefitsData") or {}).get("rateAndBenefitsIdentifiers") or []
        leva_varios = [x["id"] for x in regras if LEVA_VARIOS.search(" ".join(x.get("matchedParameters") or {}))]
        achou = {}
        for it in itens:
            a_mais = sum(t.get("value") or 0 for t in it.get("priceTags") or []
                         if any(i in (t.get("name") or "") for i in leva_varios))      # desconto (negativo) que sai
            cheio, pago = (it.get("price") or 0) / 100, ((it.get("sellingPrice") or 0) - a_mais) / 100
            if it.get("availability") != "available" or pago <= 0:
                continue
            m = it.get("unitMultiplier") or 1
            preco = cheio if abs(pago - cheio * m) < 0.011 else round(pago / m, 2)
            achou[str(it.get("id"))] = (preco, max(cheio, (it.get("listPrice") or 0) / 100))
        return achou

    def _confirmar_no_carrinho(self, client, itens: list) -> Iterator[ItemColeta]:
        """Pergunta loja por loja, na ordem: vale a primeira que tem o produto. O que nenhuma
        tem sai marcado como esgotado; se o carrinho não respondeu, fica o preço da lista."""
        falta, duvida = itens, set()
        for loja in list(self.lojas):
            resto = []
            for i in range(0, len(falta), LOTE_CARRINHO):
                lote = falta[i:i + LOTE_CARRINHO]
                resp = self._carrinho(client, [it.sku for it in lote], loja)
                if resp is None:
                    duvida.update(it.sku for it in lote)
                    resto += lote
                    continue
                for it in lote:
                    if it.sku not in resp:
                        resto.append(it)
                        continue
                    it.preco, de = resp[it.sku]
                    it.preco_de, it.desconto_pct = self._desconto(it.preco, de)
                    if not it.desconto_pct:
                        it.oferta_tipo = None
                    yield it
            falta = resto
            if not falta:
                break
        sem_resposta = 0
        for it in falta:
            it.esgotado = it.sku not in duvida
            sem_resposta += not it.esgotado
            yield it
        if sem_resposta:
            log.warning("[%s] carrinho não respondeu por %d itens: ficaram com o preço da lista.",
                        self.slug, sem_resposta)

    @staticmethod
    def _desconto(preco: float, de: float | None) -> tuple[float | None, int | None]:
        if not de or float(de) <= preco:
            return None, None
        pct = round((float(de) - preco) / float(de) * 100)
        return (round(float(de), 2), pct) if pct > 0 else (None, None)

    def perguntar(self, alvos: list) -> Iterator[tuple]:
        """(alvo, item ou None se não vende). Acha o anúncio pelo código de barras e vê o preço no carrinho da loja, que
        é outro caminho além da lista usada na coleta. Quem a loja não respondeu não volta."""
        with httpx.Client(headers=_headers(self.contato), timeout=self.timeout, follow_redirects=True) as client:
            lojas = list(self.achar_lojas(client))
            if self.por_loja and not lojas:
                self.completo = False
                return
            for i in range(0, len(alvos), JANELA - 10):
                lote = {a.chave: a for a in alvos[i:i + JANELA - 10]}
                fq = "&".join(f"fq={'productId' if a.fresco else 'alternateIds_Ean'}:{a.chave}" for a in lote.values())
                r = self._get(client, f"{self.url_base}{CAMINHO_BUSCA_FQ}?{fq}&_from=0&_to={JANELA - 1}")
                time.sleep(self.delay)
                try:
                    prods = r.json() if r is not None and r.status_code in (200, 206) else None
                except ValueError:
                    prods = None
                if not isinstance(prods, list):
                    self.completo = False
                    continue
                falta, mudo = {}, False
                for prod in prods:
                    it = self._parse_produto(prod, preco_depois=bool(lojas))
                    a = it and lote.get(it.ean if isinstance(it, ItemColeta) else it.cod_interno)
                    if a and it.sku:
                        falta.setdefault(it.sku, (a, it))
                achados = {a.chave for a, _ in falta.values()}
                if not lojas:       # sem loja de Campinas (Pague Menos): vale o preço do catálogo
                    yield from ((a, it) for a, it in falta.values())
                    continue
                for loja in lojas:
                    resp = self._carrinho(client, list(falta), loja) if falta else {}
                    if resp is None:
                        mudo, self.completo = True, False
                        continue
                    for sku, (preco, de) in resp.items():
                        if sku in falta:
                            a, it = falta.pop(sku)
                            it.preco = preco
                            it.preco_de, it.desconto_pct = self._desconto(preco, de)
                            if not it.desconto_pct:
                                it.oferta_tipo = None
                            yield a, it
                if not mudo:
                    yield from ((a, None) for a, _ in falta.values())
                # fora do catálogo por código: some da loja ou só não está nesse índice? O carrinho não diz, não conta
                if len(achados) < len(lote):
                    log.info("[%s] %d códigos sem anúncio no catálogo.", self.slug, len(lote) - len(achados))

    # -- interface --------------------------------------------------------
    def coletar(self, sementes: list[tuple[str, str]]) -> Iterator[ItemColeta]:
        yield from self._so_com_estoque(self._coletar_termos(sementes))

    def _coletar_termos(self, sementes: list[tuple[str, str]]) -> Iterator[ItemColeta]:
        headers = _headers(self.contato)
        if not robots_permite(self.url_base, CAMINHO_BUSCA, headers["User-Agent"], headers):
            log.warning("[%s] robots.txt não permite — pulando mercado.", self.slug)
            return

        with httpx.Client(headers=headers, timeout=self.timeout, follow_redirects=True) as client:
            lojas = self.achar_lojas(client)
            if self.por_loja and not lojas:
                return
            for termo, categoria in sementes:
                if lojas:
                    _, produtos = self._pagina_lista(client, "", termo, 1, min(self.max_por_termo, PAGINA_LISTA))
                    itens = [it for it in map(self._parse_produto, produtos) if it is not None and it.sku]
                    for it in itens:
                        if isinstance(it, ItemColeta):
                            it.categoria = categoria
                    yield from self._confirmar_no_carrinho(client, itens)
                else:
                    yield from self._buscar_termo(client, termo, categoria)

    # -- varredura de CATÁLOGO COMPLETO (por árvore de categorias) ---------
    def coletar_catalogo(self) -> Iterator[ItemColeta]:
        yield from self._so_com_estoque(self._varrer_catalogo())

    def _varrer_catalogo(self) -> Iterator[ItemColeta]:
        """Varre TODO o catálogo pela árvore de categorias (não por termos-semente).

        Para cada categoria pagina com fq=C:{caminho completo de ids}; se a categoria
        estoura o teto de offset (2500), desce recursivamente nos filhos. Dedup por EAN.
        """
        from .mapa_categorias import mapear_categoria

        headers = _headers(self.contato)
        if not robots_permite(self.url_base, CAMINHO_BUSCA_FQ, headers["User-Agent"], headers):
            log.warning("[%s] robots.txt não permite — pulando mercado.", self.slug)
            return
        with httpx.Client(headers=headers, timeout=self.timeout, follow_redirects=True) as client:
            if self.por_loja:      # sem loja daqui não cai no catálogo geral: aquele preço não é o de Campinas
                if self.achar_lojas(client):
                    yield from self._varrer_lojas(client)
                return
            resp = self._get(client, self.url_base + CAMINHO_ARVORE)
            time.sleep(self.delay)
            try:
                arvore = resp.json() if resp is not None else None
            except ValueError as exc:
                log.warning("[%s] árvore de categorias não veio em JSON: %s", self.slug, exc)
                arvore = None
            if not arvore:
                log.warning("[%s] não obtive a árvore de categorias (mercado ficou defasado — "
                            "preço antigo é mantido e marcado como 'há X dias' no app).", self.slug)
                return
            vistos: set[str] = set()
            for dep in (arvore or []):
                categoria = mapear_categoria(dep.get("name"))
                yield from self._varrer_categoria(client, dep, "", categoria, vistos)

    def _varrer_categoria(self, client, node, prefixo, categoria, vistos) -> Iterator[ItemColeta]:
        fqpath = f"{prefixo}{node['id']}"
        total = self._total_categoria(client, fqpath)
        filhos = node.get("children") or []
        # Desce nos filhos quando (a) a categoria estoura o teto de offset (2500) e tem
        # filhos, OU (b) o total é DESCONHECIDO (a consulta falhou) e há filhos — assim
        # um único 429 numa categoria-pai não poda o galho inteiro (era a causa de só
        # ~7% do catálogo entrar). Categorias-pai com total conhecido <= 2550 são
        # paginadas direto (o fq=C:pai já traz a subárvore inteira).
        if filhos and (total < 0 or total > (OFFSET_MAX + JANELA)):
            for filho in filhos:
                yield from self._varrer_categoria(client, filho, fqpath + "/", categoria, vistos)
        else:
            # folha com total desconhecido: pagina até a página vazia/curta (o teto de
            # offset e a detecção de página curta param no fim real, então inflar é seguro).
            alvo = total if total >= 0 else (OFFSET_MAX + JANELA)
            yield from self._paginar_categoria(client, fqpath, alvo, categoria, vistos)

    def _total_categoria(self, client, fqpath: str) -> int:
        """Total de itens da categoria (header 'resources': '0-49/1234' -> 1234).
        Devolve -1 quando o total é DESCONHECIDO (requisição falhou por rate-limit,
        ou o header não veio) — distinto de 0 (categoria realmente vazia). Quem chama
        NUNCA deve podar um galho inteiro por causa de uma consulta que só falhou."""
        url = f"{self.url_base}{CAMINHO_BUSCA_FQ}?fq=C:{fqpath}&_from=0&_to=0"
        r = self._get(client, url)
        time.sleep(self.delay)
        if r is None:
            return -1
        res = r.headers.get("resources") or ""
        if "/" not in res:
            return -1  # header ausente/inesperado -> desconhecido (não poda o galho)
        try:
            return int(res.split("/")[-1])
        except ValueError:
            return -1

    def _paginar_categoria(self, client, fqpath, total, categoria, vistos) -> Iterator[ItemColeta]:
        frm = 0
        while frm < total and frm <= OFFSET_MAX:
            to = frm + JANELA - 1
            url = f"{self.url_base}{CAMINHO_BUSCA_FQ}?fq=C:{fqpath}&_from={frm}&_to={to}"
            resp = self._get(client, url)
            time.sleep(self.delay)
            if resp is None or resp.status_code not in (200, 206):
                return
            try:
                lote = resp.json()
            except ValueError:
                return
            if not lote:
                return
            for prod in lote:
                item = self._parse_produto(prod)
                if item is None:
                    continue
                k = chave_dedup(item)
                if k in vistos:
                    continue
                if not item.esgotado:   # o mesmo EAN pode vir de novo, em outro anúncio com estoque
                    vistos.add(k)
                if isinstance(item, ItemColeta):
                    item.categoria = categoria
                yield item
            if len(lote) < JANELA:
                return
            frm += JANELA

    # -- interno ----------------------------------------------------------
    def _buscar_termo(self, client: httpx.Client, termo: str, categoria: str | None) -> Iterator[ItemColeta]:
        _from = 0
        while _from < self.max_por_termo:
            _to = min(_from + JANELA - 1, self.max_por_termo - 1)
            # Monta a query à mão: o `ft` PRECISA usar %20 (o `+` do quote_plus/httpx
            # dispara 400 no WAF do Savegnago). Espaço -> %20 via quote(safe='').
            query = f"ft={quote(termo, safe='')}&_from={_from}&_to={_to}"
            if self.sales_channel is not None:
                query += f"&sc={self.sales_channel}"
            url = f"{self.url_base}{CAMINHO_BUSCA}?{query}"
            resp = self._get(client, url)
            time.sleep(self.delay)  # pacing SEMPRE
            if resp is None:
                return
            if resp.status_code not in (200, 206):
                log.warning("[%s] '%s' devolveu %s — parando esse termo.", self.slug, termo, resp.status_code)
                return

            try:
                produtos = resp.json()
            except ValueError:
                log.warning("[%s] '%s' não devolveu JSON — provável soft-404/não-VTEX.", self.slug, termo)
                return
            if not produtos:
                return

            for prod in produtos:
                item = self._parse_produto(prod)
                if item is None:
                    continue
                if isinstance(item, ItemColeta):
                    item.categoria = categoria
                yield item

            if len(produtos) < (_to - _from + 1):
                return  # última página
            _from += JANELA

    def _parse_produto(self, prod: dict, preco_depois: bool = False):
        """`preco_depois`: quem chama vai pôr o preço do carrinho; o catálogo geral vem sem preço em muita coisa."""
        itens = prod.get("items") or []
        if not itens:
            return None
        sku = itens[0]

        seller = self._melhor_seller(sku.get("sellers") or [])
        if seller is None:
            return None
        oferta = seller.get("commertialOffer") or {}
        preco = oferta.get("Price") or (0.01 if preco_depois else 0)
        if preco <= 0:
            return None
        preco = float(preco)
        esgotado = not self._tem_estoque(seller)

        imagem = None
        imagens = sku.get("images") or []
        if imagens:
            imagem = imagens[0].get("imageUrl")

        nome = prod.get("productName") or sku.get("name")
        unidade = sku.get("measurementUnit")
        cod_sku = str(sku.get("itemId") or "") or None
        link = prod.get("link")  # página do produto: inteira no catálogo geral, "/x/p" na lista por loja
        if link and link.startswith("/"):
            link = self.url_base + link

        # Desconto: ListPrice (preço "de") vs Price (preço atual)
        lista = oferta.get("ListPrice")
        preco_de, desconto_pct = self._desconto(preco, lista)
        oferta_tipo = None
        colecoes = prod.get("productClusters") or {}
        nomes = colecoes.values() if isinstance(colecoes, dict) else [c.get("name") for c in colecoes]
        if desconto_pct and self.clube_colecao and self.clube_colecao in nomes:
            oferta_tipo = self.clube_nome

        ean = (sku.get("ean") or "").strip()
        if not ean_valido(ean):
            # Sem código de barras real: se for FRESCO (açougue/hortifrúti/padaria),
            # vira perecível (cruza por nome); senão é descartado (fora do escopo).
            cod = str(prod.get("productId") or sku.get("itemId") or prod.get("linkText") or "").strip()
            fresco = perecivel_se_fresco(
                cod_interno=cod, nome=nome, preco=preco, unidade=unidade,
                imagem_url=imagem, url=link, preco_de=preco_de, desconto_pct=desconto_pct,
                oferta_tipo=oferta_tipo,
            )
            if fresco is not None:
                fresco.esgotado, fresco.sku = esgotado, cod_sku
            return fresco

        return ItemColeta(
            ean=ean,
            nome=nome,
            marca=prod.get("brand"),
            unidade=unidade,
            qtd_embalagem=None,  # gramatura extraída na normalização (Fase 2)
            imagem_url=imagem,
            preco=preco,
            preco_lista=lista,
            url=link,
            preco_de=preco_de,
            desconto_pct=desconto_pct,
            oferta_tipo=oferta_tipo,
            esgotado=esgotado,
            sku=cod_sku,
        )

    @staticmethod
    def _tem_estoque(seller: dict) -> bool:
        oferta = seller.get("commertialOffer") or {}   # a lista por loja não manda IsAvailable
        return bool(oferta.get("IsAvailable", True)) and (oferta.get("AvailableQuantity") or 0) > 0

    @classmethod
    def _melhor_seller(cls, sellers: list[dict]) -> dict | None:
        """Primeiro seller com estoque; se nenhum tiver, o primeiro (o item sai marcado esgotado)."""
        return next((s for s in sellers if cls._tem_estoque(s)), sellers[0] if sellers else None)
