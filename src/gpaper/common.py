"""Shared models, constants, retry helpers, and text utilities."""

from __future__ import annotations

import difflib
import hashlib
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse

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

DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+\b", re.I)
ARXIV_ID_RE = re.compile(r"\b\d{4}\.\d{4,5}(?:v\d+)?\b", re.I)
SEMANTIC_SCHOLAR_PAPER_ID_RE = re.compile(r"\b[a-f0-9]{40}\b", re.I)
URL_RE = re.compile(r"^https?://", re.I)

BLOCKED_DOMAINS = (
    "sci-hub.",
    "libgen.",
    "annas-archive.",
    "z-lib.",
)
LOW_CONFIDENCE_DOI_PREFIXES = ("10.65215/",)
VENUE_ALIASES: dict[str, tuple[str, ...]] = {
    "CVPR": (
        "cvpr",
        "conference on computer vision and pattern recognition",
        "computer vision and pattern recognition conference",
        "computer vision and pattern recognition",
    ),
    "ICCV": (
        "iccv",
        "international conference on computer vision",
    ),
    "ECCV": (
        "eccv",
        "european conference on computer vision",
    ),
    "WACV": (
        "wacv",
        "winter conference on applications of computer vision",
        "workshop winter conference on applications of computer vision",
    ),
    "NeurIPS": (
        "neurips",
        "nips",
        "conference on neural information processing systems",
        "neural information processing systems",
        "advances in neural information processing systems",
    ),
    "ACL": (
        "acl",
        "annual meeting of the association for computational linguistics",
        "findings of acl",
        "findings of the association for computational linguistics",
    ),
    "EMNLP": (
        "emnlp",
        "empirical methods in natural language processing",
        "findings of emnlp",
        "findings of the association for computational linguistics emnlp",
    ),
    "NAACL": (
        "naacl",
        "north american chapter of the association for computational linguistics",
        "findings of the association for computational linguistics naacl",
    ),
    "EACL": (
        "eacl",
        "european chapter of the association for computational linguistics",
        "findings of the association for computational linguistics eacl",
    ),
    "COLING": (
        "coling",
        "international conference on computational linguistics",
    ),
    "TACL": (
        "tacl",
        "transactions of the association for computational linguistics",
    ),
    "ICLR": (
        "iclr",
        "international conference on learning representations",
    ),
    "TMLR": (
        "tmlr",
        "transactions on machine learning research",
    ),
    "ACMMM": (
        "acmmm",
        "acm multimedia",
        "acm international conference on multimedia",
    ),
    "ICML": (
        "icml",
        "international conference on machine learning",
    ),
    "AISTATS": (
        "aistats",
        "international conference on artificial intelligence and statistics",
        "artificial intelligence and statistics",
    ),
    "CoRL": (
        "corl",
        "conference on robot learning",
    ),
    "UAI": (
        "uai",
        "conference on uncertainty in artificial intelligence",
        "uncertainty in artificial intelligence",
    ),
    "COLT": (
        "colt",
        "conference on learning theory",
    ),
    "AAAI": (
        "aaai",
        "aaai conference on artificial intelligence",
    ),
    "IJCAI": (
        "ijcai",
        "international joint conference on artificial intelligence",
    ),
}

VENUE_SOURCE_FAMILIES = {
    "CVPR": "cvf",
    "ICCV": "cvf",
    "ECCV": "ecva",
    "WACV": "cvf",
    "NeurIPS": "neurips",
    "ACL": "acl",
    "EMNLP": "acl",
    "NAACL": "acl",
    "EACL": "acl",
    "COLING": "acl",
    "TACL": "acl",
    "ICLR": "openreview",
    "TMLR": "openreview",
    "ICML": "pmlr",
    "AISTATS": "pmlr",
    "CoRL": "pmlr",
    "UAI": "pmlr",
    "COLT": "pmlr",
    "AAAI": "aaai",
    "IJCAI": "ijcai",
    "ACMMM": "acm",
}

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


def pick_user_agent() -> str:
    return random.choice(USER_AGENTS)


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
    probe_trace: list[str] = field(default_factory=list)


def sleep_with_backoff(base_wait: int, attempt: int) -> None:
    time.sleep(max(1, base_wait) * attempt)


def sleep_for_rate_limit(base_wait: int, reason: str, attempt: int) -> None:
    wait_seconds = max(1, base_wait) * attempt
    print(f"[rate_limited] {reason}; retrying in {wait_seconds}s")
    time.sleep(wait_seconds)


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


def is_semanticscholar_url(text: str) -> bool:
    return urlparse(text.strip()).netloc.lower().endswith("semanticscholar.org")


def extract_semanticscholar_paper_id(text: str) -> str:
    parsed = urlparse(text.strip())
    if not parsed.netloc.lower().endswith("semanticscholar.org"):
        return ""
    path_parts = [segment for segment in parsed.path.split("/") if segment]
    for part in reversed(path_parts):
        match = SEMANTIC_SCHOLAR_PAPER_ID_RE.fullmatch(part)
        if match:
            return match.group(0).lower()
    match = SEMANTIC_SCHOLAR_PAPER_ID_RE.search(parsed.path)
    return match.group(0).lower() if match else ""


def build_semanticscholar_reader_url(paper_id: str) -> str:
    normalized = paper_id.strip().lower()
    if not SEMANTIC_SCHOLAR_PAPER_ID_RE.fullmatch(normalized):
        return ""
    return f"https://www.semanticscholar.org/reader/{normalized}"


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
    return (
        text.strip()
        .rstrip(").,; ")
        .replace("https://doi.org/", "")
        .replace("http://doi.org/", "")
    )


def is_low_confidence_doi(doi: str) -> bool:
    normalized = normalize_doi_url(doi).lower()
    return any(normalized.startswith(prefix) for prefix in LOW_CONFIDENCE_DOI_PREFIXES)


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


def normalize_venue_text(text: str) -> str:
    """统一标准化 venue 文本：转小写、去年份、常见分隔符转空格。"""
    normalized = (text or "").lower()
    normalized = re.sub(r"\b(19|20)\d{2}\b", " ", normalized)
    normalized = re.sub(r"[/\\\-&:()]+", " ", normalized)
    normalized = re.sub(r"\bproceedings of the\b", " ", normalized)
    normalized = re.sub(r"\bieee\s*/?\s*cvf\b", "ieee cvf", normalized)
    normalized = re.sub(r"\bworkshop\s+winter\b", "winter", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized


def _venue_alias_matches(normalized: str, alias: str) -> bool:
    if not normalized or not alias:
        return False
    if " " not in alias:
        return alias in normalized.split()
    return alias in normalized


def normalize_venue_hint(text: str) -> str:
    normalized = normalize_venue_text(text)
    best_code = ""
    best_alias_length = -1
    for code, aliases in VENUE_ALIASES.items():
        for alias in aliases:
            if not _venue_alias_matches(normalized, alias):
                continue
            alias_length = len(alias)
            if alias_length > best_alias_length:
                best_code = code
                best_alias_length = alias_length
    return best_code


def venue_code_to_source_family(code: str) -> str:
    return VENUE_SOURCE_FAMILIES.get(code, "")


def infer_venue_hint_from_doi(doi: str) -> str:
    """从 DOI 字符串里补会议 hint，兜底官方渠道匹配。"""
    lowered = normalize_doi_url(doi).lower()
    venue_tokens = (
        ("wacv", "WACV"),
        ("cvpr", "CVPR"),
        ("iccv", "ICCV"),
        ("eccv", "ECCV"),
        ("neurips", "NeurIPS"),
        ("nips", "NeurIPS"),
        ("emnlp", "EMNLP"),
        ("naacl", "NAACL"),
        ("eacl", "EACL"),
        ("tacl", "TACL"),
        ("acl", "ACL"),
        ("coling", "COLING"),
        ("iclr", "ICLR"),
        ("tmlr", "TMLR"),
        ("icml", "ICML"),
        ("aistats", "AISTATS"),
        ("corl", "CoRL"),
        ("uai", "UAI"),
        ("colt", "COLT"),
        ("aaai", "AAAI"),
        ("ijcai", "IJCAI"),
        ("acmmm", "ACMMM"),
    )
    for token, venue_code in venue_tokens:
        if token in lowered:
            return venue_code
    return ""


def is_published_candidate(candidate: dict[str, str]) -> bool:
    venue = normalize_title(candidate.get("venue", ""))
    doi = candidate.get("doi", "")
    if doi and not is_arxiv_doi(doi) and not is_low_confidence_doi(doi):
        return True
    return bool(venue and "arxiv" not in venue)


def extract_html_metadata(*, base_url: str, text: str) -> dict[str, Any]:
    metadata: dict[str, Any] = {"pdf_candidates": []}
    try:
        tree = html.fromstring(text)
    except Exception:  # noqa: BLE001
        return metadata

    meta_values: dict[str, str] = {}
    # 先统一收集页面里常见的 meta 键值，再按优先级挑 title/year/venue/doi。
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

    # title 优先使用学术站点常见的 citation/dc/og 系列字段。
    for key in ("citation_title", "dc.title", "og:title", "twitter:title"):
        if meta_values.get(key):
            metadata["title"] = meta_values[key]
            break

    # year 只保留年份部分，避免把完整日期格式带到后续匹配。
    for key in ("citation_publication_date", "dc.date", "article:published_time"):
        year = extract_year(meta_values.get(key, ""))
        if year:
            metadata["year"] = year
            break

    # venue 主要看期刊名、会议名这类更稳定的字段。
    for key in (
        "citation_journal_title",
        "citation_conference_title",
        "prism.publicationname",
    ):
        if meta_values.get(key):
            metadata["venue"] = meta_values[key]
            break

    # DOI 可能藏在多个不同规范里，这里按常见字段顺序逐个尝试。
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
        # 某些站点不会把 DOI 放进标准 meta，这里回退到正文文本做一次兜底提取。
        body_text = " ".join(tree.xpath("//body//text()")[:1000])
        doi = extract_doi(body_text)
        if doi:
            metadata["doi"] = doi

    pdf_candidates: list[str] = []
    # 第一批候选来自 meta 里显式声明的 PDF 地址。
    for key in (
        "citation_pdf_url",
        "pdf_url",
        "eprints.document_url",
        "wkhealth_pdf_url",
        "og:pdf",
    ):
        content = meta_values.get(key, "")
        if content:
            pdf_candidates.append(urljoin(base_url, content))

    # 第二批候选来自 `<link>` 标签，常见于站点头部资源声明。
    for node in tree.xpath("//link[@href]"):
        href = (node.get("href") or "").strip()
        rel = " ".join(
            node.get("rel", [])
            if isinstance(node.get("rel"), list)
            else [node.get("rel", "")]
        ).lower()
        typ = (node.get("type") or "").lower()
        if href and ("application/pdf" in typ or ".pdf" in href.lower() or "pdf" in rel):
            pdf_candidates.append(urljoin(base_url, href))

    # 第三批候选来自正文 `<a>` 标签，兼容“Download PDF”按钮类入口。
    for node in tree.xpath("//a[@href]"):
        href = (node.get("href") or "").strip()
        text_value = " ".join(node.xpath(".//text()")).strip().lower()
        href_lower = href.lower()
        if href and (
            href_lower.endswith(".pdf")
            or "/pdf/" in href_lower
            or href_lower.endswith("/pdf")
            or "download pdf" in text_value
            or "view pdf" in text_value
            or text_value == "pdf"
        ):
            pdf_candidates.append(urljoin(base_url, href))

    # 统一转绝对地址并去重，后续的下载探测只处理这一份候选集。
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
    normalized_query = normalize_title(query)
    ranked: list[tuple[float, dict[str, str]]] = []
    # 标题相似度是主信号，年份、venue 和是否自带 PDF 只做轻量加权。
    for item in candidates:
        title = item.get("title", "")
        if not title:
            continue
        score = title_similarity(normalized_query, normalize_title(title))
        if fallback_year and item.get("year") == fallback_year:
            score += 0.08
        if (
            fallback_venue
            and normalize_title(fallback_venue)
            and normalize_title(fallback_venue) in normalize_title(item.get("venue", ""))
        ):
            score += 0.05
        if item.get("pdf_url"):
            score += 0.03
        ranked.append((score, item))
    if not ranked:
        return None
    # 先按综合分排序，再用最低阈值过滤掉明显不靠谱的匹配。
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    if ranked[0][0] < 0.72:
        return None
    return ranked[0][1]


def normalize_title(text: str) -> str:
    normalized = text.lower()
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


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
    title = resolved.title or record.title or record.raw_input
    title = sanitize_filename(title)
    suffix_parts: list[str] = []
    if resolved.year or record.year:
        # year 放在后缀里，既保留可读性，也减少标题过长时的信息损失。
        suffix_parts.append(resolved.year or record.year)
    doi = resolved.doi or extract_doi(record.raw_input)
    if doi:
        # DOI 作为更强的唯一标识，适合拼进文件名后缀。
        suffix_parts.append(doi.replace("/", "_"))
    if not title:
        title = f"paper_{record.index:03d}"
    # 文件名尽量稳定且可读：优先标题，再拼接 year/doi，最后才退回哈希。
    base = title[:120].rstrip(" .")
    if suffix_parts:
        suffix = "__".join(
            sanitize_filename(part)[:40]
            for part in suffix_parts
            if part
        )
        if suffix:
            base = f"{base}__{suffix}"
    if not base:
        base = hashlib.sha1(record.raw_input.encode("utf-8")).hexdigest()[:16]
    return f"{base}.pdf"


def sanitize_filename(text: str) -> str:
    normalized = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text)
    normalized = re.sub(r"\s+", " ", normalized).strip(" .")
    return normalized


__all__ = [
    "ARXIV_ID_RE",
    "BLOCKED_DOMAINS",
    "DOI_RE",
    "ERROR_ALL_FALLBACKS_EXHAUSTED",
    "ERROR_DOI_CYCLE_GUARD",
    "ERROR_DOI_FALLBACK_FAILED",
    "ERROR_DOWNLOAD_BLOCKED_DOMAIN",
    "ERROR_DOWNLOAD_CONTENT_NOT_PDF",
    "ERROR_DOWNLOAD_FILE_TOO_SMALL",
    "ERROR_DOWNLOAD_REQUEST_FAILED",
    "ERROR_LANDING_PAGE_CYCLE_GUARD",
    "ERROR_LANDING_PAGE_FETCH_FAILED",
    "ERROR_LANDING_PAGE_NO_PDF_OR_DOI",
    "ERROR_NONE",
    "ERROR_TITLE_QUERY_EMPTY",
    "ERROR_TITLE_SEARCH_FAILED",
    "LOW_CONFIDENCE_DOI_PREFIXES",
    "Record",
    "Resolution",
    "USER_AGENT",
    "USER_AGENTS",
    "build_output_filename",
    "build_semanticscholar_reader_url",
    "extract_arxiv_id",
    "extract_crossref_year",
    "extract_doi",
    "extract_html_metadata",
    "extract_semanticscholar_paper_id",
    "extract_year",
    "first_non_empty",
    "first_or_empty",
    "is_arxiv_doi",
    "is_arxiv_url",
    "is_http_url",
    "is_low_confidence_doi",
    "is_probable_pdf_url",
    "is_published_candidate",
    "is_semanticscholar_url",
    "is_url",
    "normalize_doi_url",
    "normalize_title",
    "normalize_venue_hint",
    "pick_best_title_candidate",
    "pick_user_agent",
    "sanitize_filename",
    "sleep_for_rate_limit",
    "sleep_with_backoff",
    "title_similarity",
    "unique_keep_order",
]
