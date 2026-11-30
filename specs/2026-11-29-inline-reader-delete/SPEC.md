# 同页阅读、单帖占用与删除

用户要求移除iframe，顶部原帖/补图保留，单层滚动、一个主标题，阅读不修改存档；显示当前文件实际磁盘占用；添加删除功能；测试push部署。

## 阅读

/post/id通过流式HTMLParser白名单输出正文，移除原head/CSS/脚本/表单/事件/iframe/外部媒体，保持文本、排版、内嵌PNG/JPEG/GIF/WebP/AVIF。首个存档h1去重，后续h1降为h2；所有不平衡闭合标签不能逃出正文容器；IDs加前缀防干扰控制区。服务器可信壳提供唯一标题、原帖链接和现有补图表单。数据按128KiB读取，最多缓存单个未完成HTML标签（按配置单图上限约束），不整体载入大HTML。HTTP关闭连接分帧，HEAD不读全文。?raw=1兼容原流式sandbox读取，?download=1保持原字节。

原文件以O_NOFOLLOW打开并验证regular file。磁盘占用取打开文件的fstat.st_blocks*512，逻辑大小另列；不读取源站。reader view过滤仅作用响应，文件及SHA不变。

## 删除

GET /post/id/delete只展示确认页，明确不可撤销删除本地HTML、保留去重历史。POST /api/post/id/delete需要现有Basic/Origin/Fetch-Site/CSRF，以及confirm=delete；没有确认不得写入。共用crawl_lock，与抓取/补图互斥。

schema7 deleted_archives记录archive_id、deleted_at、dev、ino、pending。先提交逻辑墓碑再unlink并fsync，最后pending=0。只删除原inode；替换文件或symlink不删除。未完成删除可本地恢复，不访问网络，恢复失败记录日志且不阻塞其他任务。archives不可变，未来known仍跳过。缺失文件允许记录删除且不重建。

删除后默认/raw/download均410；首页列表和失败队列排除，补图/重扫关闭，后台直接调用也不得联网。debug增加deleted及pending_deletions，--check跳过主动删除档并报告待完成删除。保留原历史/日期/摘要记录。不得删除任何真实生产帖子作为验证。

## 验证

单元：流式安全白名单、标题/属性/实体边界、无外部媒体、读块上限、字节大小格式、inode约束。模块：去重历史、删除发布前后崩溃恢复、缺失/替换/软链、冲突和补图阻断。真实中性HTTP：同页无iframe、原帖/补图仍可用、原文件和下载不变、占用/HEAD、删除确认/鉴权/CSRF/Origin/confirm/列表/410。完整回归+Python3.12专项，中性浏览器阅读/补图/删除；VPS备份迁移后只读验证，不删真实数据，不改Tunnel/Caddy。

API/测试入口：InlineArchiveParser(emit)、stream_archive(src,emit,max_pending)、format_bytes(value)、archive_deleted(db,id)、Store.delete_archive(id)、Store.finish_delete(row)。
