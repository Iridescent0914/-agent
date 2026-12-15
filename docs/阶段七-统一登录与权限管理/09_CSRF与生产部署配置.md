# CSRF 与生产部署配置

日期：2026-12-10。生产模板已提供，本地仍按原开发 Compose 运行；尚未配置真实域名和证书、也未切换公网服务。

## 请求防护

继续使用服务器会话表与 HttpOnly Cookie。新增全 API 写请求的 CSRF 校验，并保留 Origin、SameSite 和服务端权限控制。使用方式参考 [OWASP CSRF 防护建议](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)。

- 首次 `GET /api/v1/auth/me`（未登录返回 401 也正常）设置匿名 HttpOnly nonce Cookie，并返回 `X-CSRF-Token`。
- POST、PUT、PATCH、DELETE 请求携带最近有效的 `X-CSRF-Token`。登录、注册和密码恢复也需要；GET/HEAD/OPTIONS 不需要。
- 登录成功时 token 与新会话绑定，登出后回到匿名 nonce。前端只在内存中保留 token，统一 fetch 客户端和带进度的 XHR 文件上传都已接入。
- 错误或过时 token 返回 `403 csrf_invalid`，不自动重放写入；刷新页面重新取得安全状态再操作。这样不会为了恢复 token 重复创建作业或重传文件。
- 同一 token 不能跨不同会话使用。CSRF 校验通过之后仍需验证教师身份、资源归属和管理员权限。

开发环境保留 `math_import_session` 和 `/api/v1` Cookie 路径。生产使用 `__Host-math_import_session` 与 `__Host-math_csrf_nonce`，要求 Secure、HttpOnly、SameSite=Strict、Path=/，不设置 Domain。切换环境时原开发 Cookie 不作为生产凭据，需要重新登录。生产启动校验拒绝关闭认证、CSRF、限流、Secure Cookie，拒绝开放注册和非 HTTPS/带路径/含通配符的来源配置。

非浏览器维护脚本需先 GET me，保存 Cookie 与响应中的 token；每次认证成功后更新 token，写请求带该头。`reset_admin_password --verify-local-api` 与并发测试账号准备脚本已兼容。不应把 Cookie 或 token 放进命令行参数、日志或 Git。

两位开发者同步时，应同步本批前后端代码并升级至 0057，再重新加载页面。只升级后端而继续使用旧前端，会因旧前端没有发送 CSRF 头而拒绝写请求；不能以关闭 CSRF 来替代完整同步。

## 独立生产模板

仓库新增 `docker-compose.production.yml`、`.env.production.example`、`frontend/Dockerfile.production` 和 `frontend/deploy/nginx.conf`。**不要和开发 Compose 叠加启动。**

1. 先按[数据库最小权限与协作同步](11_数据库最小权限与协作同步.md)生成专用数据库密钥文件，再将 `.env.production.example` 复制为被 Git 忽略的 `.env.production`，填写真实 HTTPS 来源、独立数据目录和证书目录。业务与迁移使用不同账号，密码不放入真实 `.env.production`。已有生产库须保留原数据库初始化密码。
2. 证书目录提供 `fullchain.pem`、`privkey.pem`。私钥不入库。由实际部署方安排证书签发与自动续期，在续期后重新加载 nginx。
3. 生产数据目录必须独立于开发数据，先备份并有计划地导入所需数据。后端以 UID/GID 10001 运行，该目录及必要的 web/uploads 子目录须允许该用户写入。目录还需有正式知识目录 `knowledge_graph_catalog.json` 和对应题图等运行资料；空目录和空数据库不会自动变成已有题库。数据库备份、正式题库导入及两位开发者数据库合并另行执行，不由这个模板自动处理。
4. 使用 `docker compose --env-file .env.production -f docker-compose.production.yml config --quiet` 校验，确认配置后用同一组参数 `up -d --build` 启动。该文件使用独立项目名和数据库卷，不发布 PostgreSQL、后端或内部打印端口。
5. 浏览器只访问同一个 HTTPS 域名。nginx 提供编译后的前端，代理 `/api/` 与题图；编译后的 `/assets/*.js`、CSS 和字体仍由前端静态服务提供。HTTP 80 跳转 HTTPS，内部 8080 仅用于受控的冻结试卷 PDF 渲染。
6. 模板固定代理 IP 为 172.31.20.10，Uvicorn 只信任该 IP 的转发头；nginx 覆盖客户端传入的转发头，数据库限流取实际请求来源。若与部署网络冲突，需同时调整子网、前端固定 IP 与 `--forwarded-allow-ips`。不要改成信任所有来源。
7. 新生产库需要先创建管理员，可使用 `python -m scripts.create_import_teacher admin --admin --credentials-file /app/data/import-admin-credentials.txt`。这个脚本遇到同名账号会重置密码，因此仅在确认目标库与账号后使用；已有管理员改密应优先使用带数据库名和 UUID 校验的 `reset_admin_password`，不要覆盖协作者的凭据文件。

生产入口启用 TLS1.2/1.3、HSTS、禁止 MIME 嗅探、禁止第三方 iframe 和 Referrer 限制；nginx access log 关闭以避免请求参数意外留存，应用业务/认证审计仍在数据库。真实服务器还需安排访问日志策略、备份恢复、监控、证书续期和配置密钥管理。模板没有实现 MFA、学校统一身份认证、找回邮件/短信或完整 CSP 策略。

## 生产模型任务

此前阶段六默认只允许运行在开发/测试环境。新增明确的生产开关 `STAGE6_PRODUCTION_ENABLED`；必须同时开启 `STAGE6_ENABLED`，并配置真实视觉及文本 provider 才能在生产使用阶段六。生产启动发现该开关已开但 provider 为 fake、缺少密钥或配置不完整时直接拒绝启动，不会静默用模拟结果批改。

生产示例默认关闭计费任务，模型调用次数、费用和并发配置需按试用规模单独确认；本次没有调整实际本地模型额度或并发限制。批量入库 S2 同样需显式配置并开启，保留原有预算控制。答题卡保留 7 天、每 7 天清理的规则与正式成绩、画像保留规则不变。

已验证前端生产构建、Compose 配置结构和后端生产安全校验。真实域名的 HTTPS 连通、证书续期、反向代理真实来源以及生产导出/模型完整链路仍应在部署服务器验收，不能用模板存在代替部署通过。
