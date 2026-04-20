"""CLI entry point and runtime configuration assembly."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from . import resolver as resolver_mod
from .common import Record, Resolution
from .downloader import Downloader


def parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def load_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}

    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key:
            values[key] = value
    return values


def get_config_value(env_values: dict[str, str], key: str, default: str = "") -> str:
    """环境变量优先于 `.env`，最后回退到默认值。"""
    return os.environ.get(key, env_values.get(key, default))


def build_runtime_args(cli_args: argparse.Namespace) -> argparse.Namespace:
    """
    【配置项智能合并逻辑】：
    将命令行参数 (CLI)、本地 `.env` 环境变量文件以及系统环境变量进行智能合并。
    优先级机制：环境变量 (os.environ) > 命令行参数 > .env 文件 > 默认值。
    """
    env_path = Path(cli_args.env_file).resolve()
    env_values = load_env_file(env_path)
    output_dir = cli_args.output_dir or get_config_value(
        env_values,
        "EXTRACT_REFS_OUTPUT_DIR",
        "./data",
    )
    return argparse.Namespace(
        url=getattr(cli_args, "url", ""),
        doi=getattr(cli_args, "doi", ""),
        name=getattr(cli_args, "name", ""),
        title=getattr(cli_args, "title", ""),
        year=getattr(cli_args, "year", ""),
        venue=getattr(cli_args, "venue", ""),
        env_file=str(env_path),
        output_dir=output_dir,
        email=get_config_value(env_values, "EXTRACT_REFS_EMAIL", ""),
        s2_api_key=get_config_value(env_values, "EXTRACT_REFS_S2_API_KEY", ""),
        openalex_api_key=get_config_value(
            env_values, "EXTRACT_REFS_OPENALEX_API_KEY", ""
        ),
        timeout=int(get_config_value(env_values, "EXTRACT_REFS_TIMEOUT", "30")),
        retries=int(get_config_value(env_values, "EXTRACT_REFS_RETRIES", "2")),
        retry_wait=int(get_config_value(env_values, "EXTRACT_REFS_RETRY_WAIT", "2")),
        rate_limit_wait=int(
            get_config_value(env_values, "EXTRACT_REFS_RATE_LIMIT_WAIT", "20")
        ),
        min_pdf_size=int(
            get_config_value(env_values, "EXTRACT_REFS_MIN_PDF_SIZE", "4096")
        ),
        overwrite=bool(
            cli_args.overwrite
            or parse_bool(
                get_config_value(env_values, "EXTRACT_REFS_OVERWRITE", "false")
            )
        ),
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Resolve paper references and download PDFs."
    )
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--url", help="Paper URL, landing page, or PDF URL.")
    source_group.add_argument("--doi", help="Paper DOI.")
    source_group.add_argument("--name", help="Paper title.")

    parser.add_argument("--title", default="", help="Optional title override.")
    parser.add_argument("--year", default="", help="Optional year hint.")
    parser.add_argument("--venue", default="", help="Optional venue hint.")
    parser.add_argument("--env-file", default=".env", help="Environment file path.")
    parser.add_argument("--output-dir", default="", help="Output directory override.")
    parser.add_argument(
        "--overwrite", action="store_true", help="Overwrite existing PDF."
    )
    return parser.parse_args()


def pick_input_value(args: argparse.Namespace) -> tuple[str, str]:
    if args.url:
        return args.url, args.title or ""
    if args.doi:
        return args.doi, args.title or ""
    return args.name, args.title or args.name


def build_resolution_from_row(row: resolver_mod.ResolveRow) -> Resolution:
    return Resolution(
        status="resolved",
        method=row.resolve_method,
        pdf_url=row.pdf_url,
        landing_url=row.landing_url,
        doi=row.doi,
        title=row.title,
        year=row.year,
        venue=row.venue,
        source=row.source,
        detail=row.detail,
        error_code=row.error_code,
        probe_trace=list(row.probe_trace),
    )


def translate_status(status: str) -> str:
    mapping = {
        resolver_mod.STATUS_READY: "可直接下载",
        resolver_mod.STATUS_MANUAL: "需人工处理",
        resolver_mod.STATUS_NOT_FOUND: "未找到公开版本",
        resolver_mod.STATUS_RATE_LIMITED: "触发限流",
    }
    return mapping.get(status, status)


def translate_reason(row: resolver_mod.ResolveRow) -> str:
    detail = row.detail or ""
    error_code = row.error_code or ""

    if row.status == resolver_mod.STATUS_READY and not detail:
        if row.source == "semantic_scholar":
            return "已通过 Semantic Scholar 自动探测到可下载 PDF"
        if row.source == "arxiv" and row.venue:
            return "已补全发表信息，当前返回可公开下载的 arXiv 版本"
        return "已定位到可公开下载的 PDF"

    if "fell back to arxiv version" in detail:
        return "正式出版源不可直接公开获取，已自动回退到 arXiv 公开版"

    if "identified paper" in detail.lower():
        return "已识别论文元信息，但未找到可公开下载的 PDF"

    # 针对常见的核心报错代码进行友好中文翻译
    if error_code == "restricted_publisher_no_open_pdf":
        return "已识别为正式出版源，但未找到可公开下载的 PDF (可能被付费墙锁定)"
    if error_code == "all_fallbacks_exhausted":
        return "尝试了所有回退策略，未能定位到有效的公开 PDF"
    if "429" in detail or "rate limit" in detail.lower():
        return "请求过于频繁，已被目标网站临时限流"
    if "forbidden" in detail.lower() or "403" in detail:
        return "目标服务器拒绝访问 (Forbidden)"
    return detail or "未知原因"


def print_formatted_summary(row: resolver_mod.ResolveRow, args: argparse.Namespace) -> None:
    input_label = "输入(url)"
    if args.doi:
        input_label = "输入(doi)"
    elif args.name:
        input_label = "输入(title)"

    print("\n[gpaper] 论文解析结果\n")
    print(f"{input_label.ljust(12)}: {row.raw_input}")
    print(f"{'标题'.ljust(12)}: {row.title}")
    print(f"{'DOI'.ljust(14)}: {row.doi or '-'}")
    print(f"{'年份'.ljust(12)}: {row.year or '-'}")
    print(f"{'期刊/会议'.ljust(10)}: {row.venue or '-'}")
    print(f"{'元数据来源'.ljust(10)}: {row.metadata_source or '-'}")
    print(f"{'置信度'.ljust(11)}: {row.metadata_confidence or '-'}")
    print("")
    print(f"{'状态'.ljust(12)}: {translate_status(row.status)}")
    print(f"{'原因'.ljust(12)}: {translate_reason(row)}")
    print(f"{'错误码'.ljust(11)}: {row.error_code or '-'}")
    print(f"{'下载链接'.ljust(10)}: {row.pdf_url or '-'}")
    if row.probe_trace:
        print("")
        print("探针链路:")
        for index, step in enumerate(row.probe_trace, start=1):
            print(f"  {index}. {step}")
    print("")


def print_manual_message(
    row: resolver_mod.ResolveRow,
    detail: str | None = None,
    error_code: str | None = None,
) -> None:
    reason = detail or row.detail or "no downloadable PDF found"
    final_error_code = error_code or row.error_code
    reason_text = f"[{final_error_code}] {reason}" if final_error_code else reason
    # 如果已经有了结构化打印，这里可以保持精简或仅在出错时最后提示一下
    if not final_error_code:
        print(f"[{row.index}] manual step required: {reason_text}")


def main() -> int:
    """
    【主流程流转】：整个 CLI 工具的入口。
    1. 解析并合并系统配置（CLI + .env）。
    2. 将用户输入组装成标准化的 Record 对象。
    3. 关键设计：实例化 Downloader 和 Resolver。这两者共用同一个 requests.Session，
       这能够完美复用 TCP 连接池，并继承在落地页解析阶段可能获得的 Cookie 及授权信息，大幅提高下载成功率。
    4. 根据解析返回的 ResolverRow 状态，决定执行最终下载或是返回人工处理建议。
    """
    cli_args = parse_args()
    args = build_runtime_args(cli_args)
    output_dir = Path(args.output_dir).resolve()
    value, title = pick_input_value(args)

    record = Record(
        index=1,
        raw_input=value,
        title=title,
        year=args.year,
        venue=args.venue,
    )
    downloader = Downloader(args)
    resolver = resolver_mod.Resolver(args, downloader=downloader)
    
    # 执行解析
    row = resolver.resolve(record, output_dir)
    
    # 【关键修改】：打印结构化的中文摘要，而非 JSON 全量 dump
    print_formatted_summary(row, cli_args)

    success = 0
    skipped = 0
    manual = 0

    if row.status == resolver_mod.STATUS_READY:
        resolved = build_resolution_from_row(row)
        result = downloader.download_pdf(record, resolved, output_dir)
        if result.get("status") == "downloaded":
            success += 1
            print(f"[{row.index}] 下载成功: {result['file_path']}")
        elif result.get("status") == "skipped_exists":
            skipped += 1
            print(f"[{row.index}] 文件已存在: {result['file_path']}")
        else:
            manual += 1
            print(f"[{row.index}] 下载失败: {result.get('detail')}")
    else:
        manual += 1

    print(f"\n完成统计: 成功 {success}, 已跳过 {skipped}, 需人工/失败 {manual}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
