# 进度
- [x] 用户确认首次候选图下载比对、缺图追加末尾及原帖后续新增图边界。
- [x] 共享候选过滤、旧图hash去重、清单持久化与失败续试。
- [x] 顶部入口、计数及中性浏览器验证。
- [x] 非首楼响应永久失效、不计失败、移出队列；schema6迁移旧记录。
- [x] 完整149项通过（52.810秒），Python3.12专项11项通过（6.460秒）。
- [x] 用户授权Web绑定Docker宿主网关，容器网络/公网401；保持纯Tunnel，不改Caddy。
- [x] 文档、push、VPS备份更新及只读验证。

## 【Handover 备忘】
全部完成。代码0d3a589，生产1.8.0/schema6。Python3.14全149项通过（52.810秒），Python3.12旧档/终态11项通过（6.460秒），中性浏览器完成候选比对及末尾补图。

VPS已在私有目录备份旧脚本/config/identity及SQLite一致性副本后部署：archives510、rejected209、pending0不变；20条确切非首楼失败转不可变终态，失败队列22→2。纯Tunnel公网未认证401、认证首页/API200，version1.8.0、unavailable20，旧档重扫按钮200；Web/timer active。未触发真实旧帖重扫。

用户明确不修改Caddy，自动审批拒绝的Caddy操作未执行。后用户明确授权crawler.web.host精确绑定Docker宿主网关，配置已备份、容器网络和公网验证通过；保留端口/token/base_path。不要还原为127.0.0.1或修改Caddy/Tunnel/DNS。

原帖显式返回非首楼时自动/手动不再请求、不计failed；旧archive保留阅读。只迁移reason完全匹配者，其他失败继续重试。无待办。
