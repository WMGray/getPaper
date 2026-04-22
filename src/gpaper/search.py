"""DOI and title-based search strategies."""

from __future__ import annotations

import difflib
import re
from typing import Any
from urllib.parse import urlparse

from .common import (
    ERROR_DOI_CYCLE_GUARD,
    ERROR_DOI_FALLBACK_FAILED,
    ERROR_TITLE_QUERY_EMPTY,
    ERROR_TITLE_SEARCH_FAILED,
    Resolution,
    extract_crossref_year,
    first_non_empty,
    first_or_empty,
    infer_venue_hint_from_doi,
    is_http_url,
    is_low_confidence_doi,
    normalize_doi_url,
    normalize_title,
    pick_best_title_candidate,
    unique_keep_order,
)
from .semantic_scholar import SEMANTIC_SCHOLAR_FIELDS, SemanticScholarResolutionMixin

AAAI_DOI_ARTICLE_ID_RE = re.compile(r"^10\.1609/aaai\.v\d+i\d+\.(\d+)$", re.I)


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
        """DOI 主链：S2 detail -> 官方渠道 -> S2 开放 PDF -> arXiv 兜底。"""
        normalized_doi = normalize_doi_url(doi).lower()
        visited_dois = set(visited_dois or set())
        visited_urls = set(visited_urls or set())
        if normalized_doi in visited_dois:
            return Resolution(
                status="not_found",
                method="doi_cycle_guard",
                doi=doi,
                title=fallback_title,
                year=fallback_year,
                venue=fallback_venue,
                detail="detected DOI resolution cycle",
                error_code=ERROR_DOI_CYCLE_GUARD,
                probe_trace=[f"doi_detail: {doi}", "doi_step: cycle_guard -> hit"],
            )
        visited_dois.add(normalized_doi)

        trace = [f"doi_detail: {doi}"]

        # 1) 先用 DOI 直查 Semantic Scholar 详情接口。
        s2_data = self.query_semantic_scholar_paper_by_id(f"DOI:{normalize_doi_url(doi)}")
        if not s2_data:
            fallback_resolution = self.resolve_doi_without_s2(
                doi=doi,
                fallback_title=fallback_title,
                fallback_year=fallback_year,
                fallback_venue=fallback_venue,
                visited_dois=visited_dois,
                visited_urls=visited_urls,
            )
            if fallback_resolution and fallback_resolution.status == "resolved":
                fallback_resolution.method = (
                    f"doi_no_s2->{fallback_resolution.method}"
                )
                fallback_resolution.probe_trace = [
                    *trace,
                    "doi_step: s2_detail -> miss",
                    *fallback_resolution.probe_trace,
                ]
                return fallback_resolution
            return Resolution(
                status="not_found",
                method="doi_fallback",
                doi=doi,
                title=fallback_title,
                year=fallback_year,
                venue=fallback_venue,
                detail="semantic scholar detail lookup returned no record",
                error_code=ERROR_DOI_FALLBACK_FAILED,
                probe_trace=[*trace, "doi_step: s2_detail -> miss"],
            )

        external_ids = s2_data.get("externalIds") or {}
        title = s2_data.get("title") or fallback_title
        year = str(s2_data.get("year") or fallback_year or "")
        venue = s2_data.get("venue") or fallback_venue or infer_venue_hint_from_doi(doi)
        resolved_doi = external_ids.get("DOI") or doi
        open_pdf = ((s2_data.get("openAccessPdf") or {}).get("url")) or ""
        arxiv_id = external_ids.get("ArXiv") or ""
        trace.append(
            (
                "doi_step: s2_detail -> hit "
                f"(year={year or '-'}, venue={venue or '-'}, open_pdf={bool(open_pdf)}, arxiv={arxiv_id or '-'})"
            )
        )

        # 2) 若存在官方开放会议渠道，优先走官方渠道下载。
        official = self.resolve_official_venue_pdf(
            title=title,
            year=year,
            venue=venue,
        )
        if official:
            official.method = f"doi_s2_official->{official.method}"
            official.doi = official.doi or resolved_doi
            official.probe_trace = [
                *trace,
                "doi_step: official_channel -> hit",
                *official.probe_trace,
            ]
            return official

        # 3) 官方渠道不可用，再尝试 S2 返回的 openAccessPdf / reader 候选。
        s2_resolution = self.resolve_semantic_scholar_data(
            data=s2_data,
            method="doi_semantic_scholar",
            input_url=s2_data.get("url") or "",
            fallback_title=title,
            fallback_year=year,
            fallback_venue=venue,
            visited_dois=visited_dois | {normalized_doi},
            visited_urls=visited_urls,
        )
        if s2_resolution and s2_resolution.pdf_url:
            s2_resolution.probe_trace = [
                *trace,
                "doi_step: s2_open_access -> hit",
                *s2_resolution.probe_trace,
            ]
            return s2_resolution

        # 4) 若仍失败，再检查 arXiv 版本兜底。
        if arxiv_id:
            return Resolution(
                status="resolved",
                method="doi_s2_arxiv_fallback",
                pdf_url=f"https://arxiv.org/pdf/{arxiv_id}.pdf",
                landing_url=f"https://arxiv.org/abs/{arxiv_id}",
                doi=resolved_doi,
                title=title,
                year=year,
                venue=venue,
                source="arxiv",
                detail="published version is not openly downloadable; fallback to arXiv",
                probe_trace=[
                    *trace,
                    f"doi_step: arxiv_fallback -> {arxiv_id}",
                ],
            )

        # 5) ??????????????????? PDF?
        return Resolution(
            status="not_found",
            method="doi_recognized_no_open_pdf",
            doi=resolved_doi,
            title=title,
            year=year,
            venue=venue,
            source="semantic_scholar",
            detail="identified paper, but no publicly downloadable PDF was found",
            error_code=ERROR_DOI_FALLBACK_FAILED,
            probe_trace=[
                *trace,
                "doi_step: no_open_pdf -> recognized metadata only",
            ],
        )

    def resolve_doi_without_s2(
        self,
        *,
        doi: str,
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
        visited_dois: set[str] | None = None,
        visited_urls: set[str] | None = None,
    ) -> Resolution | None:
        normalized_doi = normalize_doi_url(doi)
        venue = fallback_venue or infer_venue_hint_from_doi(doi)

        aaai_resolution = self.resolve_aaai_doi_fallback(
            doi=normalized_doi,
            fallback_title=fallback_title,
            fallback_year=fallback_year,
            fallback_venue=venue,
            visited_dois=visited_dois,
            visited_urls=visited_urls,
        )
        if aaai_resolution:
            return aaai_resolution

        doi_landing_url = f"https://doi.org/{normalized_doi}"
        landing_resolution = self.resolve_from_landing_page(
            url=doi_landing_url,
            fallback_title=fallback_title,
            fallback_year=fallback_year,
            fallback_venue=venue,
            visited_dois=visited_dois,
            visited_urls=visited_urls,
        )
        if landing_resolution.status == "resolved" and landing_resolution.pdf_url:
            landing_resolution.method = (
                f"doi_landing->{landing_resolution.method}"
            )
            landing_resolution.doi = landing_resolution.doi or normalized_doi
            landing_resolution.probe_trace = [
                f"doi_step: doi_landing_fallback -> {doi_landing_url}",
                *landing_resolution.probe_trace,
            ]
            return landing_resolution
        return None

    def resolve_aaai_doi_fallback(
        self,
        *,
        doi: str,
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
        visited_dois: set[str] | None = None,
        visited_urls: set[str] | None = None,
    ) -> Resolution | None:
        if (fallback_venue or infer_venue_hint_from_doi(doi)) != "AAAI":
            return None

        article_id_match = AAAI_DOI_ARTICLE_ID_RE.fullmatch(doi)
        if not article_id_match:
            return None

        article_id = article_id_match.group(1)
        landing_url = f"https://ojs.aaai.org/index.php/AAAI/article/view/{article_id}"
        landing_resolution = self.resolve_from_landing_page(
            url=landing_url,
            fallback_title=fallback_title,
            fallback_year=fallback_year,
            fallback_venue=fallback_venue or "AAAI",
            visited_dois=visited_dois,
            visited_urls=visited_urls,
        )
        if landing_resolution.status != "resolved" or not landing_resolution.pdf_url:
            return None

        landing_resolution.method = f"aaai_article_id->{landing_resolution.method}"
        landing_resolution.doi = landing_resolution.doi or doi
        landing_resolution.probe_trace = [
            f"doi_step: aaai_article_id_fallback -> article_id={article_id}",
            *landing_resolution.probe_trace,
        ]
        return landing_resolution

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
        trace = [f"title_query: {title_query}"]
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
                    resolved.probe_trace = [
                        *trace,
                        f"title_step: {step.__name__} -> hit",
                        *resolved.probe_trace,
                    ]
                    return resolved
                if resolved and partial_resolution is None:
                    partial_resolution = resolved
                trace.append(f"title_step: {step.__name__} -> miss")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{step.__name__}: {exc}")
                trace.append(f"title_step: {step.__name__} -> error={exc}")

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
            probe_trace=[
                *trace,
                *(partial_resolution.probe_trace if partial_resolution else []),
            ],
        )

    def build_s2_bulk_search_queries(
        self,
        *,
        title_query: str,
        fallback_year: str = "",
        fallback_venue: str = "",
    ) -> list[tuple[str, dict[str, Any]]]:
        # 按“标题 / 标题+年份 / 标题+venue / 仅开放 PDF”构造 bulk search 查询。
        queries: list[tuple[str, dict[str, Any]]] = [
            (
                "title_exact",
                {
                    "query": title_query,
                    "fields": SEMANTIC_SCHOLAR_FIELDS,
                    "limit": 10,
                },
            ),
        ]
        if fallback_year:
            queries.append(
                (
                    "title_year",
                    {
                        "query": title_query,
                        "year": fallback_year,
                        "fields": SEMANTIC_SCHOLAR_FIELDS,
                        "limit": 10,
                    },
                )
            )
        if fallback_venue:
            queries.append(
                (
                    "title_venue",
                    {
                        "query": title_query,
                        "venue": fallback_venue,
                        "fields": SEMANTIC_SCHOLAR_FIELDS,
                        "limit": 10,
                    },
                )
            )
        queries.append(
            (
                "title_open_pdf",
                {
                    "query": title_query,
                    "openAccessPdf": "true",
                    "fields": SEMANTIC_SCHOLAR_FIELDS,
                    "limit": 10,
                },
            )
        )
        return queries

    def query_s2_title_candidates_bulk(
        self,
        *,
        title_query: str,
        fallback_year: str = "",
        fallback_venue: str = "",
    ) -> tuple[list[dict[str, str]], list[str]]:
        # 统一调用 S2 bulk search，并把每轮查询结果写入 trace。
        headers_backup = dict(self.session.headers)
        if self.args.s2_api_key:
            self.session.headers["x-api-key"] = self.args.s2_api_key
        try:
            candidates: list[dict[str, str]] = []
            trace: list[str] = []
            for label, params in self.build_s2_bulk_search_queries(
                title_query=title_query,
                fallback_year=fallback_year,
                fallback_venue=fallback_venue,
            ):
                try:
                    response = self.request(
                        "GET",
                        "https://api.semanticscholar.org/graph/v1/paper/search/bulk",
                        params=params,
                    )
                    items = response.json().get("data") or []
                except Exception as exc:  # noqa: BLE001
                    trace.append(f"s2_bulk:{label} -> error={exc}")
                    continue

                trace.append(f"s2_bulk:{label} -> {len(items)} candidate(s)")
                for item in items:
                    candidates.append(self.build_s2_candidate(item, query_label=label))
            return candidates, trace
        finally:
            self.session.headers.clear()
            self.session.headers.update(headers_backup)

    def resolve_title_via_semantic_scholar(
        self,
        *,
        title_query: str,
        fallback_year: str = "",
        fallback_venue: str = "",
    ) -> Resolution | None:
        candidates, bulk_trace = self.query_s2_title_candidates_bulk(
            title_query=title_query,
            fallback_year=fallback_year,
            fallback_venue=fallback_venue,
        )

        best = pick_best_title_candidate(
            title_query,
            candidates,
            fallback_year=fallback_year,
            fallback_venue=fallback_venue,
        )
        if not best:
            return None
        # S2 如果已经直接给出开放 PDF，就不用再绕回 DOI 链。
        if best.get("pdf_url") or best.get("landing_url") or best.get("arxiv_id"):
            s2_resolution = self.resolve_semantic_scholar_data(
                data={
                    "title": best.get("title", ""),
                    "year": best.get("year", ""),
                    "venue": best.get("venue", ""),
                    "url": best.get("landing_url", ""),
                    "externalIds": {
                        "DOI": best.get("doi", ""),
                        "ArXiv": best.get("arxiv_id", ""),
                    },
                    "openAccessPdf": {"url": best.get("pdf_url", "")},
                },
                method="title_semantic_scholar",
                input_url=best.get("landing_url", ""),
                fallback_title=best.get("title", "") or title_query,
                fallback_year=best.get("year", "") or fallback_year,
                fallback_venue=best.get("venue", "") or fallback_venue,
            )
            if s2_resolution:
                s2_resolution.probe_trace = [
                    *bulk_trace,
                    (
                        "s2_bulk: best="
                        f"{best.get('query_label', '-')}, year={best.get('year', '-')}, "
                        f"venue={best.get('venue', '-')}, doi={best.get('doi', '-')}"
                    ),
                    *s2_resolution.probe_trace,
                ]
                return s2_resolution
        if best.get("doi"):
            resolved = self.resolve_from_doi(
                doi=best["doi"],
                fallback_title=best.get("title", "") or title_query,
                fallback_year=best.get("year", ""),
                fallback_venue=best.get("venue", ""),
            )
            resolved.probe_trace = [
                *bulk_trace,
                (
                    "s2_bulk: best="
                    f"{best.get('query_label', '-')}, year={best.get('year', '-')}, "
                    f"venue={best.get('venue', '-')}, doi={best.get('doi', '-')}"
                ),
                *resolved.probe_trace,
            ]
            return resolved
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


__all__ = [
    "DoiResolutionMixin",
    "SemanticScholarResolutionMixin",
    "TitleResolutionMixin",
]
