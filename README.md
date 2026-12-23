# YouTube 横屏短剧云端情报雷达 (`yt-drama-radar`)

一站式解决：**免 YouTube API 配额全频道扫盘 → 横屏 (`width > height`) 且时长 `≥ 10 分钟` 过滤 → 近 3 天 & 近 7 天 Top 30 → 题材多标签分类与双榜前三总结 → 近 3 天 vs 近 7 天「后起之秀」趋势对比 → 红果短剧 / 河马剧场 / 抖音同题材 45 部爆剧及欧美改造规划 → GitHub Actions 免费云端每日自动跑 + Chrome 扩展晨间直接看**。

> 本版本按需求**暂不做「换壳」识别**，专注于极速、稳定、免配额的云端横屏短剧选品雷达。

## 目录结构
- `.github/workflows/daily_radar.yml`：云端每日定时抓取工作流（UTC 22:00 = 北京时间 06:00，支持一键手动触发）
- `cloud/scraper/yt_radar_pipeline.py`：免 API 配额 YouTube InnerTube + `yt-dlp` 兜底抓取与分析主脚本
- `cloud/scraper/seed_keywords.json`：25 组多语种短剧关键词矩阵、47 标签白名单与噪音过滤规则
- `cloud/scraper/domestic_pool.json`：红果短剧 / 河马剧场 / 抖音高热爆剧库与欧美 16:9 横屏改造方案
- `cloud/pages/index.html`：GitHub Pages 数据状态页
- `data/`：云端与本地生成的 `latest_report.json`、`snapshots/`、`channels_pool.json`、`history_index.json`、`latest_report.md`
- `scripts/run_local_snapshot.ps1`：Windows 零依赖本地实测抓取脚本（无 Python/Node 也能直接跑）
- `chrome-extension/`：Google Chrome Manifest V3 扩展前端（内置最新实测快照，即装即看）
- `docs/DEPLOY_CLOUD.md`：3 分钟免费云端部署完整教程

## 立即在 Chrome 上试用（30 秒）
1. 打开 Chrome 地址栏输入 `chrome://extensions/`
2. 打开右上角 **开发者模式**
3. 点击 **加载已解压的扩展程序**，选择 `chrome-extension` 文件夹
4. 点击右上角工具栏图标，即可直接查看今日实时抓取的 YouTube 横屏短剧双榜与国内 45 部欧美改造方案！

## 开启云端每天早上自动更新
详见 [DEPLOY_CLOUD.md](docs/DEPLOY_CLOUD.md)。
