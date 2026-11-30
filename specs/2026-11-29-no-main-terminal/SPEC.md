# 无首楼错误永久跳过

用户明确要求No main post found; unsupported template, login, or access restriction与非首楼错误同样处理：不可用终态，不计failed，旧失败队列完全匹配项转换，未来自动/手动不再请求；已有存档保留。复用ThreadUnavailable/unavailable_threads与schema6，不添加数据表。旧档扫描找不到首楼使用同一确切错误。其他网络/空图片/不同错误文本不扩大匹配。

验证：中性实际HTTP缺少所有postmessage的页面，不计失败且第二次不请求；旧档无首楼只标记状态不改文件；旧队列精确与近似原因区分；全部回归及Python3.12专项。按部署SOP备份后更新VPS，不触发真实抓取，不改网关监听或Caddy。
