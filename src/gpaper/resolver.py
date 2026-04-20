"""Primary resolve orchestration for a single paper record."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from .common import (
    ERROR_ALL_FALLBACKS_EXHAUSTED,
    ERROR_NONE,
    USER_AGENT,
    Record,
    Resolution,
    build_output_filename,
    extract_arxiv_id,
    extract_doi,
    is_arxiv_url,
    normalize_doi_url,
    sleep_for_rate_limit,
    sleep_with_backoff,
)
from .downloader import Downloader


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


class ResolverSupportMixin:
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
        # 只有输入或补充元数据明确指向 arXiv 时，才允许退回 arXiv 版本。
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
                error_code=error_code,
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
            error_code=error_code,
            metadata_source=metadata_source,
            metadata_confidence=metadata_confidence,
            suggested_filename=filename,
            target_path=str((output_dir / filename).resolve()),
        )


class ResolverProbeMixin:
    def query_s2_by_doi(
        self,
        doi: str,
        max_attempts: int | None = None,
    ) -> dict[str, str]:
        total_attempts = max_attempts if max_attempts is not None else (
            self.args.retries + 1
        )
        headers = {
            "User-Agent": self.session.headers.get("User-Agent", USER_AGENT),
            "Accept-Language": "en-US,en;q=0.9",
        }
        if self.args.s2_api_key:
            headers["x-api-key"] = self.args.s2_api_key

        url = (
            "https://api.semanticscholar.org/graph/v1/paper/DOI:"
            f"{normalize_doi_url(doi)}"
        )
        params = {
            "fields": "title,year,venue,openAccessPdf,externalIds,isOpenAccess"
        }
        for attempt in range(1, total_attempts + 1):
            try:
                response = self.session.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=self.args.timeout,
                )
            except requests.RequestException:
                if attempt < total_attempts:
                    self.sleep_with_backoff(attempt)
                    continue
                return {}

            if response.status_code == 429:
                if attempt < total_attempts:
                    self.sleep_for_rate_limit(
                        f"Semantic Scholar DOI lookup hit 429 for {doi}",
                        attempt,
                    )
                    continue
                return {}
            if response.status_code != 200:
                return {}

            try:
                data = response.json()
            except ValueError:
                return {}

            return {
                "title": data.get("title") or "",
                "year": str(data.get("year") or ""),
                "venue": data.get("venue") or "",
                "open_access_pdf_url": ((data.get("openAccessPdf") or {}).get("url"))
                or "",
                "open_access_status": "OPEN" if data.get("isOpenAccess") else "CLOSED",
                "doi": ((data.get("externalIds") or {}).get("DOI")) or "",
                "arxiv_id": ((data.get("externalIds") or {}).get("ArXiv")) or "",
            }

        return {}

    def probe_pdf_url(self, url: str) -> dict[str, Any]:
        """
        【探测与合法性校验】：对疑似的 PDF 链接进行安全探测。
        核心目的：
        1. 防止由于目标网站的反爬风控（403/Blocked）或付费墙，导致将需要登录的 HTML 页面误保存为 PDF。
        2. 采用 stream=True 模式仅加载前 4KB 数据，提取并验证 b'%PDF-' 文件头签名。
        """
        last_error = ""
        total_attempts = self.args.retries + 1

        # 这里只做轻量探测，不完整下载，目的是区分真 PDF、权限页和反爬页。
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

            # 429 代表限流，可重试；401/402/403/418 更像权限或反爬，直接向上报告。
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

            # 核心校验：优先看 PDF 魔数签名，避免仅凭 URL 或后缀误判。
            # 【核心校验】：强制校验 PDF 魔数 (Magic Number) 签名
            pdf_signature = (
                b"%PDF-" in first_bytes[:4096]
                or b"%PDF-" in first_bytes.lstrip()[:4096]
            )
            # 只要文件头或 Content-Type 任一可信，就允许进入真正下载阶段。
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


class Resolver(ResolverSupportMixin, ResolverProbeMixin):
    def __init__(
        self,
        args: argparse.Namespace,
        downloader: Downloader | None = None,
    ) -> None:
        self.args = args
        self.downloader = downloader or Downloader(args)
        self.session = self.downloader.session

    def sleep_with_backoff(self, attempt: int) -> None:
        sleep_with_backoff(self.args.retry_wait, attempt)

    def sleep_for_rate_limit(self, reason: str, attempt: int) -> None:
        sleep_for_rate_limit(self.args.rate_limit_wait, reason, attempt)

    def resolve(self, record: Record, output_dir: Path) -> ResolveRow:
        # 先用 Downloader 拿到“候选解析结果”，这里再负责验证、补元数据、定最终状态。
        resolved = self.downloader.resolve_record(record)
        title = resolved.title or record.title or record.raw_input
        year = resolved.year or record.year
        venue = resolved.venue or record.venue
        doi = resolved.doi or extract_doi(record.raw_input)
        metadata_source = "resolver"
        metadata_confidence = "medium"

        if doi:
            # DOI 已知时，再用 Semantic Scholar 补 title/year/venue 和 arXiv 线索。
            s2 = self.query_s2_by_doi(doi)
            title = title or s2.get("title", "")
            year = year or s2.get("year", "")
            venue = venue or s2.get("venue", "")
            if s2:
                metadata_source = "semantic_scholar_doi"
                metadata_confidence = "high"
            if not resolved.pdf_url and s2.get("open_access_pdf_url"):
                # 解析链没拿到 PDF，但 S2 给了开放地址时，可以直接补到 resolved 上。
                resolved.pdf_url = s2["open_access_pdf_url"]
                resolved.source = resolved.source or "semantic_scholar"
                resolved.method = resolved.method or "s2_open_access_pdf"
            s2_arxiv_id = s2.get("arxiv_id", "")
        else:
            s2_arxiv_id = ""

        if resolved.status != "resolved" or not resolved.pdf_url:
            detail = resolved.detail or "no downloadable PDF found"
            status = STATUS_NOT_FOUND
            error_code = resolved.error_code or ERROR_ALL_FALLBACKS_EXHAUSTED

            if self.is_rate_limited_detail(detail):
                # 解析阶段遇到限流时只额外重试一次，避免无限放大请求量。
                status = STATUS_RATE_LIMITED
                error_code = ERROR_RESOLVE_RATE_LIMITED
                self.sleep_for_rate_limit(
                    "resolution stage hit a rate limit, retrying once",
                    1,
                )
                retried = self.downloader.resolve_record(record)
                if retried.status == "resolved" and retried.pdf_url:
                    # 重试成功时，用新的解析结果覆盖原来的失败结果。
                    resolved = retried
                    doi = doi or resolved.doi
                    title = title or resolved.title
                    year = year or resolved.year
                    venue = venue or resolved.venue
                    error_code = ERROR_NONE
                else:
                    retry_detail = retried.detail or detail
                    return self.make_row(
                        record=record,
                        title=title,
                        year=year,
                        venue=venue,
                        doi=doi,
                        resolved=resolved,
                        output_dir=output_dir,
                        status=STATUS_RATE_LIMITED,
                        detail=f"{detail}; retry_failed={retry_detail}",
                        error_code=ERROR_RESOLVE_RATE_LIMITED_RETRY_FAILED,
                        http_status="429",
                        content_type="",
                        final_url="",
                        pdf_url=resolved.pdf_url,
                        metadata_source=metadata_source,
                        metadata_confidence=metadata_confidence,
                    )

            if resolved.status != "resolved" or not resolved.pdf_url:
                # 已识别到受限 publisher 时，不再误报为普通找不到，而是标记为 manual。
                if doi and self.looks_like_restricted_publisher(record, resolved, doi):
                    status = STATUS_MANUAL
                    detail = (
                        "published source detected, but no open PDF is available"
                    )
                    error_code = ERROR_RESTRICTED_PUBLISHER_NO_OPEN_PDF

                # 如果原输入其实带 arXiv 线索，这里再给 arXiv 版本一次兜底机会。
                arxiv_row = self.try_arxiv_fallback(
                    record=record,
                    resolved=resolved,
                    title=title,
                    year=year,
                    venue=venue,
                    doi=doi,
                    output_dir=output_dir,
                    metadata_source=metadata_source,
                    metadata_confidence=metadata_confidence,
                    reason=detail,
                    arxiv_id=s2_arxiv_id,
                )
                if arxiv_row:
                    return arxiv_row

                return self.make_row(
                    record=record,
                    title=title,
                    year=year,
                    venue=venue,
                    doi=doi,
                    resolved=resolved,
                    output_dir=output_dir,
                    status=status,
                    detail=detail,
                    error_code=error_code,
                    http_status="",
                    content_type="",
                    final_url="",
                    pdf_url=resolved.pdf_url,
                    metadata_source=metadata_source,
                        metadata_confidence=metadata_confidence,
                    )

        # 真正返回前必须再探测一次 PDF 链接，确认它不是登录页或 HTML 错页。
        probe = self.probe_pdf_url(resolved.pdf_url)
        if probe["status"] == "downloadable":
            return self.make_row(
                record=record,
                title=title,
                year=year,
                venue=venue,
                doi=doi,
                resolved=resolved,
                output_dir=output_dir,
                status=STATUS_READY,
                detail=resolved.detail,
                error_code=ERROR_NONE,
                http_status=str(probe["http_status"] or ""),
                content_type=probe["content_type"],
                final_url=probe["final_url"],
                pdf_url=resolved.pdf_url,
                metadata_source=metadata_source,
                metadata_confidence=metadata_confidence,
            )

        if probe["status"] == "rate_limited":
            # PDF 探测阶段被限流时，不做额外复杂回退，直接把状态暴露给上层。
            return self.make_row(
                record=record,
                title=title,
                year=year,
                venue=venue,
                doi=doi,
                resolved=resolved,
                output_dir=output_dir,
                status=STATUS_RATE_LIMITED,
                detail=f"PDF probe rate limited; HTTP {probe['http_status']}",
                error_code=probe.get("error_code")
                or self.probe_status_to_error_code(probe["status"]),
                http_status=str(probe["http_status"] or ""),
                content_type=probe["content_type"],
                final_url=probe["final_url"],
                pdf_url=resolved.pdf_url,
                metadata_source=metadata_source,
                metadata_confidence=metadata_confidence,
            )

        fallback_reason = probe.get("detail") or (
            f"PDF probe failed; HTTP {probe.get('http_status')}"
        )
        # `not_pdf` 代表当前链接像是跳到了 HTML 页面，此时还有机会从最终页重新抽取 PDF。
        if probe["status"] == "not_pdf" and probe.get("final_url"):
            # 某些“PDF 链接”会跳回落地页，这里允许再从最终页恢复一次真实 PDF。
            landing_retry = self.downloader.resolve_from_landing_page(
                url=probe["final_url"],
                fallback_title=title,
                fallback_year=year,
                fallback_venue=venue,
            )
            if (
                landing_retry.status == "resolved"
                and landing_retry.pdf_url
                and landing_retry.pdf_url != resolved.pdf_url
            ):
                retry_probe = self.probe_pdf_url(landing_retry.pdf_url)
                if retry_probe["status"] == "downloadable":
                    return self.make_row(
                        record=record,
                        title=landing_retry.title or title,
                        year=landing_retry.year or year,
                        venue=landing_retry.venue or venue,
                        doi=landing_retry.doi or doi,
                        resolved=landing_retry,
                        output_dir=output_dir,
                        status=STATUS_READY,
                        detail=f"{fallback_reason}; recovered PDF from landing page",
                        error_code=ERROR_NONE,
                        http_status=str(retry_probe["http_status"] or ""),
                        content_type=retry_probe["content_type"],
                        final_url=retry_probe["final_url"],
                        pdf_url=landing_retry.pdf_url,
                        metadata_source=metadata_source,
                        metadata_confidence=metadata_confidence,
                    )

        # 最后一层回退：如果 DOI/官网版本都不通，但能确认有 arXiv，就退回 arXiv。
        arxiv_row = self.try_arxiv_fallback(
            record=record,
            resolved=resolved,
            title=title,
            year=year,
            venue=venue,
            doi=doi,
            output_dir=output_dir,
            metadata_source=metadata_source,
            metadata_confidence=metadata_confidence,
            reason=fallback_reason,
            arxiv_id=s2_arxiv_id,
        )
        if arxiv_row:
            return arxiv_row

        # 403/401/418 更接近“需要人工访问”，不应与普通 not_found 混为一类。
        status = (
            STATUS_MANUAL
            if probe["status"] in {"forbidden", "blocked", "auth_required"}
            else STATUS_NOT_FOUND
        )
        detail = (
            "source requires manual access or is blocked"
            if status == STATUS_MANUAL
            else fallback_reason
        )
        # 到这里说明所有自动链路都跑完了，返回最终人工/失败状态给 CLI。
        return self.make_row(
            record=record,
            title=title,
            year=year,
            venue=venue,
            doi=doi,
            resolved=resolved,
            output_dir=output_dir,
            status=status,
            detail=detail,
            error_code=probe.get("error_code")
            or self.probe_status_to_error_code(probe["status"])
            or resolved.error_code
            or ERROR_ALL_FALLBACKS_EXHAUSTED,
            http_status=str(probe["http_status"] or ""),
            content_type=probe["content_type"],
            final_url=probe["final_url"],
            pdf_url=resolved.pdf_url,
            metadata_source=metadata_source,
            metadata_confidence=metadata_confidence,
        )


__all__ = [
    "ResolveRow",
    "Resolver",
    "STATUS_MANUAL",
    "STATUS_NOT_FOUND",
    "STATUS_RATE_LIMITED",
    "STATUS_READY",
]
