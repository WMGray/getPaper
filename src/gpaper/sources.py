"""arXiv and official venue resolution strategies."""

from __future__ import annotations

import re
from typing import Callable
from urllib.parse import urljoin, urlparse

from lxml import html

from .common import (
    Resolution,
    extract_html_metadata,
    is_arxiv_doi,
    is_published_candidate,
    normalize_title,
    normalize_venue_hint,
    title_similarity,
    unique_keep_order,
    venue_code_to_source_family,
)

ACL_PAPER_PATH_RE = re.compile(r"^/\d{4}\.[a-z0-9.-]+\.\d+/?$", re.I)
AAAI_ARTICLE_VIEW_PATH_RE = re.compile(r"^/index\.php/AAAI/article/view/\d+/?$", re.I)


def _pick_best_link(
    tree: html.HtmlElement,
    *,
    base_url: str,
    title: str,
    allow_link: Callable[[str, str], bool] | None = None,
) -> tuple[float, str] | None:
    target_title = normalize_title(title)
    best_match: tuple[float, str] | None = None
    for node in tree.xpath("//a[@href]"):
        href = (node.get("href") or "").strip()
        text_value = " ".join(node.xpath(".//text()")).strip()
        if not href or not text_value:
            continue
        if allow_link and not allow_link(href, text_value):
            continue
        score = title_similarity(target_title, normalize_title(text_value))
        # 阈值故意设高一些，宁可漏掉边缘匹配，也不要把相似论文误判成目标。
        if score < 0.92:
            continue
        landing_url = href if href.startswith("http") else urljoin(base_url, href)
        if best_match is None or score > best_match[0]:
            best_match = (score, landing_url)
        if score >= 0.97:
            break
    return best_match


def _candidate_years_for_venue(*, year: str, venue_code: str) -> list[str]:
    normalized_year = year.strip()
    if not normalized_year:
        return []
    if not re.fullmatch(r"\d{4}", normalized_year):
        return [normalized_year]

    base_year = int(normalized_year)
    candidates: list[str] = []
    for offset in (0, 1, -1):
        candidate = base_year + offset
        if candidate < 1990 or candidate > 2100:
            continue
        if venue_code == "ECCV" and candidate % 2 != 0:
            continue
        if venue_code == "ICCV" and candidate % 2 == 0:
            continue
        candidates.append(str(candidate))
    return unique_keep_order(candidates)


def _normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


class ArxivResolutionMixin:
    def resolve_arxiv_record(
        self,
        *,
        arxiv_id: str,
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
    ) -> Resolution:
        """arXiv 主链：S2(arXiv ID) -> DOI/官方渠道 -> arXiv PDF 兜底。"""
        title = fallback_title
        year = fallback_year
        venue = fallback_venue
        detail = ""
        trace = [f"arxiv_detail: id={arxiv_id}"]

        # 1) 先通过 arXiv ID 查询 S2 元信息。
        s2_data = self.query_semantic_scholar_paper_by_arxiv_id(arxiv_id)
        if s2_data:
            external_ids = s2_data.get("externalIds") or {}
            title = s2_data.get("title") or title
            year = str(s2_data.get("year") or year or "")
            venue = s2_data.get("venue") or venue
            doi = external_ids.get("DOI") or ""
            if is_arxiv_doi(doi):
                doi = ""
            trace.append(
                (
                    "arxiv_step: s2_detail -> hit "
                    f"(year={year or '-'}, venue={venue or '-'}, doi={doi or '-'})"
                )
            )

            official = self.resolve_official_venue_pdf(
                title=title,
                year=year,
                venue=venue,
            )
            if official:
                official.method = f"arxiv_s2_official->{official.method}"
                official.probe_trace = [*trace, *official.probe_trace]
                return official

            # 2) 若 S2 给出 DOI，则正式发表版本后续流程同 DOI 主链。
            if doi:
                resolved = self.resolve_from_doi(
                    doi=doi,
                    fallback_title=title,
                    fallback_year=year,
                    fallback_venue=venue,
                )
                if resolved.status == "resolved" and resolved.pdf_url:
                    resolved.method = f"arxiv_s2_published->{resolved.method}"
                    resolved.probe_trace = [*trace, *resolved.probe_trace]
                    return resolved
                detail = f"found published DOI {doi}, but no open published PDF was available"
                trace.append("arxiv_step: doi_flow -> no_open_pdf")

        if not s2_data:
            # 若 S2 没命中，再回退到 arXiv abs 页补元信息。
            try:
                response = self.request(
                    "GET",
                    f"https://arxiv.org/abs/{arxiv_id}",
                    accept="text/html,application/xhtml+xml,*/*;q=0.8",
                )
                metadata = extract_html_metadata(base_url=str(response.url), text=response.text)
                title = metadata.get("title") or title
                year = metadata.get("year") or year
                venue = metadata.get("venue") or venue
                doi = metadata.get("doi", "")
                if is_arxiv_doi(doi):
                    doi = ""
                trace.append(
                    (
                        "arxiv_step: arxiv_abs_fallback -> hit "
                        f"(year={year or '-'}, venue={venue or '-'}, doi={doi or '-'})"
                    )
                )
                official = self.resolve_official_venue_pdf(
                    title=title,
                    year=year,
                    venue=venue,
                )
                if official:
                    official.method = f"arxiv_abs_official->{official.method}"
                    official.probe_trace = [*trace, *official.probe_trace]
                    return official
                if doi:
                    resolved = self.resolve_from_doi(
                        doi=doi,
                        fallback_title=title,
                        fallback_year=year,
                        fallback_venue=venue,
                    )
                    if resolved.status == "resolved" and resolved.pdf_url:
                        resolved.method = f"arxiv_abs_published->{resolved.method}"
                        resolved.probe_trace = [*trace, *resolved.probe_trace]
                        return resolved
                    detail = f"found DOI {doi}, but no open published PDF was available"
            except Exception as exc:  # noqa: BLE001
                detail = f"arXiv metadata lookup failed, falling back to arXiv PDF: {exc}"
                trace.append(f"arxiv_step: arxiv_abs_fallback -> error={exc}")

        # 3) 正式发表版本不可用时，最终使用 arXiv PDF 兜底。
        return Resolution(
            status="resolved",
            method="arxiv_fallback",
            pdf_url=f"https://arxiv.org/pdf/{arxiv_id}.pdf",
            title=title,
            year=year,
            venue=venue,
            source="arxiv",
            detail=detail,
            probe_trace=[
                *trace,
                f"arxiv_step: final_fallback -> https://arxiv.org/pdf/{arxiv_id}.pdf",
            ],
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
        # 先把 venue code 映射到 source family，再分发到对应官网解析器。
        source_family = venue_code_to_source_family(venue_code)
        if source_family == "cvf" and year:
            return self.resolve_cvf_official_pdf(
                title=title,
                year=year,
                venue_code=venue_code,
            )
        if source_family == "ecva":
            return self.resolve_eccv_official_pdf(title=title, year=year)
        if source_family == "neurips":
            return self.resolve_neurips_official_pdf(title=title, year=year)
        if venue_code == "ACMMM":
            # ACMMM 目前没有稳定官网解析器，留给通用搜索链处理。
            return None
        if source_family == "acl":
            return self.resolve_acl_anthology_pdf(
                title=title,
                year=year,
                venue_code=venue_code,
            )
        if source_family == "openreview":
            return self.resolve_openreview_pdf(title=title)
        if source_family == "pmlr":
            return self.resolve_pmlr_official_pdf(
                title=title,
                year=year,
                venue_code=venue_code,
            )
        if source_family == "aaai":
            return self.resolve_aaai_official_pdf(title=title, year=year)
        if source_family == "ijcai":
            return self.resolve_ijcai_official_pdf(title=title, year=year)
        return None

    def resolve_cvf_official_pdf(
        self,
        *,
        title: str,
        year: str,
        venue_code: str,
    ) -> Resolution | None:
        best_match: tuple[float, str] | None = None
        matched_year = year
        for candidate_year in _candidate_years_for_venue(
            year=year,
            venue_code=venue_code,
        ):
            index_url = f"https://openaccess.thecvf.com/{venue_code}{candidate_year}"
            try:
                response = self.request(
                    "GET",
                    index_url,
                    accept="text/html,application/xhtml+xml,*/*;q=0.8",
                )
                tree = html.fromstring(response.text)
            except Exception:
                continue

            pages = [index_url]
            for href in tree.xpath("//a[contains(@href, 'day=')]/@href"):
                pages.append(urljoin(index_url, href))

            for page_url in unique_keep_order(pages):
                try:
                    page_response = self.request(
                        "GET",
                        page_url,
                        accept="text/html,application/xhtml+xml,*/*;q=0.8",
                    )
                    page_tree = html.fromstring(page_response.text)
                except Exception:
                    continue
                page_match = _pick_best_link(
                    page_tree,
                    base_url=page_url,
                    title=title,
                )
                if page_match and (
                    best_match is None or page_match[0] > best_match[0]
                ):
                    best_match = page_match
                    matched_year = candidate_year
                if best_match and best_match[0] >= 0.97:
                    break
            if best_match and best_match[0] >= 0.97:
                break

        if not best_match:
            return None

        landing_url = best_match[1]
        try:
            paper_response = self.request(
                "GET",
                landing_url,
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            paper_meta = extract_html_metadata(
                base_url=str(paper_response.url),
                text=paper_response.text,
            )
            downloadable = self.pick_first_downloadable_pdf_candidate(
                paper_meta.get("pdf_candidates", []),
            )
        except Exception:
            downloadable = None

        if downloadable:
            # 如果 HTML 页面里已经暴露真实 PDF，就直接用站点给出的链接。
            pdf_url = downloadable[0]
        else:
            # 否则按 CVF 固定命名规则自己构造 PDF 地址。
            pdf_url = landing_url.replace("/html/", "/papers/").replace(
                "_paper.html",
                "_paper.pdf",
            )
            if venue_code == "ICCV":
                pdf_url = pdf_url.replace("/content_iccv_", "/content_ICCV_")

        return Resolution(
            status="resolved",
            method="official_cvf",
            pdf_url=pdf_url,
            landing_url=landing_url,
            title=title,
            year=matched_year,
            venue=venue_code,
            source="cvf_openaccess",
        )

    def resolve_eccv_official_pdf(
        self,
        *,
        title: str,
        year: str,
    ) -> Resolution | None:
        papers_url = "https://www.ecva.net/papers.php"
        try:
            response = self.request(
                "GET",
                papers_url,
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            tree = html.fromstring(response.text)
        except Exception:
            return None

        target_title = normalize_title(title)
        candidate_years = set(_candidate_years_for_venue(year=year, venue_code="ECCV"))
        best_match: tuple[float, str, str, str] | None = None
        anchor_nodes = tree.xpath("//a[@href]")
        for index, node in enumerate(anchor_nodes):
            href = (node.get("href") or "").strip()
            text_value = " ".join(node.xpath(".//text()")).strip()
            href_lower = href.lower()
            if (
                not href
                or not text_value
                or "papers/eccv_" not in href_lower
                or "_paper.php" not in href_lower
            ):
                continue

            score = title_similarity(target_title, normalize_title(text_value))
            if score < 0.92:
                continue

            landing_url = href if href.startswith("http") else urljoin(papers_url, href)
            landing_year_match = re.search(r"eccv_(\d{4})", landing_url, re.I)
            landing_year = landing_year_match.group(1) if landing_year_match else ""
            direct_pdf_url = ""
            for nearby_node in anchor_nodes[index + 1 : index + 6]:
                nearby_href = (nearby_node.get("href") or "").strip()
                nearby_text = " ".join(nearby_node.xpath(".//text()")).strip().lower()
                if not nearby_href:
                    continue
                if nearby_text == "pdf" or nearby_href.lower().endswith(".pdf"):
                    direct_pdf_url = (
                        nearby_href
                        if nearby_href.startswith("http")
                        else urljoin(papers_url, nearby_href)
                    )
                    break
            if candidate_years and landing_year in candidate_years:
                score += 0.03
            elif candidate_years and landing_year:
                score -= 0.01
            if direct_pdf_url:
                score += 0.02

            if best_match is None or score > best_match[0]:
                best_match = (score, landing_url, landing_year, direct_pdf_url)
            if score >= 0.99:
                break

        if not best_match:
            return None

        landing_url = best_match[1]
        matched_year = best_match[2] or year
        direct_pdf_url = best_match[3]
        if direct_pdf_url:
            return Resolution(
                status="resolved",
                method="official_eccv",
                pdf_url=direct_pdf_url,
                landing_url=landing_url,
                title=title,
                year=matched_year,
                venue="ECCV",
                source="ecva",
            )

        try:
            paper_response = self.request(
                "GET",
                landing_url,
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            paper_meta = extract_html_metadata(
                base_url=str(paper_response.url),
                text=paper_response.text,
            )
            downloadable = self.pick_first_downloadable_pdf_candidate(
                paper_meta.get("pdf_candidates", []),
            )
        except Exception:
            downloadable = None

        if not downloadable:
            return None

        return Resolution(
            status="resolved",
            method="official_eccv",
            pdf_url=downloadable[0],
            landing_url=landing_url,
            title=title,
            year=matched_year,
            venue="ECCV",
            source="ecva",
        )

    def resolve_neurips_official_pdf(
        self,
        *,
        title: str,
        year: str,
    ) -> Resolution | None:
        search_url = "https://papers.nips.cc/papers/search"
        try:
            response = self.request(
                "GET",
                search_url,
                params={"q": title},
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            tree = html.fromstring(response.text)
        except Exception:
            return None

        best_match = _pick_best_link(tree, base_url=search_url, title=title)
        if not best_match:
            return None

        landing_url = best_match[1]
        # NeurIPS 落地页 URL 可以稳定映射到 Paper PDF 地址。
        pdf_url = landing_url.replace("/hash/", "/file/")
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


class VenueResolutionMixin:
    def resolve_acl_anthology_pdf(
        self,
        *,
        title: str,
        year: str,
        venue_code: str,
    ) -> Resolution | None:
        def allow_acl_link(href: str, *, require_year: bool) -> bool:
            path = urlparse(href).path or href
            lowered_path = path.lower()
            if not ACL_PAPER_PATH_RE.fullmatch(path):
                return False
            if require_year and year and not lowered_path.startswith(f"/{year}."):
                return False
            return venue_code.lower() in lowered_path

        search_url = "https://aclanthology.org/search/"
        candidate_pages = [
            f"https://aclanthology.org/events/{venue_code.lower()}-{candidate_year}/"
            for candidate_year in _candidate_years_for_venue(
                year=year,
                venue_code=venue_code,
            )
        ]
        candidate_pages.append(f"https://aclanthology.org/venues/{venue_code.lower()}/")
        candidate_pages.append(search_url)

        for page_url in unique_keep_order(candidate_pages):
            try:
                params = {"q": title} if page_url == search_url else None
                response = self.request(
                    "GET",
                    page_url,
                    params=params,
                    accept="text/html,application/xhtml+xml,*/*;q=0.8",
                )
                tree = html.fromstring(response.text)
            except Exception:
                continue

            require_year = "/events/" in page_url
            best_match = _pick_best_link(
                tree,
                base_url=str(response.url),
                title=title,
                allow_link=lambda href, _text: allow_acl_link(
                    href,
                    require_year=require_year,
                ),
            )
            if not best_match and page_url == search_url:
                best_match = _pick_best_link(
                    tree,
                    base_url=str(response.url),
                    title=title,
                )
            if not best_match:
                continue

            landing_url = best_match[1]
            return Resolution(
                status="resolved",
                method="official_acl",
                pdf_url=landing_url.rstrip("/") + ".pdf",
                landing_url=landing_url,
                title=title,
                year=year,
                venue=venue_code,
                source="acl_anthology",
            )
        return None

    def resolve_openreview_pdf(
        self,
        *,
        title: str,
    ) -> Resolution | None:
        try:
            response = self.request(
                "GET",
                "https://api.openreview.net/notes",
                params={
                    "content.title": title,
                    "details": "replyCount",
                    "offset": 0,
                    "limit": 5,
                },
                accept="application/json,*/*;q=0.8",
            )
            notes = (response.json() or {}).get("notes") or []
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
        if not best_match:
            return None

        landing_url = best_match[1]
        return Resolution(
            status="resolved",
            method="official_openreview",
            pdf_url=landing_url.replace("/forum?", "/pdf?"),
            landing_url=landing_url,
            title=title,
            source="openreview",
        )

    def resolve_pmlr_official_pdf(
        self,
        *,
        title: str,
        year: str,
        venue_code: str,
    ) -> Resolution | None:
        search_url = "https://proceedings.mlr.press/"
        try:
            response = self.request(
                "GET",
                search_url,
                params={"q": title},
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            tree = html.fromstring(response.text)
        except Exception:
            return None

        best_match = _pick_best_link(
            tree,
            base_url=search_url,
            title=title,
            allow_link=lambda href, _: bool(
                re.match(
                    r"^/?v\d+/[^/]+\.html$",
                    urlparse(href).path or href,
                )
            ),
        )
        if not best_match:
            return None

        landing_url = best_match[1]
        parsed_path = urlparse(landing_url).path
        match = re.match(r"^/?(v\d+/)([^/]+)\.html$", parsed_path)
        if match:
            pdf_url = (
                f"https://proceedings.mlr.press/{match.group(1)}"
                f"{match.group(2)}/{match.group(2)}.pdf"
            )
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
        try:
            response = self.request(
                "GET",
                "https://ojs.aaai.org/index.php/AAAI/search/search",
                params={"query": title, "searchField": "title"},
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            tree = html.fromstring(response.text)
        except Exception:
            return None

        best_match = _pick_best_link(
            tree,
            base_url="https://ojs.aaai.org/",
            title=title,
            allow_link=lambda href, _: "/article/view/" in href,
        )
        if not best_match:
            archive_url = "https://ojs.aaai.org/index.php/AAAI/issue/archive"
            try:
                archive_response = self.request(
                    "GET",
                    archive_url,
                    accept="text/html,application/xhtml+xml,*/*;q=0.8",
                )
                archive_tree = html.fromstring(archive_response.text)
            except Exception:
                return None

            matched_issue_urls: list[str] = []
            fallback_issue_urls: list[str] = []
            year_token = f"AAAI-{year[-2:]}" if year and len(year) == 4 else ""
            for node in archive_tree.xpath("//a[contains(@href, '/issue/view/')]"):
                href = (node.get("href") or "").strip()
                text_value = _normalize_space(" ".join(node.xpath(".//text()")))
                if not href or not text_value:
                    continue
                issue_url = urljoin(str(archive_response.url), href)
                fallback_issue_urls.append(issue_url)
                if year_token and year_token.lower() in text_value.lower():
                    matched_issue_urls.append(issue_url)

            issue_urls = unique_keep_order(matched_issue_urls or fallback_issue_urls)
            for issue_url in issue_urls[:16]:
                try:
                    issue_response = self.request(
                        "GET",
                        issue_url,
                        accept="text/html,application/xhtml+xml,*/*;q=0.8",
                    )
                    issue_tree = html.fromstring(issue_response.text)
                except Exception:
                    continue

                best_match = _pick_best_link(
                    issue_tree,
                    base_url=str(issue_response.url),
                    title=title,
                    allow_link=lambda href, _: bool(
                        AAAI_ARTICLE_VIEW_PATH_RE.fullmatch(urlparse(href).path or href)
                    ),
                )
                if best_match:
                    break
        if not best_match:
            return None

        landing_url = best_match[1]
        try:
            paper_response = self.request(
                "GET",
                landing_url,
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            metadata = extract_html_metadata(
                base_url=str(paper_response.url),
                text=paper_response.text,
            )
            downloadable = self.pick_first_downloadable_pdf_candidate(
                metadata.get("pdf_candidates", []),
            )
        except Exception:
            downloadable = None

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
        candidate_years = _candidate_years_for_venue(year=year, venue_code="IJCAI")
        if not candidate_years:
            return None
        for candidate_year in candidate_years:
            index_url = f"https://www.ijcai.org/proceedings/{candidate_year}/"
            try:
                response = self.request(
                    "GET",
                    index_url,
                    accept="text/html,application/xhtml+xml,*/*;q=0.8",
                )
                tree = html.fromstring(response.text)
            except Exception:
                continue

            best_match = _pick_best_link(
                tree,
                base_url=index_url,
                title=title,
                allow_link=lambda href, _: href.endswith(".pdf"),
            )
            if not best_match:
                continue

            return Resolution(
                status="resolved",
                method="official_ijcai",
                pdf_url=best_match[1],
                landing_url=index_url,
                title=title,
                year=candidate_year,
                venue="IJCAI",
                source="ijcai",
            )
        return None


__all__ = ["ArxivResolutionMixin", "VenueResolutionMixin"]
