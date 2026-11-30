# 部署与数据库迁移

适用于用户明确授权更新既有Debian/Ubuntu安装。主机由当前会话提供，不在仓库保存私有域名、Cookie或token。

1. 本地完成全量测试与目标Python专项，检查diff和凭据，提交push。
2. 只读检查目标git status/HEAD、system Python、Web/timer/crawler状态及crawl_lock。工作区有修改不覆盖；抓取运行时先等待，不并行迁移。
3. 在/var/backups建立0700目录。保存旧HEAD和脚本，SQLite用Connection.backup建立0600一致性备份，并复制身份marker。不得只复制可能仍有WAL的主库；不输出配置或token。
4. git pull --ff-only。以已有服务账号执行Config.from_file和crawl_lock内Store初始化、recover（仅本地恢复，不调用crawl）。比对迁移前后archives/rejected/pending计数。
5. 重启Web，不启动crawl、不改timer或反代。验证service active，旧failed状态只清理标志，不能宣称一次新抓取成功。
6. 在目标机读取token至进程内存，依据config.web_host做Basic请求（Docker网关绑定应从Tunnel容器网络验证，不假定127.0.0.1）；通过公网HTTPS请求验证首页、只读API、静态脚本及存档HEAD（X-Archive-View: inline）和删除确认GET；严禁对真实存档执行测试删除。若有HTTPS反代，以正确SNI+证书校验测试同一路由；不输出真实标题正文或token，不触发POST。
7. 有错误时保留备份，勿用旧代码打开升级后的数据库。必要时停止服务、连同状态恢复备份后再回退代码；恢复前检查已有新写入，不静默丢弃。
8. 记录版本、计数、状态和HTTP验证结果，更新TASKS与TESTING后push；纯文档同步无需重启。
