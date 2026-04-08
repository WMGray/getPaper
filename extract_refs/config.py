"""配置加载模块。

职责：
1. 读取 `.env`
2. 合并环境变量与 CLI 覆盖项
3. 生成统一运行参数
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path


def parse_bool(value: str | None, default: bool = False) -> bool:
    """把字符串布尔值解析成 Python bool。"""
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def load_env_file(path: Path) -> dict[str, str]:
    """读取简单的 `.env` 文件，不引入额外依赖。"""
    if not path.exists():
        return {}

    values: dict[str, str] = {}
    # 只支持最常见的 KEY=VALUE 形式，保持实现足够简单。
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
    """把 CLI 与 `.env` 合并成统一运行参数。"""
    env_path = Path(cli_args.env_file).resolve()
    env_values = load_env_file(env_path)

    # 输出目录和 manifest 允许通过 CLI 临时覆盖。
    output_dir = cli_args.output_dir or get_config_value(env_values, "EXTRACT_REFS_OUTPUT_DIR", "./data")
    manifest = cli_args.manifest or get_config_value(env_values, "EXTRACT_REFS_MANIFEST", "./data/resolve_manifest.csv")

    return argparse.Namespace(
        url=getattr(cli_args, "url", ""),
        doi=getattr(cli_args, "doi", ""),
        name=getattr(cli_args, "name", ""),
        title=getattr(cli_args, "title", ""),
        year=getattr(cli_args, "year", ""),
        venue=getattr(cli_args, "venue", ""),
        env_file=str(env_path),
        output_dir=output_dir,
        manifest=manifest,
        email=get_config_value(env_values, "EXTRACT_REFS_EMAIL", ""),
        s2_api_key=get_config_value(env_values, "EXTRACT_REFS_S2_API_KEY", ""),
        openalex_api_key=get_config_value(env_values, "EXTRACT_REFS_OPENALEX_API_KEY", ""),
        timeout=int(get_config_value(env_values, "EXTRACT_REFS_TIMEOUT", "15")),
        retries=int(get_config_value(env_values, "EXTRACT_REFS_RETRIES", "2")),
        retry_wait=int(get_config_value(env_values, "EXTRACT_REFS_RETRY_WAIT", "2")),
        rate_limit_wait=int(get_config_value(env_values, "EXTRACT_REFS_RATE_LIMIT_WAIT", "20")),
        min_pdf_size=int(get_config_value(env_values, "EXTRACT_REFS_MIN_PDF_SIZE", "4096")),
        overwrite=bool(
            cli_args.overwrite
            or parse_bool(get_config_value(env_values, "EXTRACT_REFS_OVERWRITE", "false"))
        ),
    )
