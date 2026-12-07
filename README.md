# zane-wechat-sync

把微信公众号的文章抓取归档到本地——标题清单、正文 Markdown、配图一次存下来，方便用 Obsidian 阅读，或交给 AI agent 做摘要和跨篇对比。

只用 Python 标准库：**不需要登录，不需要第三方服务，不需要 Docker，不需要 `pip install`。**

## 特性

- **增量续跑**：已抓过的内容不会重复请求，重复运行只补新增。
- **累计合并**：分批喂链接、多次运行，同一公众号的清单只增不减。
- **自动去重**：同一篇文章的不同链接形式会识别成同一篇。
- **图片本地化**：配图下载到本地，断网也能看；文件名按 URL 哈希，不会互相覆盖。
- **限流退避**：遇到限流自动退避重试，失败项会明确标出。
- **零依赖**：Python 3.9+ 直接跑，实测在 3.13。

## 安装

这是一个符合 Agent Skills 规范的 skill（`SKILL.md` + `scripts/`），兼容 Claude Code、WorkBuddy、Codex 等支持该规范的 agent。

手动安装最省事，用软链方便后续更新：

```bash
git clone https://github.com/unintended0x/zane-wechat-sync.git

# 全局安装
ln -s "$(pwd)/zane-wechat-sync" ~/.agents/skills/zane-wechat-sync

# 或者只装到某个项目
ln -s "$(pwd)/zane-wechat-sync" <项目目录>/.agents/skills/zane-wechat-sync
```

装好后直接跟 agent 说「把这个公众号的文章同步到本地」即可，脚本也可以单独当命令行工具用。

## 快速开始

```bash
# 1. 先拿清单，确认账号和篇数
python3 scripts/wechat_sync.py "<微信文章链接>" --csv --out archive

# 2. 确认无误后抓正文和配图
python3 scripts/wechat_sync.py "<微信文章链接>" --fulltext --images --out archive

# 大号分批抓，重复运行会自动续传
python3 scripts/wechat_sync.py "<微信文章链接>" --fulltext --images --limit 40 --out archive
```

链接可以一次给多个，也可以把链接写进一个 txt（一行一个）传进来：

```bash
python3 scripts/wechat_sync.py links.txt --fulltext --images --out archive
```

## 产出

```
archive/
├── _state.json                     # 增量状态，别删
└── <公众号名>/
    ├── 标题清单.md                  # 序号 / 标题 / 日期 / 本地跳转 / 原文链接
    ├── 标题清单.csv                 # --csv 时生成
    ├── 文章/YYYY-MM-DD 标题.md      # --fulltext 时生成
    └── images/<hash>.<ext>         # --images 时生成
```

正文 md 头部带公众号、发布日期和原文链接，方便溯源。

## 参数

| 参数 | 说明 |
|---|---|
| `--out DIR` | 输出根目录，默认 `archive` |
| `--csv` | 额外产出 `标题清单.csv` |
| `--fulltext` | 正文落成 Markdown |
| `--images` | 正文图片下载到本地（配合 `--fulltext`） |
| `--limit N` | 本次最多抓 N 篇正文，0 = 不限 |
| `--delay SEC` | 请求间隔，默认 1.5 秒 |
| `--json` | 进度走 stderr，最终结果 JSON 打到 stdout |
| `--quiet` | 不打印进度 |

退出码：`0` 正常；`1` 没找到微信链接；`2` 全部请求失败（网络问题）。

## 说明

- 只抓取公开、匿名可访问的内容；需要登录或购买才能看到的部分拿不到。
- 请求间隔不要低于 0.5 秒，否则容易触发限流；默认的 1.5 秒是安全值。
- 抓正文比较慢（每篇正文 + 每张图都要请求），大号建议分批跑并放后台。
- `_state.json` 是增量状态，删掉会导致下次从头重抓。

## License

[MIT](LICENSE)
