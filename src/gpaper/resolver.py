"""Primary resolve orchestration for a single paper record."""

from __future__ import annotations

import argparse
from pathlib import Path

from .common import (
    ERROR_ALL_FALLBACKS_EXHAUSTED,
    ERROR_NONE,
    Record,
    extract_doi,
    sleep_for_rate_limit,
    sleep_with_backoff,
)
from .downloader import Downloader
from .resolver_support import (
    ERROR_RESOLVE_RATE_LIMITED,
    ERROR_RESOLVE_RATE_LIMITED_RETRY_FAILED,
    ERROR_RESTRICTED_PUBLISHER_NO_OPEN_PDF,
    ResolveRow,
    ResolverProbeMixin,
    ResolverSupportMixin,
    STATUS_MANUAL,
    STATUS_NOT_FOUND,
    STATUS_RATE_LIMITED,
    STATUS_READY,
)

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
        """
        【主流程流转】：核心的解析调度器。
        1. 调用底层 Downloader 执行多源解析与回退策略。
        2. 若失败且原因是限流 (429)，触发退避并自动重试一次完整解析。
        3. 对最终确定的链接执行探测 (Probe) 与 PDF 文件头合法性校验。
        4. 生成结构化的 ResolveRow 返回结果（包含成功、限流、需人工等明确状态）。
        """
        # 先用 Downloader 拿到“候选解析结果”，这里再负责验证、补元数据、定最终状态。
        resolved = self.downloader.resolve_record(record)

        # 初始元数据从解析结果或原始输入中提取
        title = resolved.title or record.title
        year = resolved.year or record.year
        venue = resolved.venue or record.venue
        doi = resolved.doi or extract_doi(record.raw_input)
        s2_doi: dict[str, str] = {}
        s2_title: dict[str, str] = {}

        if doi:
            # DOI 已知时，再用 Semantic Scholar 补 title/year/venue 和 arXiv 线索。
            s2_doi = self.query_s2_by_doi(doi)
            if s2_doi:
                # 只有当 S2 拿到信息且当前标题还是空时才覆盖；
                # 特别地，如果之前的标题是解析到的 URL，这里会被规范的标题替换。
                title = s2_doi.get("title", "") or title
                year = s2_doi.get("year", "") or year
                venue = s2_doi.get("venue", "") or venue
                doi = s2_doi.get("doi", "") or doi
                self.append_probe_trace(
                    resolved,
                    (
                        "s2_detail: "
                        f"year={s2_doi.get('year') or '-'}, "
                        f"venue={s2_doi.get('venue') or '-'}, "
                        f"doi={s2_doi.get('doi') or '-'}, "
                        f"open_pdf={bool(s2_doi.get('open_access_pdf_url'))}, "
                        f"pub_date={s2_doi.get('publication_date') or '-'}, "
                        f"pub_types={s2_doi.get('publication_types') or '-'}"
                    ),
                )

        should_query_s2_by_title = bool(title) and (
            resolved.source == "arxiv"
            or not venue
            or not year
            or not doi
            or resolved.status != "resolved"
            or not resolved.pdf_url
        )
        if should_query_s2_by_title:
            s2_title = self.query_s2_by_title(
                title,
                fallback_year=year,
                fallback_venue=venue,
            )
            if s2_title:
                if not title or title == record.raw_input:
                    title = s2_title.get("title", "") or title
                year = year or s2_title.get("year", "")
                venue = venue or s2_title.get("venue", "")
                doi = doi or s2_title.get("doi", "")
                self.append_probe_trace(
                    resolved,
                    (
                        "s2_bulk_title: "
                        f"year={s2_title.get('year') or '-'}, "
                        f"venue={s2_title.get('venue') or '-'}, "
                        f"doi={s2_title.get('doi') or '-'}, "
                        f"open_pdf={bool(s2_title.get('open_access_pdf_url'))}"
                    ),
                )

        metadata_source, metadata_confidence = self.summarize_metadata_source(
            s2_doi,
            s2_title,
        )
        if metadata_source == "resolver":
            if any("arxiv_step: s2_detail -> hit" in step for step in resolved.probe_trace):
                metadata_source = "semantic_scholar_arxiv"
                metadata_confidence = "high"
            elif any("s2_bulk:" in step for step in resolved.probe_trace):
                metadata_source = "semantic_scholar_title"
                metadata_confidence = "medium"
        self.append_probe_trace(
            resolved,
            (
                "metadata_resolved: "
                f"source={metadata_source}, confidence={metadata_confidence}, "
                f"year={year or '-'}, venue={venue or '-'}, doi={doi or '-'}"
            ),
        )

        s2_open_access_pdf_url = (
            s2_doi.get("open_access_pdf_url")
            or s2_title.get("open_access_pdf_url")
            or ""
        )
        if not resolved.pdf_url and s2_open_access_pdf_url:
            resolved.status = "resolved"
            resolved.pdf_url = s2_open_access_pdf_url
            resolved.landing_url = (
                resolved.landing_url
                or s2_doi.get("landing_url", "")
                or s2_title.get("landing_url", "")
            )
            resolved.source = resolved.source or "semantic_scholar"
            s2_method = (
                "s2_doi_open_access_pdf"
                if s2_doi.get("open_access_pdf_url")
                else "s2_title_open_access_pdf"
            )
            resolved.method = (
                f"{resolved.method}->{s2_method}" if resolved.method else s2_method
            )
            self.append_probe_trace(
                resolved,
                f"s2_open_pdf_adopted: method={s2_method}, url={s2_open_access_pdf_url}",
            )

        s2_arxiv_id = s2_doi.get("arxiv_id", "") or s2_title.get("arxiv_id", "")

        # 如果到最后还是没拿到标题，才万不得已用原始输入
        title = title or record.raw_input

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
        self.append_probe_trace(
            resolved,
            (
                "final_probe: "
                f"status={probe['status']}, "
                f"http={probe.get('http_status') or '-'}, "
                f"content_type={probe.get('content_type') or '-'}, "
                f"url={probe.get('final_url') or resolved.pdf_url}"
            ),
        )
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

        if probe["status"] == "network_error" and resolved.pdf_url:
            retry_candidate = self.downloader.pick_first_downloadable_pdf_candidate(
                [resolved.pdf_url]
            )
            if retry_candidate:
                self.append_probe_trace(
                    resolved,
                    f"final_probe_network_retry: hit -> {retry_candidate[1]}",
                )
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
                    http_status="200",
                    content_type="application/pdf",
                    final_url=retry_candidate[1],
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
                self.append_probe_trace(
                    landing_retry,
                    (
                        "landing_retry_probe: "
                        f"status={retry_probe['status']}, "
                        f"http={retry_probe.get('http_status') or '-'}, "
                        f"url={retry_probe.get('final_url') or landing_retry.pdf_url}"
                    ),
                )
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
