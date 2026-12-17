# AutoClaw 每日签到

自动完成 AutoClaw 的每日签到并领取活动积分，支持多账号、自动续期和飞书推送。

基于 [L0NE-6/AutoClaw-Daily](https://github.com/L0NE-6/AutoClaw-Daily)（MIT），按「短信登录工具 + 单文件签到脚本 + GitHub Actions」的方式重新整理。

## 它做了什么

1. 读取 AutoClaw 2.6 的「连续签到」卡片（`/asset-operation/api/v1/checkin/card`），未领取时调用 `claim` 领取当天奖励；旧的任务接口（`autoclaw-task-list` / `autoclaw-task-complete`）仅作兜底
2. 读取积分流水，确认当天的「活跃即发」活动积分是否到账；没到账时会触发一次发放并复核
3. 按钱包汇总积分流水里的最新余额，随报告一起输出

签到和活动积分都是幂等的：当天已完成时接口会直接返回「已完成」/「已领取」，不会重复加分。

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

#### 让登录工具直接写 Secret（推荐）

不想手动复制的话，加上 `--browser --save-secret`：脚本会在浏览器里打开一个本机页面，你在页面里填手机号和验证码，登录成功后账号行直接写进本仓库的 Secret，不在终端显示凭据。

```powershell
pip install requests pynacl
python autoclaw_login.py --browser --save-secret
```

- 写入用的是这台电脑的 Git 凭据管理器里保存的 GitHub 登录，它需要有目标仓库 Actions Secrets 的读写权限。仓库地址按本仓库的 `origin` 确定；要写到别的仓库，写成 `--save-secret 用户名/仓库名`。
- 多账号不用重复运行：登录成功一个账号后，在页面里点「继续添加下一个账号」，换下一个手机号继续。每个账号登录成功后立即写入 Secret，新账号追加为新的一行。全部登录完点「全部完成」。
- 追加时要和之前写入的内容合并。GitHub 不允许读回 Secret，所以之前写入的内容会在本机留一份副本（`~/.checkin-secrets` 目录，Windows 上已加密，只有当前系统用户能解开）。本机没有这份副本时，脚本不会覆盖已有的 Secret，而是把账号行打印出来。
- 没有装 pynacl、或写入失败时，同样会退回到打印账号行的方式。
- **每个账号要用本工具单独登录一次，不能复制别的工具（例如 magpie）里保存的 AutoClaw 凭据。** AutoClaw 的续期凭据是一次性的：两个程序拿着同一份续期凭据，谁先续期谁生效，另一边随即失效。各自独立登录后互不影响。

### 2. 配置 Secrets

仓库 → Settings → Secrets and variables → Actions → New repository secret：

| Secret | 必填 | 内容 |
| :--- | :--- | :--- |
| `AUTOCLAW_TOKENS` | 是 | 登录工具输出的账号行，多账号每行一条；用 `--save-secret` 时由登录工具自动写入 |
| `AUTOCLAW_CACHE_KEY` | 是 | 任意一串较长的随机字符，用来加密保存续期后的凭据 |
| `FEISHU_WEBHOOK` | 否 | 飞书自定义机器人的 Webhook 地址 |

`AUTOCLAW_CACHE_KEY` 可以用这样的命令生成：

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

### 3. 试运行

仓库 → Actions → AutoClaw Daily Checkin → Run workflow。想确认飞书能收到消息，勾选 `force_push`。

工作流每天北京时间 08:35 和 12:20 各运行一次。已签到的账号再次运行只显示「今天已签到」，不会重复领取，也不会重复推送；每次运行都会读取并报告当前积分余额（运行日志里能看到，有新签到时也会随推送内容一起发出）。

## 账号行的格式

```
备注|token|refresh_token|device_id
```

即登录工具输出的内容。四段都建议保留：`device_id` 是登录时使用的设备标识，续期时需要一并提交。

## 已知限制

- **凭据会轮换。** 续期时旧凭据作废，新值保存在加密缓存里。缓存被清理后（GitHub 的缓存不保证长期保留），如果 Secret 里的旧 refresh token 已失效，需要重新运行登录工具并更新 `AUTOCLAW_TOKENS`。
- **活动积分没有领取接口。** 它由服务端在客户端登录时自动发放，脚本只能触发并核对，不能保证每次都到账。脚本按积分流水的入账日期识别活动积分（签到活动奖励、新用户每日奖励等）；当天的「每日签到」本身不算活动积分。报告里的「活动福利今天尚未到账」表示当天确实没有活动积分入账，不影响签到结果。
- **上游接口会变。** 2026-12-17 上游下线了 `/autoclaw-proxy/proxy/autoclaw-task-list` 与 `-task-complete`（未授权探测返回 gin 的 `404 page not found`，不是鉴权失败），签到改走 2.6 客户端的签到卡片。脚本已改成「卡片优先、旧任务接口兜底」，两类接口都不可用时会在报告里写清失败原因。

## 本地运行

```powershell
python autoclaw_daily.py                   # 正常签到
python autoclaw_daily.py --refresh-only    # 只续期并保存凭据
python autoclaw_daily.py --only 2          # 只跑第 2 个账号
python autoclaw_daily.py --no-notify       # 不推送
```

## 验证情况

- 单元测试覆盖了签到卡片流程与旧任务接口兜底、凭据失效后的续期重试、活动积分的识别与汇总、积分余额的按钱包汇总、请求签名、登录工具直接写 Secret、浏览器登录页连续登录多个账号、推送结果的记录（42 项，全部通过）。
- 已确认脚本使用的请求签名和接口路径被服务端接受：用无效凭据访问时返回的是「token 无效」/「用户未登录」，而不是签名错误或路径不存在。2026-12-17 复核：`/asset-operation/api/v1/checkin/card` 与 `/checkin/claim` 均返回 `200` + `410000 用户未登录`（路由存在），而 `autoclaw-task-list` / `autoclaw-task-complete` 返回 `404 page not found`（路由已下线）。
- 已用真实账号走通短信登录（发送验证码、提交验证码、拿到凭据）和签到脚本的查询。
- **已观察到脚本完成真实的每日签到**（2026-12-13，GitHub Actions 上运行）：三个账号分别获得 200 签到积分，积分流水里有对应的「每日签到」入账。
- 活动积分的识别规则已对照真实积分流水修正并核对：旧规则按 `grant_date` 判断，永远匹配不到真实流水（新用户奖励的 `grant_date` 是活动配置日期），所以之前每次都报告「尚未到账」。新规则按入账日期和活动标识判断。
- **已观察到脚本触发活动积分入账**（2026-12-13 08:16，GitHub Actions 上运行）：两个当天还没有活动积分的账号，在脚本运行的时间段内各有一笔 +1500 的新用户奖励入账，报告显示「活动福利 +1500 已到账」。
- **已用真实账号读到积分余额**（2026-12-13 本地运行）：积分流水按钱包汇总，报告里显示「当前积分余额 12100 / 12200」。

## 许可证

MIT。原始实现来自 [L0NE-6/AutoClaw-Daily](https://github.com/L0NE-6/AutoClaw-Daily)，版权归原作者所有。
