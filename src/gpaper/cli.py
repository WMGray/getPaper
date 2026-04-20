"""CLI entry point and runtime configuration assembly."""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict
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
    return os.environ.get(key, env_values.get(key, default))


def build_runtime_args(cli_args: argparse.Namespace) -> argparse.Namespace:
    """
    【配置项智能合并逻辑】：
    将命令行参数 (CLI)、本地 `.env` 环境变量文件以及系统环境变量进行智能合并。
    优先级机制：环境变量 (os.environ) > 命令行参数 > .env 文件 > 默认值。
    """
    # 先把 `.env` 路径转成绝对路径，避免不同启动目录下解析结果不一致。
    env_path = Path(cli_args.env_file).resolve()
    env_values = load_env_file(env_path)
    # `output_dir` 允许命令行覆盖；未显式传入时再回退到环境配置。
    output_dir = cli_args.output_dir or get_config_value(
        env_values,
        "EXTRACT_REFS_OUTPUT_DIR",
        "./data",
    )
    # 这里统一返回一份运行时配置，后续模块只依赖这一份参数快照。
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
        openalex_api_key=get_config_value(env_values, "EXTRACT_REFS_OPENALEX_API_KEY", ""),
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
    parser = argparse.ArgumentParser(description="Resolve paper references and download PDFs.")
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--url", help="Paper URL, landing page, or PDF URL.")
    source_group.add_argument("--doi", help="Paper DOI.")
    source_group.add_argument("--name", help="Paper title.")

    parser.add_argument("--title", default="", help="Optional title override.")
    parser.add_argument("--year", default="", help="Optional year hint.")
    parser.add_argument("--venue", default="", help="Optional venue hint.")
    parser.add_argument("--env-file", default=".env", help="Environment file path.")
    parser.add_argument("--output-dir", default="", help="Output directory override.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing PDF.")
    return parser.parse_args()


def pick_input_value(args: argparse.Namespace) -> tuple[str, str]:
    # CLI 入口只允许三选一输入：url / doi / name。
    if args.url:
        return args.url, args.title or ""
    if args.doi:
        return args.doi, args.title or ""
    return args.name, args.title or args.name


def build_resolution_from_row(row: resolver_mod.ResolveRow) -> Resolution:
    # `Resolver` 产出的对象偏报告格式，这里转回下载器需要的 Resolution 结构。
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
    )


def print_manual_message(
    row: resolver_mod.ResolveRow,
    detail: str | None = None,
    error_code: str | None = None,
) -> None:
    reason = detail or row.detail or "no downloadable PDF found"
    final_error_code = error_code or row.error_code
    reason_text = f"[{final_error_code}] {reason}" if final_error_code else reason
    print(f"[{row.index}] manual step required: {reason_text}")


def main() -> int:
    # 第一步先把 CLI 参数和环境配置合并成统一的运行时参数。
    args = build_runtime_args(parse_args())
    output_dir = Path(args.output_dir).resolve()
    value, title = pick_input_value(args)

    # CLI 每次只处理一条输入，因此直接构造单条 Record。
    record = Record(
        index=1,
        raw_input=value,
        title=title,
        year=args.year,
        venue=args.venue,
    )
    # 初始化下载器，负责后续 PDF 下载
    downloader = Downloader(args)  
    # 初始化解析器，负责根据输入信息解析论文来源与状态
    resolver = resolver_mod.Resolver(args, downloader=downloader)  
    # 执行解析，返回当前记录对应的解析结果行。
    row = resolver.resolve(record, output_dir)
    # 先打印 JSON，方便外部脚本消费解析结果。
    print(json.dumps(asdict(row), ensure_ascii=False))

    success = 0
    skipped = 0
    manual = 0

    # 只有解析阶段明确给出了可下载 PDF，才进入真正下载。
    if row.status == resolver_mod.STATUS_READY:
        resolved = build_resolution_from_row(row)
        result = downloader.download_pdf(record, resolved, output_dir)
        if result.get("status") == "downloaded":
            success += 1
            print(f"[{row.index}] downloaded: {result['file_path']}")
        elif result.get("status") == "skipped_exists":
            skipped += 1
            print(f"[{row.index}] already exists: {result['file_path']}")
        else:
            # 下载失败时，把下载阶段的 detail/error_code 透传给人工处理提示。
            manual += 1
            print_manual_message(row, result.get("detail"), result.get("error_code"))
    else:
        # 解析阶段没有拿到 ready_download 时，直接进入人工处理分支。
        manual += 1
        print_manual_message(row)

    # 输出一行摘要，方便 shell 脚本或批处理做统计。
    print(f"done: success={success}, skipped={skipped}, manual={manual}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
