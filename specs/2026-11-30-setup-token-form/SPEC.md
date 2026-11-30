# 网页填写初始化令牌

用户要求首次初始化改为网页输入Setup Token。未初始化时首页和/setup均直接显示token/用户名/密码/确认表单。token为password输入、required、autocomplete off、禁止拼写检查；仅POST JSON提交给既有token+CSRF验证，GET query不注入HTML或自动填写。初始化完成仍关闭入口，保留既有数据和token，不重新部署或清空数据库。

无需新API或schema。更新静态原型、README/架构和部署说明；单元/HTTP测试覆盖页面公开但token不泄露、GET query不回显、空/错误token失败且不删除文件/创建账户、正确token成功和重复拒绝、CSRF保持；浏览器在临时实例验证错误提示及成功进入，使用中性临时凭据。部署使用既有私有备份流程，仅更新脚本重启Web，保留账户/站点/历史。

追加用户要求：专属域名直接使用根路径。目标config.web.base_path改为空，保持监听/端口/secure_cookie和Tunnel不变；不清空data/output，不旋转setup token。补根路径真实HTTP初始化/认证/资源/PWA测试，公网验证根入口无旧后缀。
