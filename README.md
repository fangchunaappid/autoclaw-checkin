# AutoClaw 每日签到

自动完成 AutoClaw 的每日签到并领取活动积分，支持多账号、自动续期和飞书推送。

基于 [L0NE-6/AutoClaw-Daily](https://github.com/L0NE-6/AutoClaw-Daily)（MIT），按「短信登录工具 + 单文件签到脚本 + GitHub Actions」的方式重新整理。

## 它做了什么

1. 调用签到接口完成当天的「每日签到」
2. 读取积分流水，确认当天的「活跃即发」活动积分是否到账；没到账时会触发一次发放并复核

签到和活动积分都是幂等的：当天已完成时接口会直接返回「已完成」，不会重复加分。

## 第一次使用

### 1. 短信登录

```powershell
pip install requests
python autoclaw_login.py
```

按提示输入手机号，收到验证码后输入验证码。登录成功后终端会输出一行内容，填到 Secret `AUTOCLAW_TOKENS`。

也可以直接带上参数：

```powershell
python autoclaw_login.py --note 主号 --verify
```

多账号：每个手机号分别运行一次，把输出的行用换行拼在一起。

### 2. 配置 Secrets

仓库 → Settings → Secrets and variables → Actions → New repository secret：

| Secret | 必填 | 内容 |
| :--- | :--- | :--- |
| `AUTOCLAW_TOKENS` | 是 | 登录工具输出的账号行，多账号每行一条 |
| `AUTOCLAW_CACHE_KEY` | 是 | 任意一串较长的随机字符，用来加密保存续期后的凭据 |
| `FEISHU_WEBHOOK` | 否 | 飞书自定义机器人的 Webhook 地址 |

`AUTOCLAW_CACHE_KEY` 可以用这样的命令生成：

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

### 3. 试运行

仓库 → Actions → AutoClaw Daily Checkin → Run workflow。想确认飞书能收到消息，勾选 `force_push`。

工作流每天北京时间 08:35 和 12:20 各运行一次。已签到的账号再次运行只显示「今天已签到」，不重复推送。

## 账号行的格式

```
备注|token|refresh_token|device_id
```

即登录工具输出的内容。四段都建议保留：`device_id` 是登录时使用的设备标识，续期时需要一并提交。

## 已知限制

- **凭据会轮换。** 续期时旧凭据作废，新值保存在加密缓存里。缓存被清理后（GitHub 的缓存不保证长期保留），如果 Secret 里的旧 refresh token 已失效，需要重新运行登录工具并更新 `AUTOCLAW_TOKENS`。
- **活动积分没有领取接口。** 它由服务端在客户端登录时自动发放，脚本只能触发并核对，不能保证每次都到账。

## 本地运行

```powershell
python autoclaw_daily.py                   # 正常签到
python autoclaw_daily.py --refresh-only    # 只续期并保存凭据
python autoclaw_daily.py --only 2          # 只跑第 2 个账号
python autoclaw_daily.py --no-notify       # 不推送
```

## 验证情况

- 单元测试覆盖了签到流程、凭据失效后的续期重试、活动积分的识别与汇总、请求签名（12 项，全部通过）。
- 已确认脚本使用的请求签名和接口路径被服务端接受：用无效凭据访问时返回的是「token 无效」，而不是签名错误或路径不存在。
- **还没有用真实账号完成过一次签到，也没有实际发送过短信验证码。** 这两步需要你的手机号才能验证。

## 许可证

MIT。原始实现来自 [L0NE-6/AutoClaw-Daily](https://github.com/L0NE-6/AutoClaw-Daily)，版权归原作者所有。
