# 任务清单：Post 页面精简、5 秒撤销删除与图片收藏

- [x] 调研现有代码架构、数据库 schema v7、磁盘限额清理与测试契约
- [x] 编写规格书 `SPEC.md` 与任务清单 `TASKS.md`
- [x] 实现 `FavoriteStore` 与流式内嵌图片提取器（`decode_data_image` / `extract_archive_images`）
- [x] 改造 `InlineArchiveParser`、`render_post_controls`、`STYLE` 与 `app.js`（折叠无关信息、5 秒 Undo 删除、悬浮 ⭐️ 按钮、一键收藏全部）
- [x] 在 `make_web_server` 与 `make_hub_server` 中接入收藏 API、`Hub` 收藏库与主页收藏画廊 UI
- [x] 编写专项测试 `tests/test_post_ux_favorites.py` 并运行全量测试回归
- [x] 更新 `AGENTS.md` 索引并完成最终校验
