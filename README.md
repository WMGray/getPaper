---
updated: 2026-04-20 12:00:00
---

# 📄 gPaper

`gPaper` 是一款专为学术研究人员设计的、高可用性的单篇论文 PDF 自动获取工具。

只需提供论文的 **URL**、**DOI** 或**标题**，工具便会通过精密的优先级决策树，自动在各大数据库、公开学术索引及出版商落地页中游走，尽最大可能为您下载最高质量的正式版公开 PDF 文件。当无法自动获取时，它还会智能生成规范的建议文件名与保存路径，方便您进行人工干预。

## ✨ 核心特性

- **多维度输入**：灵活支持 URL（arXiv、会议落地页、PDF 直链等）、DOI 或纯文本标题解析。
- **智能降级与回退 (Fallback)**：优先尝试 CVPR、NeurIPS、ACL 等顶会的官方正式公开版；若遇阻，依次回退至公开学术索引（Semantic Scholar, OpenAlex 等）、DOI 落地页解析，最后兜底至 arXiv 预印本。
- **严格的内容校验**：底层执行严格的 `%PDF-` 文件头签名校验，彻底杜绝将需登录的 HTML 拦截页或错误信息保存为失效 PDF。
- **自适应反爬与限流处理**：内置 HTTP 429 智能退避重试机制，复用 Session 连接池与一致的浏览器指纹，大幅提升解析与下载成功率。

## 🔄 核心工作流与多级回退策略

`gPaper` 采用严格的**分层模块化架构**。无论您的初始线索多么稀缺，系统都会尝试自顶向下地穿越以下层级，直至找到最终的 PDF：

### 1. 输入层 (Input)
接受三种维度的模糊或精确输入：
*   **URL**：支持直接的 PDF 链接、各大出版商落地页、甚至 arXiv 的网页版链接。
*   **DOI**：学术界最精准的唯一标识符（如 `10.1109/CVPR.2018.00813`）。
*   **纯文本标题**：当没有任何链接时，通过论文标题（Title）硬搜。

### 2. 高优专属通道 (Fast Track)
在开始大范围检索前，系统优先判定是否能直接走官方的“绿色通道”：
*   **顶级会议官方直连**：如果线索包含特定的顶级会议或期刊（如 CVPR, NeurIPS, ACL, ICLR, AAAI 等），直接调用专属解析器，从官方 Open Access 数据库无损提取。
*   **arXiv 智能流转**：如果是 arXiv 预印本链接，系统会尝试探查其是否已正式发表。若是，则优先寻找更高质量的正式公开版；若否，保留 `arXiv` 作为后续的兜底方案。

### 3. 多源 DOI 回退链 (DOI Fallback Chain)
如果无法通过高优通道直接获取，但系统识别到了论文的 **DOI**，将依次回退尝试：
1.  **出版商规则推断**：针对 ACM、Springer、ScienceDirect 等大厂，绕过中间页面，直接根据 DOI 前缀和 URL 规律硬拼接出直达的 PDF 链接。
2.  **开放获取 API (OA API)**：轮询学术索引库（如 Unpaywall、Semantic Scholar、OpenAlex），寻找合法的免费公开版本。
3.  **落地页深度解析**：访问论文的官方发表页，提取 `<meta>` 标签（如 `citation_pdf_url`）或网页正文里的下载链接。

### 4. 纯文本兜底检索 (Title Fallback)
如果连 DOI 都没有（或者 DOI 检索全军覆没），触发最终检索策略：
*   利用“论文标题 + 年份/会议”调用 **Semantic Scholar** 或 **Crossref** 搜索引擎进行模糊检索。若标题相似度极高（>0.92）并获得了确切条目，再重新打回第 3 步的 DOI 回退链。

### 5. 核心下载与文件头校验 (Downloader & Validation)
任何一条链路发现的“候选 PDF 链接”，在最终落盘前都必须经过严苛的体检：
*   **嗅探校验**：流式加载候选文件的前 4KB 数据，严格检查其是否包含底层的 `b"%PDF-"` 签名。
*   **防误判机制**：彻底防止因遭遇出版商的付费墙（Paywall）或风控，而把各类要求登录的 HTML 错误页面错误地保存为“假 PDF”。

### 6. 终端输出状态 (Outputs)
所有的请求最终必定落入以下四种状态之一，并生成统一的 JSON 报告：
*   ✅ **成功 (Success)**：校验通过，返回 HTTP 200，完整的 PDF 顺利下载。
*   ⏳ **限流等待 (Rate Limited)**：遭遇目标网站或 API 的 429 报错，进入退避重试队列。
*   🔒 **需要人工介入 (Manual Required)**：遭遇 403 / 401 报错，或已知被死死锁定在 IEEE 等必须付费的数据库中。工具会自动为您生成建议的规范文件名，以备手动下载后重命名。
*   ❌ **未找到 (Not Found)**：所有策略和兜底预印本均已穷尽，互联网上确实没有公开版本。

## 🚀 快速开始

### 1. 安装依赖

本项目需要 Python 3.11 或更高版本。

```bash
pip install -r requirements.txt
```

如果后续发布到 PyPI，推荐的安装方式会是：

```bash
pip install gPaper
```

### 2. 配置环境

复制根目录下的 `.env.example` 并重命名为 `.env`，根据需要调整以下配置项以提升解析成功率：

```env
# 核心配置
EXTRACT_REFS_OUTPUT_DIR=./data

# API 凭证 (可选，但强烈建议配置以提升标题/DOI搜索成功率)
EXTRACT_REFS_EMAIL=your_email@example.com
EXTRACT_REFS_S2_API_KEY=your_semantic_scholar_api_key
EXTRACT_REFS_OPENALEX_API_KEY=your_openalex_api_key

# 网络与重试策略
EXTRACT_REFS_TIMEOUT=30
EXTRACT_REFS_RETRIES=2
EXTRACT_REFS_RETRY_WAIT=2
EXTRACT_REFS_RATE_LIMIT_WAIT=20
```

### 3. 运行脚本

您可以选择多种灵活的输入方式来解析并下载论文：

**按 URL 解析并下载：**
```bash
python -m gpaper --url "https://arxiv.org/abs/1711.07971" --title "Non-local Neural Networks" --year 2018 --venue CVPR
```

**按 DOI 解析并下载：**
```bash
python -m gpaper --doi "10.1109/CVPR.2018.00813" --title "Non-local Neural Networks" --year 2018 --venue CVPR
```

**按标题硬搜并下载：**
```bash
python -m gpaper --name "Mask R-CNN" --year 2017 --venue ICCV
```

安装成命令行工具后，也可以直接这样运行：

```bash
gpaper --name "Mask R-CNN" --year 2017 --venue ICCV
```

> **💡 提示**：提供 `--year` 和 `--venue` 等补充信息，可以大幅提高模糊搜索的准确率和回退命中率，并有助于生成更规范的 PDF 文件名。
