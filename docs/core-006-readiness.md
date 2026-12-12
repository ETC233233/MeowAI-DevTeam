# CORE-006 · DeepSeek 自动唤醒前检查

在工作台设置页查看「DeepSeek 额度采集配置」。打开设置仅读取本地签名记录，不发送推理请求。保存或手动刷新查询密钥沿用原有余额采集流程。

## 余额和执行权限

采集器使用本机采集密钥对查询凭据计算带用途标识的 HMAC，随余额记录一起签名。设置页只显示核验结果和有效余额，不返回比对标签。密钥切换、签名失效、过期或缺少标签时，不沿用旧余额。旧记录需刷新一次。锁屏清空页面中的读数。

[官方余额接口](https://api-docs.deepseek.com/api/get-user-balance/) 提供余额和可用状态。查询密钥标签只能证明前后使用同一查询凭据，不能证明 Harness 的登录账户归属。严格派单仍要求独立的账户证据。

## 唤醒检查

设置页列出派单开关、客户端、预算门禁、执行账户和受控执行器的阻塞项。任务编制预览和确认按选中的执行或复核通道检查，DeepSeek 不依赖 Antigravity 桥。余额核验结果不授予执行权限。

## 两条登录通道可以共存

[账号通道](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/llm/llm-deepseek-account/README.zh.md) 使用 deepseek-account。用户在开发平台完成登录，MeowAI 不收集手机号和验证码。账号退出不能转用查询 Key 执行。

[API Key 通道](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/llm/llm-deepseek-api-key/README.zh.md) 为 deepseek-official，有独立的凭据解析与模型目录。MeowAI 的余额查询直接调用官方只读 API，不启用此推理通道。两条通道可在 Harness 中共存，当前项目只派发账号通道。观察到其他通道时，保留预算等待对账，不自动重试。通道相符只说明鉴权类型相符，无法证明钱包归属。
