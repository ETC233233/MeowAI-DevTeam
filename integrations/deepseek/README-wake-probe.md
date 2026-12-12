# 本地适配说明
- DeepSeek 的 wake-readiness-probe.mjs 保留历史触发载荷的解析，用于离线测试。插件加载不会注册派发、监听触发文件或调用模型。真实执行需要服务端验证执行授权、钱包归属和成本上限。
- Antigravity 插件模板在 ../antigravity/。先用 Neon 和独立成员角色 gemini-neon。模板中的 Python、MCP 入口应指向本机文件，不要把成员令牌写进文档。入口默认 8765；若测试服务监听 8766，把 --port 8766 加入入口参数。
