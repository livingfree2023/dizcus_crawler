# Post 页面精简、5 秒撤销删除与图片收藏（2.0.5）

## 需求目标

1. **Post 页面精简 UI 与 5 秒撤销删除**：
   - 将与帖子正文无关的元信息与运维工具（原帖链接、下载单文件存档、磁盘占用、图片清单/补图/重扫控件、抓取状态、隐藏正文提示）统一折叠进默认收起的 `<details class="post-info">` 面板，主视口聚焦于标题、快捷操作与正文。
   - 顶部工具栏提供直接的「删除」按钮，点击无需二次确认弹窗或跳转确认页，立即进入 5 秒可撤销窗口（页面内容置淡并展示底部撤销条倒计时）；5 秒内点击「撤销」立即恢复且不产生任何落盘或数据库写入；5 秒到期（或未撤销即离开页面时通过 `sendBeacon`）提交 `POST /api/post/<id>/delete` 完成本地删除并返回列表。
   - 既有 `GET /post/<id>/delete` 与 `POST /api/post/<id>/delete`（含 CSRF、Origin、confirm 校验与不可变墓碑契约）保持完全兼容。

2. **图片悬浮 ⭐️ 一键收藏、磁盘限额豁免与主页收藏入口**：
   - Post 页面每张合法内嵌图片外层包裹 `.img-fav-wrap`，鼠标悬浮（或触屏可见、已收藏常驻高亮）显示右上角 `☆`/`★` 按钮，点击一键切换收藏状态。
   - 收藏图片以独立文件持久化在管理目录 `favorites/<sha256>.<ext>`（权限 `0600`，原子写入），元数据持久化于 `hub.sqlite3` 的 `favorite_images` 表（单站模式存于同目录 `favorites.sqlite3`），不改动站点 `archive.sqlite3` schema v7。
   - 收藏图片独立于站点 `output/site-<id>/` 存档目录，**完全免于站点 `disk_limit_bytes` 自动清理及帖子删除的影响**；即使原帖因磁盘限额或手动删除被清理，已收藏图片仍完好保留并可正常查看。
   - 主页顶栏新增「★ 收藏图片」入口及数量角标，点击打开收藏画廊弹窗，支持分页浏览、大图预览、跳转原帖与取消收藏。

3. **Post 页面一键收藏全部**：
   - Post 页面顶部工具栏提供「收藏全部」按钮，点击调用 `POST /api/post/<id>/favorites/all`，在服务端流式解析当前存档内所有合法内嵌图片并批量加入收藏（按 SHA-256 自动去重），前端同步点亮所有图片 `★` 按钮与状态提示。

## API 契约

- `POST <site_prefix>/api/post/<archive_id>/favorites/toggle`（表单 `csrf`、`index`、可选 `hash`）：切换单张图片收藏状态，返回 JSON `{ok, favorited, sha256, id?, count}`。
- `POST <site_prefix>/api/post/<archive_id>/favorites/all`（表单 `csrf`）：收藏当前帖子全部合法内嵌图片，返回 JSON `{ok, added, total_in_post, hashes, count}`。
- `GET /api/favorites?page=1&size=60`：返回收藏图片分页列表 `{count, items}`。
- `GET /api/favorites/<id>/image`：鉴权后以 `O_NOFOLLOW` 安全返回收藏图片原始字节流。
- `POST /api/favorites/delete`（JSON `{id, csrf}`）：取消收藏并删除对应独立图片文件。
- `GET /api/hub/state` / `GET /api/debug/state`：增加 `favorites` 收藏总数。

## 测试规划

- **单元测试**：`FavoriteStore` 增删去重与原子写入；`extract_archive_images` 流式提取多格式内嵌图片与边界过滤；`InlineArchiveParser` 带/不带 `favorited_hashes` 的输出兼容。
- **模块测试**：站点 `enforce_disk_limit()` 删除超限旧存档后，收藏图片文件与数据库记录完整保留；单帖删除后收藏图片不受影响。
- **真实本地 HTTP 集成测试**：
  - Post 页面精简折叠 UI、无二次确认删除按钮与 `app.js` 5 秒 Undo 逻辑；
  - 单张图片收藏/取消收藏、一键收藏全部、鉴权/CSRF/Origin 防护；
  - 主页收藏入口、`/api/favorites` 列表、`/api/favorites/<id>/image` 原始字节读取、`/api/favorites/delete` 删除；
  - 触发磁盘限额自动清理后，原帖返回 410 而已收藏图片仍返回 200 且字节一致。
