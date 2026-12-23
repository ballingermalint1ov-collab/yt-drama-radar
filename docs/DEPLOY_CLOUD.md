# 免费云端部署指南（GitHub Actions + GitHub Pages）

不需要买服务器，不需要申请 YouTube Data API Key（**零配额限制**），电脑关机也能每天早上 **06:00（北京时间）** 自动完成全网抓取并更新到你的 Chrome 扩展。

## 第 1 步：上传项目到 GitHub 仓库
1. 登录 GitHub，点击右上角 **New repository**，仓库名填 `yt-drama-radar`（建议选 Public 公开仓库，可免费使用 GitHub Pages 且无配额限制）。
2. 将 `yt-drama-radar` 目录下的**全部文件与隐藏目录 `.github/`** 上传到仓库 `main` 分支（可用 GitHub Desktop、网页 Upload，或 `git push`）。

## 第 2 步：开启 GitHub Pages 与定时任务
1. 打开仓库 **Settings → Pages**，在 **Build and deployment → Source** 选择 **GitHub Actions**。
2. 打开仓库 **Actions** 页面，点击左侧 **`YouTube Horizontal Short Drama Daily Radar`**。
3. 点击右侧 **Run workflow** 先手动跑通第一次（约 2–4 分钟）。
4. 完成后你的云端数据地址就是：
   ```text
   https://<你的GitHub用户名>.github.io/yt-drama-radar/data
   ```
   打开 `https://<你的GitHub用户名>.github.io/yt-drama-radar/` 可以看到最新日报状态页。

## 第 3 步：在 Chrome 扩展绑定云端地址
1. 点击 Chrome 右上角 **YouTube横屏短剧雷达** 图标打开看板。
2. 切到 **「5. 云端部署 & 扩展设置」**。
3. 把上面的 `https://<你的GitHub用户名>.github.io/yt-drama-radar/data` 粘贴到 **云端数据目录 URL**，设定你的早上提醒时间（默认 `08:30`），点击 **保存设置并测试连接**。
4. 以后每天早上打开浏览器，扩展会自动同步最新云端日报并弹出更新提醒！

## 可选进阶配置
- **扩展内一键触发云端抓取**：在 GitHub 生成一个 Fine-grained Personal Access Token（仅授权该仓库 `Actions: Read and write`），填进扩展第 5 页后，随时可点右上角「⚡ 触发云端抓取」。
- **AI 总监晨间简报**：在仓库 **Settings → Secrets and variables → Actions** 添加 `LLM_API_KEY`（兼容 OpenAI / DeepSeek / 通义 / Gemini OpenAI 协议）、`LLM_BASE_URL`、`LLM_MODEL`，每日简报将自动附加 AI 总结。
- **修改自动抓取时间**：编辑 `.github/workflows/daily_radar.yml` 中的 `cron: '0 22 * * *'`（UTC 时间 +8 小时 = 北京时间）。
