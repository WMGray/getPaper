#!/usr/bin/env python
"""底层解析与下载工具。

核心能力：
1. 解析输入（URL / DOI / 标题）并识别论文来源
2. 按优先级依次尝试多个 PDF 来源，逐步回退
3. 下载 PDF 并进行合法性校验

解析优先级：
  官方正式版（CVF / NeurIPS / ACL / OpenReview / PMLR / AAAI / IJCAI）
  → 出版商规则推断（ACM / Springer / ScienceDirect）
  → Unpaywall → Semantic Scholar → OpenAlex
  → DOI 落地页解析 → arXiv 回退

CLI 入口由 `main.py`（单篇）和 `pdf_downloader.py`（manifest 回放）负责。
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import requests
from lxml import html


USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) "
    "Gecko/20100101 Firefox/132.0",
)
USER_AGENT = USER_AGENTS[0]


def pick_user_agent() -> str:
    return random.choice(USER_AGENTS)


DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+\b", re.I)
ARXIV_ID_RE = re.compile(r"\b\d{4}\.\d{4,5}(?:v\d+)?\b", re.I)
URL_RE = re.compile(r"^https?://", re.I)
BLOCKED_DOMAINS = (
    "sci-hub.",
    "libgen.",
    "annas-archive.",
    "z-lib.",
)
LOW_CONFIDENCE_DOI_PREFIXES = (
    "10.65215/",
)
VENUE_PATTERNS = {
    r"\bCVPR\b": "CVPR",
    r"\bICCV\b": "ICCV",
    r"\bECCV\b": "ECCV",
    r"\bWACV\b": "WACV",
    r"\bNEURIPS\b": "NeurIPS",
    r"\bNIPS\b": "NeurIPS",
    r"\bACL\b": "ACL",
    r"\bEMNLP\b": "EMNLP",
    r"\bNAACL\b": "NAACL",
    r"\bEACL\b": "EACL",
    r"\bCOLING\b": "COLING",
    r"\bTACL\b": "TACL",
    r"\bICLR\b": "ICLR",
    r"\bTMLR\b": "TMLR",
    r"\bACM\s+MULTIMEDIA\b": "ACMMM",
    r"\bACMMM\b": "ACMMM",
    # PMLR 系列（proceedings.mlr.press）
    r"\bICML\b": "ICML",
    r"\bAISTATS\b": "AISTATS",
    r"\bCoRL\b": "CoRL",
    r"\bUAI\b": "UAI",
    r"\bCOLT\b": "COLT",
    # AAAI / IJCAI
    r"\bAAAI\b": "AAAI",
    r"\bIJCAI\b": "IJCAI",
}


@dataclass
class Record:
    index: int
    raw_input: str
    title: str = ""
    year: str = ""
    venue: str = ""
    notes: list[str] = field(default_factory=list)


@dataclass
class Resolution:
    status: str
    method: str
    pdf_url: str = ""
    landing_url: str = ""
    doi: str = ""
    title: str = ""
    year: str = ""
    venue: str = ""
    source: str = ""
    detail: str = ""
    error_code: str = ""


ERROR_NONE = ""
ERROR_ALL_FALLBACKS_EXHAUSTED = "all_fallbacks_exhausted"
ERROR_DOI_CYCLE_GUARD = "doi_cycle_guard"
ERROR_DOI_FALLBACK_FAILED = "doi_fallback_failed"
ERROR_LANDING_PAGE_CYCLE_GUARD = "landing_page_cycle_guard"
ERROR_LANDING_PAGE_FETCH_FAILED = "landing_page_fetch_failed"
ERROR_LANDING_PAGE_NO_PDF_OR_DOI = "landing_page_no_pdf_or_doi"
ERROR_TITLE_QUERY_EMPTY = "title_query_empty"
ERROR_TITLE_SEARCH_FAILED = "title_search_failed"
ERROR_DOWNLOAD_CONTENT_NOT_PDF = "download_content_not_pdf"
ERROR_DOWNLOAD_FILE_TOO_SMALL = "download_file_too_small"
ERROR_DOWNLOAD_BLOCKED_DOMAIN = "download_blocked_domain"
ERROR_DOWNLOAD_REQUEST_FAILED = "download_request_failed"


def classify_download_error(exc: Exception) -> str:
    text = str(exc)
    lowered = text.lower()
    if "命中禁止域名" in text:
        return ERROR_DOWNLOAD_BLOCKED_DOMAIN
    if "不是 pdf" in lowered:
        return ERROR_DOWNLOAD_CONTENT_NOT_PDF
    if "文件太小" in text:
        return ERROR_DOWNLOAD_FILE_TOO_SMALL
    return ERROR_DOWNLOAD_REQUEST_FAILED


class Downloader:
    """底层网络客户端。

    负责：
    - 多来源解析
    - 下载 PDF
    - 统一请求重试
    """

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
        wait_seconds = max(1, getattr(self.args, "rate_limit_wait", 20)) * attempt
        print(f"[rate_limited] {reason}，{wait_seconds}s 后重试")
        time.sleep(wait_seconds)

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
            raise RuntimeError(f"命中禁止域名: {urlparse(url).netloc}")
        timeout = timeout or self.args.timeout
        headers: dict[str, str] = {}
        if accept:
            headers["Accept"] = accept
        last_error: Exception | None = None
        total_attempts = self.args.retries + 1
        for attempt in range(1, total_attempts + 1):
            try:
                response = self.session.request(
                    method=method,
                    url=url,
                    headers=headers,
                    params=params,
                    timeout=timeout,
                    stream=stream,
                    allow_redirects=allow_redirects,
                )
                if response.status_code == 429:
                    response.close()
                    if attempt < total_attempts:
                        self.sleep_for_rate_limit(f"请求触发 429 限流: {url}", attempt)
                        continue
                response.raise_for_status()
                return response
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt < total_attempts:
                    time.sleep(self.args.retry_wait)
                    continue
        raise RuntimeError(str(last_error) if last_error else f"请求失败: {url}")

    @staticmethod
    def is_blocked_domain(url: str) -> bool:
        host = urlparse(url).netloc.lower()
        return any(blocked in host for blocked in BLOCKED_DOMAINS)

    def resolve_record(self, record: Record) -> Resolution:
        """解析单条输入，返回最可能的 PDF 候选。"""
        raw = record.raw_input.strip()
        doi = extract_doi(raw)
        arxiv_id = extract_arxiv_id(raw)

        # arXiv 输入优先走专用链路，便于后续转正式版或回退 arXiv。
        # 同时覆盖 arXiv DOI（10.48550/arXiv.*）输入场景。
        if arxiv_id and (is_arxiv_url(raw) or is_arxiv_doi(doi)):
            return self.resolve_arxiv_record(
                arxiv_id=arxiv_id,
                fallback_title=record.title,
                fallback_year=record.year,
                fallback_venue=record.venue,
            )

        # 直接 PDF URL 不再额外猜测来源，先按可下载候选处理。
        if is_probable_pdf_url(raw):
            return Resolution(
                status="resolved",
                method="direct_pdf_url",
                pdf_url=raw,
                title=record.title,
                year=record.year,
                venue=record.venue,
                source="input",
            )

        if doi:
            return self.resolve_from_doi(
                doi=doi,
                fallback_title=record.title,
                fallback_year=record.year,
                fallback_venue=record.venue,
            )

        # 普通落地页先解析页面，再决定是否继续走 DOI / OA 链路。
        if is_url(raw):
            landing_resolution = self.resolve_from_landing_page(
                url=raw,
                fallback_title=record.title,
                fallback_year=record.year,
                fallback_venue=record.venue,
            )
            if landing_resolution.status == "resolved":
                return landing_resolution

        title_query = record.title or raw
        official_resolution = self.resolve_official_venue_pdf(
            title=title_query,
            year=record.year,
            venue=record.venue,
        )
        if official_resolution:
            official_resolution.method = f"title_official->{official_resolution.method}"
            return official_resolution
        title_resolution = self.resolve_from_title(
            title_query=title_query,
            fallback_year=record.year,
            fallback_venue=record.venue,
        )
        if title_resolution.status == "resolved":
            return title_resolution

        return Resolution(
            status="not_found",
            method="all_fallbacks_exhausted",
            doi=title_resolution.doi,
            landing_url=title_resolution.landing_url,
            source=title_resolution.source,
            title=record.title or raw,
            year=record.year,
            venue=record.venue,
            detail=title_resolution.detail if title_resolution.detail else "未找到合法公开 PDF",
            error_code=title_resolution.error_code or ERROR_ALL_FALLBACKS_EXHAUSTED,
        )

    def resolve_arxiv_record(
        self,
        *,
        arxiv_id: str,
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
    ) -> Resolution:
        title = fallback_title
        year = fallback_year
        venue = fallback_venue
        detail = ""

        try:
            resp = self.request(
                "GET",
                f"https://arxiv.org/abs/{arxiv_id}",
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            metadata = extract_html_metadata(base_url=str(resp.url), text=resp.text)
            title = metadata.get("title") or title
            year = metadata.get("year") or year
            venue = metadata.get("venue") or venue

            official = self.resolve_official_venue_pdf(title=title, year=year, venue=venue)
            if official:
                official.method = f"arxiv_official->{official.method}"
                return official

            doi = metadata.get("doi", "")
            if is_arxiv_doi(doi):
                doi = ""
            if doi:
                resolved = self.resolve_from_doi(
                    doi=doi,
                    fallback_title=title,
                    fallback_year=year,
                    fallback_venue=venue,
                )
                if resolved.status == "resolved":
                    resolved.method = f"arxiv_published->{resolved.method}"
                    return resolved
                detail = f"检测到正式 DOI {doi}，但未找到公开正式版 PDF，回退 arXiv"
            elif title:
                published = self.lookup_published_title_candidate(title, fallback_year=year)
                if published and is_published_candidate(published):
                    if published.get("doi"):
                        resolved = self.resolve_from_doi(
                            doi=published["doi"],
                            fallback_title=published.get("title", "") or title,
                            fallback_year=published.get("year", "") or year,
                            fallback_venue=published.get("venue", "") or venue,
                        )
                        if resolved.status == "resolved":
                            resolved.method = f"arxiv_title_published->{resolved.method}"
                            return resolved
                        detail = (
                            f"检测到正式发表版本 DOI {published['doi']}，"
                            "但未找到公开正式版 PDF，回退 arXiv"
                        )
                    else:
                        detail = "检测到正式发表记录，但未解析到 DOI，回退 arXiv"
        except Exception as exc:  # noqa: BLE001
            detail = f"arXiv 元信息校验失败，回退 arXiv: {exc}"

        return Resolution(
            status="resolved",
            method="arxiv_fallback",
            pdf_url=f"https://arxiv.org/pdf/{arxiv_id}.pdf",
            title=title,
            year=year,
            venue=venue,
            source="arxiv",
            detail=detail,
        )

    def resolve_official_venue_pdf(
        self,
        *,
        title: str,
        year: str,
        venue: str,
    ) -> Resolution | None:
        venue_code = normalize_venue_hint(venue)
        if not title or not venue_code:
            return None
        if venue_code in {"CVPR", "ICCV", "ECCV", "WACV"} and year:
            return self.resolve_cvf_official_pdf(title=title, year=year, venue_code=venue_code)
        if venue_code == "NeurIPS":
            return self.resolve_neurips_official_pdf(title=title, year=year)
        if venue_code == "ACMMM":
            # ACM Multimedia 论文在 dl.acm.org，DOI 链路（10.1145/）已覆盖，此处不单独搜索。
            return None
        if venue_code in {"ACL", "EMNLP", "NAACL", "EACL", "COLING", "TACL"}:
            return self.resolve_acl_anthology_pdf(title=title)
        if venue_code in {"ICLR", "TMLR"}:
            return self.resolve_openreview_pdf(title=title)
        if venue_code in {"ICML", "AISTATS", "CoRL", "UAI", "COLT"}:
            return self.resolve_pmlr_official_pdf(title=title, year=year, venue_code=venue_code)
        if venue_code == "AAAI":
            return self.resolve_aaai_official_pdf(title=title, year=year)
        if venue_code == "IJCAI":
            return self.resolve_ijcai_official_pdf(title=title, year=year)
        return None

    def resolve_cvf_official_pdf(
        self,
        *,
        title: str,
        year: str,
        venue_code: str,
    ) -> Resolution | None:
        index_url = f"https://openaccess.thecvf.com/{venue_code}{year}"
        try:
            resp = self.request("GET", index_url, accept="text/html,application/xhtml+xml,*/*;q=0.8")
            tree = html.fromstring(resp.text)
        except Exception:
            return None

        pages = [index_url]
        for href in tree.xpath("//a[contains(@href, 'day=')]/@href"):
            pages.append(urljoin(index_url, href))

        target_title = normalize_title(title)
        best_match: tuple[float, str, str] | None = None

        # 找到高置信度匹配（≥0.97）后立即退出，避免遍历所有子页造成不必要请求
        found_high_confidence = False
        for page_url in unique_keep_order(pages):
            if found_high_confidence:
                break
            try:
                page_resp = self.request("GET", page_url, accept="text/html,application/xhtml+xml,*/*;q=0.8")
                page_tree = html.fromstring(page_resp.text)
            except Exception:
                continue
            for node in page_tree.xpath("//a[@href]"):
                text_value = " ".join(node.xpath(".//text()")).strip()
                href = (node.get("href") or "").strip()
                if not href or not text_value:
                    continue
                score = title_similarity(target_title, normalize_title(text_value))
                if score < 0.92:
                    continue
                paper_html = urljoin(page_url, href)
                if best_match is None or score > best_match[0]:
                    best_match = (score, paper_html, text_value)
                if score >= 0.97:
                    found_high_confidence = True
                    break

        if best_match:
            paper_html = best_match[1]
            try:
                paper_resp = self.request("GET", paper_html, accept="text/html,application/xhtml+xml,*/*;q=0.8")
                paper_meta = extract_html_metadata(base_url=str(paper_resp.url), text=paper_resp.text)
                pdf_candidates = paper_meta.get("pdf_candidates", [])
                downloadable = self.pick_first_downloadable_pdf_candidate(pdf_candidates)
            except Exception:
                downloadable = None
            if downloadable:
                pdf_url = downloadable[0]
            else:
                # 兜底：按 CVF URL 规则推断 PDF 路径（实际 PDF URL 由页面 meta 优先获取）
                pdf_url = paper_html.replace("/html/", "/papers/").replace("_paper.html", "_paper.pdf")
                if venue_code == "ICCV":
                    pdf_url = pdf_url.replace("/content_iccv_", "/content_ICCV_")
            return Resolution(
                status="resolved",
                method="official_cvf",
                pdf_url=pdf_url,
                landing_url=paper_html,
                title=title,
                year=year,
                venue=venue_code,
                source="cvf_openaccess",
            )
        return None

    def resolve_neurips_official_pdf(
        self,
        *,
        title: str,
        year: str,
    ) -> Resolution | None:
        search_url = "https://papers.nips.cc/papers/search"
        try:
            resp = self.request("GET", search_url, params={"q": title}, accept="text/html,application/xhtml+xml,*/*;q=0.8")
            tree = html.fromstring(resp.text)
        except Exception:
            return None

        target_title = normalize_title(title)
        best_match: tuple[float, str] | None = None
        for node in tree.xpath("//a[@href]"):
            text_value = " ".join(node.xpath(".//text()")).strip()
            href = (node.get("href") or "").strip()
            if not href or not text_value:
                continue
            score = title_similarity(target_title, normalize_title(text_value))
            if score < 0.92:
                continue
            landing_url = urljoin(search_url, href)
            if best_match is None or score > best_match[0]:
                best_match = (score, landing_url)
        if best_match:
            landing_url = best_match[1]
            pdf_url = landing_url.replace("/hash/", "/file/")
            # NeurIPS 2022+ 使用 -Paper-Conference.pdf 后缀，需保留 -Conference 部分
            pdf_url = re.sub(r"-Abstract(-Conference)?\.html$", r"-Paper\1.pdf", pdf_url)
            return Resolution(
                status="resolved",
                method="official_neurips",
                pdf_url=pdf_url,
                landing_url=landing_url,
                title=title,
                year=year,
                venue="NeurIPS",
                source="neurips_proceedings",
            )
        return None

    def resolve_acl_anthology_pdf(
        self,
        *,
        title: str,
    ) -> Resolution | None:
        search_url = "https://aclanthology.org/search/"
        try:
            resp = self.request(
                "GET",
                search_url,
                params={"q": title},
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            tree = html.fromstring(resp.text)
        except Exception:
            return None

        target_title = normalize_title(title)
        best_match: tuple[float, str] | None = None
        for node in tree.xpath("//a[@href]"):
            text_value = " ".join(node.xpath(".//text()")).strip()
            href = (node.get("href") or "").strip()
            if not href or not text_value:
                continue
            score = title_similarity(target_title, normalize_title(text_value))
            if score < 0.92:
                continue
            landing_url = urljoin(search_url, href)
            if best_match is None or score > best_match[0]:
                best_match = (score, landing_url)
        if best_match:
            landing_url = best_match[1]
            pdf_url = landing_url.rstrip("/") + ".pdf"
            return Resolution(
                status="resolved",
                method="official_acl",
                pdf_url=pdf_url,
                landing_url=landing_url,
                title=title,
                source="acl_anthology",
            )
        return None

    def resolve_openreview_pdf(
        self,
        *,
        title: str,
    ) -> Resolution | None:
        # 使用 REST API 而非搜索页，避免依赖 JS 渲染
        api_url = "https://api.openreview.net/notes"
        try:
            resp = self.request(
                "GET",
                api_url,
                params={"content.title": title, "details": "replyCount", "offset": 0, "limit": 5},
                accept="application/json,*/*;q=0.8",
            )
            notes = (resp.json() or {}).get("notes") or []
        except Exception:
            return None

        target_title = normalize_title(title)
        best_match: tuple[float, str] | None = None
        for note in notes:
            note_title = ((note.get("content") or {}).get("title")) or ""
            forum_id = note.get("forum") or note.get("id") or ""
            if not note_title or not forum_id:
                continue
            score = title_similarity(target_title, normalize_title(note_title))
            if score < 0.92:
                continue
            landing_url = f"https://openreview.net/forum?id={forum_id}"
            if best_match is None or score > best_match[0]:
                best_match = (score, landing_url)
        if best_match:
            landing_url = best_match[1]
            pdf_url = landing_url.replace("/forum?", "/pdf?")
            return Resolution(
                status="resolved",
                method="official_openreview",
                pdf_url=pdf_url,
                landing_url=landing_url,
                title=title,
                source="openreview",
            )
        return None

    def resolve_pmlr_official_pdf(
        self,
        *,
        title: str,
        year: str,
        venue_code: str,
    ) -> Resolution | None:
        """通过 proceedings.mlr.press 搜索 ICML / AISTATS / CoRL / UAI / COLT 等 PMLR 收录论文。

        PDF URL 规则：论文页 /vNN/authorYY.html → PDF /vNN/authorYY/authorYY.pdf
        """
        search_url = "https://proceedings.mlr.press/"
        try:
            resp = self.request(
                "GET",
                search_url,
                params={"q": title},
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            tree = html.fromstring(resp.text)
        except Exception:
            return None

        target_title = normalize_title(title)
        best_match: tuple[float, str] | None = None
        for node in tree.xpath("//a[@href]"):
            href = (node.get("href") or "").strip()
            text_value = " ".join(node.xpath(".//text()")).strip()
            if not href or not text_value:
                continue
            # PMLR 论文页 URL 形如 /vNN/authorYY.html
            if not re.match(r"^/v\d+/\w+\.html$", href):
                continue
            score = title_similarity(target_title, normalize_title(text_value))
            if score < 0.92:
                continue
            landing_url = urljoin(search_url, href)
            if best_match is None or score > best_match[0]:
                best_match = (score, landing_url)
            if score >= 0.97:
                break

        if not best_match:
            return None

        landing_url = best_match[1]
        parsed_path = urlparse(landing_url).path  # e.g. /v162/smith22a.html
        m = re.match(r"^(/v\d+/)(\w+)\.html$", parsed_path)
        if m:
            pdf_url = f"https://proceedings.mlr.press{m.group(1)}{m.group(2)}/{m.group(2)}.pdf"
        else:
            pdf_url = landing_url.replace(".html", ".pdf")
        return Resolution(
            status="resolved",
            method="official_pmlr",
            pdf_url=pdf_url,
            landing_url=landing_url,
            title=title,
            year=year,
            venue=venue_code,
            source="pmlr",
        )

    def resolve_aaai_official_pdf(
        self,
        *,
        title: str,
        year: str,
    ) -> Resolution | None:
        """通过 ojs.aaai.org 搜索 AAAI 论文，解析 citation_pdf_url 获取 PDF。"""
        try:
            resp = self.request(
                "GET",
                "https://ojs.aaai.org/index.php/AAAI/search/search",
                params={"query": title, "searchField": "title"},
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            tree = html.fromstring(resp.text)
        except Exception:
            return None

        target_title = normalize_title(title)
        best_match: tuple[float, str] | None = None
        for node in tree.xpath("//a[@href]"):
            href = (node.get("href") or "").strip()
            text_value = " ".join(node.xpath(".//text()")).strip()
            if not href or not text_value or "/article/view/" not in href:
                continue
            score = title_similarity(target_title, normalize_title(text_value))
            if score < 0.92:
                continue
            landing_url = href if href.startswith("http") else urljoin("https://ojs.aaai.org/", href)
            if best_match is None or score > best_match[0]:
                best_match = (score, landing_url)
            if score >= 0.97:
                break

        if not best_match:
            return None

        landing_url = best_match[1]
        try:
            paper_resp = self.request("GET", landing_url, accept="text/html,application/xhtml+xml,*/*;q=0.8")
            paper_meta = extract_html_metadata(base_url=str(paper_resp.url), text=paper_resp.text)
            pdf_candidates = paper_meta.get("pdf_candidates", [])
            downloadable = self.pick_first_downloadable_pdf_candidate(pdf_candidates)
        except Exception:
            return None

        if not downloadable:
            return None

        return Resolution(
            status="resolved",
            method="official_aaai",
            pdf_url=downloadable[0],
            landing_url=landing_url,
            title=title,
            year=year,
            venue="AAAI",
            source="aaai",
        )

    def resolve_ijcai_official_pdf(
        self,
        *,
        title: str,
        year: str,
    ) -> Resolution | None:
        """通过 ijcai.org/proceedings/<year> 爬取年份目录，匹配论文 PDF 链接。

        IJCAI 论文页以 PDF 直链形式列在年份索引页，如 /proceedings/2024/123.pdf。
        无 year 时无法定位索引页，直接返回 None。
        """
        if not year:
            return None
        index_url = f"https://www.ijcai.org/proceedings/{year}/"
        try:
            resp = self.request(
                "GET",
                index_url,
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            tree = html.fromstring(resp.text)
        except Exception:
            return None

        target_title = normalize_title(title)
        best_match: tuple[float, str] | None = None
        for node in tree.xpath("//a[@href]"):
            href = (node.get("href") or "").strip()
            text_value = " ".join(node.xpath(".//text()")).strip()
            if not href or not text_value:
                continue
            # IJCAI 论文链接形如 <number>.pdf 或 /proceedings/<year>/<number>.pdf
            if not href.endswith(".pdf"):
                continue
            score = title_similarity(target_title, normalize_title(text_value))
            if score < 0.92:
                continue
            pdf_url = urljoin(index_url, href)
            if best_match is None or score > best_match[0]:
                best_match = (score, pdf_url)
            if score >= 0.97:
                break

        if not best_match:
            return None

        return Resolution(
            status="resolved",
            method="official_ijcai",
            pdf_url=best_match[1],
            landing_url=index_url,
            title=title,
            year=year,
            venue="IJCAI",
            source="ijcai",
        )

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
        """按 DOI 做多源回退。"""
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
                detail="检测到循环 DOI 引用，跳过",
                error_code=ERROR_DOI_CYCLE_GUARD,
            )
        visited_dois.add(normalized_doi)
        official = self.resolve_official_venue_pdf(
            title=fallback_title,
            year=fallback_year,
            venue=fallback_venue,
        )
        if official:
            official.method = f"doi_official->{official.method}"
            official.doi = official.doi or doi
            return official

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
                if resolved and resolved.method in {"doi_cycle_guard", "landing_page_cycle_guard"}:
                    return resolved
                if resolved and resolved.pdf_url:
                    return resolved
            except Exception as exc:  # noqa: BLE001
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
        if not self.args.email:
            return None
        url = f"https://api.unpaywall.org/v2/{quote(doi)}"
        resp = self.request("GET", url, params={"email": self.args.email})
        data = resp.json()
        candidates: list[str] = []
        best = data.get("best_oa_location") or {}
        if best.get("url_for_pdf"):
            candidates.append(best["url_for_pdf"])
        for item in data.get("oa_locations", []) or []:
            if item.get("url_for_pdf"):
                candidates.append(item["url_for_pdf"])
        for candidate in unique_keep_order(candidates)[:3]:
            if is_http_url(candidate):
                return Resolution(
                    status="resolved",
                    method="doi_unpaywall",
                    pdf_url=candidate,
                    landing_url=(best.get("url") or ""),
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
        headers_backup = dict(self.session.headers)
        if self.args.s2_api_key:
            self.session.headers["x-api-key"] = self.args.s2_api_key
        try:
            url = f"https://api.semanticscholar.org/graph/v1/paper/DOI:{quote(doi)}"
            params = {
                "fields": "title,year,venue,externalIds,isOpenAccess,openAccessPdf,url",
            }
            resp = self.request("GET", url, params=params)
            data = resp.json()
        finally:
            self.session.headers.clear()
            self.session.headers.update(headers_backup)
        pdf = ((data.get("openAccessPdf") or {}).get("url")) or ""
        if pdf:
            return Resolution(
                status="resolved",
                method="doi_semantic_scholar",
                pdf_url=pdf,
                landing_url=data.get("url") or "",
                doi=(data.get("externalIds") or {}).get("DOI") or doi,
                title=data.get("title") or fallback_title,
                year=str(data.get("year") or fallback_year or ""),
                venue=data.get("venue") or fallback_venue,
                source="semantic_scholar",
            )
        return None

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
            resp = self.request("GET", "https://api.openalex.org/works", params=params)
        except Exception:
            return None
        data = resp.json()
        results = data.get("results") or []
        if not results:
            return None
        item = results[0]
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
        landing = f"https://doi.org/{quote(doi)}"
        resolved = self.resolve_from_landing_page(
            url=landing,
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

    def build_publisher_pdf_candidates(self, landing_url: str, doi: str = "") -> list[str]:
        candidates: list[str] = []
        normalized_doi = normalize_doi_url(doi).lower()
        parsed = urlparse(landing_url)
        final_url = landing_url.strip()

        if normalized_doi.startswith("10.1145/"):
            candidates.append(f"https://dl.acm.org/doi/pdf/{normalize_doi_url(doi)}")
        if normalized_doi.startswith("10.1007/"):
            candidates.append(f"https://link.springer.com/content/pdf/{normalize_doi_url(doi)}.pdf")

        host = parsed.netloc.lower()
        path = parsed.path
        if "dl.acm.org" in host and path.startswith("/doi/") and not path.startswith("/doi/pdf/"):
            candidates.append(f"{parsed.scheme}://{parsed.netloc}{path.replace('/doi/', '/doi/pdf/', 1)}")

        pii_match = re.search(r"/(?:retrieve|article)/pii/([A-Z0-9]+)", final_url, re.I)
        if pii_match:
            pii = pii_match.group(1)
            candidates.append(f"https://www.sciencedirect.com/science/article/pii/{pii}/pdfft?isDTMRedir=true&download=true")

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
        candidates = self.build_publisher_pdf_candidates("", doi)
        downloadable_candidate = self.pick_first_downloadable_pdf_candidate(candidates)
        if not downloadable_candidate:
            return None
        candidate, candidate_final_url = downloadable_candidate
        return Resolution(
            status="resolved",
            method="doi_publisher_pattern",
            pdf_url=candidate,
            landing_url=candidate_final_url,
            doi=doi,
            title=fallback_title,
            year=fallback_year,
            venue=fallback_venue,
            source="publisher_pattern",
        )

    def pick_first_downloadable_pdf_candidate(self, candidates: list[str]) -> tuple[str, str] | None:
        for candidate in unique_keep_order(candidates)[:3]:
            if not is_http_url(candidate):
                continue
            try:
                resp = self.request(
                    "GET",
                    candidate,
                    accept="application/pdf,*/*;q=0.8",
                    stream=True,
                    timeout=max(self.args.timeout, 15),
                )
            except Exception:
                continue
            content_type = (resp.headers.get("Content-Type") or "").lower()
            first_bytes = b""
            try:
                for chunk in resp.iter_content(chunk_size=2048):
                    if not chunk:
                        continue
                    first_bytes += chunk
                    if len(first_bytes) >= 4096:
                        break
            finally:
                resp.close()
            # application/octet-stream 不足以判定为 PDF，必须同时检查 %PDF- 文件头；
            # 仅当 Content-Type 明确为 application/pdf 时才可跳过签名检查。
            pdf_signature = b"%PDF-" in first_bytes[:4096] or b"%PDF-" in first_bytes.lstrip()[:4096]
            if pdf_signature or "application/pdf" in content_type:
                return candidate, str(resp.url)
        return None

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
        """解析落地页中的元信息、PDF 链接或 DOI。"""
        visited_dois = set(visited_dois or set())
        visited_urls = set(visited_urls or set())
        normalized_url = url.strip()
        if normalized_url in visited_urls:
            return Resolution(
                status="not_found",
                method="landing_page_cycle_guard",
                landing_url=url,
                title=fallback_title,
                year=fallback_year,
                venue=fallback_venue,
                detail="检测到循环落地页引用，跳过",
                error_code=ERROR_LANDING_PAGE_CYCLE_GUARD,
            )
        visited_urls.add(normalized_url)
        try:
            resp = self.request(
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

        final_url = str(resp.url)
        content_type = (resp.headers.get("Content-Type") or "").lower()
        if "application/pdf" in content_type:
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
            pdf_url = final_url.replace("/html/", "/papers/").replace("_paper.html", "_paper.pdf")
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

        metadata = extract_html_metadata(base_url=final_url, text=resp.text)
        title = metadata.get("title") or fallback_title
        year = metadata.get("year") or fallback_year
        venue = metadata.get("venue") or fallback_venue

        publisher_candidates = self.build_publisher_pdf_candidates(final_url, metadata.get("doi") or extract_doi(final_url))
        downloadable_candidate = self.pick_first_downloadable_pdf_candidate(
            publisher_candidates + metadata.get("pdf_candidates", [])
        )
        if downloadable_candidate:
            candidate, candidate_final_url = downloadable_candidate
            return Resolution(
                status="resolved",
                method="landing_meta_pdf",
                pdf_url=candidate,
                landing_url=final_url or candidate_final_url,
                doi=metadata.get("doi", ""),
                title=title,
                year=year,
                venue=venue,
                source="landing_page_meta",
            )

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
            detail="落地页未发现合法 PDF 或 DOI",
            error_code=ERROR_LANDING_PAGE_NO_PDF_OR_DOI,
        )

    def resolve_from_title(
        self,
        *,
        title_query: str,
        fallback_year: str = "",
        fallback_venue: str = "",
    ) -> Resolution:
        if not title_query.strip():
            return Resolution(
                status="not_found",
                method="title_search",
                detail="标题为空",
                error_code=ERROR_TITLE_QUERY_EMPTY,
            )
        steps = [
            self.resolve_title_via_semantic_scholar,
            self.resolve_title_via_crossref,
            self.resolve_title_via_openalex,
        ]
        errors: list[str] = []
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
            detail=(partial_resolution.detail if partial_resolution and partial_resolution.detail else "; ".join(errors)[:500]),
            error_code=(partial_resolution.error_code if partial_resolution and partial_resolution.error_code else ERROR_TITLE_SEARCH_FAILED),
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
            params = {
                "query": title_query,
                "limit": 5,
                "fields": "title,year,venue,externalIds,url,openAccessPdf",
            }
            resp = self.request(
                "GET",
                "https://api.semanticscholar.org/graph/v1/paper/search",
                params=params,
            )
            data = resp.json().get("data") or []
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
        params = {
            "query.bibliographic": title_query,
            "rows": 5,
            "select": "DOI,title,container-title,published-print,published-online,link",
        }
        resp = self.request("GET", "https://api.crossref.org/works", params=params)
        items = (resp.json().get("message") or {}).get("items") or []
        candidates: list[dict[str, str]] = []
        for item in items:
            year = extract_crossref_year(item)
            links = item.get("link") or []
            pdf_url = ""
            for link in links:
                if (link.get("content-type") or "").lower() == "application/pdf":
                    pdf_url = link.get("URL") or ""
                    break
            candidates.append(
                {
                    "title": first_or_empty(item.get("title")),
                    "year": year,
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
            resp = self.request("GET", "https://api.openalex.org/works", params=params)
        except Exception:
            return None
        results = resp.json().get("results") or []
        candidates: list[dict[str, str]] = []
        for item in results:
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
            normalized_query = normalize_title(title_query)
            normalized_title = normalize_title(candidate.get("title", ""))
            score = difflib.SequenceMatcher(None, normalized_query, normalized_title).ratio()
            if score < 0.9:
                return None
        return candidate

    def _lookup_crossref_title_candidate(self, title_query: str) -> dict[str, str] | None:
        """Crossref 标题查询，复用 self.request() 确保超时/重试与全局一致。"""
        try:
            resp = self.request(
                "GET",
                "https://api.crossref.org/works",
                params={
                    "query.bibliographic": title_query,
                    "rows": 5,
                    "select": "DOI,title,container-title,published-print,published-online,URL",
                },
            )
            resp.raise_for_status()
        except Exception:
            return None

        items = (resp.json().get("message") or {}).get("items") or []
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

    def download_pdf(self, record: Record, resolved: Resolution, output_dir: Path) -> dict[str, Any]:
        """下载 PDF 到本地文件。"""
        output_dir.mkdir(parents=True, exist_ok=True)
        filename = build_output_filename(record, resolved)
        target = output_dir / filename
        if target.exists() and not self.args.overwrite:
            return {
                "status": "skipped_exists",
                "file_path": str(target),
                "detail": "文件已存在，跳过",
                "error_code": ERROR_NONE,
            }

        temp_path = target.with_suffix(".part")
        try:
            resp = self.request(
                "GET",
                resolved.pdf_url,
                accept="application/pdf,*/*;q=0.8",
                stream=True,
            )
            final_url = str(resp.url)
            content_type = (resp.headers.get("Content-Type") or "").lower()
            if self.is_blocked_domain(final_url):
                raise RuntimeError(f"命中禁止域名: {urlparse(final_url).netloc}")

            first_bytes = b""
            with temp_path.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    if len(first_bytes) < 4096:
                        need = 4096 - len(first_bytes)
                        first_bytes += chunk[:need]
                    fh.write(chunk)

            pdf_signature = b"%PDF-" in first_bytes[:4096] or b"%PDF-" in first_bytes.lstrip()[:4096]
            # 与候选探测逻辑保持一致：octet-stream 不足以判定为 PDF，
            # 必须有 %PDF- 文件头；仅 application/pdf 时可跳过签名检查。
            if not pdf_signature and "application/pdf" not in content_type:
                raise RuntimeError("下载内容不是 PDF")

            file_size = temp_path.stat().st_size
            if file_size < self.args.min_pdf_size:
                raise RuntimeError("文件太小，可能不是有效 PDF")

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


# ---------------------------------------------------------------------------
# 纯函数工具
# ---------------------------------------------------------------------------

def is_url(text: str) -> bool:
    return bool(URL_RE.match(text.strip()))


def is_http_url(text: str) -> bool:
    parsed = urlparse(text)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def is_probable_pdf_url(text: str) -> bool:
    parsed = urlparse(text.strip())
    path = parsed.path.lower()
    host = parsed.netloc.lower()
    if not is_http_url(text):
        return False
    if "semanticscholar.org" in host:
        return False
    if path.endswith(".pdf") or path.endswith("/pdf"):
        return True
    if "arxiv.org" in host and "/pdf/" in path:
        return True
    if "dl.acm.org" in host and "/doi/pdf/" in path:
        return True
    return False


def is_arxiv_url(text: str) -> bool:
    return "arxiv.org" in urlparse(text.strip()).netloc.lower()


def extract_doi(text: str) -> str:
    if not text:
        return ""
    candidate = text.strip()
    candidate = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", candidate, flags=re.I)
    match = DOI_RE.search(candidate)
    if not match:
        return ""
    doi = normalize_doi_url(match.group(0))
    if is_low_confidence_doi(doi):
        return ""
    return doi


def normalize_doi_url(text: str) -> str:
    return text.strip().rstrip(").,; ").replace("https://doi.org/", "").replace("http://doi.org/", "")


def is_low_confidence_doi(doi: str) -> bool:
    doi = normalize_doi_url(doi).lower()
    return any(doi.startswith(prefix) for prefix in LOW_CONFIDENCE_DOI_PREFIXES)


def is_arxiv_doi(doi: str) -> bool:
    return normalize_doi_url(doi).lower().startswith("10.48550/arxiv.")


def extract_arxiv_id(text: str) -> str:
    parsed = urlparse(text.strip())
    if "arxiv.org" in parsed.netloc.lower():
        path = parsed.path.strip("/")
        if path.startswith("abs/"):
            path = path[4:]
        elif path.startswith("pdf/"):
            path = path[4:]
        path = path.removesuffix(".pdf")
        match = ARXIV_ID_RE.search(path)
        return re.sub(r"v\d+$", "", match.group(0)) if match else ""
    if parsed.scheme and parsed.netloc:
        return ""
    match = ARXIV_ID_RE.search(text)
    return re.sub(r"v\d+$", "", match.group(0)) if match else ""


def extract_year(text: str) -> str:
    if not text:
        return ""
    match = re.search(r"\b(19|20)\d{2}\b", text)
    return match.group(0) if match else ""


def normalize_venue_hint(text: str) -> str:
    for pattern, code in VENUE_PATTERNS.items():
        if re.search(pattern, text or "", re.I):
            return code
    return ""


def is_published_candidate(candidate: dict[str, str]) -> bool:
    venue = normalize_title(candidate.get("venue", ""))
    if candidate.get("doi") and not is_arxiv_doi(candidate["doi"]) and not is_low_confidence_doi(candidate["doi"]):
        return True
    return bool(venue and "arxiv" not in venue)


def extract_html_metadata(*, base_url: str, text: str) -> dict[str, Any]:
    """从 HTML 页面提取标题、年份、期刊会议信息和 PDF 候选。"""
    metadata: dict[str, Any] = {"pdf_candidates": []}
    try:
        tree = html.fromstring(text)
    except Exception:  # noqa: BLE001
        return metadata

    meta_values: dict[str, str] = {}
    for node in tree.xpath("//meta[@content]"):
        key = (
            node.get("name")
            or node.get("property")
            or node.get("http-equiv")
            or node.get("itemprop")
            or ""
        ).strip().lower()
        content = (node.get("content") or "").strip()
        if key and content and key not in meta_values:
            meta_values[key] = content

    for key in ("citation_title", "dc.title", "og:title", "twitter:title"):
        if meta_values.get(key):
            metadata["title"] = meta_values[key]
            break

    for key in ("citation_publication_date", "dc.date", "article:published_time"):
        year = extract_year(meta_values.get(key, ""))
        if year:
            metadata["year"] = year
            break

    for key in ("citation_journal_title", "citation_conference_title", "prism.publicationname"):
        if meta_values.get(key):
            metadata["venue"] = meta_values[key]
            break

    doi_candidates = [
        meta_values.get("citation_doi", ""),
        meta_values.get("dc.identifier", ""),
        meta_values.get("dc.identifier.doi", ""),
        meta_values.get("prism.doi", ""),
        meta_values.get("doi", ""),
    ]
    for doi_candidate in doi_candidates:
        doi = extract_doi(doi_candidate)
        if doi:
            metadata["doi"] = doi
            break
    if not metadata.get("doi"):
        body_text = " ".join(tree.xpath("//body//text()")[:1000])
        doi = extract_doi(body_text)
        if doi:
            metadata["doi"] = doi

    pdf_candidates: list[str] = []
    for key in ("citation_pdf_url", "pdf_url", "eprints.document_url", "wkhealth_pdf_url", "og:pdf"):
        content = meta_values.get(key, "")
        if content:
            pdf_candidates.append(urljoin(base_url, content))

    for node in tree.xpath("//link[@href]"):
        href = (node.get("href") or "").strip()
        rel = " ".join(node.get("rel", []) if isinstance(node.get("rel"), list) else [node.get("rel", "")]).lower()
        typ = (node.get("type") or "").lower()
        if href and ("application/pdf" in typ or ".pdf" in href.lower() or "pdf" in rel):
            pdf_candidates.append(urljoin(base_url, href))

    for node in tree.xpath("//a[@href]"):
        href = (node.get("href") or "").strip()
        text_value = " ".join(node.xpath(".//text()")).strip().lower()
        href_lower = href.lower()
        if (
            href
            and (
                href_lower.endswith(".pdf")
                or "/pdf/" in href_lower
                or href_lower.endswith("/pdf")
                or "download pdf" in text_value
                or text_value == "pdf"
            )
        ):
            pdf_candidates.append(urljoin(base_url, href))

    metadata["pdf_candidates"] = unique_keep_order(
        [candidate for candidate in pdf_candidates if is_http_url(candidate)]
    )
    return metadata


def pick_best_title_candidate(
    query: str,
    candidates: list[dict[str, str]],
    *,
    fallback_year: str = "",
    fallback_venue: str = "",
) -> dict[str, str] | None:
    ranked: list[tuple[float, dict[str, str]]] = []
    normalized_query = normalize_title(query)
    for item in candidates:
        title = item.get("title", "")
        if not title:
            continue
        score = difflib.SequenceMatcher(None, normalized_query, normalize_title(title)).ratio()
        if fallback_year and item.get("year") == fallback_year:
            score += 0.08
        if fallback_venue and normalize_title(fallback_venue) and normalize_title(fallback_venue) in normalize_title(item.get("venue", "")):
            score += 0.05
        if item.get("pdf_url"):
            score += 0.03
        ranked.append((score, item))
    if not ranked:
        return None
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    if ranked[0][0] < 0.72:
        return None
    return ranked[0][1]


def normalize_title(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def title_similarity(left: str, right: str) -> float:
    return difflib.SequenceMatcher(None, left, right).ratio()


def extract_crossref_year(item: dict[str, Any]) -> str:
    for key in ("published-print", "published-online", "created", "issued"):
        parts = (((item.get(key) or {}).get("date-parts")) or [])
        if parts and parts[0]:
            return str(parts[0][0])
    return ""


def first_or_empty(values: Any) -> str:
    if isinstance(values, list):
        return str(values[0]) if values else ""
    return str(values or "")


def first_non_empty(*values: str) -> str:
    for value in values:
        if value:
            return value
    return ""


def unique_keep_order(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        key = value.strip()
        if key and key not in seen:
            seen.add(key)
            result.append(key)
    return result


def build_output_filename(record: Record, resolved: Resolution) -> str:
    """生成稳定、可复现的输出文件名。"""
    title = resolved.title or record.title or record.raw_input
    title = sanitize_filename(title)
    suffix_parts = []
    if resolved.year or record.year:
        suffix_parts.append(resolved.year or record.year)
    doi = resolved.doi or extract_doi(record.raw_input)
    if doi:
        suffix_parts.append(doi.replace("/", "_"))
    if not title:
        title = f"paper_{record.index:03d}"
    base = title[:120].rstrip(" .")
    if suffix_parts:
        suffix = "__".join(sanitize_filename(part)[:40] for part in suffix_parts if part)
        if suffix:
            base = f"{base}__{suffix}"
    if not base:
        base = hashlib.sha1(record.raw_input.encode("utf-8")).hexdigest()[:16]
    return f"{base}.pdf"


def sanitize_filename(text: str) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text
