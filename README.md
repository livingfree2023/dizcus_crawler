# Discuz 存档

将多个 Discuz 论坛的精华主帖保存为独立 HTML，包含原尺寸图片和 GIF，可直接离线阅读。仅依赖 Python 3.11+ 标准库，生产入口为单脚本 `discuz_archive.py`。

- 网页设置管理员账户，管理多个网站及各自的 Cookie、图片门槛和抓取计划。
- 统一存档列表、来源筛选、标题搜索、发帖时间排序和20/50/100条分页。
- 同页阅读，保留原帖链接、单帖磁盘占用、补图及确认删除。
- 每帖首次存档后不自动更新；补图仅下载之前失败的图片。
- 成功图片不足门槛永久跳过；移走 HTML 或删除本地存档不会导致自动重抓。

## 快速开始

```sh
cp config.example.toml config.toml
python3 discuz_archive.py --config config.toml --serve
```

访问配置的地址。第一次需要使用初始化链接，防止公开实例被他人抢先注册：在服务器终端读取启动信息所示的 `setup-token.txt`，访问 `http://127.0.0.1:8080/setup?token=该文件内容`，自行设置用户名和密码。创建成功后链接自动失效。不要分享链接或输入真实凭据到演示原型。

进入首页「设置 → 网站管理」添加论坛主页或精华板块 URL。Cookie 使用浏览器请求头里的 `Cookie` 字符串（例如 `name=value; other=value`），不包含 `Cookie:` 前缀；不需要登录的网站可留空。每站独立保存，编辑时不会回显旧值；留空保留，勾选清除可移除。

抓取计划支持每隔若干分钟/小时，或每天指定时间，**每天定时使用 UTC**，界面会标明时区。新网站首次自动任务在下一个计划时间执行，也可立即手动抓取。修改设置立即保存，正在执行的任务继续使用启动时设置。

## 后台运行（Debian / Ubuntu）

将脚本和配置放在持久目录（例如 `/opt/discuz-archive`），使用系统 Python：

```sh
sudo env -u SUDO_USER /usr/bin/python3 discuz_archive.py --config /opt/discuz-archive/config.toml --install
```

安装后启用两个常驻服务：

- `discuz-archive-web.service`：网页阅读和管理。
- `discuz-archive.service`：各网站独立调度，最多同时执行两个网站任务。

「抓取全部」会对启用站点排队，超过并发上限的任务等待；单站自动、手动和补图任务不会重叠。暂停只关闭自动监控，仍可手动抓取；移除网站保留全部已有存档与历史，不再监控。

```sh
journalctl -u discuz-archive-web.service -u discuz-archive.service -f
sudo /usr/bin/python3 discuz_archive.py --config /opt/discuz-archive/config.toml --uninstall
```

卸载只移除服务，保留配置和存档。也可不安装服务，分别使用 `--serve` 和 `--scheduler` 运行两个进程。不加运行模式时对启用站点执行一轮。

## 配置与反向代理

`config.toml` 只设置部署路径、监听地址和请求限制；管理员、网站及计划在网页设置，不再填写账号或 token_file。

- `[web] host / port`：监听地址和端口。
- `base_path`：子路径部署，例如 `/archive`；代理应原样转发此前缀。
- `secure_cookie = true`：通过 HTTPS 代理或 Cloudflare Tunnel 访问时开启；仅本机 HTTP 调试使用 false。
- `[request] timeout`：每次网络阻塞操作的超时，不是整个图片任务的总时限。
- `image_workers`：每站图片并发数量，1–8，默认4。

Cloudflare Tunnel 将服务 URL 指向运行进程所在网络可达的 HTTP 地址，外部访问保持 HTTPS。如果 Tunnel 在 Docker 中，`127.0.0.1` 指向容器自身，需使用宿主机可达地址；应用仅监听必要的私有地址。

## 存档规则与日常使用

每帖一个 HTML，文件名使用标题，重名时增加后缀。图片内嵌原始字节，不压缩或缩放源文件；阅读页面按屏幕宽度显示。原始发帖时间无法识别时显示「未知」。

修改网站 URL 仅用于同一论坛换域名；另一个论坛请新建网站。修改或移除网站不会删旧存档。已存档内容不随源帖编辑而改变，已永久排除的帖子也不会因改 Cookie 或阈值重新尝试。

补图只处理记录的失败项；无清单的旧 HTML 可显式重扫候选图片、比对内容，并把新图追加到末尾，原正文与已有图片保持。原帖失效不计入可重试失败。

本地删除需要确认，删除后保留历史，不再自动下载。HTML 可以移到其他目录，程序会继续运行；页面对已移走的文件提示不可用。备份应涵盖配置、完整状态目录和输出目录，不要单独删除历史数据库。

登录会话12小时过期。密码只保存加盐哈希，退出撤销当前会话；修改密码需要当前密码并使其他登录失效。数据目录包含网站 Cookie，请限制访问权限。

2.0 本次采用全新部署，不自动迁移旧实例。部署前先备份，勿用新管理库覆盖旧历史。
