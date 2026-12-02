import xml.etree.ElementTree as ET
from urllib.parse import urlparse

import httpx


class SearchClient:
    def __init__(self, settings, factory=None):
        self.settings = settings
        self.factory = factory or (
            lambda: httpx.AsyncClient(
                timeout=httpx.Timeout(12.0, connect=5.0),
                trust_env=getattr(settings, "web_trust_env", False),
            )
        )

    async def extract(self, url):
        if not self.settings.search_api_key:
            raise ValueError("使用 Tavily 网页读取前请配置搜索密钥")
        async with self.factory() as client:
            response = await client.post(
                "https://api.tavily.com/extract",
                headers={"Authorization": "Bearer " + self.settings.search_api_key},
                json={"urls": [url], "extract_depth": "basic", "format": "markdown"},
            )
        if response.is_error:
            raise ValueError(f"Tavily 网页读取返回 HTTP {response.status_code}，请检查服务配置")
        results = response.json().get("results", [])
        if not results or not results[0].get("raw_content"):
            raise ValueError("Tavily 未返回此网页正文；请尝试其他来源或使用搜索摘要")
        return {
            "provider": "tavily",
            "url": results[0].get("url", url),
            "content": str(results[0]["raw_content"])[:12000],
        }

    async def search(self, query, time_range=None):
        provider = self.settings.search_provider
        valid_ranges = {"day", "week", "month", "year"}
        clean_range = time_range if time_range in valid_ranges else None
        if provider in {"tavily", "serper"} and not self.settings.search_api_key:
            raise ValueError(f"使用 {provider} 前请配置 SEARCH_API_KEY")
        if provider == "searxng":
            parsed = urlparse(self.settings.searxng_url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                raise ValueError("请配置有效的 SEARXNG_URL")
        async with self.factory() as client:
            if provider == "bing_rss":
                # Fixed provider endpoint, independent of arbitrary-page SSRF filtering.
                response = await client.get(
                    "https://www.bing.com/search", params={"format": "rss", "q": query}
                )
            elif provider == "tavily":
                payload = {"query": query, "max_results": 5}
                if clean_range:
                    payload["time_range"] = clean_range
                response = await client.post(
                    "https://api.tavily.com/search",
                    headers={"Authorization": "Bearer " + self.settings.search_api_key},
                    json=payload,
                )
            elif provider == "serper":
                payload = {"q": query, "num": 5}
                if clean_range:
                    payload["tbs"] = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m", "year": "qdr:y"}[
                        clean_range
                    ]
                response = await client.post(
                    "https://google.serper.dev/search",
                    headers={"X-API-KEY": self.settings.search_api_key},
                    json=payload,
                )
            elif provider == "searxng":
                # A configured self-hosted instance may intentionally use a private address.
                params = {"q": query, "format": "json"}
                if clean_range:
                    params["time_range"] = clean_range
                response = await client.get(
                    self.settings.searxng_url.rstrip("/") + "/search", params=params
                )
            else:
                raise ValueError("此搜索源需要通过 RSS 适配器执行")
        if response.is_error:
            raise ValueError(f"{provider} 搜索返回 HTTP {response.status_code}，请检查服务配置")
        if provider == "bing_rss":
            return self.rss(response.text)
        data = response.json()
        items = data.get("organic", []) if provider == "serper" else data.get("results", [])
        return {"provider": provider, "results": [self.item(item) for item in items[:5]]}

    @staticmethod
    def item(item):
        return {
            "title": str(item.get("title", ""))[:500],
            "url": item.get("url") or item.get("link", ""),
            "content": str(item.get("content") or item.get("snippet", ""))[:1500],
        }

    @classmethod
    def rss(cls, content):
        try:
            root = ET.fromstring(content)
        except ET.ParseError as exc:
            raise ValueError("搜索源未返回有效 RSS，请选择其他搜索源") from exc
        return {
            "provider": "bing_rss",
            "results": [
                {
                    "title": item.findtext("title", "")[:500],
                    "url": item.findtext("link", ""),
                    "content": item.findtext("description", "")[:1500],
                }
                for item in root.findall(".//item")[:5]
            ],
        }
