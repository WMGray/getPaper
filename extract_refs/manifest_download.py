#!/usr/bin/env python
"""manifest 驱动下载辅助入口。

这个文件主要用于：
1. 调试或回放已有 manifest
2. 批量二次下载

常规使用仍然推荐走 `python -m extract_refs`。
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

from . import core


def parse_args() -> argparse.Namespace:
    """解析 manifest 下载模式参数。"""
    parser = argparse.ArgumentParser(description="根据 manifest 执行下载")
    parser.add_argument("--manifest", default="./data/resolve_manifest.csv")
    parser.add_argument("--output-dir", default="./data")
    parser.add_argument("--email", default="")
    parser.add_argument("--s2-api-key", default="")
    parser.add_argument("--openalex-api-key", default="")
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--retries", type=int, default=1)
    parser.add_argument("--retry-wait", type=int, default=2)
    parser.add_argument("--rate-limit-wait", type=int, default=20)
    parser.add_argument("--min-pdf-size", type=int, default=4096)
    parser.add_argument("--overwrite", action="store_true")
    return parser.parse_args()


def read_manifest(path: Path) -> list[dict[str, str]]:
    """读取解析结果清单。"""
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def build_record(row: dict[str, str]) -> core.Record:
    """把 manifest 行还原成下载阶段需要的 Record。"""
    return core.Record(
        index=int(row["index"]),
        raw_input=row["raw_input"],
        title=row.get("title", ""),
        year=row.get("year", ""),
        venue=row.get("venue", ""),
    )


def build_resolution(row: dict[str, str]) -> core.Resolution:
    """把 manifest 行还原成下载阶段需要的 Resolution。"""
    return core.Resolution(
        status="resolved",
        method=row.get("resolve_method", ""),
        pdf_url=row.get("pdf_url", ""),
        landing_url=row.get("landing_url", ""),
        doi=row.get("doi", ""),
        title=row.get("title", ""),
        year=row.get("year", ""),
        venue=row.get("venue", ""),
        source=row.get("source", ""),
        detail=row.get("detail", ""),
        error_code=row.get("error_code", ""),
    )


def main() -> int:
    args = parse_args()
    manifest_path = Path(args.manifest).resolve()
    output_dir = Path(args.output_dir).resolve()

    rows = read_manifest(manifest_path)
    downloader = core.Downloader(args)

    success = 0
    manual = 0
    skipped = 0

    for row in rows:
        status = row.get("status", "")
        if status == "ready_download":
            record = build_record(row)
            resolved = build_resolution(row)
            result = downloader.download_pdf(record, resolved, output_dir)
            if result.get("status") == "downloaded":
                success += 1
                print(f"[{row['index']}] 下载成功: {result['file_path']}")
            elif result.get("status") == "skipped_exists":
                skipped += 1
                print(f"[{row['index']}] 已存在: {result['file_path']}")
            else:
                manual += 1
                target_path = row.get("target_path") or str((output_dir / row["suggested_filename"]).resolve())
                error_code = result.get("error_code", "")
                reason = result.get("detail", "下载失败")
                if error_code:
                    reason = f"[{error_code}] {reason}"
                print(
                    f"[{row['index']}] 当前文献由于{reason}，无法下载，请手动获取，并重命名为{row['suggested_filename']}，路径为{target_path}"
                )
        else:
            manual += 1
            target_path = row.get("target_path") or str((output_dir / row["suggested_filename"]).resolve())
            reason = row.get("detail", "未找到可用 PDF")
            if row.get("error_code", ""):
                reason = f"[{row['error_code']}] {reason}"
            print(
                f"[{row['index']}] 当前文献由于{reason}，无法下载，请手动获取，并重命名为{row['suggested_filename']}，路径为{target_path}"
            )

    print(f"完成: 成功 {success}，已存在 {skipped}，需人工 {manual}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
