# extract_refs

`extract_refs` 是一个面向单篇论文的 PDF 获取工具。

它接收 `URL`、`DOI` 或论文标题作为输入，优先尝试官方公开来源，再回退到公开学术索引与落地页解析；如果仍然无法自动获取，就输出人工处理提示和建议文件名。

## 使用方式

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

### 2. 配置 `.env`

复制 `.env.example` 为 `.env`，按需填写：

- `EXTRACT_REFS_OUTPUT_DIR`
- `EXTRACT_REFS_MANIFEST`
- `EXTRACT_REFS_EMAIL`
- `EXTRACT_REFS_S2_API_KEY`
- `EXTRACT_REFS_OPENALEX_API_KEY`
- `EXTRACT_REFS_TIMEOUT`
- `EXTRACT_REFS_RETRIES`
- `EXTRACT_REFS_RETRY_WAIT`
- `EXTRACT_REFS_RATE_LIMIT_WAIT`
- `EXTRACT_REFS_MIN_PDF_SIZE`
- `EXTRACT_REFS_OVERWRITE`

### 3. 运行主入口

按 URL：

```bash
python -m extract_refs --url "https://arxiv.org/abs/1711.07971" --title "Non-local Neural Networks" --year 2018 --venue CVPR
```

按 DOI：

```bash
python -m extract_refs --doi "10.1109/CVPR.2018.00813" --title "Non-local Neural Networks" --year 2018 --venue CVPR
```

按标题：

```bash
python -m extract_refs --name "Mask R-CNN" --year 2017 --venue ICCV
```

如果你已经把项目安装成包，也可以直接使用：

```bash
extract-refs --doi "10.1109/CVPR.2018.00813"
```

### 4. 根据 manifest 重新下载

```bash
python -m extract_refs.manifest_download --manifest ./data/resolve_manifest.csv --output-dir ./data
```

或：

```bash
extract-refs-manifest --manifest ./data/resolve_manifest.csv --output-dir ./data
```
