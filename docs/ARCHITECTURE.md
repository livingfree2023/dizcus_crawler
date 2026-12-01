# 2.0 单脚本架构

生产入口discuz_archive.py，Python3.11+标准库，无构建依赖。Config无[forum]时启用管理模式；旧Config内部兼容入口供回归测试，不提供自动迁移。

## 管理与站点隔离

Hub独立SQLite目录，管理员、哈希会话、站点与run_queue持久化。每站ID自动递增且不复用，site-ID为forum_key；输出output/site-ID、状态data/sites/site-ID/archive.sqlite3。修改同站URL/Cookie/计划保持身份与文件，移除只标记removed；source Cookie只在精确同源请求通过unredirected header发送，外域及跨源重定向不携带。

后台Web快照线程每5秒读取本地各站数据，合并未删除存档和失败队列；磁盘每60秒后台统计。列表/API只读内存快照，不发外部请求、不阻塞遍历输出目录。站点公开设置只含cookie_set，不含secret。全局列表id为siteId-localId，站内阅读及写操作委派到/s/siteId，既有净化、原字节下载和锁协议复用。

## 鉴权

首次生成0600 setup-token.txt；未初始化时直接展示Setup Token输入表单，GET不回显或接收query中的token。POST token加匿名会话CSRF创建唯一admin，SQLite事务防重复；用完删除token。PBKDF2-HMAC-SHA256/600000轮/随机salt，密码12–1024字符。session仅存SHA256摘要，HttpOnly/SameSiteStrict/远程Secure，绝对12小时；匿名30分钟。登录peer与全局账户桶10次/15分钟，失败日志不含username或password。

登录验证后在BEGIN IMMEDIATE重新核对账户hash+username并原子创建会话，避免旧密码在并发改密后重新获得会话。改密要求当前密码，同事务更新hash、撤销其他session、旋转当前CSRF。写接口必须会话/CSRF/Origin/Fetch-Site校验，JSON32KiB（Cookie16KiB）；旧站内表单1KiB。静态资源中性公开，业务API需登录。CSP拒绝iframe，界面外链JS/CSS，用户文本用textContent。

## 调度

Web与scheduler两个常驻systemd服务，旧daily timer被移除。scheduler.lock保证每库一个调度循环；每2秒检查启用站点due，interval从任务完成起计算，daily按UTC下一时刻。错过计划补一轮，不累积补跑。Web线程仅处理鉴权手动任务，两个worker-N.lock限制跨进程同时两站；站内既有crawl_lock隔离自动/手动/补图/删除。

抓取全部及批量失败重试进入run_queue，按站点去重，同站不同kind冲突明确返回；queue.lock串行调度，队列保留到任务结果同事务提交，进程中断后重启重试。暂停/移除取消待启动项，当前任务继续其配置快照。单站失败不影响其他站点，每站progress及last_run/next_run持久化；日志worker字段识别site-ID线程。读取接口不触发抓取。

## 抓取与归档

Client urllib限速、robots、有限重试、响应大小与图片魔数验证。每帖ImageWindow有限并发4路（最多8），顺序消费并有界缓冲。精华扫描支持classic/X/常见伪静态，仅首楼白名单正文，剔除广告、回帖、交互、外部活动内容。成功原图片字节内嵌HTML，GIF不转码。

Store继承schema7不可变历史、阈值永久排除、失效终态及不覆盖发布。图片不足不保存正文；成功后不重抓，移出HTML不影响历史。手动补图仅失败URL；旧档显式rescan按hash去重并追加，原正文/已保存图片冻结。详见DATABASE。

## 阅读与删除

O_NOFOLLOW/O_NONBLOCK打开regular file；UTF8增量解析128KiB块，白名单输出同页，去首h1/head/scripts/forms/events/iframe/CSS，ID加前缀、图只允许内嵌安全格式。原文件和download不变；可信标题/原帖/补图/占用/删除控件与正文隔离。无内层纵向滚动。

删除GET仅确认；鉴权表单POST必须confirm=delete，持站内flock。墓碑先提交，核验inode后unlink/fsync再完成，异常待恢复不误删替换文件；已删除历史继续known跳过。缺失文件允许隐藏，不重建；所有读取/补图入口410。

## 部署与离线

--install/uninstall仅操作固定marker unit，服务普通账号运行，解释器/路径/权限探针和systemd-analyze verify先行。安装web.enabled=true时两个服务常驻；卸载保留数据。管理部署不在config放用户密码或网站Cookie。HTTPS交由既有代理/Tunnel，secure_cookie须true。PWA按base_path隔离，只缓存中性离线资源，不缓存登录业务内容。

每站磁盘限额按已登记本地 HTML 分配空间统计。后台快照记录 site_storage。归档和补图写入临时文件后先检查单篇大小，成功发布后按发帖时间（缺失时使用归档时间）清理；删除前比对摘要并交由删除日志恢复。调度器每 30 秒在站点锁下处理存量超额与待恢复记录，包括暂停站点。修改限额与本站任务互斥，避免活动任务使用旧限额删除存档。
