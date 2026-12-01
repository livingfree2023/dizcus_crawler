# 抓取历史与首次存档

## 存储位置及身份

- 使用 Python 标准库支持的 SQLite，存放于 `data/archive.sqlite3`，与 `output/` 中的 HTML 分开管理。
- 归档身份为配置指定的稳定 `forum_key` 加帖子 `tid`，建立联合唯一约束。同一帖跨板块出现或列表参数变化不影响身份；同一论坛更换镜像域名时沿用 forum_key。
- 成功记录包含 forum_key、tid、首次归档标题、相对文件路径、UTC 归档时间、文件字节数和 SHA-256。正文与图片只存于 HTML，不复制到数据库。
- schema v2 引入 `rejected`，保存 forum_key、tid、available_images、min_images、reason、rejected_at；不保存被跳过帖子的正文或图片。旧库在下次抓取持锁后事务升级，原成功记录、待完成记录和身份原样保留。
- 标题不能充当唯一键；同名帖子可能不同，已归档帖标题也可能在源站变更。

schema v3 引入 `archive_dates` 侧表，以 forum_key+tid 关联成功记录，保存规范化的原始发帖时间。日期与成功记录同事务提交且禁止更新/删除；已准备的 HTML 元数据可用于崩溃恢复。旧记录不回填，不改写原 HTML。只读服务兼容旧库。当前schema v7：v4加入image_manifests（首次及当前失败清单）、image_versions（只追加的有效文件摘要）、image_jobs（待发布补图恢复记录）；v5加入crawl_failures可重试队列，v6加入不可变unavailable_threads（forum_key、tid、reason、marked_at），表示用户指定的首楼失效终态。旧库在持锁写任务中事务迁移，不重抓或回填旧内容。

## 不可更新规则

1. 扫描精华列表后先查询成功和永久跳过历史。任一命中立即跳过，不请求正文和媒体，也不再次核验该帖的精华置顶标记。
2. `min_images > 0` 时成功图片足量才保存正文与成功图片；不足则写入 rejected 终态，没有 HTML 或 pending。`min_images = 0` 或未配置时沿用旧版全部目标图片完整后才保存、失败允许重试。
3. 已成功记录是终态，常规运行不能改写、重命名、覆盖或主动刷新。源站后续编辑或删除都不影响本地副本。用户明确点击补图是唯一例外：使用首次保存的失败URL补回原位置，不请求源帖正文、不重下成功图片。原archives行保持不可变，有效文件摘要取最新image_versions。
4. 成功记录对应HTML被移走或删除是正常使用场景。抓取不检查该文件是否存在，不计failed，不重抓；--check只报告missing_files信息并允许正常退出。仍在本地的文件若摘要不符或路径不安全，检查仍报告错误。
5. 卸载服务、更新程序均保留数据库和 HTML；备份与迁移须成对保留。删除数据库会丢失去重依据，不能自动当作安全重建。
6. `rejected` 和成功归档一样不可更新或删除。调低阈值、更换 Cookie、图片恢复或源帖编辑都不解除永久跳过；既有成功存档不按新阈值回溯。
7. 数据库触发器保证同一 forum_key+tid 不能同时出现在 rejected 与 archives/pending，避免已排除的帖子意外存档或已有完整快照被改判排除。

## 文件与数据库一致性

SQLite 与文件系统不能构成同一个原子事务。`pending` 表持久化待提交记录，包含预定路径、临时文件名与已验证文件的摘要；文件完成写入并 fsync 后，使用同目录硬链接发布，禁止覆盖已有文件，再在同一数据库事务里插入成功历史并删除 pending。

崩溃恢复先核对待提交记录与本地最终文件，匹配后直接补记成功，不能因成功记录尚未落库就重新抓取。如果只留下未完成临时文件，则属于失败尝试，可清理并重试。用进程锁和数据库唯一约束共同防止手动任务与定时任务争抢。

输出目录 `.discuz-archive.json` 与 SQLite `meta.identity` 绑定，防止历史丢失后自动重新初始化；marker 与历史同样需要备份。仅有 rejected 没有 HTML 时也受身份保护。成功表与 rejected 的 UPDATE/DELETE 均由触发器拒绝。`pending` 文件若已准备好却丢失或损坏，拒绝自动重新下载以保护首次接受归档的版本。

marker内容是随机identity和格式version，不含帖子列表、下载进度、Cookie或Web密码；用户只需移动已完成的HTML。删除或移动marker与移动HTML不同，仍属于身份保护失败。Web访问已移走的HTML返回404，不终止服务；先打开文件再发送响应，避免并发移走导致重复发送错误响应。

备份前停止抓取与阅读服务，复制完整工作目录中的输出和状态；不要在任务仍写入时仅复制一个 SQLite 主文件。恢复时保留相对目录布局与输出 marker。

## Web 读路径

列表仅查询成功记录并分页；阅读仅加载记录指定的本地文件。读取与诊断均不访问源论坛。SQLite 和运行状态目录不通过静态服务公开。

实时进度 `progress.json` 是独立的运行观测数据，不承担永久去重；损坏或丢失不影响 archives/rejected/pending。安装时对该具名状态文件的 root 所有权迁移与数据库一致处理，不递归接管其它账号的数据。

`--check` 和 `/api/debug/state` 返回 rejected 计数，但不将业务筛选当成本地完整性错误；旧 v1 历史在尚未触发写入迁移时也可只读查看（rejected 为 0）。

## 手动补图与失败队列

新HTML在head中嵌入base64 JSON失败清单（URL、原始Referer、占位符、原因及目标图片总数），无外部图片自动加载；初次成功提交时同步保存image_manifests，pending恢复仅从已校验文件提取。清单本地敏感，不在公开文档或日志泄露原URL参数。

补图持有crawl_lock，验证有效摘要后只请求清单失败URL，替换对应占位；生成完整临时HTML并fsync，先提交image_jobs，再原子replace原文件，最后同事务追加image_versions、更新清单及删除job。恢复校验旧/新摘要完成本地发布，不联网。目标移走时清理待发布记录且不重建；replace后已移走则保留新版本摘要。--check使用有效摘要并统计未恢复job。文件名、原始标题、日期和去重终态不变。

crawl_failures以forum_key+tid去重保存title/url/reason/time。仅已确认精华身份的帖子抓取失败入队，板块错误/未证实精华不允许绕过筛选重试；成功存档或转rejected同事务移除。缺图项从image_manifests派生，已修复自动消失。无清单旧档不猜测失败数；用户可明确触发重扫候选图比对建立legacy清单，见下节。批量点击时获取队列快照，以同一跨进程锁串行处理，不更新首次成功的正文。

## 旧档初始化与首楼失效

旧档重扫在验证本地有效摘要后读取当前原帖首楼及附件URL，采用共享image_candidates过滤规则。旧HTML中的嵌入图片按SHA256建立known_hashes；以现有journal发布补图区占位和legacy清单后才下载候选。命中已有hash时移除占位，不插入图片；新增图仅补图区追加。当前原帖的正文、标题和日期不写回旧档。候选URL总数不是首次缺图总数；无法区分源站后续新增图。后续仅请求清单未完成项。

ThreadUnavailable保留确切错误文本Server returned a reply instead of the first floor，来自显式非首楼楼层证据。普通抓取、失败重试、旧档重扫均持久标记unavailable_threads并移除crawl_failures，不计failed；后续扫描在请求正文前跳过，Web手动入口410且不发源站请求，缺图项从队列隐藏。允许与旧成功存档共存以保留阅读，不允许新archives/pending插入。v5旧失败队列中reason完全匹配者在v6事务迁移中转为该终态；其他网络/权限错误不套用此规则。

1.8.1按用户要求扩展不可用终态：No main post found; unsupported template, login, or access restriction（确切全文）与显式非首楼响应同样处理。旧档扫描未找到首楼统一使用该原因；启动Store事务将旧队列中两种原因的精确匹配项转为终态，不匹配其他错误后缀或网络失败。schema仍为6。

## 确认删除（v7）

deleted_archives保存archive_id、deleted_at、原dev/ino与pending。字段及记录不可改删，仅pending=1→0完成转换允许。先持久化墓碑再unlink并fsync，后提交pending0；前后崩溃均可本地恢复。路径缺失是正常情况，不重建；inode变化/软链/非普通文件拒绝误删，pending保留并记录日志，恢复其他任务继续。

archives、日期、补图版本及去重身份不删除。删除是用户显式确认对HTML文件的操作，不删除论坛原帖，也不重建文件。列表和缺图队列过滤墓碑，known照旧命中；读取/raw/download/补图均关闭，后台补图也在网络前跳过。--check不把确认删除当missing_files，但未完成删除计pending。诊断archives是历史总数，deleted单列；首页篇数为未主动删除的记录，手动移出的未删除历史仍沿用旧契约。

同页阅读仅过滤HTTP输出，原HTML和原摘要不变；下载仍为原字节。单帖占用来自打开的实际文件，不拿旧archives.size替代补图后文件大小。

## 2.0 管理存储与多站隔离

当前新部署使用单独的管理数据库data/hub.sqlite3，不与站点schema7历史混用。每站稳定自动递增ID，不复用；对应forum_key为site-ID、状态data/sites/site-ID/archive.sqlite3、输出output/site-ID。上述首次存档/永久排除/失效/删除契约在各站独立成立。

管理表：admin唯一id=1/username/PBKDF2-hash；sessions仅token摘要、CSRF、认证状态和绝对过期时间；login_limits账户与peer限速；sites独立name/url/cookie/enabled/removed/plan/interval_minutes/daily_time/min_images/next_run/last_run/revision；run_queue以site_id唯一保存kind/items/queued_at。hub_meta.version=1与站点PRAGMA user_version=7分别管理，不能混用。

网站Cookie为HTTP请求头字符串，明文仅在0600管理库内持久化，用于发起请求；Web/API仅公开cookie_set，备份需同等保护。密码永不明文保存，session仅SHA256。setup-token.txt为0600随机一次性能力，初始化事务完成后删除，不在config中保存账户。

sites移除只更新removed/enabled，不删除任何历史或文件。编辑URL仍使用原site_id；切换到不同论坛须新建站点。管理库及所有站点库/output应作为整体备份。新实例不自动导入旧库；当前任务用户已授权备份后清理旧实例。

run_queue保留至worker结束，结果last_run/next_run（crawl时）与队列删除在同事务提交。中断后flock由OS释放，重启可继续队列；先前已发布的本地存档依旧由Store恢复且去重，不覆盖首次版本。同站同kind重复提交去重，不同kind显式冲突；暂停/移除取消待启动项，已有worker不受影响。

管理库 sites 增加 disk_limit_bytes（0 不限额），既有站点自动补 0。清理复用 deleted_archives 并保留 archives；单篇超出限额写入 rejected，reason=archive_exceeds_disk_limit，图片计数 0/1 仅用于兼容既有约束。
