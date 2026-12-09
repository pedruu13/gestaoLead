import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from bs4 import BeautifulSoup
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
}


@dataclass
class ProviderCircuitState:
    failures: int = 0
    blocked_until: float = 0.0
    last_error: str = ""

    def is_open(self, now=None):
        now = now if now is not None else time.monotonic()
        return now < self.blocked_until

    def record_success(self):
        self.failures = 0
        self.blocked_until = 0.0
        self.last_error = ""

    def record_failure(self, reason, cooldown_seconds=180, immediate_open=False):
        self.failures += 1
        self.last_error = str(reason)
        if immediate_open or self.failures >= 2:
            self.blocked_until = time.monotonic() + cooldown_seconds


class BaseSearchProvider:
    name = "base"
    requires_key = False
    cost_per_query_usd = 0.0

    def configured(self):
        return True

    def search(self, query, max_results=8, timeout=8):
        raise NotImplementedError


class SerperSearchProvider(BaseSearchProvider):
    """Serper.dev Google Search JSON API (2.500 consultas gratuitas sem cartão no cadastro)."""
    name = "serper"
    requires_key = True
    cost_per_query_usd = 0.0

    def __init__(self, api_key=None, http_post=None):
        self.api_key = (api_key or os.environ.get("SERPER_API_KEY", "")).strip()
        self._http_post = http_post

    def configured(self):
        return bool(self.api_key)

    def search(self, query, max_results=8, timeout=8):
        url = "https://google.serper.dev/search"
        payload = json.dumps({"q": query, "gl": "br", "hl": "pt-br", "num": max_results}).encode("utf-8")
        headers = {"X-API-KEY": self.api_key, "Content-Type": "application/json"}
        if self._http_post:
            status, body = self._http_post(url, payload, headers, timeout)
        else:
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    status = getattr(resp, "status", 200)
                    body = resp.read(250_000).decode("utf-8", errors="ignore")
            except urllib.error.HTTPError as err:
                if err.code in (401, 403, 429):
                    raise RuntimeError(f"serper_blocked:{err.code}") from None
                raise RuntimeError(f"serper_http_error:{err.code}") from None
            except Exception as err:
                raise RuntimeError(f"serper_network:{type(err).__name__}") from None
        if status in (401, 403, 429):
            raise RuntimeError(f"serper_blocked:{status}")
        data = json.loads(body)
        return [
            {
                "title": item.get("title") or "",
                "url": item.get("link") or "",
                "snippet": item.get("snippet") or "",
                "provider": self.name,
            }
            for item in (data.get("organic") or [])[:max_results]
        ]


class TavilySearchProvider(BaseSearchProvider):
    """Tavily Search API (1.000 créditos/mês gratuitos recorrentes sem cartão)."""
    name = "tavily"
    requires_key = True
    cost_per_query_usd = 0.0

    def __init__(self, api_key=None, http_post=None):
        self.api_key = (api_key or os.environ.get("TAVILY_API_KEY", "")).strip()
        self._http_post = http_post

    def configured(self):
        return bool(self.api_key)

    def search(self, query, max_results=8, timeout=8):
        url = "https://api.tavily.com/search"
        payload = json.dumps({
            "api_key": self.api_key,
            "query": query,
            "search_depth": "basic",
            "max_results": max_results,
        }).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._http_post:
            status, body = self._http_post(url, payload, headers, timeout)
        else:
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    status = getattr(resp, "status", 200)
                    body = resp.read(250_000).decode("utf-8", errors="ignore")
            except urllib.error.HTTPError as err:
                if err.code in (401, 403, 429):
                    raise RuntimeError(f"tavily_blocked:{err.code}") from None
                raise RuntimeError(f"tavily_http_error:{err.code}") from None
            except Exception as err:
                raise RuntimeError(f"tavily_network:{type(err).__name__}") from None
        if status in (401, 403, 429):
            raise RuntimeError(f"tavily_blocked:{status}")
        data = json.loads(body)
        return [
            {
                "title": item.get("title") or "",
                "url": item.get("url") or "",
                "snippet": item.get("content") or "",
                "provider": self.name,
            }
            for item in (data.get("results") or [])[:max_results]
        ]


class BraveSearchProvider(BaseSearchProvider):
    """Brave Search API ($5/mês de crédito gratuito, porém requer cartão no cadastro)."""
    name = "brave"
    requires_key = True
    cost_per_query_usd = 0.005

    def __init__(self, api_key=None, http_get=None):
        self.api_key = (api_key or os.environ.get("BRAVE_SEARCH_API_KEY", "")).strip()
        self._http_get = http_get

    def configured(self):
        return bool(self.api_key)

    def search(self, query, max_results=8, timeout=8):
        url = f"https://api.search.brave.com/res/v1/web/search?q={urllib.parse.quote(query)}&count={max_results}"
        headers = {"X-Subscription-Token": self.api_key, "Accept": "application/json"}
        if self._http_get:
            status, body = self._http_get(url, headers, timeout)
        else:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                body = resp.read(250_000).decode("utf-8", errors="ignore")
        if status in (401, 403, 429):
            raise RuntimeError(f"brave_blocked:{status}")
        data = json.loads(body)
        return [
            {
                "title": item.get("title") or "",
                "url": item.get("url") or "",
                "snippet": item.get("description") or "",
                "provider": self.name,
            }
            for item in ((data.get("web") or {}).get("results") or [])[:max_results]
        ]


class SearXNGSearchProvider(BaseSearchProvider):
    """SearXNG JSON API (instância self-hosted ou lista configurada em SEARXNG_URLS)."""
    name = "searxng"
    requires_key = False
    cost_per_query_usd = 0.0

    def __init__(self, urls=None, http_get=None):
        raw_urls = urls or os.environ.get("SEARXNG_URLS", "")
        if isinstance(raw_urls, str):
            self.urls = [u.strip().rstrip("/") for u in raw_urls.split(",") if u.strip()]
        else:
            self.urls = [str(u).strip().rstrip("/") for u in raw_urls if str(u).strip()]
        self._http_get = http_get

    def configured(self):
        return bool(self.urls)

    def search(self, query, max_results=8, timeout=8):
        last_err = "no_searxng_urls"
        for base in self.urls:
            url = f"{base}/search?q={urllib.parse.quote(query)}&format=json&language=pt-BR"
            try:
                if self._http_get:
                    status, body = self._http_get(url, DEFAULT_HEADERS, timeout)
                else:
                    req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        status = getattr(resp, "status", 200)
                        body = resp.read(250_000).decode("utf-8", errors="ignore")
                if status in (403, 429) or "captcha" in body.lower():
                    last_err = f"searxng_blocked:{status}"
                    continue
                data = json.loads(body)
                return [
                    {
                        "title": item.get("title") or "",
                        "url": item.get("url") or "",
                        "snippet": item.get("content") or "",
                        "provider": self.name,
                    }
                    for item in (data.get("results") or [])[:max_results]
                ]
            except Exception as err:
                last_err = f"searxng_error:{type(err).__name__}"
        raise RuntimeError(last_err)


class DuckDuckGoHtmlProvider(BaseSearchProvider):
    """DuckDuckGo HTML público (gratuito sem chave, sujeito a rate limit/CAPTCHA em rajadas)."""
    name = "duckduckgo_html"
    requires_key = False
    cost_per_query_usd = 0.0

    def __init__(self, http_get=None):
        self._http_get = http_get

    def search(self, query, max_results=8, timeout=8):
        url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query)
        if self._http_get:
            status, html = self._http_get(url, DEFAULT_HEADERS, timeout)
        else:
            req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                html = resp.read(300_000).decode("utf-8", errors="ignore")

        if status in (202, 403, 429) or "anomaly-modal" in html.lower() or "captcha" in html.lower():
            raise RuntimeError(f"ddg_blocked_or_captcha:{status}")

        soup = BeautifulSoup(html, "html.parser")
        results = []
        for res in soup.select(".result")[:max_results]:
            a = res.select_one("a.result__a")
            snip = res.select_one(".result__snippet")
            if not a:
                continue
            href = str(a.get("href") or "")
            if "uddg=" in href:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                href = qs.get("uddg", [href])[0]
            results.append({
                "title": a.get_text(" ", strip=True),
                "url": href,
                "snippet": snip.get_text(" ", strip=True) if snip else "",
                "provider": self.name,
            })
        return results


@dataclass
class SearchProviderRouter:
    providers: list = field(default_factory=list)
    circuits: dict = field(default_factory=dict)
    cooldown_seconds: int = 180

    @classmethod
    def default(cls, http_get=None, http_post=None):
        return cls(
            providers=[
                SerperSearchProvider(http_post=http_post),
                TavilySearchProvider(http_post=http_post),
                BraveSearchProvider(http_get=http_get),
                SearXNGSearchProvider(http_get=http_get),
                DuckDuckGoHtmlProvider(http_get=http_get),
            ]
        )

    def _state(self, name):
        return self.circuits.setdefault(name, ProviderCircuitState())

    def search(self, query, max_results=8, timeout=8, quota_check=None):
        errors = []
        for provider in self.providers:
            if not provider.configured():
                continue
            if quota_check and not quota_check(provider.name):
                errors.append(f"{provider.name}:quota_exceeded")
                continue
            state = self._state(provider.name)
            if state.is_open():
                errors.append(f"{provider.name}:circuit_open")
                continue
            try:
                results = provider.search(query, max_results=max_results, timeout=timeout)
                state.record_success()
                return results, provider.name, None
            except Exception as err:
                msg = str(err)
                is_block = any(k in msg.lower() for k in ("blocked", "captcha", "429", "403", "202"))
                state.record_failure(msg, cooldown_seconds=self.cooldown_seconds, immediate_open=is_block)
                errors.append(f"{provider.name}:{msg}")
                time.sleep(random.uniform(0.15, 0.35))
        return [], None, "; ".join(errors) or "no_search_provider_available"
