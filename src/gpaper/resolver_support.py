"""Support models and probe helpers for resolver orchestration."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from .common import (
    ERROR_ALL_FALLBACKS_EXHAUSTED,
    ERROR_NONE,
    Record,
    Resolution,
    build_output_filename,
    extract_arxiv_id,
    extract_doi,
    is_arxiv_url,
    normalize_doi_url,
    pick_best_title_candidate,
)

STATUS_READY = "ready_download"
STATUS_MANUAL = "manual_required"
STATUS_NOT_FOUND = "not_found"
STATUS_RATE_LIMITED = "rate_limited"

ERROR_RESOLVE_RATE_LIMITED = "resolve_rate_limited"
ERROR_RESOLVE_RATE_LIMITED_RETRY_FAILED = "resolve_rate_limited_retry_failed"
ERROR_RESTRICTED_PUBLISHER_NO_OPEN_PDF = "restricted_publisher_no_open_pdf"
ERROR_PDF_PROBE_RATE_LIMITED = "pdf_probe_rate_limited"
ERROR_PDF_PROBE_AUTH_REQUIRED = "pdf_probe_auth_required"
ERROR_PDF_PROBE_FORBIDDEN = "pdf_probe_forbidden"
ERROR_PDF_PROBE_BLOCKED = "pdf_probe_blocked"
ERROR_PDF_PROBE_HTTP_ERROR = "pdf_probe_http_error"
ERROR_PDF_PROBE_NETWORK_ERROR = "pdf_probe_network_error"
ERROR_PDF_PROBE_NOT_PDF = "pdf_probe_not_pdf"

RESTRICTED_DOI_PREFIXES = (
    "10.1109/",
    "10.1093/",
    "10.1007/",
    "10.1016/",
    "10.1111/",
    "10.1002/",
)
RESTRICTED_HOST_PATTERNS = (
    "ieeexplore.ieee.org",
    "academic.oup.com",
    "link.springer.com",
    "sciencedirect.com",
    "onlinelibrary.wiley.com",
)


@dataclass
class ResolveRow:
    index: int
    raw_input: str
    title: str
    year: str
    venue: str
    doi: str
    resolve_method: str
    source: str
    status: str
    pdf_url: str
    landing_url: str
    final_url: str
    http_status: str
    content_type: str
    detail: str
    error_code: str
    metadata_source: str
    metadata_confidence: str
    suggested_filename: str
    target_path: str
    probe_trace: list[str]


class ResolverSupportMixin:
    @staticmethod
    def finalize_error_code(
        *,
        status: str,
        error_code: str,
        resolved: Resolution,
        detail: str,
    ) -> str:
        """统一兜底 error_code，避免个别分支漏传导致输出为空。"""
        if error_code:
            return error_code
        if status == STATUS_READY:
            return ERROR_NONE
        if resolved.error_code:
            return resolved.error_code

        detail_text = (detail or "").lower()
        if status == STATUS_RATE_LIMITED or "rate limit" in detail_text or "429" in detail_text:
            return ERROR_RESOLVE_RATE_LIMITED
        if "authentication required" in detail_text:
            return ERROR_PDF_PROBE_AUTH_REQUIRED
        if "forbidden" in detail_text:
            return ERROR_PDF_PROBE_FORBIDDEN
        if "blocked" in detail_text:
            return ERROR_PDF_PROBE_BLOCKED
        if "not a pdf" in detail_text:
            return ERROR_PDF_PROBE_NOT_PDF
        return ERROR_ALL_FALLBACKS_EXHAUSTED

    @staticmethod
    def append_probe_trace(
        resolved: Resolution,
        *steps: str,
    ) -> None:
        resolved.probe_trace = [
            *resolved.probe_trace,
            *[step for step in steps if step],
        ]

    @staticmethod
    def summarize_metadata_source(
        s2_doi: dict[str, str],
        s2_title: dict[str, str],
    ) -> tuple[str, str]:
        if s2_doi and s2_title:
            return "semantic_scholar_doi+title", "high"
        if s2_doi:
            return "semantic_scholar_doi", "high"
        if s2_title:
            return "semantic_scholar_title", "medium"
        return "resolver", "medium"

    @staticmethod
    def is_rate_limited_detail(detail: str) -> bool:
        text = (detail or "").lower()
        return "429" in text or "rate limit" in text or "rate_limited" in text

    @staticmethod
    def probe_status_to_error_code(status: str) -> str:
        return {
            "rate_limited": ERROR_PDF_PROBE_RATE_LIMITED,
            "auth_required": ERROR_PDF_PROBE_AUTH_REQUIRED,
            "forbidden": ERROR_PDF_PROBE_FORBIDDEN,
            "blocked": ERROR_PDF_PROBE_BLOCKED,
            "http_error": ERROR_PDF_PROBE_HTTP_ERROR,
            "network_error": ERROR_PDF_PROBE_NETWORK_ERROR,
            "not_pdf": ERROR_PDF_PROBE_NOT_PDF,
        }.get(status, ERROR_NONE)

    @staticmethod
    def looks_like_restricted_publisher(
        record: Record,
        resolved: Resolution,
        doi: str,
    ) -> bool:
        text = " ".join(
            [record.raw_input, resolved.landing_url, resolved.pdf_url, doi, resolved.venue]
        ).lower()
        return any(pattern in text for pattern in RESTRICTED_HOST_PATTERNS) or any(
            doi.lower().startswith(prefix) for prefix in RESTRICTED_DOI_PREFIXES
        )

    @staticmethod
    def should_fallback_to_arxiv(
        record: Record,
        resolved: Resolution,
        arxiv_id: str = "",
    ) -> bool:
        raw = record.raw_input.strip()
        candidate_arxiv_id = extract_arxiv_id(raw) or arxiv_id
        if not candidate_arxiv_id:
            return False
        if not (is_arxiv_url(raw) or "arxiv.org/pdf/" in raw.lower() or arxiv_id):
            return False
        return resolved.source != "arxiv"

    @staticmethod
    def build_arxiv_fallback_resolution(
        record: Record,
        resolved: Resolution,
        title: str,
        year: str,
        venue: str,
        arxiv_id: str = "",
    ) -> Resolution:
        candidate_arxiv_id = arxiv_id or extract_arxiv_id(record.raw_input.strip())
        return Resolution(
            status="resolved",
            method=f"{resolved.method}->arxiv_fallback",
            pdf_url=f"https://arxiv.org/pdf/{candidate_arxiv_id}.pdf",
            landing_url=f"https://arxiv.org/abs/{candidate_arxiv_id}",
            doi=resolved.doi,
            title=title,
            year=year,
            venue=venue,
            source="arxiv",
            detail=resolved.detail,
            probe_trace=[
                *resolved.probe_trace,
                f"arxiv_fallback: candidate={candidate_arxiv_id}",
            ],
        )

    def try_arxiv_fallback(
        self,
        *,
        record: Record,
        resolved: Resolution,
        title: str,
        year: str,
        venue: str,
        doi: str,
        output_dir: Path,
        metadata_source: str,
        metadata_confidence: str,
        reason: str,
        arxiv_id: str = "",
    ) -> ResolveRow | None:
        if not self.should_fallback_to_arxiv(record, resolved, arxiv_id):
            return None

        arxiv_resolution = self.build_arxiv_fallback_resolution(
            record,
            resolved,
            title,
            year,
            venue,
            arxiv_id,
        )
        arxiv_probe = self.probe_pdf_url(arxiv_resolution.pdf_url)
        if arxiv_probe["status"] != "downloadable":
            return None
        self.append_probe_trace(
            arxiv_resolution,
            f"arxiv_fallback_probe: status={arxiv_probe['status']}, http={arxiv_probe['http_status'] or '-'}",
        )

        return self.make_row(
            record=record,
            title=title,
            year=year,
            venue=venue,
            doi=doi,
            resolved=arxiv_resolution,
            output_dir=output_dir,
            status=STATUS_READY,
            detail=f"{reason}; fell back to arXiv version",
            error_code=ERROR_NONE,
            http_status=str(arxiv_probe["http_status"] or ""),
            content_type=arxiv_probe["content_type"],
            final_url=arxiv_probe["final_url"],
            pdf_url=arxiv_resolution.pdf_url,
            metadata_source=metadata_source,
            metadata_confidence=metadata_confidence,
        )

    def make_row(
        self,
        *,
        record: Record,
        title: str,
        year: str,
        venue: str,
        doi: str,
        resolved: Resolution,
        output_dir: Path,
        status: str,
        detail: str,
        error_code: str,
        http_status: str,
        content_type: str,
        final_url: str,
        pdf_url: str,
        metadata_source: str,
        metadata_confidence: str,
    ) -> ResolveRow:
        final_error_code = self.finalize_error_code(
            status=status,
            error_code=error_code,
            resolved=resolved,
            detail=detail,
        )
        filename = build_output_filename(
            record,
            Resolution(
                status=resolved.status,
                method=resolved.method,
                pdf_url=pdf_url,
                landing_url=resolved.landing_url,
                doi=doi,
                title=title,
                year=year,
                venue=venue,
                source=resolved.source,
                detail=detail,
                error_code=final_error_code,
            ),
        )
        return ResolveRow(
            index=record.index,
            raw_input=record.raw_input,
            title=title,
            year=year,
            venue=venue,
            doi=doi,
            resolve_method=resolved.method,
            source=resolved.source,
            status=status,
            pdf_url=pdf_url,
            landing_url=resolved.landing_url,
            final_url=final_url,
            http_status=http_status,
            content_type=content_type,
            detail=detail,
            error_code=final_error_code,
            metadata_source=metadata_source,
            metadata_confidence=metadata_confidence,
            suggested_filename=filename,
            target_path=str((output_dir / filename).resolve()),
            probe_trace=list(resolved.probe_trace),
        )


class ResolverProbeMixin:
    def query_s2_by_doi(
        self,
        doi: str,
        max_attempts: int | None = None,
    ) -> dict[str, str]:
        del max_attempts
        data = self.downloader.query_semantic_scholar_paper_by_id(
            f"DOI:{normalize_doi_url(doi)}"
        )
        if not data:
            return {}
        candidate = self.downloader.build_s2_candidate(data)
        return {
            "title": candidate.get("title", ""),
            "year": candidate.get("year", ""),
            "venue": candidate.get("venue", ""),
            "open_access_pdf_url": candidate.get("pdf_url", ""),
            "open_access_status": "OPEN" if data.get("isOpenAccess") else "CLOSED",
            "doi": candidate.get("doi", ""),
            "arxiv_id": candidate.get("arxiv_id", ""),
            "landing_url": candidate.get("landing_url", ""),
            "publication_date": candidate.get("publication_date", ""),
            "publication_types": candidate.get("publication_types", ""),
        }

    def query_s2_by_title(
        self,
        title: str,
        *,
        fallback_year: str = "",
        fallback_venue: str = "",
        max_attempts: int | None = None,
    ) -> dict[str, str]:
        title_query = title.strip()
        if not title_query:
            return {}
        del max_attempts
        candidates, _ = self.downloader.query_s2_title_candidates_bulk(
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
        return best or {}

    def probe_pdf_url(self, url: str) -> dict[str, Any]:
        """
        【探测与合法性校验】：对疑似的 PDF 链接进行安全探测。
        核心目的：
        1. 防止由于目标网站的反爬风控（403/Blocked）或付费墙，导致将需要登录的 HTML 页面误保存为 PDF。
        2. 采用 stream=True 模式仅加载前 4KB 数据，提取并验证 b'%PDF-' 文件头签名。
        """
        last_error = ""
        total_attempts = self.args.retries + 1

        for attempt in range(1, total_attempts + 1):
            try:
                response = self.session.get(
                    url,
                    headers={"Accept": "application/pdf,*/*;q=0.8"},
                    timeout=self.args.timeout,
                    stream=True,
                    allow_redirects=True,
                )
            except requests.RequestException as exc:
                last_error = str(exc)
                if attempt < total_attempts:
                    self.sleep_with_backoff(attempt)
                    continue
                return {
                    "status": "network_error",
                    "http_status": "",
                    "content_type": "",
                    "final_url": "",
                    "detail": last_error,
                    "error_code": ERROR_PDF_PROBE_NETWORK_ERROR,
                }

            final_url = str(response.url)
            content_type = (response.headers.get("Content-Type") or "").lower()
            http_status = response.status_code

            if http_status == 429:
                response.close()
                if attempt < total_attempts:
                    self.sleep_for_rate_limit("PDF probe hit HTTP 429", attempt)
                    continue
                return {
                    "status": "rate_limited",
                    "http_status": http_status,
                    "content_type": content_type,
                    "final_url": final_url,
                    "detail": "rate limited",
                    "error_code": ERROR_PDF_PROBE_RATE_LIMITED,
                }
            if http_status in {401, 402}:
                response.close()
                return {
                    "status": "auth_required",
                    "http_status": http_status,
                    "content_type": content_type,
                    "final_url": final_url,
                    "detail": "authentication required",
                    "error_code": ERROR_PDF_PROBE_AUTH_REQUIRED,
                }
            if http_status == 403:
                response.close()
                return {
                    "status": "forbidden",
                    "http_status": http_status,
                    "content_type": content_type,
                    "final_url": final_url,
                    "detail": "access forbidden",
                    "error_code": ERROR_PDF_PROBE_FORBIDDEN,
                }
            if http_status == 418:
                response.close()
                return {
                    "status": "blocked",
                    "http_status": http_status,
                    "content_type": content_type,
                    "final_url": final_url,
                    "detail": "site blocked the request",
                    "error_code": ERROR_PDF_PROBE_BLOCKED,
                }
            if http_status >= 500:
                response.close()
                if attempt < total_attempts:
                    self.sleep_with_backoff(attempt)
                    continue
                return {
                    "status": "http_error",
                    "http_status": http_status,
                    "content_type": content_type,
                    "final_url": final_url,
                    "detail": f"HTTP {http_status}",
                    "error_code": ERROR_PDF_PROBE_HTTP_ERROR,
                }
            if http_status >= 400:
                response.close()
                return {
                    "status": "http_error",
                    "http_status": http_status,
                    "content_type": content_type,
                    "final_url": final_url,
                    "detail": f"HTTP {http_status}",
                    "error_code": ERROR_PDF_PROBE_HTTP_ERROR,
                }

            first_bytes = b""
            try:
                # 只攒前 4KB，够看 PDF 头，不会造成大文件无意义传输。
                for chunk in response.iter_content(chunk_size=2048):
                    if not chunk:
                        continue
                    first_bytes += chunk
                    if len(first_bytes) >= 4096:
                        break
            finally:
                response.close()

            # 【核心校验】：强制校验 PDF 魔数 (Magic Number) 签名
            pdf_signature = (
                b"%PDF-" in first_bytes[:4096]
                or b"%PDF-" in first_bytes.lstrip()[:4096]
            )
            # 仅当响应头明确声明其为纯净的 'application/pdf' 或签名通过时，才判定合法
            if pdf_signature or "application/pdf" in content_type:
                return {
                    "status": "downloadable",
                    "http_status": http_status,
                    "content_type": content_type,
                    "final_url": final_url,
                    "detail": "",
                    "error_code": ERROR_NONE,
                }
            return {
                "status": "not_pdf",
                "http_status": http_status,
                "content_type": content_type,
                "final_url": final_url,
                "detail": "response content is not a PDF",
                "error_code": ERROR_PDF_PROBE_NOT_PDF,
            }

        return {
            "status": "network_error",
            "http_status": "",
            "content_type": "",
            "final_url": "",
            "detail": last_error,
            "error_code": ERROR_PDF_PROBE_NETWORK_ERROR,
        }
