# 项目入口

- 遵守用户提供的全局只读基线，不修改全局规则文件。
- 当前阶段：用户已授权完整开发，改动完成并验证通过后自动 commit 并 push；生产入口为单脚本 `discuz_archive.py`，仅依赖 Python 3.11+ 标准库。
- 验证入口：`python3 -B -m unittest discover -v`；本地 HTTP 测试需要监听回环端口。
- 规格与进度：`specs/2026-11-03-discuz-archive/`。
- 图片阈值与永久跳过：`specs/2026-11-03-image-threshold/`。
- 实时诊断、有限图片并发与安装权限排障：`specs/2026-11-03-live-progress/`。
- 已归档HTML移出与历史独立：`specs/2026-11-03-moved-archives/`。
- systemd路径语法修复：`specs/2026-11-03-systemd-path/`。
- Web子路径反代：`specs/2026-11-03-web-base-path/`。
- 抓取历史与首次存档契约：`docs/DATABASE.md`。
- 架构、约定与验证：`docs/ARCHITECTURE.md`、`docs/CONVENTIONS.md`、`docs/TESTING.md`。
- 静态样例：`docs/prototype/output/`。其中内容为明确标注的中性测试素材，不代表真实抓取成功。
- 生产输出统一到根目录 `output/`；构建产物统一到 `dist/`，均不提交。
- 不将凭据、Cookie、真实归档内容或临时探针写入版本控制。

- 列表日期与分页：`specs/2026-11-03-list-publication/`（旧时间未知不回填）。
- Web手动抓取：`specs/2026-11-03-manual-crawl/`。
- 增量补图、失败队列与磁盘统计：`specs/2026-11-03-image-repair/`（扩展见EXTENSION.md）。
- 既有VPS更新与数据库迁移SOP：`.skills/deploy/SKILL.md`（仅用户授权后应用）。
- 旧档重扫及首楼失效永久跳过：`specs/2026-11-29-legacy-rescan/`。
- 无首楼错误永久跳过：`specs/2026-11-29-no-main-terminal/`。
- 同页安全阅读、单帖占用与确认删除：`specs/2026-11-29-inline-reader-delete/`。

- 多站/首次初始化交互原型：`specs/2026-11-29-multisite-prototype/`（已确认原型，入口`docs/prototype/multisite.html`）。

- 当前2.0完整开发：`specs/2026-11-30-multisite/`；单脚本管理模式无[forum]，每站独立状态，fresh部署SOP见`.skills/deploy/SKILL.md`。

- 首次初始化令牌表单：`specs/2026-11-30-setup-token-form/`（2.0.1，只更新服务，保留数据）。

- 每站磁盘限额：`specs/2026-12-01-site-disk-limit/`。

- 全局隐藏帖子正文文字（设置 → 阅读）：`specs/2026-12-08-hide-post-text/`。

- 批量删除与删除后列表即时隐藏：`specs/2026-12-08-batch-delete/`。

- Post 页面精简、同按钮二次点击删除与图片收藏（磁盘限额豁免与主页画廊）：`specs/2026-12-15-post-ux-and-favorites/`。
