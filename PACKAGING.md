# Python 包发布与当前目录结构说明

本文档对应当前仓库在 `2026-04-20` 的 package 化结果。

## 当前目录结构

```text
.
├── pyproject.toml
├── README.md
├── LICENSE
├── .env.example
└── src/
    └── gpaper/
        ├── __init__.py
        ├── __main__.py
        ├── cli.py
        ├── common.py
        ├── downloader.py
        ├── search.py
        ├── sources.py
        └── resolver.py
```

说明：

 - 正式源码只保留在 `src/gpaper/`。
- 当前已经压缩到 8 个文件，包含 `__main__.py`。
- `common.py` 负责公共模型、常量、重试与文本工具。
- `sources.py` 负责 `arXiv` 和官方 venue source 的解析。
- `search.py` 负责 DOI/title 检索与回退逻辑。
- `downloader.py` 负责 HTTP 请求、landing page 解析与实际下载。
- `resolver.py` 负责元数据补全、PDF probe 和最终输出行组装。

## 发布成 Python 包需要什么

最少需要以下内容：

1. 标准包目录
   - 推荐使用 `src/` layout。
   - 包目录内包含 `__init__.py`。
2. `pyproject.toml`
   - 声明 build backend。
   - 声明项目元数据、依赖、Python 版本与 CLI entry points。
3. README 与 LICENSE
   - README 会显示在 PyPI 项目页。
   - LICENSE 会进入发布产物元数据。
4. CLI 入口
   - 通过 `[project.scripts]` 暴露命令。
   - 同时保留 `python -m gpaper` 入口。
5. 构建与上传工具
   - `build` 负责生成 `sdist` 和 `wheel`。
   - `twine` 负责检查和上传。

## 本地构建

```bash
python -m pip install --upgrade pip build twine
python -m build
python -m twine check dist/*
```

## 本地验证

未安装时：

```bash
$env:PYTHONPATH = "src"
python -m gpaper --help
```

可编辑安装时：

```bash
python -m pip install -e .
gpaper --help
```

## 发布到 TestPyPI

```bash
python -m twine upload --repository testpypi dist/*
python -m pip install --index-url https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ gPaper
```

## 发布到正式 PyPI

```bash
python -m twine upload dist/*
```

## 发布前建议

- 先确认 `gPaper` 这个 distribution name 是否未被占用。
- 每次发布都递增版本号。
- 在 CI 里加入 `python -m build` 和 `python -m twine check dist/*`。
- 增加最小 CLI smoke test。
