"""DOI and title-based search strategies."""

from __future__ import annotations

import difflib
import re
from urllib.parse import quote, urlparse

from .common import (
    ERROR_DOI_CYCLE_GUARD,
    ERROR_DOI_FALLBACK_FAILED,
    ERROR_TITLE_QUERY_EMPTY,
    ERROR_TITLE_SEARCH_FAILED,
    Resolution,
    extract_crossref_year,
    first_non_empty,
    first_or_empty,
    is_http_url,
    is_low_confidence_doi,
    normalize_doi_url,
    normalize_title,
    pick_best_title_candidate,
    unique_keep_order,
)


class DoiResolutionMixin:
    def resolve_from_doi(
        self,
        *,
        doi: str,
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
        visited_dois: set[str] | None = None,
        visited_urls: set[str] | None = None,
    ) -> Resolution:
        """
        【多源 DOI 回退链核心策略】：
        若官方直接提取失败，则启动按优先级排序的回退链：
        1. Publisher Pattern: 直接根据 DOI 前缀暴力推断出版商 PDF 下载格式。
        2. Unpaywall: 著名的开放获取文献数据库接口。
        3. Semantic Scholar: 基于图谱的开放学术搜索 API。
        4. OpenAlex: 全面的开放学术元数据目录。
        5. DOI 落地页解析: 请求 `https://doi.org/...` 并在其最终重定向的页面里通过正则/Meta标签盲搜 PDF。
        """
        normalized_doi = normalize_doi_url(doi).lower()
        visited_dois = set(visited_dois or set())
        visited_urls = set(visited_urls or set())
        if normalized_doi in visited_dois:
            # DOI 跳 DOI 或 DOI 跳 landing page 再跳回 DOI 时，要防止无限递归。
            return Resolution(
                status="not_found",
                method="doi_cycle_guard",
                doi=doi,
                title=fallback_title,
                year=fallback_year,
                venue=fallback_venue,
                detail="detected DOI resolution cycle",
                error_code=ERROR_DOI_CYCLE_GUARD,
            )
        visited_dois.add(normalized_doi)

        # 如果用户已经给了较可靠的 venue/year，先尝试官方会场通道。
        official = self.resolve_official_venue_pdf(
            title=fallback_title,
            year=fallback_year,
            venue=fallback_venue,
        )
        if official:
            official.method = f"doi_official->{official.method}"
            official.doi = official.doi or doi
            return official

        # 再按成本和可靠性从强到弱依次尝试多个 DOI 回退来源。
        steps = [
            self.resolve_doi_via_publisher_patterns,
            self.resolve_doi_via_unpaywall,
            self.resolve_doi_via_semantic_scholar,
            self.resolve_doi_via_openalex,
            self.resolve_doi_via_doi_landing,
        ]
        errors: list[str] = []
        for step in steps:
            try:
                resolved = step(
                    doi=doi,
                    fallback_title=fallback_title,
                    fallback_year=fallback_year,
                    fallback_venue=fallback_venue,
                    visited_dois=visited_dois,
                    visited_urls=visited_urls,
                )
                if resolved and resolved.method in {
                    "doi_cycle_guard",
                    "landing_page_cycle_guard",
                }:
                    return resolved
                if resolved and resolved.pdf_url:
                    return resolved
            except Exception as exc:  # noqa: BLE001
                # 单个来源失败不直接中断，把异常记下来继续试下一条回退链。
                errors.append(f"{step.__name__}: {exc}")

        return Resolution(
            status="not_found",
            method="doi_fallback",
            doi=doi,
            title=fallback_title,
            year=fallback_year,
            venue=fallback_venue,
            detail="; ".join(errors)[:500],
            error_code=ERROR_DOI_FALLBACK_FAILED,
        )

    def resolve_doi_via_unpaywall(
        self,
        *,
        doi: str,
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
        visited_dois: set[str] | None = None,
        visited_urls: set[str] | None = None,
    ) -> Resolution | None:
        del visited_dois, visited_urls
        if not self.args.email:
            return None
        response = self.request(
            "GET",
            f"https://api.unpaywall.org/v2/{quote(doi)}",
            params={"email": self.args.email},
        )
        data = response.json()
        candidates: list[str] = []
        best = data.get("best_oa_location") or {}
        # best_oa_location 不一定覆盖所有开放版本，因此把 oa_locations 一并扫描。
        if best.get("url_for_pdf"):
            candidates.append(best["url_for_pdf"])
        for item in data.get("oa_locations", []) or []:
            if item.get("url_for_pdf"):
                candidates.append(item["url_for_pdf"])
        for candidate in unique_keep_order(candidates)[:3]:
            if is_http_url(candidate):
                # 这里只返回首个可用候选，避免把多个等价开放版本都带回上层。
                return Resolution(
                    status="resolved",
                    method="doi_unpaywall",
                    pdf_url=candidate,
                    landing_url=best.get("url") or "",
                    doi=doi,
                    title=data.get("title") or fallback_title,
                    year=str(data.get("year") or fallback_year or ""),
                    venue=data.get("journal_name") or fallback_venue,
                    source="unpaywall",
                )
        return None

    def resolve_doi_via_semantic_scholar(
        self,
        *,
        doi: str,
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
        visited_dois: set[str] | None = None,
        visited_urls: set[str] | None = None,
    ) -> Resolution | None:
        del visited_dois, visited_urls
        headers_backup = dict(self.session.headers)
        # 临时注入 API key，调用结束后恢复 session 头，避免污染其他请求。
        if self.args.s2_api_key:
            self.session.headers["x-api-key"] = self.args.s2_api_key
        try:
            response = self.request(
                "GET",
                f"https://api.semanticscholar.org/graph/v1/paper/DOI:{quote(doi)}",
                params={
                    "fields": "title,year,venue,externalIds,isOpenAccess,openAccessPdf,url"
                },
            )
            data = response.json()
        finally:
            self.session.headers.clear()
            self.session.headers.update(headers_backup)

        pdf_url = ((data.get("openAccessPdf") or {}).get("url")) or ""
        if not pdf_url:
            return None
        return Resolution(
            status="resolved",
            method="doi_semantic_scholar",
            pdf_url=pdf_url,
            landing_url=data.get("url") or "",
            doi=((data.get("externalIds") or {}).get("DOI")) or doi,
            title=data.get("title") or fallback_title,
            year=str(data.get("year") or fallback_year or ""),
            venue=data.get("venue") or fallback_venue,
            source="semantic_scholar",
        )

    def resolve_doi_via_openalex(
        self,
        *,
        doi: str,
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
        visited_dois: set[str] | None = None,
        visited_urls: set[str] | None = None,
    ) -> Resolution | None:
        del visited_dois, visited_urls
        params = {
            "filter": f"doi:https://doi.org/{doi}",
            "per_page": 1,
            "select": (
                "title,display_name,publication_year,primary_location,"
                "best_oa_location,open_access,content_url"
            ),
        }
        if self.args.openalex_api_key:
            params["api_key"] = self.args.openalex_api_key
        try:
            response = self.request(
                "GET",
                "https://api.openalex.org/works",
                params=params,
            )
        except Exception:
            return None

        results = response.json().get("results") or []
        if not results:
            return None
        item = results[0]
        # OpenAlex 可能给出多个开放地址，这里按“最可能是正文 PDF”的顺序试。
        candidates = [
            ((item.get("best_oa_location") or {}).get("pdf_url")) or "",
            ((item.get("primary_location") or {}).get("pdf_url")) or "",
            item.get("content_url") or "",
            ((item.get("open_access") or {}).get("oa_url")) or "",
        ]
        for candidate in unique_keep_order(candidates)[:3]:
            if is_http_url(candidate):
                return Resolution(
                    status="resolved",
                    method="doi_openalex",
                    pdf_url=candidate,
                    doi=doi,
                    title=item.get("title") or item.get("display_name") or fallback_title,
                    year=str(item.get("publication_year") or fallback_year or ""),
                    venue=fallback_venue,
                    source="openalex",
                )
        return None

    def resolve_doi_via_doi_landing(
        self,
        *,
        doi: str,
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
        visited_dois: set[str] | None = None,
        visited_urls: set[str] | None = None,
    ) -> Resolution | None:
        # DOI 官方入口本质上也是一个 landing page，因此复用同一套解析逻辑。
        landing_url = f"https://doi.org/{quote(doi)}"
        resolved = self.resolve_from_landing_page(
            url=landing_url,
            fallback_title=fallback_title,
            fallback_year=fallback_year,
            fallback_venue=fallback_venue,
            visited_dois=visited_dois,
            visited_urls=visited_urls,
        )
        if resolved.status == "resolved":
            resolved.method = f"doi_landing->{resolved.method}"
            resolved.doi = resolved.doi or doi
            return resolved
        return None

    def build_publisher_pdf_candidates(
        self,
        landing_url: str,
        doi: str = "",
    ) -> list[str]:
        candidates: list[str] = []
        normalized_doi = normalize_doi_url(doi).lower()
        parsed = urlparse(landing_url)
        final_url = landing_url.strip()

        # 对少数 publisher，可以直接从 DOI 或 landing URL 推导出稳定 PDF 模板。
        if normalized_doi.startswith("10.1145/"):
            candidates.append(f"https://dl.acm.org/doi/pdf/{normalize_doi_url(doi)}")
        if normalized_doi.startswith("10.1007/"):
            candidates.append(
                f"https://link.springer.com/content/pdf/{normalize_doi_url(doi)}.pdf"
            )

        host = parsed.netloc.lower()
        path = parsed.path
        if "dl.acm.org" in host and path.startswith("/doi/") and not path.startswith(
            "/doi/pdf/"
        ):
            candidates.append(
                f"{parsed.scheme}://{parsed.netloc}{path.replace('/doi/', '/doi/pdf/', 1)}"
            )

        pii_match = re.search(r"/(?:retrieve|article)/pii/([A-Z0-9]+)", final_url, re.I)
        if pii_match:
            pii = pii_match.group(1)
            candidates.append(
                "https://www.sciencedirect.com/science/article/pii/"
                f"{pii}/pdfft?isDTMRedir=true&download=true"
            )

        return unique_keep_order(candidates)

    def resolve_doi_via_publisher_patterns(
        self,
        *,
        doi: str,
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
        visited_dois: set[str] | None = None,
        visited_urls: set[str] | None = None,
    ) -> Resolution | None:
        del visited_dois, visited_urls
        # 这一支完全不查元数据接口，只靠已知 publisher URL 模板做快速命中。
        downloadable = self.pick_first_downloadable_pdf_candidate(
            self.build_publisher_pdf_candidates("", doi),
        )
        if not downloadable:
            return None
        return Resolution(
            status="resolved",
            method="doi_publisher_pattern",
            pdf_url=downloadable[0],
            landing_url=downloadable[1],
            doi=doi,
            title=fallback_title,
            year=fallback_year,
            venue=fallback_venue,
            source="publisher_pattern",
        )

    def pick_first_downloadable_pdf_candidate(
        self,
        candidates: list[str],
    ) -> tuple[str, str] | None:
        # 只探测少量候选，避免把多个无效链接都完整打一遍。
        for candidate in unique_keep_order(candidates)[:3]:
            if not is_http_url(candidate):
                continue
            try:
                response = self.request(
                    "GET",
                    candidate,
                    accept="application/pdf,*/*;q=0.8",
                    stream=True,
                    timeout=max(self.args.timeout, 15),
                )
            except Exception:
                continue

            content_type = (response.headers.get("Content-Type") or "").lower()
            first_bytes = b""
            try:
                # 这里只读取极小前缀，足够判断是不是 PDF，但不会把整个文件都拉下来。
                for chunk in response.iter_content(chunk_size=2048):
                    if not chunk:
                        continue
                    first_bytes += chunk
                    if len(first_bytes) >= 4096:
                        break
            finally:
                response.close()

            pdf_signature = (
                b"%PDF-" in first_bytes[:4096]
                or b"%PDF-" in first_bytes.lstrip()[:4096]
            )
            if pdf_signature or "application/pdf" in content_type:
                return candidate, str(response.url)
        return None


class TitleResolutionMixin:
    def resolve_from_title(
        self,
        *,
        title_query: str,
        fallback_year: str = "",
        fallback_venue: str = "",
    ) -> Resolution:
        # 标题链路比 DOI 更模糊，因此一定要保留“部分成功”的线索给上层兜底。
        if not title_query.strip():
            return Resolution(
                status="not_found",
                method="title_search",
                detail="title query is empty",
                error_code=ERROR_TITLE_QUERY_EMPTY,
            )

        steps = [
            self.resolve_title_via_semantic_scholar,
            self.resolve_title_via_crossref,
            self.resolve_title_via_openalex,
        ]
        errors: list[str] = []
        # 即使没拿到 PDF，也尽量保留 DOI/landing_url 这样的半解析结果用于后续兜底。
        partial_resolution: Resolution | None = None
        for step in steps:
            try:
                resolved = step(
                    title_query=title_query,
                    fallback_year=fallback_year,
                    fallback_venue=fallback_venue,
                )
                if resolved and resolved.status == "resolved":
                    return resolved
                if resolved and partial_resolution is None:
                    partial_resolution = resolved
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{step.__name__}: {exc}")

        return Resolution(
            status="not_found",
            method="title_search",
            doi=partial_resolution.doi if partial_resolution else "",
            landing_url=partial_resolution.landing_url if partial_resolution else "",
            title=title_query,
            year=fallback_year,
            venue=fallback_venue,
            source=partial_resolution.source if partial_resolution else "",
            detail=(
                partial_resolution.detail
                if partial_resolution and partial_resolution.detail
                else "; ".join(errors)[:500]
            ),
            error_code=(
                partial_resolution.error_code
                if partial_resolution and partial_resolution.error_code
                else ERROR_TITLE_SEARCH_FAILED
            ),
        )

    def resolve_title_via_semantic_scholar(
        self,
        *,
        title_query: str,
        fallback_year: str = "",
        fallback_venue: str = "",
    ) -> Resolution | None:
        headers_backup = dict(self.session.headers)
        if self.args.s2_api_key:
            self.session.headers["x-api-key"] = self.args.s2_api_key
        try:
            response = self.request(
                "GET",
                "https://api.semanticscholar.org/graph/v1/paper/search",
                params={
                    "query": title_query,
                    "limit": 5,
                    "fields": "title,year,venue,externalIds,url,openAccessPdf",
                },
            )
            data = response.json().get("data") or []
        finally:
            self.session.headers.clear()
            self.session.headers.update(headers_backup)

        best = pick_best_title_candidate(
            title_query,
            [
                {
                    "title": item.get("title", ""),
                    "year": str(item.get("year") or ""),
                    "venue": item.get("venue", ""),
                    "doi": ((item.get("externalIds") or {}).get("DOI")) or "",
                    "pdf_url": ((item.get("openAccessPdf") or {}).get("url")) or "",
                    "landing_url": item.get("url") or "",
                    "source": "semantic_scholar",
                }
                for item in data
            ],
            fallback_year=fallback_year,
            fallback_venue=fallback_venue,
        )
        if not best:
            return None
        # S2 如果已经直接给出开放 PDF，就不用再绕回 DOI 链。
        if best.get("pdf_url"):
            return Resolution(
                status="resolved",
                method="title_semantic_scholar",
                pdf_url=best["pdf_url"],
                landing_url=best.get("landing_url", ""),
                doi=best.get("doi", ""),
                title=best.get("title", ""),
                year=best.get("year", ""),
                venue=best.get("venue", ""),
                source="semantic_scholar",
            )
        if best.get("doi"):
            # 没直接 PDF 时，把最像的候选 DOI 交回 DOI 链继续追正文。
            return self.resolve_from_doi(
                doi=best["doi"],
                fallback_title=best.get("title", "") or title_query,
                fallback_year=best.get("year", ""),
                fallback_venue=best.get("venue", ""),
            )
        return None

    def resolve_title_via_crossref(
        self,
        *,
        title_query: str,
        fallback_year: str = "",
        fallback_venue: str = "",
    ) -> Resolution | None:
        response = self.request(
            "GET",
            "https://api.crossref.org/works",
            params={
                "query.bibliographic": title_query,
                "rows": 5,
                "select": "DOI,title,container-title,published-print,published-online,link",
            },
        )
        items = (response.json().get("message") or {}).get("items") or []
        candidates: list[dict[str, str]] = []
        for item in items:
            pdf_url = ""
            # Crossref 的 PDF 链接通常放在 link 列表里，需要手动挑 content-type。
            for link in item.get("link") or []:
                if (link.get("content-type") or "").lower() == "application/pdf":
                    pdf_url = link.get("URL") or ""
                    break
            candidates.append(
                {
                    "title": first_or_empty(item.get("title")),
                    "year": extract_crossref_year(item),
                    "venue": first_or_empty(item.get("container-title")),
                    "doi": item.get("DOI", ""),
                    "pdf_url": pdf_url,
                    "landing_url": "",
                    "source": "crossref",
                }
            )
        best = pick_best_title_candidate(
            title_query,
            candidates,
            fallback_year=fallback_year,
            fallback_venue=fallback_venue,
        )
        if not best:
            return None
        if best.get("pdf_url"):
            return Resolution(
                status="resolved",
                method="title_crossref_link",
                pdf_url=best["pdf_url"],
                doi=best.get("doi", ""),
                title=best.get("title", ""),
                year=best.get("year", ""),
                venue=best.get("venue", ""),
                source="crossref",
            )
        if best.get("doi"):
            # Crossref 更常给 DOI 而不是 PDF，因此这里经常会回退到 DOI 解析链。
            return self.resolve_from_doi(
                doi=best["doi"],
                fallback_title=best.get("title", "") or title_query,
                fallback_year=best.get("year", ""),
                fallback_venue=best.get("venue", ""),
            )
        return None

    def resolve_title_via_openalex(
        self,
        *,
        title_query: str,
        fallback_year: str = "",
        fallback_venue: str = "",
    ) -> Resolution | None:
        # OpenAlex 的标题搜索返回更偏“作品目录”，需要自己挑最像的候选。
        params = {
            "search": title_query,
            "per_page": 5,
            "select": (
                "title,display_name,doi,publication_year,primary_location,"
                "best_oa_location,open_access,content_url"
            ),
        }
        if self.args.openalex_api_key:
            params["api_key"] = self.args.openalex_api_key
        try:
            response = self.request(
                "GET",
                "https://api.openalex.org/works",
                params=params,
            )
        except Exception:
            return None

        candidates: list[dict[str, str]] = []
        for item in response.json().get("results") or []:
            # 这里优先挑单篇作品最像“正文 PDF”的地址，而不是随便返回任意开放链接。
            pdf_url = first_non_empty(
                ((item.get("best_oa_location") or {}).get("pdf_url")) or "",
                ((item.get("primary_location") or {}).get("pdf_url")) or "",
                item.get("content_url") or "",
                ((item.get("open_access") or {}).get("oa_url")) or "",
            )
            candidates.append(
                {
                    "title": item.get("title") or item.get("display_name") or "",
                    "year": str(item.get("publication_year") or ""),
                    "venue": "",
                    "doi": normalize_doi_url(item.get("doi") or ""),
                    "pdf_url": pdf_url,
                    "landing_url": "",
                    "source": "openalex",
                }
            )
        best = pick_best_title_candidate(
            title_query,
            candidates,
            fallback_year=fallback_year,
            fallback_venue=fallback_venue,
        )
        if not best:
            return None
        # 和其他标题来源一样：有 PDF 直接返回，只有 DOI 时交给 DOI 链继续深挖。
        if best.get("pdf_url"):
            return Resolution(
                status="resolved",
                method="title_openalex",
                pdf_url=best["pdf_url"],
                doi=best.get("doi", ""),
                title=best.get("title", ""),
                year=best.get("year", ""),
                venue=best.get("venue", ""),
                source="openalex",
            )
        if best.get("doi"):
            return self.resolve_from_doi(
                doi=best["doi"],
                fallback_title=best.get("title", "") or title_query,
                fallback_year=best.get("year", ""),
                fallback_venue=best.get("venue", ""),
            )
        return None

    def lookup_published_title_candidate(
        self,
        title_query: str,
        *,
        fallback_year: str = "",
    ) -> dict[str, str] | None:
        candidate = self._lookup_crossref_title_candidate(title_query)
        if not candidate:
            return None
        if fallback_year and candidate.get("year") and candidate.get("year") != fallback_year:
            score = difflib.SequenceMatcher(
                None,
                normalize_title(title_query),
                normalize_title(candidate.get("title", "")),
            ).ratio()
            if score < 0.9:
                return None
        return candidate

    def _lookup_crossref_title_candidate(
        self,
        title_query: str,
    ) -> dict[str, str] | None:
        try:
            response = self.request(
                "GET",
                "https://api.crossref.org/works",
                params={
                    "query.bibliographic": title_query,
                    "rows": 5,
                    "select": "DOI,title,container-title,published-print,published-online,URL",
                },
            )
        except Exception:
            return None

        items = (response.json().get("message") or {}).get("items") or []
        candidates: list[dict[str, str]] = []
        for item in items:
            doi = item.get("DOI", "")
            if not doi or is_low_confidence_doi(doi):
                continue
            venue = first_or_empty(item.get("container-title"))
            if not venue:
                continue
            candidates.append(
                {
                    "title": first_or_empty(item.get("title")),
                    "year": extract_crossref_year(item),
                    "venue": venue,
                    "doi": doi,
                    "landing_url": item.get("URL", ""),
                    "pdf_url": "",
                    "source": "crossref_lookup",
                }
            )
        return pick_best_title_candidate(title_query, candidates)


__all__ = ["DoiResolutionMixin", "TitleResolutionMixin"]
