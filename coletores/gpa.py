"""Coletor Pão de Açúcar (GPA) — API pública `api.vendas.gpa.digital/pa` (sem auth).

Descoberto por engenharia reversa do front (Next.js): a busca é
    POST /pa/search/search  {terms, page, resultsPerPage, storeId, department:'ecom',
                             customerPlus, partner:'fallback', allowRedirect}
que devolve produtos com PREÇO (mas sem EAN). O EAN vem do detalhe do produto.

Detalhe: até 05/11/2026 era GET /pa/v4/products/ecom/{id} (JSON leve). Em 06/11 o GPA
tirou essa rota ("No matching handler", 404 em tudo) e o EAN passou a vir só da página do
produto, montada no servidor (Next.js). Hoje:
    1º) cache id->EAN dos links já gravados no banco (carregar_cache_ean) — a maioria;
    2º) GET /_next/data/{buildId}/produto/{id}.json -> pageProps.product.ean (só os novos);
        o buildId muda a cada deploy do site: lido do __NEXT_DATA__ da página do produto.

LISTA INTEIRA, POR LOJA (dez/2026): POST /pa/search/category-page {multiCategory, storeId, page,
resultsPerPage: 100} devolve tudo o que UMA loja tem, com estoque; o que acabou vem com
stock=false e sem preço. As lojas que atendem um CEP saem em GET /pa/v2/delivery/ecom/{cep}.
O preço das lojas normais de Campinas é o mesmo; as "Minuto" (24 e 2793) cobram outro e ficam
de fora. Só o EAN dos produtos novos custa 1 página cada (`novos_por_rodada`, na rodada completa, e no
máximo `minutos_novos`: em 29/12/2026 foram 3.000 a 2 s cada e o GitHub cortou a rodada no meio).
A busca por termo (coletar) ficou de reserva, para quando a lista falhar.
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from typing import Iterator

import httpx

from .base import (Coletor, ItemColeta, MercadoIndisponivel,
                   perecivel_se_fresco)
from .mapa_categorias import mapear_categoria
from .vtex import ean_valido

from analise import normalizar

log = logging.getLogger("coletor.gpa")

API = "https://api.vendas.gpa.digital/pa"
# thumbPath/productImages começam com /img/... — o static-images.gpa.digital saiu do ar (nov/2026)
IMG_BASE = "https://static.paodeacucar.com"
DEPARTAMENTOS = ("alimentos", "bebidas", "limpeza", "perfumaria", "petshop", "descartaveis",
                 "bebe-e-crianca", "bazar", "textil")
CLUBE = "Pão de Açúcar Mais"   # priceType "M": preço do programa (o site mostra este, com o normal riscado)
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


class ColetorGPA(Coletor):
    plataforma = "gpa"

    def __init__(
        self, *, slug: str, nome: str, url_base: str, store_id: int = 461,
        cidade: str | None = None, delay: float = 0.6, timeout: float = 25.0,
        max_por_termo: int = 48, limite_por_rodada: int = 3000,
        lojas: list[int] | None = None, novos_por_rodada: int = 3000, minutos_novos: float = 40,
        contato: str = "contato@exemplo.com", **_ignorado,
    ) -> None:
        self.slug = slug
        self.lojas = [int(lj) for lj in lojas or []]   # de Campinas, na ordem de preferência
        self.novos_por_rodada = int(novos_por_rodada)
        self.minutos_novos = float(minutos_novos)
        self._novos_ate = float("inf")
        self.lista_inteira = bool(self.lojas)
        self.esgotados: dict[str, object] = {}
        self.completo = False       # True = todas as páginas vieram (o que não veio, não vende)
        self._sem_ean: set[str] = set()         # frescos já conhecidos: não procura EAN de novo
        store_id = self.lojas[0] if self.lojas else store_id
        self.nome = nome
        self.url_base = url_base.rstrip("/")
        self.store_id = int(store_id)
        self.cidade = cidade
        self.delay = max(delay, 0.0)
        self.timeout = timeout
        # cada produto custa 1 busca + 1 detalhe (EAN); limita o total por rodada.
        self.max_por_termo = min(max_por_termo, 48)
        self.limite_por_rodada = max(1, int(limite_por_rodada))
        self.contato = contato
        self._coletados = 0
        self._falhas_seguidas = 0
        self._max_falhas = 6  # disjuntor: aborta o mercado após N falhas seguidas
        self._ean_por_id: dict[str, str] = {}   # cache id do GPA -> EAN (links do banco)
        self._build_id: str | None = None       # buildId do Next.js do site (muda a cada deploy)
        self._ean_falhas = 0                    # detalhes seguidos sem EAN -> o site mudou?
        self._conhecido: str | None = None      # produto da lista com EAN conhecido, pra tirar essa dúvida
        self._max_ean_falhas = 25

    def carregar_cache_ean(self, conn, mercado_id: int) -> None:
        """id do produto -> EAN a partir dos links já gravados (url /produto/{id}/...):
        evita baixar a página de cada produto de novo todo dia."""
        for r in conn.execute("SELECT ean, url FROM links WHERE mercado_id = ?", (mercado_id,)):
            m = re.search(r"/produto/(\d+)", r["url"] or "")
            if m and r["ean"]:
                self._ean_por_id[m.group(1)] = r["ean"]
        self._sem_ean = {r["cod_interno"] for r in conn.execute(
            "SELECT cod_interno FROM pereciveis WHERE mercado_id = ?", (mercado_id,))}
        log.info("[%s] cache de EAN: %d produtos já conhecidos.", self.slug, len(self._ean_por_id))

    def _headers(self) -> dict:
        return {"User-Agent": _UA, "Accept": "application/json",
                "Content-Type": "application/json", "Origin": self.url_base,
                "Referer": self.url_base + "/", "From": self.contato}

    def _req(self, client: httpx.Client, method: str, url: str, json=None,
             tentativas: int = 4) -> httpx.Response | None:
        """GET/POST com pacing, retry+backoff em 429/5xx e disjuntor (auto-cura;
        None se esgotar sem derrubar o mercado)."""
        espera = 2.0
        for i in range(tentativas):
            try:
                resp = client.request(method, url, json=json)
            except httpx.HTTPError as exc:
                if i == tentativas - 1:
                    log.warning("[%s] erro de rede: %s", self.slug, exc)
                    self._contar_falha()
                    return None
                time.sleep(espera); espera = min(espera * 2, 30); continue
            finally:
                time.sleep(self.delay)
            if resp.status_code == 429 or 500 <= resp.status_code < 600:
                if i == tentativas - 1:
                    log.warning("[%s] HTTP %s após %d tentativas", self.slug, resp.status_code, tentativas)
                    self._contar_falha()
                    return resp
                ra = resp.headers.get("retry-after")
                pausa = float(ra) if (ra and ra.replace(".", "", 1).isdigit()) else espera
                time.sleep(min(pausa, 30)); espera = min(espera * 2, 30); continue
            self._falhas_seguidas = 0
            return resp
        return None

    def _contar_falha(self) -> None:
        self._falhas_seguidas += 1
        if self._falhas_seguidas >= self._max_falhas:
            raise MercadoIndisponivel(f"{self.slug}: {self._falhas_seguidas} falhas seguidas")

    def coletar_catalogo(self) -> Iterator[ItemColeta]:
        """Tudo o que as lojas de Campinas têm pra vender agora."""
        self.esgotados, self.completo = {}, False
        achados: dict[str, tuple[dict, str]] = {}      # id -> (produto da lista, departamento)
        faltou = 0
        with httpx.Client(headers=self._headers(), timeout=self.timeout, follow_redirects=True) as client:
            for loja in self.lojas:
                for dep in DEPARTAMENTOS:
                    pagina, paginas = 1, 1
                    while pagina <= paginas:
                        d = self._pagina(client, loja, dep, pagina)
                        if d is None:
                            faltou += 1
                        else:
                            paginas = d.get("totalPages") or 0
                            for p in d.get("products") or []:
                                if p.get("id") and p.get("stock") is not False and (p.get("price") or 0) > 0:
                                    achados.setdefault(str(p["id"]), (p, dep))
                        pagina += 1
            if not achados:
                return
            log.info("[%s] lojas %s: %d itens à venda%s.", self.slug, ", ".join(map(str, self.lojas)),
                     len(achados), f" ({faltou} páginas não vieram)" if faltou else "")
            ordem = list(achados)
            random.shuffle(ordem)   # os sem EAN não ficam guardados: a ordem muda pra eles não travarem a fila dos novos
            self._novos = self.novos_por_rodada if self.leve else 0
            self._novos_ate = time.monotonic() + self.minutos_novos * 60
            self._conhecido = next((pid for pid in ordem if pid in self._ean_por_id), None)
            for pid in ordem:
                p, dep = achados[pid]
                try:
                    item = self._ler(client, p, mapear_categoria(dep if dep != "alimentos" else p.get("name")))
                except MercadoIndisponivel as exc:   # o preço vem da lista: sem a página, só faltam os produtos novos
                    self.problema, self._novos = str(exc), self.novos_por_rodada
                    continue
                if item is not None:
                    yield item
        self.completo = not faltou

    def perguntar(self, alvos: list) -> Iterator[tuple]:
        """Procura cada produto pelo nome, loja por loja, e confere o número dele. (alvo, item ou None se não vende).
        Quando a busca não traz o produto, não dá para saber: não conta."""
        self._sem_ean, self._novos = set(), self.novos_por_rodada     # aqui não procura código de barras
        with httpx.Client(headers=self._headers(), timeout=self.timeout, follow_redirects=True) as client:
            for a in alvos:
                m = re.search(r"/produto/(\d+)/?([^/?#]*)", a.url or "")
                if not m:
                    continue
                nome = a.nome if a.fresco else m.group(2).replace("-", " ") or a.nome
                achado = None
                for loja in self.lojas:
                    r = self._req(client, "POST", f"{API}/search/search", json={
                        "terms": nome, "page": 1, "sortBy": "relevance", "resultsPerPage": 24, "allowRedirect": True,
                        "storeId": loja, "department": "ecom", "customerPlus": True, "partner": "linx"})
                    try:
                        prods = r.json().get("products") if r is not None and r.status_code == 200 else None
                    except ValueError:
                        prods = None
                    if prods is None:
                        self.completo = False
                    p = next((p for p in prods or [] if str(p.get("id")) == m.group(1)), None)
                    if p is not None:
                        achado = p
                        if p.get("stock") is not False and (p.get("price") or 0) > 0:
                            yield a, self._montar(p, None if a.fresco else a.chave, None)
                            break
                else:
                    if achado is not None:
                        yield a, None

    def _pagina(self, client, loja: int, dep: str, pagina: int) -> dict | None:
        r = self._req(client, "POST", f"{API}/search/category-page", json={
            "page": pagina, "resultsPerPage": 100, "sortBy": "relevance", "department": "ecom",
            "storeId": loja, "customerPlus": True, "partner": "linx", "multiCategory": dep, "filters": []})
        try:
            d = r.json() if r is not None and r.status_code == 200 else None
        except ValueError:
            d = None
        return d if isinstance(d, dict) and isinstance(d.get("products"), list) else None

    def _ler(self, client, p: dict, categoria: str | None):
        """Produto da lista -> item. EAN só do que já se conhece ou, até o limite, da página do produto."""
        pid = str(p["id"])
        peso = bool(p.get("variableWeight"))
        ean = self._ean_por_id.get(pid)
        if ean is None and not peso and pid not in self._sem_ean:
            if self._novos >= self.novos_por_rodada or time.monotonic() >= self._novos_ate:   # o resto, amanhã
                return None
            self._novos += 1
            ean = self._ean(client, pid)
        # vendido a peso, o "EAN" do site é código da casa (0000000304863): entra como fresco
        return self._montar(p, None if peso else ean, categoria)

    def coletar(self, sementes: list[tuple[str, str]]) -> Iterator[ItemColeta]:
        vistos_ean: set[str] = set()
        vistos_id: set[str] = set()
        self._coletados = 0
        with httpx.Client(headers=self._headers(), timeout=self.timeout, follow_redirects=True) as client:
            for termo, categoria in sementes:
                if self._coletados >= self.limite_por_rodada:
                    log.info("[%s] limite da rodada (%d) atingido.", self.slug, self.limite_por_rodada)
                    return
                yield from self._buscar(client, termo, categoria, vistos_ean, vistos_id)

    def _buscar(self, client, termo, categoria, vistos_ean, vistos_id) -> Iterator[ItemColeta]:
        got = page = 0
        while got < self.max_por_termo:
            body = {"terms": termo, "page": page, "sortBy": "", "resultsPerPage": 24,
                    "allowRedirect": True, "storeId": self.store_id, "department": "ecom",
                    "customerPlus": True, "partner": "fallback"}
            r = self._req(client, "POST", f"{API}/search/search", json=body)
            if r is None or r.status_code != 200:
                return
            try:
                d = r.json()
            except ValueError:
                return
            prods = d.get("products") or []
            if not prods:
                return
            for p in prods:
                pid = str(p.get("id") or "")
                if not pid or pid in vistos_id:
                    continue
                vistos_id.add(pid)
                item = self._parse(client, p, categoria, vistos_ean)
                if item is not None:
                    got += 1
                    self._coletados += 1
                    yield item
                    if got >= self.max_por_termo or self._coletados >= self.limite_por_rodada:
                        return
            if page + 1 >= (d.get("totalPages") or 1):
                return
            page += 1

    def _parse(self, client, p, categoria, vistos_ean):
        pid = p.get("id")
        preco = p.get("price")
        if not pid or not preco or preco <= 0:
            return None
        if p.get("stock") is False:
            return None   # "Ops :( No momento não temos esse produto em estoque" no site
        ean = self._ean(client, pid)
        if ean and ean_valido(ean):
            if ean in vistos_ean:
                return None
            vistos_ean.add(ean)
        return self._montar(p, ean, categoria)

    def _montar(self, p: dict, ean: str | None, categoria: str | None):
        pid, preco, nome = str(p["id"]), float(p["price"]), p.get("name")
        marca = p.get("brand")
        imgs = p.get("productImages") or []
        imagem = (IMG_BASE + imgs[0]) if (imgs and str(imgs[0]).startswith("/")) else (imgs[0] if imgs else None)
        url = p.get("urlDetails")
        por_peso = bool(p.get("variableWeight"))
        unidade = "kg" if por_peso else None
        de = p.get("priceFrom") or 0
        pct = round((de - preco) / de * 100) if de > preco else 0
        de, pct = (float(de), pct) if pct else (None, None)
        tipo = (CLUBE if p.get("priceType") == "M" else "oferta") if pct else None

        if ean and ean_valido(ean):
            return ItemColeta(
                ean=ean, nome=nome, marca=marca, unidade=unidade, qtd_embalagem=None,
                imagem_url=imagem, preco=preco, categoria=categoria, url=url, sku=pid,
                preco_de=de, desconto_pct=pct, oferta_tipo=tipo,
            )
        # Sem EAN universal: só entra como fresco se o nome for de fato fresco.
        # Item por peso: a API dá o preço da PEÇA/BANDEJA ("Contra Filé Swift 1,5kg" =
        # 104,85 = 69,90/kg). O site diz o R$/kg (variableWeightPrice) ou o peso está no nome;
        # sem nenhum dos dois é o preço da peça, SEM "/kg" (provolone "Kg" de 31,23 = um pedaço).
        if por_peso:
            medida = normalizar.extrair_medida(nome or "")
            kg = (p.get("variableWeightPrice") or {}).get("price")
            if not kg and medida and medida.unidade == "kg" and medida.qtd_base > 0:
                kg = round(preco / medida.qtd_base, 2)
            if kg:
                de = round(de * kg / preco, 2) if de else None
                preco = float(kg)
            else:
                unidade = None
        item = perecivel_se_fresco(
            cod_interno=pid, nome=nome, preco=preco, unidade=unidade, imagem_url=imagem, url=url,
            preco_de=de, desconto_pct=pct, oferta_tipo=tipo,
        )
        if item is not None:
            item.sku = pid
        return item

    def _ean(self, client, pid) -> str | None:
        pid = str(pid)
        if pid in self._ean_por_id:
            return self._ean_por_id[pid]
        ean = self._ean_do_site(client, pid)
        if ean:
            self._ean_falhas = 0
            self._ean_por_id[pid] = ean
            return ean
        # muitos detalhes seguidos sem EAN: ou o site mudou de novo (em 06/11/2026 foi 1h30 batendo em 404), e aí
        # para logo e o robô manda e-mail; ou estes não têm mesmo (12% não têm). Um que tem tira a dúvida.
        self._ean_falhas += 1
        if self._ean_falhas >= self._max_ean_falhas:
            if not (self._conhecido and self._ean_do_site(client, self._conhecido)):
                raise MercadoIndisponivel(f"{self.slug}: a página do produto não dá mais o código de barras")
            self._ean_falhas = 0
        return None

    def _ean_do_site(self, client, pid: str) -> str | None:
        """EAN pelos dados da página do produto (Next.js). Sem buildId (ou se ele venceu),
        lê a página HTML, que já traz o EAN e o buildId novo."""
        if self._build_id:
            r = self._req(client, "GET", f"{self.url_base}/_next/data/{self._build_id}/produto/{pid}.json")
            if r is not None and r.status_code == 200:
                try:
                    prod = ((r.json().get("pageProps") or {}).get("product") or {})
                    return str(prod.get("ean") or "").strip() or None
                except ValueError:
                    pass
            self._build_id = None   # site publicou versão nova: pega o buildId de novo
        r = self._req(client, "GET", f"{self.url_base}/produto/{pid}")
        if r is None or r.status_code != 200:
            return None
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
        if not m:
            return None
        try:
            nd = json.loads(m.group(1))
        except ValueError:
            return None
        self._build_id = nd.get("buildId")
        prod = ((nd.get("props") or {}).get("pageProps") or {}).get("product") or {}
        return str(prod.get("ean") or "").strip() or None
