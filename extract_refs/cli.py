#!/usr/bin/env python
"""统一入口。

主流程：
1. 读取 CLI 输入和 `.env` 配置
2. 解析论文信息
3. 生成 manifest
4. 若可下载则直接下载，否则输出人工处理提示
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from . import config
from . import core
from . import resolver as resolver_mod


def parse_args() -> argparse.Namespace:
    """只保留用户需要频繁填写的参数。"""
    parser = argparse.ArgumentParser(description="extract_refs 下载入口")
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--url", help="论文 URL，可以是落地页、arXiv 页面或 PDF 链接")
    source_group.add_argument("--doi", help="论文 DOI")
    source_group.add_argument("--name", help="论文标题")

    parser.add_argument("--title", default="", help="补充标题，可选")
    parser.add_argument("--year", default="", help="补充年份，可选")
    parser.add_argument("--venue", default="", help="补充会议或期刊，可选")
    parser.add_argument("--env-file", default=".env", help="配置文件路径")
    parser.add_argument("--output-dir", default="", help="覆盖保存目录，可选")
    parser.add_argument("--manifest", default="", help="覆盖 manifest 路径，可选")
    parser.add_argument("--overwrite", action="store_true", help="覆盖已存在文件")
    return parser.parse_args()


def pick_input_value(args: argparse.Namespace) -> tuple[str, str]:
    """统一三种输入源，并补出可用标题。"""
    if args.url:
        return args.url, args.title or ""
    if args.doi:
        return args.doi, args.title or ""
    return args.name, args.title or args.name


def build_resolution_from_row(row: resolver_mod.ResolveRow) -> core.Resolution:
    """把解析结果行还原成下载阶段使用的 Resolution。"""
    return core.Resolution(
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
    """统一人工处理提示格式。"""
    reason = detail or row.detail or "未找到可用 PDF"
    final_error_code = error_code or row.error_code
    reason_text = f"[{final_error_code}] {reason}" if final_error_code else reason
    print(
        f"[{row.index}] 当前文献由于{reason_text}，无法下载，请手动获取，并重命名为{row.suggested_filename}，路径为{row.target_path}"
    )


def main() -> int:
    args = config.build_runtime_args(parse_args())
    output_dir = Path(args.output_dir).resolve()
    manifest_path = Path(args.manifest).resolve()
    value, title = pick_input_value(args)

    record = core.Record(
        index=1,
        raw_input=value,
        title=title,
        year=args.year,
        venue=args.venue,
    )

    # 解析阶段和下载阶段共用同一个 Downloader / Session。
    downloader = core.Downloader(args)
    resolver = resolver_mod.Resolver(args, downloader=downloader)
    row = resolver.resolve(record, output_dir)
    resolver_mod.write_manifest(manifest_path, [row])
    print(json.dumps(asdict(row), ensure_ascii=False))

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
            print(f"[{row.index}] 已存在: {result['file_path']}")
        else:
            manual += 1
            print_manual_message(row, result.get("detail"), result.get("error_code"))
    else:
        manual += 1
        print_manual_message(row)

    print(f"完成: 成功 {success}，已存在 {skipped}，需人工 {manual}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
