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
)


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


class ArxivResolutionMixin:
    def resolve_arxiv_record(
        self,
        *,
        arxiv_id: str,
        fallback_title: str = "",
        fallback_year: str = "",
        fallback_venue: str = "",
    ) -> Resolution:
        """
        【arXiv 智能流转机制】：
        不仅是简单地下载 arXiv 版本。它会去请求 arXiv 的 abs 页面，提取 Meta 数据，
        检查论文是否已经有了正式发表的 DOI 或已知的期刊会议记录。
        如果有，它会优先将请求“重定向”回官方会议链路或 DOI 回退链；如果失败，最后才老老实实下载 arXiv 预印本。
        """
        title = fallback_title
        year = fallback_year
        venue = fallback_venue
        detail = ""

        try:
            response = self.request(
                "GET",
                f"https://arxiv.org/abs/{arxiv_id}",
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            # 先读 arXiv abs 页元数据，把 title/year/venue/doi 尽量补全。
            metadata = extract_html_metadata(base_url=str(response.url), text=response.text)
            title = metadata.get("title") or title
            year = metadata.get("year") or year
            venue = metadata.get("venue") or venue

            # arXiv 页面如果已经暴露 venue/year，优先回到官方 proceedings 通道。
            official = self.resolve_official_venue_pdf(title=title, year=year, venue=venue)
            if official:
                official.method = f"arxiv_official->{official.method}"
                return official

            doi = metadata.get("doi", "")
            if is_arxiv_doi(doi):
                doi = ""
            if doi:
                # 有正式发表 DOI 时，把后续解析权交回 DOI 回退链。
                resolved = self.resolve_from_doi(
                    doi=doi,
                    fallback_title=title,
                    fallback_year=year,
                    fallback_venue=venue,
                )
                if resolved.status == "resolved":
                    resolved.method = f"arxiv_published->{resolved.method}"
                    return resolved
                detail = f"found DOI {doi}, but no open published PDF was available"
            elif title:
                # 没有 DOI 时，只能靠标题反查是否已有正式发表记录。
                published = self.lookup_published_title_candidate(
                    title,
                    fallback_year=year,
                )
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
                            f"found published DOI {published['doi']}, "
                            "but no open published PDF was available"
                        )
                    else:
                        detail = "found a published record, but could not resolve its DOI"
        except Exception as exc:  # noqa: BLE001
            detail = f"arXiv metadata lookup failed, falling back to arXiv PDF: {exc}"

        # 只有正式发表版找不到开放 PDF 时，才真正退回 arXiv 预印本。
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
        # 根据会议/期刊来源分发到对应官网解析器，命中率通常高于通用搜索。
        if venue_code in {"CVPR", "ICCV", "ECCV", "WACV"} and year:
            return self.resolve_cvf_official_pdf(
                title=title,
                year=year,
                venue_code=venue_code,
            )
        if venue_code == "NeurIPS":
            return self.resolve_neurips_official_pdf(title=title, year=year)
        if venue_code == "ACMMM":
            # ACMMM 目前没有稳定官网解析器，留给通用搜索链处理。
            return None
        if venue_code in {"ACL", "EMNLP", "NAACL", "EACL", "COLING", "TACL"}:
            return self.resolve_acl_anthology_pdf(title=title)
        if venue_code in {"ICLR", "TMLR"}:
            return self.resolve_openreview_pdf(title=title)
        if venue_code in {"ICML", "AISTATS", "CoRL", "UAI", "COLT"}:
            return self.resolve_pmlr_official_pdf(
                title=title,
                year=year,
                venue_code=venue_code,
            )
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
            response = self.request(
                "GET",
                index_url,
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            tree = html.fromstring(response.text)
        except Exception:
            return None

        pages = [index_url]
        for href in tree.xpath("//a[contains(@href, 'day=')]/@href"):
            pages.append(urljoin(index_url, href))

        best_match: tuple[float, str] | None = None
        # CVF 年会目录常按 day 分页，这里逐页扫描并保留相似度最高的候选。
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
            page_match = _pick_best_link(page_tree, base_url=page_url, title=title)
            if page_match and (best_match is None or page_match[0] > best_match[0]):
                best_match = page_match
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
            year=year,
            venue=venue_code,
            source="cvf_openaccess",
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
    ) -> Resolution | None:
        search_url = "https://aclanthology.org/search/"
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
        return Resolution(
            status="resolved",
            method="official_acl",
            pdf_url=landing_url.rstrip("/") + ".pdf",
            landing_url=landing_url,
            title=title,
            source="acl_anthology",
        )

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
            allow_link=lambda href, _: bool(re.match(r"^/v\d+/\w+\.html$", href)),
        )
        if not best_match:
            return None

        landing_url = best_match[1]
        parsed_path = urlparse(landing_url).path
        match = re.match(r"^(/v\d+/)(\w+)\.html$", parsed_path)
        if match:
            pdf_url = (
                f"https://proceedings.mlr.press{match.group(1)}"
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
        if not year:
            return None
        index_url = f"https://www.ijcai.org/proceedings/{year}/"
        try:
            response = self.request(
                "GET",
                index_url,
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            tree = html.fromstring(response.text)
        except Exception:
            return None

        best_match = _pick_best_link(
            tree,
            base_url=index_url,
            title=title,
            allow_link=lambda href, _: href.endswith(".pdf"),
        )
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


__all__ = ["ArxivResolutionMixin", "VenueResolutionMixin"]
