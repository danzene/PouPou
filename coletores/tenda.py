"""Coletor do Tenda Atacado — plataforma própria (Next.js + API custom).

A API fica em api.tendaatacado.com.br/api e exige um bearer anônimo no header
`X-Authorization`. O token é gerado dinamicamente em 2 passos (fluxo do próprio
front, com credenciais públicas embutidas):
  1) POST /public/anonymous-client            -> {user, password} (credenciais anônimas)
  2) POST /public/oauth/access-token          -> {access_token} (grant_type=password)
Depois:
  GET  /public/store/search?query={termo}&page=N&perPage=  (com X-Authorization)

Campos: barcode -> ean | name -> nome | price -> preco | url -> link | thumbnail | brand
Token expira em ~3h; geramos um por coleta.

PREÇO E ESTOQUE SÃO POR LOJA. Sem dizer a loja, o preço é o geral (10% diferente do de Campinas)
e o "in_stock" vem em TODOS os produtos, até nos que não vendem aqui (17% em dez/2026). Então:
  POST /shopping-cart {type, zipcode, branchId} -> carrinho vazio da loja; o `cartId` dele nas
       consultas devolve o preço daquela loja (é o que o site faz quando a pessoa põe o CEP)
  inventory[] de cada produto                   -> quanto cada loja tem; zero = não dá pra comprar
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Iterator
from urllib.parse import quote

import httpx

from .base import Coletor, ItemColeta, chave_dedup, perecivel_se_fresco
from .vtex import ean_valido

log = logging.getLogger("coletor.tenda")

API = "https://api.tendaatacado.com.br/api"
# Credenciais públicas do client OAuth (embutidas no JS do front — password grant).
CLIENT_ID = "kvlp9ojse3yvepnu3jcs97gws4esu1g9"
CLIENT_SECRET = "qxlh237yndwy4ejy26ko8liioh53ign2nndvsix7i2qi58y413ef8wepxpz4zzs7"
MAX_PAGINAS = 5
JUNTAS = 4   # vitrines lidas ao mesmo tempo: o site manda 20 produtos por página, mais de 1 s cada
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 MercadoBaratoBot/0.1")


def mintar_token(timeout: float = 25.0) -> str | None:
    """Gera um bearer anônimo: anonymous-client -> oauth. Devolve access_token ou None."""
    h = {"User-Agent": _UA, "Accept": "application/json",
         "Origin": "https://www.tendaatacado.com.br", "Referer": "https://www.tendaatacado.com.br/"}
    try:
        r = httpx.post(f"{API}/public/anonymous-client", headers=h, timeout=timeout)
        if r.status_code != 201:
            log.warning("Tenda anonymous-client -> %s", r.status_code)
            return None
        cred = r.json()
        body = {"username": cred["user"], "password": cred["password"],
                "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "grant_type": "password"}
        r2 = httpx.post(f"{API}/public/oauth/access-token?g-recaptcha-response=",
                        headers={**h, "Content-Type": "application/x-www-form-urlencoded"},
                        data=body, timeout=timeout)
        if r2.status_code != 200:
            log.warning("Tenda oauth -> %s: %s", r2.status_code, r2.text[:100])
            return None
        return r2.json().get("access_token")
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        log.warning("Tenda: falha ao gerar token: %s", exc)
        return None


class ColetorTenda(Coletor):
    plataforma = "tenda"

    def __init__(
        self, *, slug: str, nome: str, url_base: str, cidade: str | None = None,
        delay: float = 1.2, timeout: float = 25.0, max_por_termo: int = 50,
        contato: str = "contato@exemplo.com", lojas: list[dict] | None = None, **_ignorado,
    ) -> None:
        self.slug = slug
        # lojas de Campinas ({id, tipo, cep}) na ordem de preferência: vale o preço da primeira
        # que tem o produto. A lista de todas sai em GET /public/branch/all.
        self.lojas = list(lojas or [])
        self.esgotados: dict[str, object] = {}
        self.lista_inteira = bool(self.lojas)
        self.completo = False       # True = todas as páginas vieram (o que não veio, não vende)
        self._carrinho: str | None = None
        self.nome = nome
        self.url_base = url_base.rstrip("/")
        self.cidade = cidade
        self.delay = max(delay, 0.0)
        self.timeout = timeout
        self.max_por_termo = max_por_termo
        self.contato = contato

    def _headers(self, token: str) -> dict:
        return {"User-Agent": _UA, "Accept": "application/json", "Accept-Language": "pt-BR,pt;q=0.9",
                "Origin": self.url_base, "Referer": self.url_base + "/",
                "X-Authorization": f"Bearer {token}", "From": self.contato}

    def coletar(self, sementes: list[tuple[str, str]]) -> Iterator[ItemColeta]:
        token = mintar_token(self.timeout)
        if not token:
            log.warning("[%s] não obtive token — pulando mercado.", self.slug)
            return
        with httpx.Client(headers=self._headers(token), timeout=self.timeout, follow_redirects=True) as client:
            loja = next((lj for lj in self.lojas if self._abrir_carrinho(client, lj)), None)
            if self.lojas and loja is None:
                return
            for termo, categoria in sementes:
                for item in self._buscar_termo(client, termo, categoria, loja):
                    if not item.esgotado:
                        yield item

    def _abrir_carrinho(self, client: httpx.Client, loja: dict) -> bool:
        """Carrinho anônimo e vazio da loja: é o que faz o site devolver o preço dela."""
        self._carrinho = None
        for espera in (2, 8, 0):
            try:
                r = client.post(f"{API}/shopping-cart", json={
                    "type": loja["tipo"], "zipcode": loja["cep"], "branchId": loja["id"]})
                d = r.json() if r.status_code in (200, 201) else {}
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("[%s] carrinho da loja %s: %s", self.slug, loja["id"], exc)
                d = {}
            if d.get("shoppingCartId") and str(d.get("branchId")) == str(loja["id"]):
                self._carrinho = str(d["shoppingCartId"])
                return True
            time.sleep(espera)
        log.warning("[%s] a loja %s não abriu carrinho (preço antigo é mantido).", self.slug, loja["id"])
        return False

    # -- varredura de CATÁLOGO COMPLETO (por árvore de categorias) ---------
    def coletar_catalogo(self) -> Iterator[ItemColeta]:
        """Lê todas as vitrines do site, página por página, na primeira loja; nas outras, só pergunta o que faltou.

        O pai NÃO traz tudo o que os filhos têm, nem o contrário (dez/2026: Queijos 132 no pai, 130 nos filhos, 164
        juntos): lê os dois, cada vitrine uma vez só.
        """
        from .mapa_categorias import mapear_categoria

        token = mintar_token(self.timeout)
        if not token:
            log.warning("[%s] não obtive token — pulando mercado.", self.slug)
            return
        with httpx.Client(headers=self._headers(token), timeout=self.timeout, follow_redirects=True) as client:
            arvore = self._arvore(client)
            if not arvore:
                log.warning("[%s] não obtive a árvore de categorias (mercado defasado — "
                            "preço antigo mantido e marcado como 'há X dias').", self.slug)
                return
            vitrines = {}
            for dep in arvore:
                for vid in self._vitrines_para_varrer(dep):
                    vitrines.setdefault(vid, mapear_categoria(dep.get("name")))
            vitrines = list(vitrines.items())
            vendendo: set = set()
            sem: dict[str, object] = {}
            self._falhou = not vitrines
            lido = False
            so_la: list = []             # (produto, categoria) que só as próximas lojas têm
            for n, loja in enumerate(self.lojas or [None]):
                if loja and not self._abrir_carrinho(client, loja):
                    self._falhou = True
                    continue
                vistos: set = set()
                with ThreadPoolExecutor(JUNTAS) as juntas:
                    if lido:             # as prateleiras são as mesmas: basta perguntar os que faltam, um por um
                        categorias = [c for _, c in so_la]
                        lidas = juntas.map(lambda p: [self._produto(client, p[0]["token"])], so_la)
                    else:
                        categorias = [c for _, c in vitrines]
                        lidas = juntas.map(lambda v: self._ler_vitrine(client, v[0]), vitrines)
                    so_la = []
                    for categoria, prods in zip(categorias, lidas):
                        for prod in prods:
                            self._falhou |= prod is None
                            item = self._parse(prod, categoria, loja) if prod else None
                            k = item and (item.sku or chave_dedup(item))
                            if item is None or k in vistos:
                                continue
                            vistos.add(k)
                            if item.esgotado:
                                sem.setdefault(k, item)
                                if any(self._tem(prod, o) for o in self.lojas[n + 1:]):
                                    so_la.append((prod, categoria))
                            elif k not in vendendo:
                                vendendo.add(k)
                                yield item
                lido = True
                if not so_la:
                    break
            self.esgotados = {k: i for k, i in sem.items() if k not in vendendo}
            self.completo = not self._falhou

    def perguntar(self, alvos: list) -> Iterator[tuple]:
        """Abre a página de cada produto com o carrinho da loja. (alvo, item ou None se não vende)."""
        token = mintar_token(self.timeout)
        falta = [a for a in alvos if "/produto/" in (a.url or "")]
        if not token:
            self.completo = False
            return
        with (httpx.Client(headers=self._headers(token), timeout=self.timeout, follow_redirects=True) as client,
              ThreadPoolExecutor(JUNTAS) as juntas):
            for loja in self.lojas:
                if not self._abrir_carrinho(client, loja):
                    self.completo = False
                    return
                resto = []
                paginas = juntas.map(lambda a: self._produto(client, a.url.rstrip("/").rsplit("/", 1)[-1]), falta)
                for a, p in zip(falta, paginas):
                    if p is None:
                        self.completo = False          # a loja não respondeu: não conta
                        continue
                    it = self._parse(p, None, loja) if p else None
                    chave = it and (it.ean if isinstance(it, ItemColeta) else it.cod_interno)
                    if it is None or it.esgotado or chave != a.chave:
                        resto.append(a)
                    else:
                        yield a, it
                falta = resto
        yield from ((a, None) for a in falta)

    def _produto(self, client, token: str) -> dict | None:
        """Um produto pela página dele, com o preço da loja do carrinho. {} = não existe mais; None = não respondeu."""
        r = self._get(client, f"{API}/public/store/product/{token}?cartId={self._carrinho}")
        if r is None or r.status_code not in (200, 404):
            return None
        try:
            return r.json() if r.status_code == 200 else {}
        except ValueError:
            return {}

    def _arvore(self, client: httpx.Client) -> list[dict]:
        """Departamentos com as vitrines dentro: os do menu do site e os do all-categories, que abre as vitrines em
        filhas (e às vezes dá 504). Nele, "Novidades" repete a loja inteira: por isso os departamentos do menu vêm
        antes, que são os que dizem a categoria certa."""
        resp = self._get(client, f"{API}/public/store/departments")
        tudo = self._get(client, f"{API}/public/store/all-categories", tentativas=2)
        try:
            menu = resp.json() if resp is not None and resp.status_code == 200 else []
            filhos = tudo.json().get("children") or [] if tudo is not None and tudo.status_code == 200 else []
        except (ValueError, AttributeError):
            return []
        if menu and not filhos:
            log.warning("[%s] o site não abriu a árvore inteira: quem só está nas filhas e já é do app será perguntado "
                        "um por um.", self.slug)
        nomes = [d.get("name") for d in menu]
        return menu and menu + sorted(filhos, key=lambda d: d.get("name") not in nomes)

    def _get(self, client: httpx.Client, url: str, tentativas: int = 4) -> httpx.Response | None:
        """GET com pacing e retry+backoff em 429/5xx (auto-cura rate-limit).
        None se esgotar — o mercado não é derrubado, o preço antigo fica."""
        espera = 2.0
        for i in range(tentativas):
            try:
                resp = client.get(url)
            except httpx.HTTPError as exc:
                if i == tentativas - 1:
                    log.warning("[%s] erro de rede: %s", self.slug, exc)
                    return None
                time.sleep(espera); espera = min(espera * 2, 30); continue
            finally:
                time.sleep(self.delay)
            if resp.status_code == 429 or 500 <= resp.status_code < 600:
                if i == tentativas - 1:
                    return resp
                ra = resp.headers.get("retry-after")
                pausa = float(ra) if (ra and ra.replace(".", "", 1).isdigit()) else espera
                time.sleep(min(pausa, 30)); espera = min(espera * 2, 30); continue
            return resp
        return resp

    @staticmethod
    def _vitrines_para_varrer(node) -> Iterator[int]:
        """IDs dos nós VITRINE que valem paginar: folhas + pais com produtos exclusivos."""
        filhos = node.get("children") or []
        filhos_vitrine = [c for c in filhos if c.get("type") == "VITRINE"]
        if node.get("type") == "VITRINE" and node.get("id") != 1:
            soma = sum(c.get("countProducts") or 0 for c in filhos_vitrine)
            if not filhos_vitrine or (node.get("countProducts") or 0) > soma:
                yield node["id"]
        for c in filhos:
            yield from ColetorTenda._vitrines_para_varrer(c)

    @staticmethod
    def _tem(prod: dict, loja: dict | None) -> bool:
        """A loja tem o produto pra vender? Sem a lista por loja, vale o aviso geral do site."""
        estoque = prod.get("inventory")
        if loja is None or not isinstance(estoque, list):
            return prod.get("availability") in (None, "in_stock")
        return any(str(e.get("branchId")) == str(loja["id"]) and (e.get("totalAvailable") or 0) > 0 for e in estoque)

    def _ler_vitrine(self, client, cid) -> list[dict]:
        """Todos os produtos de uma vitrine, página por página."""
        prods: list[dict] = []
        page = 1
        while True:
            # Sem `order` a API ignora `page` e devolve sempre a pág. 1 (20 itens) — foi o
            # que segurou o Tenda em ~2.400 EANs. O front sempre manda order=relevance.
            url = (f"{API}/public/store/category/{cid}/products?page={page}&order=relevance&perPage=50"
                   + (f"&cartId={self._carrinho}" if self._carrinho else ""))
            resp = self._get(client, url)
            if resp is None or resp.status_code != 200 or "json" not in (resp.headers.get("content-type") or ""):
                self._falhou = True
                return prods
            data = resp.json()
            prods += data.get("products") or []
            if not data.get("products") or page >= (data.get("total_pages") or page):
                return prods
            page += 1

    def _buscar_termo(self, client: httpx.Client, termo: str, categoria: str | None, loja=None) -> Iterator[ItemColeta]:
        vistos = 0
        for page in range(1, MAX_PAGINAS + 1):
            if vistos >= self.max_por_termo:
                return
            url = (f"{API}/public/store/search?query={quote(termo, safe='')}&page={page}&perPage=50"
                   + (f"&cartId={self._carrinho}" if self._carrinho else ""))
            resp = self._get(client, url)
            if resp is None:
                return
            if resp.status_code != 200 or "json" not in (resp.headers.get("content-type") or ""):
                log.warning("[%s] '%s' p%d -> %s; parando termo.", self.slug, termo, page, resp.status_code)
                return
            data = resp.json()
            produtos = data.get("products") or []
            if not produtos:
                return
            for prod in produtos:
                item = self._parse(prod, categoria, loja)
                if item is not None:
                    vistos += 1
                    yield item
            if page >= (data.get("total_pages") or page):
                return

    def _parse(self, prod: dict, categoria: str | None, loja: dict | None = None):
        item = self._ler(prod, categoria)
        if item is not None:
            item.esgotado = not self._tem(prod, loja)
            item.sku = str(prod.get("token") or "") or None
        return item

    def _ler(self, prod: dict, categoria: str | None):
        preco = prod.get("price")
        if not preco or preco <= 0:
            return None
        preco = round(float(preco), 2)
        # preço "de" (promoção): a Tenda pode expor em campos variados — tenta os comuns
        de = (prod.get("oldPrice") or prod.get("priceFrom") or prod.get("originalPrice")
              or prod.get("listPrice") or prod.get("price_from"))
        preco_de = desconto_pct = None
        try:
            de = float(de) if de else None
        except (TypeError, ValueError):
            de = None
        if de and de > preco:
            preco_de = round(de, 2)
            desconto_pct = round((preco_de - preco) / preco_de * 100)
            if desconto_pct <= 0:
                preco_de = desconto_pct = None
        nome = prod.get("name")
        imagem = prod.get("thumbnail")
        url = prod.get("url")

        ean = str(prod.get("barcode") or "").strip()
        if not ean_valido(ean):
            # Sem código de barras: se for fresco (açougue/hortifrúti/...), vira perecível.
            cod = str(prod.get("id") or prod.get("sku") or prod.get("slug") or url or "").strip()
            return perecivel_se_fresco(
                cod_interno=cod, nome=nome, preco=preco, unidade=None,
                imagem_url=imagem, url=url, preco_de=preco_de, desconto_pct=desconto_pct,
            )
        return ItemColeta(
            ean=ean,
            nome=nome,
            marca=prod.get("brand"),
            unidade=None,           # normalização extrai do nome
            qtd_embalagem=None,
            imagem_url=imagem,
            preco=preco,
            categoria=categoria,
            url=url,
            preco_de=preco_de,
            desconto_pct=desconto_pct,
        )
