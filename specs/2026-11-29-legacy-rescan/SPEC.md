# 旧存档重扫并增量补图

用户明确接受：首次允许候选图片下载比对，缺图追加末尾。旧档无URL映射及占位，不能识别原帖后续新增图；当前原帖图片集作为候选。只读页不访问源站。手动Basic+CSRF+Origin POST /api/post/id/rescan-images，复用现有flock及后台线程。只接受当前forum的已有本地legacy档且无清单；移走/摘要不符则拒绝，不重建。

只扫描原帖首楼正文与首楼附件，沿用广告/权限/占位/表情过滤、源URL选择优先级，不抓回复。取得候选URL后先将补图section、占位、legacy清单及已有图片SHA256集合通过现有journal原子发布，再下载候选。旧正文/成功图字节保持；新增图追加到旧article之后，不能恢复原位。URL下载内容若命中已有hash则删除补图区占位，不插入重复图片。每次成功追加更新hash集合，失败项保存。后续仅处理清单失败项，不重扫正文、不重下已完成候选。中断恢复沿用image_jobs；只在用户再次点击后继续网络请求。

扩展manifest legacy/known_hashes；后续用户要求加入schema6 unavailable_threads，确切非首楼错误永久跳过且不计失败。v5历史队列完全匹配项迁移为终态；旧new-format失败清单仍按原占位补图。空候选/无首楼/无权限拒绝建立假成功清单，旧档保持原样。总数为重扫候选URL数，不冒充初始缺图数。

验证：中性真实HTTP+SQLite，首次允许重新下载成功图比对、body冻结、哈希去重、失败清单持久化与后续只补失败、不重新扫/重复初始化、移走/权限/空候选、鉴权CSRF及前缀、原有完整回归。VPS只读验证按钮，不触发真实旧帖重扫。Cloudflare说明仅提供配置，不擅自修改Tunnel/Caddy/DNS。

用户明确不修改Caddy；后授权将crawler.web.host改为Docker宿主网关，保持端口/token/base_path，纯Tunnel接入。配置已备份并重启；容器网络及公网无认证401验证通过。后续部署保留此配置，不改Caddy、Tunnel或DNS。
