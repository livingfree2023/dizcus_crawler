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

## 2.0 用户明确授权的全新部署

只在用户已明确授权清理该实例数据时使用；不套用旧库迁移流程。

1. 全量与目标Python测试通过，push；只读确认目标工作区、服务/锁、路径和文件系统。保留现有私有监听/端口/base_path/HTTPS Cookie配置，不修改Tunnel/Caddy。
2. 停Web、timer、crawler，确认无运行锁。创建root0700私有备份目录，保存HEAD/脚本/配置/unit；静止SQLite再用backup生成0600一致性备份。旧output和data在同文件系统时移动到备份目录以保留全部旧HTML和身份文件；不在活动目录复用。
3. 生成无[forum]/token_file的干净配置，新建服务账号所有的output/data。以系统Python安装两个常驻服务，移除旧timer；systemd-analyze校验与权限检查必须通过。
4. 确认Web/scheduler active、timer不再启用、管理库sites/admin/queues均0、初始化token0600且服务用户可读。检查公网初始化表单含Setup Token输入框、不回显真实token、资源200及业务API401。不得替用户创建生产管理员；用户从服务器终端获取token并在网页填写。
5. 记录备份路径在私有会话交付中，公共文档不含主机/域名/凭据。后续配置由用户在网页添加；无站点时不触发真实抓取。

## 2.x 保留数据更新

Web 和调度器都从同一脚本启动。检查工作区和站点锁，空闲时暂停两个服务，对管理库执行 SQLite 一致性备份并保留旧脚本、配置与提交号。将私有 umask 限于备份操作，快进到已推送且测试通过的提交。确认既有服务账号能读取脚本，再启动并检查两个服务。比对站点及存档历史计数，通过公网验证入口与鉴权。新增磁盘限额字段默认为 0，生产验证使用只读检查，限额清理测试使用专用临时数据。
