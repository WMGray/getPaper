"""Semantic Scholar query and resolution helpers."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from .common import (
    Resolution,
    build_semanticscholar_reader_url,
    extract_semanticscholar_paper_id,
    normalize_doi_url,
    unique_keep_order,
)

SEMANTIC_SCHOLAR_FIELDS = (
    "paperId,title,year,venue,externalIds,isOpenAccess,openAccessPdf,url,"
    "publicationDate,publicationTypes"
)


class SemanticScholarResolutionMixin:
    def query_semantic_scholar_paper_by_id(self, paper_id: str) -> dict[str, Any]:
        normalized_id = paper_id.strip()
        if not normalized_id:
            return {}

        headers_backup = dict(self.session.headers)
        if self.args.s2_api_key:
            self.session.headers["x-api-key"] = self.args.s2_api_key
        try:
            response = self.request(
                "GET",
                "https://api.semanticscholar.org/graph/v1/paper/"
                f"{quote(normalized_id)}",
                params={"fields": SEMANTIC_SCHOLAR_FIELDS},
            )
            return response.json()
        except Exception:
            return {}
        finally:
            self.session.headers.clear()
            self.session.headers.update(headers_backup)

    def query_semantic_scholar_paper_by_arxiv_id(self, arxiv_id: str) -> dict[str, Any]:
        """通过 arXiv ID 直查 S2，兼容不同前缀大小写。"""
        for prefix in ("ARXIV:", "ArXiv:"):
            data = self.query_semantic_scholar_paper_by_id(f"{prefix}{arxiv_id}")
            if data:
                return data
        return {}

    @staticmethod
    def build_s2_candidate(
        item: dict[str, Any],
        *,
        query_label: str = "",
    ) -> dict[str, str]:
        """把 S2 原始返回统一整理成内部候选结构。"""
        external_ids = item.get("externalIds") or {}
        return {
            "title": item.get("title", ""),
            "year": str(item.get("year") or ""),
            "venue": item.get("venue", ""),
            "doi": external_ids.get("DOI") or "",
            "arxiv_id": external_ids.get("ArXiv") or "",
            "pdf_url": ((item.get("openAccessPdf") or {}).get("url")) or "",
            "landing_url": item.get("url") or "",
            "publication_date": str(item.get("publicationDate") or ""),
            "publication_types": ",".join(item.get("publicationTypes") or []),
            "query_label": query_label,
            "source": "semantic_scholar",
        }

    def resolve_semantic_scholar_url(
        self,
        *,
        url: str,
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
        visited_dois: set[str] | None = None,
        visited_urls: set[str] | None = None,
    ) -> Resolution | None:
        paper_id = extract_semanticscholar_paper_id(url)
        data = self.query_semantic_scholar_paper_by_id(paper_id) if paper_id else {}
        return self.resolve_semantic_scholar_data(
            data=data,
            method="s2_url",
            input_url=url,
            fallback_title=fallback_title,
            fallback_year=fallback_year,
            fallback_venue=fallback_venue,
            visited_dois=visited_dois,
            visited_urls=visited_urls,
        )

    def resolve_semantic_scholar_data(
        self,
        *,
        data: dict[str, Any],
        method: str,
        input_url: str = "",
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
        visited_dois: set[str] | None = None,
        visited_urls: set[str] | None = None,
    ) -> Resolution | None:
        """将 S2 detail 结果转成可下载/可回退的统一 Resolution。"""
        external_ids = data.get("externalIds") or {}
        paper_id = (
            str(data.get("paperId") or "")
            or extract_semanticscholar_paper_id(input_url)
        )
        title = data.get("title") or fallback_title
        year = str(data.get("year") or fallback_year or "")
        venue = data.get("venue") or fallback_venue
        doi = external_ids.get("DOI") or ""
        arxiv_id = external_ids.get("ArXiv") or ""
        landing_url = data.get("url") or input_url
        open_pdf_url = ((data.get("openAccessPdf") or {}).get("url")) or ""
        publication_date = str(data.get("publicationDate") or "")
        publication_types = ",".join(data.get("publicationTypes") or [])
        trace = [
            (
                f"{method}_detail: title={bool(title)}, year={year or '-'}, "
                f"venue={venue or '-'}, doi={doi or '-'}, arxiv={arxiv_id or '-'}, "
                f"open_pdf={bool(open_pdf_url)}, pub_date={publication_date or '-'}, "
                f"pub_types={publication_types or '-'}"
            )
        ]

        official = self.resolve_official_venue_pdf(
            title=title,
            year=year,
            venue=venue,
        )
        if official:
            official.method = f"{method}_official->{official.method}"
            official.doi = official.doi or doi
            official.probe_trace = [
                *trace,
                f"{method}_official_channel -> hit",
                *official.probe_trace,
            ]
            return official

        if title and venue:
            trace.append(f"{method}_official_channel -> miss")

        candidate_urls = unique_keep_order(
            [
                open_pdf_url,
                build_semanticscholar_reader_url(paper_id),
            ]
        )
        downloadable = self.pick_first_downloadable_pdf_candidate(candidate_urls)
        if downloadable:
            return Resolution(
                status="resolved",
                method=f"{method}_pdf_probe",
                pdf_url=downloadable[0],
                landing_url=landing_url or downloadable[1],
                doi=doi,
                title=title,
                year=year,
                venue=venue,
                source="semantic_scholar",
                probe_trace=[
                    *trace,
                    f"{method}_candidate_probe: {len(candidate_urls)} candidate(s)",
                    f"{method}_candidate_hit: {downloadable[0]}",
                ],
            )

        visited_dois_set = set(visited_dois or set())
        normalized_doi = normalize_doi_url(doi).lower()
        if doi and normalized_doi not in visited_dois_set:
            resolved = self.resolve_from_doi(
                doi=doi,
                fallback_title=title,
                fallback_year=year,
                fallback_venue=venue,
                visited_dois=visited_dois,
                visited_urls=visited_urls,
            )
            if resolved.status == "resolved" and resolved.pdf_url:
                resolved.method = f"{method}->{resolved.method}"
                resolved.probe_trace = [
                    *trace,
                    f"{method}_candidate_probe: {len(candidate_urls)} candidate(s), no direct PDF",
                    *resolved.probe_trace,
                ]
                return resolved

        if arxiv_id:
            return Resolution(
                status="resolved",
                method=f"{method}_arxiv",
                pdf_url=f"https://arxiv.org/pdf/{arxiv_id}.pdf",
                landing_url=f"https://arxiv.org/abs/{arxiv_id}",
                doi=doi,
                title=title,
                year=year,
                venue=venue,
                source="arxiv",
                probe_trace=[
                    *trace,
                    f"{method}_fallback: arxiv_id={arxiv_id}",
                ],
            )

        visited_urls_set = set(visited_urls or set())
        if landing_url and landing_url not in visited_urls_set:
            resolved = self.resolve_from_landing_page(
                url=landing_url,
                fallback_title=title,
                fallback_year=year,
                fallback_venue=venue,
                visited_dois=visited_dois,
                visited_urls=visited_urls,
            )
            if resolved.status == "resolved" and resolved.pdf_url:
                resolved.method = f"{method}->{resolved.method}"
                resolved.probe_trace = [
                    *trace,
                    f"{method}_candidate_probe: {len(candidate_urls)} candidate(s), landing fallback",
                    *resolved.probe_trace,
                ]
                return resolved

        return None
