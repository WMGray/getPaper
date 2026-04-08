#!/usr/bin/env python
"""解析单条论文输入并输出 manifest。"""

from __future__ import annotations

import argparse
import csv
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import requests

import paper_core as core


STATUS_READY = "ready_download"
STATUS_MANUAL = "manual_required"
STATUS_NOT_FOUND = "not_found"
STATUS_RATE_LIMITED = "rate_limited"

ERROR_NONE = ""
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


class Resolver:
    def __init__(self, args: argparse.Namespace, downloader: core.Downloader | None = None) -> None:
        self.args = args
        self.core = downloader or core.Downloader(args)
        self.session = self.core.session

    def sleep_with_backoff(self, attempt: int) -> None:
        time.sleep(max(1, self.args.retry_wait) * attempt)

    def sleep_for_rate_limit(self, reason: str, attempt: int) -> None:
        wait_seconds = max(1, self.args.rate_limit_wait) * attempt
        print(f"[rate_limited] {reason}，{wait_seconds}s 后重试")
        time.sleep(wait_seconds)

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
        }.get(status, core.ERROR_NONE)

    @staticmethod
    def looks_like_restricted_publisher(record: core.Record, resolved: core.Resolution, doi: str) -> bool:
        text = " ".join([record.raw_input, resolved.landing_url, resolved.pdf_url, doi, resolved.venue]).lower()
        return any(p in text for p in RESTRICTED_HOST_PATTERNS) or any(doi.lower().startswith(p) for p in RESTRICTED_DOI_PREFIXES)

    @staticmethod
    def should_fallback_to_arxiv(record: core.Record, resolved: core.Resolution, arxiv_id: str = "") -> bool:
        raw = record.raw_input.strip()
        candidate_arxiv_id = core.extract_arxiv_id(raw) or arxiv_id
        if not candidate_arxiv_id:
            return False
        if not (core.is_arxiv_url(raw) or "arxiv.org/pdf/" in raw.lower() or arxiv_id):
            return False
        return resolved.source != "arxiv"

    @staticmethod
    def build_arxiv_fallback_resolution(
        record: core.Record,
        resolved: core.Resolution,
        title: str,
        year: str,
        venue: str,
        arxiv_id: str = "",
    ) -> core.Resolution:
        arxiv_id = arxiv_id or core.extract_arxiv_id(record.raw_input.strip())
        return core.Resolution(
            status="resolved",
            method=f"{resolved.method}->arxiv_fallback",
            pdf_url=f"https://arxiv.org/pdf/{arxiv_id}.pdf",
            landing_url=f"https://arxiv.org/abs/{arxiv_id}",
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
        record: core.Record,
        resolved: core.Resolution,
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
        arxiv_resolution = self.build_arxiv_fallback_resolution(record, resolved, title, year, venue, arxiv_id)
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
            detail=f"{reason}，已回退到 arXiv 版本",
            error_code=ERROR_NONE,
            http_status=str(arxiv_probe["http_status"] or ""),
            content_type=arxiv_probe["content_type"],
            final_url=arxiv_probe["final_url"],
            pdf_url=arxiv_resolution.pdf_url,
            metadata_source=metadata_source,
            metadata_confidence=metadata_confidence,
        )

    def query_s2_by_doi(self, doi: str, max_attempts: int | None = None) -> dict[str, str]:
        total_attempts = max_attempts if max_attempts is not None else (self.args.retries + 1)
        headers = {
            "User-Agent": self.session.headers.get("User-Agent", core.USER_AGENT),
            "Accept-Language": "en-US,en;q=0.9",
        }
        if self.args.s2_api_key:
            headers["x-api-key"] = self.args.s2_api_key
        params = {"fields": "title,year,venue,openAccessPdf,externalIds,isOpenAccess"}
        url = f"https://api.semanticscholar.org/graph/v1/paper/DOI:{core.normalize_doi_url(doi)}"
        for attempt in range(1, total_attempts + 1):
            try:
                resp = self.session.get(url, params=params, headers=headers, timeout=self.args.timeout)
            except requests.RequestException:
                if attempt < total_attempts:
                    self.sleep_with_backoff(attempt)
                    continue
                return {}
            if resp.status_code == 429:
                if attempt < total_attempts:
                    self.sleep_for_rate_limit(f"Semantic Scholar DOI 查询触发 429: {doi}", attempt)
                    continue
                return {}
            if resp.status_code != 200:
                return {}
            try:
                data = resp.json()
            except ValueError:
                return {}
            return {
                "title": data.get("title") or "",
                "year": str(data.get("year") or ""),
                "venue": data.get("venue") or "",
                "open_access_pdf_url": ((data.get("openAccessPdf") or {}).get("url")) or "",
                "open_access_status": "OPEN" if data.get("isOpenAccess") else "CLOSED",
                "doi": ((data.get("externalIds") or {}).get("DOI")) or "",
                "arxiv_id": ((data.get("externalIds") or {}).get("ArXiv")) or "",
            }
        return {}

    def probe_pdf_url(self, url: str) -> dict[str, Any]:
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
                    self.sleep_for_rate_limit("PDF 探测触发 429 限流", attempt)
                    continue
                return {
                    "status": "rate_limited",
                    "http_status": http_status,
                    "content_type": content_type,
                    "final_url": final_url,
                    "detail": "限流",
                    "error_code": ERROR_PDF_PROBE_RATE_LIMITED,
                }
            if http_status in {401, 402}:
                response.close()
                return {
                    "status": "auth_required",
                    "http_status": http_status,
                    "content_type": content_type,
                    "final_url": final_url,
                    "detail": "需要授权",
                    "error_code": ERROR_PDF_PROBE_AUTH_REQUIRED,
                }
            if http_status == 403:
                response.close()
                return {
                    "status": "forbidden",
                    "http_status": http_status,
                    "content_type": content_type,
                    "final_url": final_url,
                    "detail": "访问被拒绝",
                    "error_code": ERROR_PDF_PROBE_FORBIDDEN,
                }
            if http_status == 418:
                response.close()
                return {
                    "status": "blocked",
                    "http_status": http_status,
                    "content_type": content_type,
                    "final_url": final_url,
                    "detail": "站点风控拦截",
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
                for chunk in response.iter_content(chunk_size=2048):
                    if not chunk:
                        continue
                    first_bytes += chunk
                    if len(first_bytes) >= 4096:
                        break
            finally:
                response.close()

            # octet-stream 不单独作为有效判定，必须同时存在 %PDF- 文件头
            pdf_signature = b"%PDF-" in first_bytes[:4096] or b"%PDF-" in first_bytes.lstrip()[:4096]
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
                "detail": "返回内容不是 PDF",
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

    def make_row(
        self,
        *,
        record: core.Record,
        title: str,
        year: str,
        venue: str,
        doi: str,
        resolved: core.Resolution,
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
        file_name = core.build_output_filename(
            record,
            core.Resolution(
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
            suggested_filename=file_name,
            target_path=str((output_dir / file_name).resolve()),
        )

    def resolve(self, record: core.Record, output_dir: Path) -> ResolveRow:
        resolved = self.core.resolve_record(record)
        title = resolved.title or record.title or record.raw_input
        year = resolved.year or record.year
        venue = resolved.venue or record.venue
        doi = resolved.doi or core.extract_doi(record.raw_input)
        metadata_source = "resolver"
        metadata_confidence = "medium"

        if doi:
            s2 = self.query_s2_by_doi(doi)
            # 只在当前值为空时才用 S2 补充，避免覆盖更高质量来源的元数据
            title = title or s2.get("title", "")
            year = year or s2.get("year", "")
            venue = venue or s2.get("venue", "")
            if s2:
                metadata_source = "semantic_scholar_doi"
                metadata_confidence = "high"
            if not resolved.pdf_url and s2.get("open_access_pdf_url"):
                resolved.pdf_url = s2["open_access_pdf_url"]
                resolved.source = resolved.source or "semantic_scholar"
                resolved.method = resolved.method or "s2_open_access_pdf"
            s2_arxiv_id = s2.get("arxiv_id", "")
        else:
            s2 = {}
            s2_arxiv_id = ""

        if resolved.status != "resolved" or not resolved.pdf_url:
            detail = resolved.detail or "未找到可用 PDF"
            status = STATUS_NOT_FOUND
            error_code = resolved.error_code or core.ERROR_ALL_FALLBACKS_EXHAUSTED
            if self.is_rate_limited_detail(detail):
                status = STATUS_RATE_LIMITED
                error_code = ERROR_RESOLVE_RATE_LIMITED
                self.sleep_for_rate_limit("解析阶段触发限流，准备二次重试", 1)
                retried = self.core.resolve_record(record)
                if retried.status == "resolved" and retried.pdf_url:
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
                if doi and self.looks_like_restricted_publisher(record, resolved, doi):
                    status = STATUS_MANUAL
                    detail = "已识别到正式版本，但公开来源未提供可下载 PDF"
                    error_code = ERROR_RESTRICTED_PUBLISHER_NO_OPEN_PDF
                # 真正进入人工处理前，最后补一次 arXiv 兜底。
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
            return self.make_row(
                record=record,
                title=title,
                year=year,
                venue=venue,
                doi=doi,
                resolved=resolved,
                output_dir=output_dir,
                status=STATUS_RATE_LIMITED,
                detail=f"PDF 链接被限流，HTTP {probe['http_status']}",
                error_code=probe.get("error_code") or self.probe_status_to_error_code(probe["status"]),
                http_status=str(probe["http_status"] or ""),
                content_type=probe["content_type"],
                final_url=probe["final_url"],
                pdf_url=resolved.pdf_url,
                metadata_source=metadata_source,
                metadata_confidence=metadata_confidence,
            )

        fallback_reason = probe.get("detail") or f"PDF 探测失败，HTTP {probe.get('http_status')}"
        if probe["status"] == "not_pdf" and probe.get("final_url"):
            # 某些出版商会先返回 HTML 落地页，再从落地页给出真实 PDF。
            landing_retry = self.core.resolve_from_landing_page(
                url=probe["final_url"],
                fallback_title=title,
                fallback_year=year,
                fallback_venue=venue,
            )
            if landing_retry.status == "resolved" and landing_retry.pdf_url and landing_retry.pdf_url != resolved.pdf_url:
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
                        detail=f"{fallback_reason}，已从落地页解析到可下载 PDF",
                        error_code=ERROR_NONE,
                        http_status=str(retry_probe["http_status"] or ""),
                        content_type=retry_probe["content_type"],
                        final_url=retry_probe["final_url"],
                        pdf_url=landing_retry.pdf_url,
                        metadata_source=metadata_source,
                        metadata_confidence=metadata_confidence,
                    )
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

        status = STATUS_MANUAL if probe["status"] in {"forbidden", "blocked", "auth_required"} else STATUS_NOT_FOUND
        detail = "当前文献需要授权访问或被风控拦截，请人工获取" if status == STATUS_MANUAL else fallback_reason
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
            error_code=probe.get("error_code") or self.probe_status_to_error_code(probe["status"]) or resolved.error_code or core.ERROR_ALL_FALLBACKS_EXHAUSTED,
            http_status=str(probe["http_status"] or ""),
            content_type=probe["content_type"],
            final_url=probe["final_url"],
            pdf_url=resolved.pdf_url,
            metadata_source=metadata_source,
            metadata_confidence=metadata_confidence,
        )


def write_manifest(path: Path, rows: list[ResolveRow]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(asdict(rows[0]).keys()))
        writer.writeheader()
        for row in rows:
            writer.writerow(asdict(row))


