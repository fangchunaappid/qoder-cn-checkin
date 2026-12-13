# Qoder CN 每日签到

自动领取 Qoder 中国版的每日 Credits（每天 100，有效期 30 天），支持多账号、自动续期和飞书推送。

基于 [L0NE-6/Qoder-Daily](https://github.com/L0NE-6/Qoder-Daily)（MIT），按「登录工具 + 单文件签到脚本 + GitHub Actions」的方式重新整理。

## 它做了什么

1. 拉取活动列表，识别「每日 Credits」活动（排除限定模型、Sonus、SOTA 等其它活动）
2. 领取该活动
3. 领取前后各读一次剩余额度，核对是否真的到账

**时间**：Qoder 的每日奖励北京时间 10:00 刷新。主触发在 cron-job.org（每天北京时间 10:05）；GitHub 自带的兜底定时在 10:35 和 11:10 各跑一次。10:00–12:00 之间如果活动还没下发，脚本会等待重试。已领取的账号再次运行只显示「今日已领取」，不重复推送。

## 第一次使用

### 1. 登录并导出设备身份

在一台**装着 Qoder CN 客户端**的电脑上运行：

```powershell
pip install requests
python qoder_login.py
```

脚本会打开 Qoder 官方登录页。登录你的 Qoder 中国版账号并确认授权后，终端会输出两行内容：

- 一行填到 Secret `QODER_TOKENS`（账号凭据）
- 一行填到 Secret `QODER_DEVICE`（这台电脑的设备身份）

> 登录动作在 Qoder 官方网页里完成。Qoder 没有可供脚本调用的短信登录接口，所以验证码、扫码等操作都在浏览器里做，脚本只负责发起授权和接收结果。

多账号：每个账号分别运行一次，把输出的 `QODER_TOKENS` 行用换行拼在一起。加 `--note 主号` 可以给账号加备注。

`QODER_DEVICE` 各账号通用，只需生成一次。如果只想重新生成它，运行 `python qoder_login.py --export-device`。

#### 让登录工具直接写 Secret（推荐）

不想手动复制的话，加上 `--save-secret`：登录成功后，账号行和本机设备身份直接写进本仓库的 Secret（`QODER_TOKENS`、`QODER_DEVICE`），不在终端显示。

```powershell
pip install requests pynacl
python qoder_login.py --save-secret
```

- 写入用的是这台电脑的 Git 凭据管理器里保存的 GitHub 登录，它需要有目标仓库 Actions Secrets 的读写权限。仓库地址按本仓库的 `origin` 确定；要写到别的仓库，写成 `--save-secret 用户名/仓库名`。
- 多账号：每个账号运行一次，新账号会追加为新的一行。
- 追加时要和之前写入的内容合并。GitHub 不允许读回 Secret，所以之前写入的 `QODER_TOKENS` 内容会在本机留一份副本（`~/.checkin-secrets` 目录，Windows 上已加密，只有当前系统用户能解开）。本机没有这份副本时，脚本不会覆盖已有的 Secret，而是把账号行打印出来。
- 没有装 pynacl、或写入失败时，同样会退回到打印账号行的方式。
- `python qoder_login.py --export-device --save-secret` 只更新 `QODER_DEVICE`。

### 2. 配置 Secrets

仓库 → Settings → Secrets and variables → Actions → New repository secret：

| Secret | 必填 | 内容 |
| :--- | :--- | :--- |
| `QODER_TOKENS` | 是 | 登录工具输出的账号行，多账号每行一条；用 `--save-secret` 时由登录工具自动写入 |
| `QODER_DEVICE` | 是 | 登录工具输出的设备身份行 |
| `QODER_CACHE_KEY` | 是 | 任意一串较长的随机字符，用来加密保存续期后的凭据 |
| `FEISHU_WEBHOOK` | 否 | 飞书自定义机器人的 Webhook 地址 |

`QODER_CACHE_KEY` 可以用这样的命令生成：

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

### 3. 试运行

仓库 → Actions → Qoder CN Daily Checkin → Run workflow。想确认飞书能收到消息，勾选 `force_push`。

## 账号行的格式

```
备注|access_token|refresh_token
```

例如登录工具输出的内容。没有 refresh token 时第三段写 `-`，这种情况下凭据过期后需要重新登录。

## 已知限制

- **多个账号可以共用一份设备身份。** 脚本按顺序逐个账号领取。实测同一份设备身份下，两个试用版账号在同一天都各自领到了每日积分。个别账号如果收到「同一设备身份下已有其他账号领取」，说明服务端对这个账号按设备限领，需要给它单独的设备身份（例如在另一台装着 Qoder CN 的电脑上运行 `qoder_login.py --export-device`，放进单独的仓库或工作流）。
- **凭据会轮换。** 续期时 Qoder 会同时更换 access token 和 refresh token，新值保存在加密缓存里。缓存被清理后（GitHub 的缓存不保证长期保留），如果 Secret 里的旧 refresh token 已失效，需要重新登录并更新 `QODER_TOKENS`。
- **客户端升级后**，建议重新运行一次 `--export-device`，让设备身份里的客户端版本保持最新。
- **免费版账号没有每日积分。** Qoder CN 自 2026-11-19 起只向试用、付费个人版和会员卡发放每日积分。免费版账号（套餐类型 `personal_standard`）会被报告为「免费版账号没有每日积分活动」，按正常处理，不算失败，也不推送提醒。
- **当天已经在 Qoder 客户端或别的工具里领过的话**，脚本会识别为「今日已领取」。如果非免费版账号既没有可领活动、也没有已领取记录，脚本会报告「未下发每日积分活动」并推送提醒，这时需要留意。

## 本地运行

```powershell
python qoder_daily.py                   # 正常签到
python qoder_daily.py --refresh-only    # 只续期并保存凭据
python qoder_daily.py --only 2          # 只跑第 2 个账号
python qoder_daily.py --no-notify       # 不推送
```

本地运行时如果设置了 `QODER_DEVICE`，脚本会使用它；没有设置时会直接调用本机 Qoder CN 客户端自带的组件生成设备身份。

## 验证情况

- 单元测试覆盖了活动识别、领取结果判定、登录失效与额度耗尽的区分、凭据轮换后的恢复、免费版账号的识别、免费版账号不等待重试、等待重试窗口的覆盖范围、登录工具直接写 Secret、推送结果的记录（49 项，全部通过）。
- 已确认脚本携带本机设备身份访问 Qoder 接口时，服务端正常返回「未登录」，而不是设备或风控错误。
- 已用真实账号走通网页授权登录（拿到凭据、读到活动列表）和签到脚本在登录后的活动查询。
- 已用 3 个真实账号（2 个试用版、1 个免费版）走通登录后的活动查询：两个试用版账号当天已领取每日积分，脚本识别为「今日已领取」；免费版账号识别为「免费版账号没有每日积分活动」。
- **已观察到脚本自己完成每日积分的领取**（2026-12-13 10:05 的运行，GitHub Actions）：两个试用版账号各领取 +100，剩余额度 400 → 500、282 → 382，报告推送到飞书。免费版账号按正常处理，不等待重试窗口。

## 许可证

MIT。原始实现来自 [L0NE-6/Qoder-Daily](https://github.com/L0NE-6/Qoder-Daily)，版权归原作者所有。
