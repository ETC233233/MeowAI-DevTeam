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

## P0-02 · 执行账户核验仍然阻塞

核对官方 Harness `bb6cdc38265d7e445b9ae6e18ff025cc918a9b87`：

- [账户接口](https://github.com/deepseek-ai/deepseek-harness/blob/bb6cdc38265d7e445b9ae6e18ff025cc918a9b87/packages/account/deepseek-account/src/index.ts#L213-L256)的 `getState` 只证明凭据存在；`getProfile` 刷新失败可能返回缓存，[账号 ID 可空、余额单独返回且无 ID 或凭据代次](https://github.com/deepseek-ai/deepseek-harness/blob/bb6cdc38265d7e445b9ae6e18ff025cc918a9b87/packages/account/deepseek-account/src/types.ts#L38-L70)。[单次查询会拒绝在途切号](https://github.com/deepseek-ai/deepseek-harness/blob/bb6cdc38265d7e445b9ae6e18ff025cc918a9b87/packages/account/deepseek-account/src/index.ts#L393-L410)，但两次读取和稍后的执行不是一个原子操作。Remote watch 通知不能替代代次证明。鉴权失效还可能触发本地登出，本轮未调用真实接口。
- [账号模型只接受账号登录](https://github.com/deepseek-ai/deepseek-harness/blob/bb6cdc38265d7e445b9ae6e18ff025cc918a9b87/packages/llm/llm-deepseek-account/src/index.ts#L38-L41)。[通用鉴权的 auto 模式](https://github.com/deepseek-ai/deepseek-harness/blob/bb6cdc38265d7e445b9ae6e18ff025cc918a9b87/packages/account/deepseek-auth/src/index.ts#L167-L177)在调用方允许两类凭据时可回退到 Key。不能据模型名称推断所有收费操作的账户。
- 解锁条件：由可信 Harness 宿主证明新鲜的非空账户标识、登录代次和钱包来自同一授权，并在实际执行前对同一代次、同一计费通道复验。切号、登出、失联、过期或重启须使旧授权失效，禁止静默改用 Key。独立 Key 查询只作展示；相同金额或 Owner 声明不构成上述证明。

当前 `quota_center.matches_quota_binding` 不接受 DeepSeek 查询记录作为执行身份；`DeepSeekHarnessAdapter.trigger_attempt` 仍拒绝仅凭回调启动。离线 [严格模式回归](../tests/test_deepseek_identity_lifecycle.py) 覆盖同额换 Key 再换回、错误执行账户、声明挑战及钱包到期、刷新失败、删除 Key、重建 Hub 后恢复展示。均在派单前拒绝，未生成尝试或预留；这不是 Harness 登录或登出实测。
