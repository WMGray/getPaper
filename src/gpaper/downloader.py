"""Primary downloader facade and shared request helpers."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import requests

from .common import (
    BLOCKED_DOMAINS,
    ERROR_ALL_FALLBACKS_EXHAUSTED,
    ERROR_DOWNLOAD_BLOCKED_DOMAIN,
    ERROR_DOWNLOAD_CONTENT_NOT_PDF,
    ERROR_DOWNLOAD_FILE_TOO_SMALL,
    ERROR_DOWNLOAD_REQUEST_FAILED,
    ERROR_LANDING_PAGE_CYCLE_GUARD,
    ERROR_LANDING_PAGE_FETCH_FAILED,
    ERROR_LANDING_PAGE_NO_PDF_OR_DOI,
    ERROR_NONE,
    Record,
    Resolution,
    build_semanticscholar_reader_url,
    build_output_filename,
    extract_arxiv_id,
    extract_doi,
    extract_html_metadata,
    extract_semanticscholar_paper_id,
    is_arxiv_doi,
    is_arxiv_url,
    is_probable_pdf_url,
    is_semanticscholar_url,
    is_url,
    normalize_venue_hint,
    pick_best_title_candidate,
    pick_user_agent,
    sleep_for_rate_limit as pause_for_rate_limit,
    sleep_with_backoff,
)
from .search import (
    DoiResolutionMixin,
    SemanticScholarResolutionMixin,
    TitleResolutionMixin,
)
from .sources import ArxivResolutionMixin, VenueResolutionMixin


def classify_download_error(exc: Exception) -> str:
    lowered = str(exc).lower()
    if "blocked domain" in lowered:
        return ERROR_DOWNLOAD_BLOCKED_DOMAIN
    if "not a pdf" in lowered:
        return ERROR_DOWNLOAD_CONTENT_NOT_PDF
    if "too small" in lowered:
        return ERROR_DOWNLOAD_FILE_TOO_SMALL
    return ERROR_DOWNLOAD_REQUEST_FAILED


def detect_input_kind(raw: str, doi: str, arxiv_id: str) -> str:
    if doi:
        return "doi"
    if arxiv_id and (is_arxiv_url(raw) or is_arxiv_doi(doi)):
        return "arxiv"
    if is_url(raw):
        return "url"
    return "title"


DIRECT_PDF_VENUE_TOKEN_RE = re.compile(
    r"\b(CVPR|ICCV|ECCV|WACV|AAAI|IJCAI|ICLR|ICML|EMNLP|ACL|NAACL|EACL|COLING|TMLR|AISTATS|UAI|COLT|CORL|NEURIPS|NIPS)\b",
    re.I,
)


class Downloader(
    ArxivResolutionMixin,
    VenueResolutionMixin,
    SemanticScholarResolutionMixin,
    DoiResolutionMixin,
    TitleResolutionMixin,
):
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": pick_user_agent(),
                "Accept-Language": "en-US,en;q=0.9",
            }
        )

    def sleep_for_rate_limit(self, reason: str, attempt: int) -> None:
        pause_for_rate_limit(getattr(self.args, "rate_limit_wait", 20), reason, attempt)

    def request(
        self,
        method: str,
        url: str,
        *,
        accept: str | None = None,
        params: dict[str, Any] | None = None,
        timeout: int | None = None,
        stream: bool = False,
        allow_redirects: bool = True,
    ) -> requests.Response:
        if self.is_blocked_domain(url):
            raise RuntimeError(f"blocked domain: {urlparse(url).netloc}")

        headers: dict[str, str] = {}
        if accept:
            headers["Accept"] = accept

        # 所有外部请求统一走这里，集中处理重试、限流和屏蔽域名判断。
        resolved_timeout = timeout or self.args.timeout
        total_attempts = self.args.retries + 1
        last_error: Exception | None = None
        for attempt in range(1, total_attempts + 1):
            try:
                response = self.session.request(
                    method=method,
                    url=url,
                    headers=headers,
                    params=params,
                    timeout=resolved_timeout,
                    stream=stream,
                    allow_redirects=allow_redirects,
                )
                if response.status_code == 429:
                    response.close()
                    if attempt < total_attempts:
                        self.sleep_for_rate_limit(
                            f"HTTP 429 while requesting {url}",
                            attempt,
                        )
                        continue
                response.raise_for_status()
                return response
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt < total_attempts:
                    sleep_with_backoff(self.args.retry_wait, attempt)
                    continue

        raise RuntimeError(str(last_error) if last_error else f"request failed: {url}")

    @staticmethod
    def is_blocked_domain(url: str) -> bool:
        host = urlparse(url).netloc.lower()
        return any(blocked in host for blocked in BLOCKED_DOMAINS)

    def infer_direct_pdf_url_clues(
        self,
        url: str,
        record: Record,
    ) -> tuple[str, str, str]:
        """从 PDF URL 中尽量提取 title/year/venue 线索，供后续 S2 补元数据。"""
        parsed = urlparse(url)
        decoded_path = unquote(parsed.path)

        venue_guess = record.venue
        year_guess = record.year
        title_guess = record.title

        # CVF/OpenAccess 这类链接通常会把 venue/year 放在目录层级中。
        path_match = re.search(
            r"/content(?:_[^/]+)?/(?P<venue>[A-Za-z]+)(?P<year>20\d{2})/",
            decoded_path,
            re.I,
        )
        if path_match:
            venue_guess = venue_guess or normalize_venue_hint(path_match.group("venue"))
            year_guess = year_guess or path_match.group("year")

        filename = Path(decoded_path).name
        stem = re.sub(r"\.pdf$", "", filename, flags=re.I)
        stem_parts = [part for part in stem.split("_") if part]
        if not stem_parts:
            return title_guess, year_guess, venue_guess

        if not venue_guess:
            for part in reversed(stem_parts):
                venue_code = normalize_venue_hint(part)
                if venue_code:
                    venue_guess = venue_code
                    break

        if not year_guess:
            for part in reversed(stem_parts):
                if re.fullmatch(r"(19|20)\d{2}", part):
                    year_guess = part
                    break

        if title_guess:
            return title_guess, year_guess, venue_guess

        title_end = len(stem_parts)
        if venue_guess:
            for index, part in enumerate(stem_parts):
                if normalize_venue_hint(part) == venue_guess:
                    title_end = index
                    break
        elif year_guess:
            for index, part in enumerate(stem_parts):
                if part == year_guess:
                    title_end = index
                    break

        title_start = 0
        # CVF/AAAI 论文 PDF 文件名常见前缀是作者姓，尽量去掉第一段作者前缀。
        if title_end - title_start >= 3:
            title_start = 1

        title_tokens = stem_parts[title_start:title_end]
        if not title_tokens:
            title_tokens = stem_parts[:title_end]

        title_guess = re.sub(
            r"\s+",
            " ",
            " ".join(token.replace("-", " ") for token in title_tokens),
        ).strip()
        return title_guess, year_guess, venue_guess

    def enrich_direct_pdf_resolution(
        self,
        *,
        url: str,
        record: Record,
    ) -> Resolution:
        """PDF 直链先走 S2 补元数据，再交给下载阶段落盘。"""
        resolution = Resolution(
            status="resolved",
            method="direct_pdf_url",
            pdf_url=url,
            title=record.title,
            year=record.year,
            venue=record.venue,
            source="input",
            probe_trace=["input_direct_pdf: accepted probable PDF URL"],
        )

        doi = extract_doi(url)
        if doi:
            s2_data = self.query_semantic_scholar_paper_by_id(
                f"DOI:{normalize_doi_url(doi)}"
            )
            if s2_data:
                candidate = self.build_s2_candidate(s2_data)
                resolution.title = candidate.get("title", "") or resolution.title
                resolution.year = candidate.get("year", "") or resolution.year
                resolution.venue = candidate.get("venue", "") or resolution.venue
                resolution.doi = candidate.get("doi", "") or doi
                resolution.landing_url = (
                    candidate.get("landing_url", "") or resolution.landing_url
                )
                resolution.probe_trace.extend(
                    [
                        "direct_pdf_s2_doi: hit",
                        (
                            "direct_pdf_metadata: "
                            f"title={resolution.title or '-'}, "
                            f"year={resolution.year or '-'}, "
                            f"venue={resolution.venue or '-'}, "
                            f"doi={resolution.doi or '-'}"
                        ),
                    ]
                )
                return resolution
            resolution.probe_trace.append("direct_pdf_s2_doi: miss")

        title_guess, year_guess, venue_guess = self.infer_direct_pdf_url_clues(url, record)
        resolution.title = resolution.title or title_guess
        resolution.year = resolution.year or year_guess
        resolution.venue = resolution.venue or venue_guess
        resolution.probe_trace.append(
            (
                "direct_pdf_clues: "
                f"title={resolution.title or '-'}, "
                f"year={resolution.year or '-'}, "
                f"venue={resolution.venue or '-'}"
            )
        )

        if not resolution.title:
            return resolution

        candidates, bulk_trace = self.query_s2_title_candidates_bulk(
            title_query=resolution.title,
            fallback_year=resolution.year,
            fallback_venue=resolution.venue,
        )
        best = pick_best_title_candidate(
            resolution.title,
            candidates,
            fallback_year=resolution.year,
            fallback_venue=resolution.venue,
        )
        resolution.probe_trace.extend(bulk_trace)
        if not best:
            resolution.probe_trace.append("direct_pdf_s2_title: miss")
            return resolution

        resolution.title = best.get("title", "") or resolution.title
        resolution.year = best.get("year", "") or resolution.year
        resolution.venue = best.get("venue", "") or resolution.venue
        resolution.doi = best.get("doi", "") or resolution.doi
        resolution.landing_url = best.get("landing_url", "") or resolution.landing_url
        resolution.probe_trace.extend(
            [
                (
                    "direct_pdf_s2_title: best="
                    f"{best.get('query_label', '-')}, "
                    f"year={best.get('year', '-')}, "
                    f"venue={best.get('venue', '-')}, "
                    f"doi={best.get('doi', '-')}"
                ),
                (
                    "direct_pdf_metadata: "
                    f"title={resolution.title or '-'}, "
                    f"year={resolution.year or '-'}, "
                    f"venue={resolution.venue or '-'}, "
                    f"doi={resolution.doi or '-'}"
                ),
            ]
        )
        return resolution

    def resolve_record(self, record: Record) -> Resolution:
        """
        【多级回退策略核心】：负责分发单条输入记录，返回最可能的 PDF 候选。
        按优先级穿越以下层级：
        1. 预印本通道：如果是 arXiv 相关的 URL 或 DOI，优先走 arXiv 专用链路（含转正式版逻辑）。
        2. 直连通道：如果明确是 PDF URL，直接返回。
        3. DOI 权威解析：如果包含 DOI，进入多源 DOI 回退链。
        4. 落地页解析：如果是普通网页，请求后提取元数据或最终 PDF 链接。
        5. 纯文本兜底：尝试顶会直连，如果失败则利用 S2/Crossref 进行标题模糊搜索。
        """
        raw = record.raw_input.strip()
        doi = extract_doi(raw)
        arxiv_id = extract_arxiv_id(raw)
        input_kind = detect_input_kind(raw, doi, arxiv_id)
        base_trace = [f"normalize_input: kind={input_kind}, value={raw}"]

        def with_base_trace(resolution: Resolution) -> Resolution:
            resolution.probe_trace = [*base_trace, *resolution.probe_trace]
            return resolution
        # 阶段 1：输入若明确来自 arXiv，先尝试追正式发表版，失败再退回 arXiv PDF。

        # 阶段1：如果是 arXiv 相关的 URL 或 DOI，优先走 arXiv 专用链路。
        # 内部逻辑会尝试寻找这篇预印本是否已经正式发表，若发表则尝试获取正式版；否则回退预印本。
        if arxiv_id and (is_arxiv_url(raw) or is_arxiv_doi(doi)):
            return with_base_trace(
                self.resolve_arxiv_record(
                arxiv_id=arxiv_id,
                fallback_title=record.title,
                fallback_year=record.year,
                fallback_venue=record.venue,
            )
            )

        # 阶段 2：已经是明确的 PDF 直链时，直接返回，避免额外解析。
        if is_probable_pdf_url(raw):
            return with_base_trace(
                self.enrich_direct_pdf_resolution(url=raw, record=record)
            )

        if doi:
            return with_base_trace(self.resolve_from_doi(
                doi=doi,
                fallback_title=record.title,
                fallback_year=record.year,
                fallback_venue=record.venue,
            ))

        # 走到这里通常说明输入不是 DOI，也不是直接 PDF，需要依赖 URL 或标题继续解析。
        # 阶段 3：普通 URL 先解析落地页；纯标题输入再走官方 venue 和学术检索回退链。
        if is_url(raw):
            if is_semanticscholar_url(raw):
                s2_resolution = self.resolve_semantic_scholar_url(
                    url=raw,
                    fallback_title=record.title,
                    fallback_year=record.year,
                    fallback_venue=record.venue,
                )
                if s2_resolution and s2_resolution.status == "resolved":
                    return with_base_trace(s2_resolution)

            landing_resolution = self.resolve_from_landing_page(
                url=raw,
                fallback_title=record.title,
                fallback_year=record.year,
                fallback_venue=record.venue,
            )
            if landing_resolution.status == "resolved":
                return with_base_trace(landing_resolution)

        title_query = record.title or raw
        official_resolution = self.resolve_official_venue_pdf(
            title=title_query,
            year=record.year,
            venue=record.venue,
        )
        if official_resolution:
            # 命中官网 proceedings 时，显式标注这条结果来自标题+官网链路。
            official_resolution.method = (
                f"title_official->{official_resolution.method}"
            )
            return with_base_trace(official_resolution)

        title_resolution = self.resolve_from_title(
            title_query=title_query,
            fallback_year=record.year,
            fallback_venue=record.venue,
        )
        if title_resolution.status == "resolved":
            return with_base_trace(title_resolution)

        # 所有回退链都失败后，仍尽量把已知 DOI / landing_url / source 带回去。
        return with_base_trace(Resolution(
            status="not_found",
            method="all_fallbacks_exhausted",
            doi=title_resolution.doi,
            landing_url=title_resolution.landing_url,
            source=title_resolution.source,
            title=record.title or raw,
            year=record.year,
            venue=record.venue,
            detail=title_resolution.detail or "no valid open PDF was found",
            error_code=title_resolution.error_code or ERROR_ALL_FALLBACKS_EXHAUSTED,
            probe_trace=list(title_resolution.probe_trace),
        ))

    def resolve_from_landing_page(
        self,
        *,
        url: str,
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
        visited_dois: set[str] | None = None,
        visited_urls: set[str] | None = None,
    ) -> Resolution:
        visited_dois = set(visited_dois or set())
        visited_urls = set(visited_urls or set())
        normalized_url = url.strip()
        # DOI 落地页和页面内跳转可能互相回环，这里用 visited_urls 做保护。
        if normalized_url in visited_urls:
            return Resolution(
                status="not_found",
                method="landing_page_cycle_guard",
                landing_url=url,
                title=fallback_title,
                year=fallback_year,
                venue=fallback_venue,
                detail="detected landing-page resolution cycle",
                error_code=ERROR_LANDING_PAGE_CYCLE_GUARD,
            )
        visited_urls.add(normalized_url)

        try:
            response = self.request(
                "GET",
                url,
                accept="text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8",
            )
        except Exception as exc:
            return Resolution(
                status="not_found",
                method="landing_page_fetch",
                landing_url=url,
                title=fallback_title,
                year=fallback_year,
                venue=fallback_venue,
                detail=str(exc),
                error_code=ERROR_LANDING_PAGE_FETCH_FAILED,
            )

        final_url = str(response.url)
        content_type = (response.headers.get("Content-Type") or "").lower()
        if "application/pdf" in content_type:
            # 某些 landing page 会直接 302/200 到 PDF，这时无需再解析 HTML。
            return Resolution(
                status="resolved",
                method="landing_direct_pdf",
                pdf_url=final_url,
                landing_url=url,
                title=fallback_title,
                year=fallback_year,
                venue=fallback_venue,
                source="landing_page",
            )

        parsed_final = urlparse(final_url)
        if (
            "openaccess.thecvf.com" in parsed_final.netloc.lower()
            and "/html/" in parsed_final.path
            and parsed_final.path.endswith("_paper.html")
        ):
            pdf_url = final_url.replace("/html/", "/papers/").replace(
                "_paper.html",
                "_paper.pdf",
            )
            if "/content_iccv_" in pdf_url:
                pdf_url = pdf_url.replace("/content_iccv_", "/content_ICCV_")
            return Resolution(
                status="resolved",
                method="landing_cvf_html_pdf",
                pdf_url=pdf_url,
                landing_url=final_url,
                title=fallback_title,
                year=fallback_year,
                venue=fallback_venue,
                source="cvf_openaccess",
            )

        # 先尝试站点特例，再统一解析 meta/link/a 标签里的 PDF 线索。
        metadata = extract_html_metadata(base_url=final_url, text=response.text)
        title = metadata.get("title") or fallback_title
        year = metadata.get("year") or fallback_year
        venue = metadata.get("venue") or fallback_venue

        publisher_candidates = self.build_publisher_pdf_candidates(
            final_url,
            metadata.get("doi") or extract_doi(final_url),
        )
        if is_semanticscholar_url(final_url):
            s2_reader_url = build_semanticscholar_reader_url(
                extract_semanticscholar_paper_id(final_url)
            )
            if s2_reader_url:
                publisher_candidates.append(s2_reader_url)
        # 先试 publisher 模板，再试 HTML 里提取到的候选链接。
        downloadable_candidate = self.pick_first_downloadable_pdf_candidate(
            publisher_candidates + metadata.get("pdf_candidates", []),
        )
        if downloadable_candidate:
            return Resolution(
                status="resolved",
                method="landing_meta_pdf",
                pdf_url=downloadable_candidate[0],
                landing_url=final_url or downloadable_candidate[1],
                doi=metadata.get("doi", ""),
                title=title,
                year=year,
                venue=venue,
                source="landing_page_meta",
            )

        official_resolution = self.resolve_official_venue_pdf(
            title=title,
            year=year,
            venue=venue,
        )
        if official_resolution:
            official_resolution.method = (
                f"landing_official->{official_resolution.method}"
            )
            official_resolution.doi = (
                official_resolution.doi or metadata.get("doi", "")
            )
            return official_resolution

        # 页面本身没有直接 PDF 时，再把提取到的 DOI 交给 DOI 解析链继续追。
        doi = metadata.get("doi") or extract_doi(final_url)
        if doi:
            return self.resolve_from_doi(
                doi=doi,
                fallback_title=title,
                fallback_year=year,
                fallback_venue=venue,
                visited_dois=visited_dois,
                visited_urls=visited_urls | {final_url},
            )

        return Resolution(
            status="not_found",
            method="landing_page_parse",
            landing_url=final_url,
            title=title,
            year=year,
            venue=venue,
            detail="landing page did not expose a usable PDF or DOI",
            error_code=ERROR_LANDING_PAGE_NO_PDF_OR_DOI,
        )

    def download_pdf(
        self,
        record: Record,
        resolved: Resolution,
        output_dir: Path,
    ) -> dict[str, Any]:
        output_dir.mkdir(parents=True, exist_ok=True)
        filename = build_output_filename(record, resolved)
        target = output_dir / filename
        if target.exists() and not self.args.overwrite:
            return {
                "status": "skipped_exists",
                "file_path": str(target),
                "detail": "target file already exists",
                "error_code": ERROR_NONE,
            }

        # 先写入 .part 临时文件，只有通过校验后才替换成正式 PDF。
        temp_path = target.with_suffix(".part")
        try:
            response = self.request(
                "GET",
                resolved.pdf_url,
                accept="application/pdf,*/*;q=0.8",
                stream=True,
            )
            final_url = str(response.url)
            content_type = (response.headers.get("Content-Type") or "").lower()
            if self.is_blocked_domain(final_url):
                raise RuntimeError(f"blocked domain: {urlparse(final_url).netloc}")

            first_bytes = b""
            with temp_path.open("wb") as file_obj:
                # 边下载边缓存前 4KB，后面用来做 PDF 头校验。
                for chunk in response.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    if len(first_bytes) < 4096:
                        first_bytes += chunk[: 4096 - len(first_bytes)]
                    file_obj.write(chunk)

            # 同时检查文件头和 Content-Type，避免把 HTML 错页保存成 PDF。
            pdf_signature = (
                b"%PDF-" in first_bytes[:4096]
                or b"%PDF-" in first_bytes.lstrip()[:4096]
            )
            if not pdf_signature and "application/pdf" not in content_type:
                raise RuntimeError("downloaded content is not a PDF")

            # 过小文件通常不是正文 PDF，而是登录页、错误页或限流占位响应。
            if temp_path.stat().st_size < self.args.min_pdf_size:
                raise RuntimeError("downloaded file is too small")

            # 只有所有校验都通过后，才把临时文件原子替换成目标文件。
            temp_path.replace(target)
            return {
                "status": "downloaded",
                "file_path": str(target),
                "final_url": final_url,
                "content_type": content_type,
                "error_code": ERROR_NONE,
            }
        except Exception as exc:  # noqa: BLE001
            if temp_path.exists():
                temp_path.unlink()
            return {
                "status": "bad_pdf",
                "detail": str(exc),
                "error_code": classify_download_error(exc),
            }


__all__ = ["Downloader"]
