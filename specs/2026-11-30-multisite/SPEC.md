# 2.0 多站管理

已确认原型：docs/prototype/multisite.html。本次全新部署，无旧配置/数据迁移；用户明确授权备份后清理目标实例旧数据。

保持单生产脚本/标准库。管理数据库保存管理员PBKDF2哈希、会话哈希及CSRF、站点配置及下次运行时间；每站稳定ID作为forum_key，独立数据库/output目录/Cookie。删除站点是停止监控，不删存档或站点历史。URL更改用于同站换域名；其他论坛新建站点。首次存档/补图/永久排除/确认删除契约继续有效。

首次启动生成0600一次性token文件；未初始化公开入口展示Setup Token及账户表单，由用户从终端读取令牌后粘贴填写。POST token+预登录会话CSRF用于创建唯一管理员，事务防抢占。密码至少12字符、哈希不保存明文；HttpOnly/SameSite=Strict会话，远程Secure，绝对12小时过期；登录限速；退出撤销，改密撤销其他会话。所有写接口校验Origin、CSRF、类型与有限请求体。Cookie仅同源站点请求，管理API只回传是否配置，不回传内容，不写日志。

默认CLI运行所有启用站点一轮，--serve运行Web，--scheduler运行常驻调度。systemd两个常驻服务（Web、调度），无旧daily timer。每站独立interval或daily UTC计划；错过仅补一轮，下一次从完成时间计算；失败继续计划，最多两站并发，站内所有写任务共享既有flock；配置变更对下一任务生效，不中断当前任务。移除/暂停自动任务，显式补图仍可进行。运行状态与下次时间持久化，进程退出通过flock/PID识别。

Web统一本地存档列表、站点过滤/查询/日期排序/20/50/100分页，保留原帖、流式正文、增量补图、失败面板、磁盘和删除确认。列表与诊断后台5秒快照，磁盘60秒后台统计，不回源。

验证：单元密码/计划/输入/Cookie隔离；模块SQLite唯一初始化/会话撤销/限速/任务计划及锁/配置持久化/站点身份隔离；真实localhostHTTP完整初始化登录设置、两站实际中性抓取/去重/并发、已有阅读补图删除回归、systemd生成与真实Ubuntu安装。公网仅验证未初始化入口与静态资源，不创建用户真实管理员；一次性链接交给用户完成初始化。

## 管理接口契约

所有路由带web.base_path。GET /api/sites返回sites（公开字段、cookie_set、queued/running/progress）、csrf和username；GET /api/hub/state及/api/debug/state返回聚合计数与磁盘快照；GET /api/archives接page/size(20/50/100)/sort(newest/oldest/archived_desc)/site/q，返回count和rows，row.id为site-local；GET /api/failures返回带站点action的队列快照。站点Cookie不回显。

JSON POST上限32KiB，均含csrf：/api/setup需token/username/password/confirm，/api/login需username/password，/api/logout撤销当前；/api/account需username/current_password/password/confirm。/api/sites/save需name/url/cookie/clear_cookie/enabled/plan/interval_minutes/daily_time/min_images，可选id；/api/sites/delete需id，逻辑移除；/api/sites/run需id或all；/api/failures/retry-all跨站入队。任务返回202及accepted/busy/message，无可执行返回409；其他输入400、未登录401、CSRF/Origin403。账户创建及登录旋转session cookie。

/post/site-local映射/s/site/post/local；站内阅读/下载/补图/删除继续既有接口、URLencoded csrf/confirm和站内锁，CSRF使用当前登录session。暂停仅关闭自动抓取，单站手动仍允许；移除不能新抓取，已有阅读及补图保留。初始化token与管理员为空时无源站请求。
