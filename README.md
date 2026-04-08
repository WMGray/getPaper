# getPaper

`getPaper` 是一个面向单篇论文的 PDF 获取脚本。

它支持使用论文 `URL`、`DOI` 或标题作为输入，优先尝试官方公开来源，再依次回退到公开学术索引与落地页解析；如果仍然无法自动获取，就输出人工处理提示，以及建议的文件名和保存路径。

本项目按脚本方式使用，不作为 Python 包安装或调用。

## 使用方式

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

### 2. 配置 `.env`

复制 `.env.example` 为 `.env`，按需填写以下配置项：

- `EXTRACT_REFS_OUTPUT_DIR`
- `EXTRACT_REFS_EMAIL`
- `EXTRACT_REFS_S2_API_KEY`
- `EXTRACT_REFS_OPENALEX_API_KEY`
- `EXTRACT_REFS_TIMEOUT`
- `EXTRACT_REFS_RETRIES`
- `EXTRACT_REFS_RETRY_WAIT`
- `EXTRACT_REFS_RATE_LIMIT_WAIT`
- `EXTRACT_REFS_MIN_PDF_SIZE`
- `EXTRACT_REFS_OVERWRITE`

### 3. 运行脚本

按 URL 解析并下载：

```bash
python main.py --url "https://arxiv.org/abs/1711.07971" --title "Non-local Neural Networks" --year 2018 --venue CVPR
```

按 DOI 解析并下载：

```bash
python main.py --doi "10.1109/CVPR.2018.00813" --title "Non-local Neural Networks" --year 2018 --venue CVPR
```

按标题解析并下载：

```bash
python main.py --name "Mask R-CNN" --year 2017 --venue ICCV
```
