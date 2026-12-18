# usst-rollcall

> **本地增强版说明**：本仓库基于 [Nitmi/usst-rollcall](https://github.com/Nitmi/usst-rollcall) v0.1.6（上游基线提交 `93a4c3e`）修改而来，由 Wangshu-LunaDriver 维护本地增强内容，不是上游官方版本。原项目版权归 Nitmi 所有；本项目及其修改继续按 MIT License 发布。上游许可全文见 [LICENSE](LICENSE)，来源与修改者版权见 [NOTICE](NOTICE)。

上海理工大学一网畅学课程签到提醒和自动签到工具。

它可以在后台定时检查是否有课程签到，并在发现签到时发送通知。你也可以按需开启自动签到。

支持在公网环境运行，不要求必须连接校园网。

## 功能

- 检查课程签到
- 同时查询雷达签到和当天课表签到两路，按平台签到 id 合并去重；课表来源临时不可用时仍保留雷达结果并提示原因
- 有签到时推送通知
- 自动登录
- 支持 Bark、Gotify、邮件、控制台通知
- 支持多个账号
- 支持数字签到自动提交；只读取平台学生端详情顶层的四位数字码，取不到合法数字码时直接提示手动处理，不反复尝试
- 支持雷达签到自动提交，可配置多个候选坐标，提交后回查平台确认；确认成功后记住该课程的位置，下次优先尝试
- 只把平台确认的签到记为成功；临时网络错误指数退避并加随机抖动，平台明确拒绝不重试
- 同一任务只发终态通知，失败通知会重试并在进程重启后补发
- 运行错误通知使用中文，说明发生了什么、下一步怎么办，并保留必要的技术信息
- `poll-once --dry-run` 只读体检：检查登录、配置和当前签到计划，不提交、不发通知、不改状态库
- 默认只在 `07:30-20:30` 检查，减少无意义请求
- 默认每 1 分钟检查一次

二维码签到暂不支持自动提交。

## 安装

推荐使用 `uv` 安装，适合长期运行命令行工具：

```bash
uv tool install usst-rollcall
```

更新：

```bash
uv tool upgrade usst-rollcall
```

也可以使用 `pip` 安装：

```bash
pip install usst-rollcall
```

安装后检查命令是否可用：

```bash
usst-rollcall --help
usst-rollcall version
```

## 第一次使用

### 1. 直接写入账号密码

最简单的方法是直接用命令写入账号密码：

```bash
usst-rollcall set-account
```

或者手动编辑配置文件：

```yaml
accounts:
  - id: main
    name: Main
    enabled: true
    session_file: sessions/main.json
    login:
      enabled: true
      username: 你的学号或账号
      password: 你的密码
    sign:
      enabled: true
```

这个命令会默认帮你：

- 开启自动登录
- 开启自动签到
- 保存到 `main` 账号

可以先主动测试一次登录：

```bash
usst-rollcall login
usst-rollcall login-status
```

程序会自动维护内部 session 缓存，你不需要手动处理。

### 2. 测试能否查询签到

```bash
usst-rollcall poll-once
```

如果能正常输出课程签到数量，说明配置基本可用。

### 3. 查看配置文件位置

```bash
usst-rollcall where
```

常见位置：

| 系统 | 配置文件 |
| --- | --- |
| Windows | `%LOCALAPPDATA%\usst-rollcall\config.yaml` |
| Linux / VPS | `~/.config/usst-rollcall/config.yaml` |

### 4. 手动生成默认配置文件

如果你只想先生成模板，再自己慢慢编辑，也可以执行：

```bash
usst-rollcall init-config
```

## 配置通知

打开配置文件，找到对应账号下面的 `notify`。

### Bark 示例

iOS 用户推荐直接使用 Bark，配置最简单，推送也最稳定。

```yaml
accounts:
  - id: main
    notify:
      bark:
        enabled: true
        server: https://api.day.app
        key: 你的 Bark key
```

测试通知：

```bash
usst-rollcall notify-test
```

如果手机能收到消息，通知配置成功。

### 邮箱授权码放在环境变量里

```yaml
accounts:
  - id: main
    notify:
      email:
        enabled: true
        smtp_host: smtp.qq.com
        smtp_port: 587
        username: your@qq.com
        password_env: USST_ROLLCALL_SMTP_PASSWORD
        from_addr: your@qq.com
        to_addrs:
          - your@qq.com
        use_tls: true
```

`password_env` 指定保存 SMTP 授权码的环境变量名；不设置时仍读取 `password`。

## 自动登录说明

如果 `watch` 或 `poll-once` 遇到 `401`，工具会自动尝试重新登录，再继续请求。
如果本地还没有 session 缓存，程序也会先自动登录，再开始查询。

## 开启自动监控

推荐监控所有已启用账号：

```bash
usst-rollcall watch --all
```

只监控默认账号：

```bash
usst-rollcall watch
```

默认情况下，程序只会在 `07:30-20:30` 之间请求签到接口。其他时间程序会保持运行，但不会检查签到。

启动后会先显示运行摘要，你可以看到当前是否启用了 `--all`、是否启用了 `--sign`、正在监控哪些账号。

如果部署在 VPS，建议用 `supervisor`、`systemd`、Docker 或其他进程管理工具守护运行。

## 开启自动签到

自动签到默认开启。如果你不想自动签到，可以手动关闭：

```yaml
accounts:
  - id: main
    sign:
      enabled: false
```

如果你想保留自动签到，默认配置已经是：

```yaml
accounts:
  - id: main
    sign:
      enabled: true
      number_enabled: true
      radar_enabled: false
      notify_result: true
```

临时开启一次：

```bash
usst-rollcall poll-once --sign
```

监控时开启：

```bash
usst-rollcall watch --all --sign
```

说明：

- 数字签到：只读取平台学生端详情顶层 `number_code`（或 `numberCode`）字段，值必须是恰好四位的 ASCII 数字，提交时保留前导零。其他数值字段（课程编号、学号等）不会被当作签到码；字段缺失或不是四位数字时立即转人工提醒，不提交、不重试。命中字段和签到码会明文写入状态库的 `sign_number_code_source`、`sign_number_code` 列，并出现在通知正文与 `watch.log` 中，便于事后核对。
- 雷达签到：需要你自己配置经纬度，并开启 `radar_enabled`，支持 `radar_locations` 多候选按顺序尝试。某门课某个坐标被平台确认成功后，本地 SQLite 会记住该位置，下次同一账号同一课程先试它，失败再按原配置顺序尝试；只有确认成功才会更新缓存，失败不会覆盖之前成功的位置。缓存只存在本地状态库，不会提交到网络或代码仓库。
- 二维码签到：不会自动提交，只发手动扫码提醒。

雷达签到配置示例：

```yaml
accounts:
  - id: main
    sign:
      enabled: true
      radar_enabled: true
      radar_location:
        latitude: 31.000000
        longitude: 121.000000
        accuracy: 35.0
```

### 上海理工大学军工路校区候选坐标

本地在用的 4 个候选点（WGS-84，`accuracy: 4.9`，按尝试顺序）：

| 顺序 | 地点 | 纬度 | 经度 | 状态 |
|---:|---|---:|---:|---|
| 1 | 三教门口 | 31.29682385 | 121.5514541 | 2026-12-16 16:53 实测自动签到成功并回查确认 |
| 2 | 一教门口 | 31.29391335 | 121.5511817 | 候选点，尚未经真实雷达签到验证 |
| 3 | 四教门口 | 31.288823 | 121.55308065 | 候选点，尚未经真实雷达签到验证 |
| 4 | 卓越楼 | 31.29116395 | 121.5506673 | 候选点，尚未经真实雷达签到验证 |

可直接复制的配置见 [examples/usst-radar-locations.yaml](examples/usst-radar-locations.yaml)，使用说明和依据见 [docs/radar-locations.md](docs/radar-locations.md)。它们是校园公共楼宇附近的候选坐标，不是官方测绘数据；只有三教门口有一次真实成功记录。

```yaml
sign:
  enabled: true
  radar_enabled: true
  radar_locations:
    - name: 三教门口
      latitude: 31.29682385
      longitude: 121.5514541
      accuracy: 4.9
    # 其余候选点及可直接使用的完整模板见 examples/usst-radar-locations.yaml
```

## 重试与退避

本地增强版把“临时故障”和“明确失败”分开：

- 超时、连接失败、HTTP `408/425/429/5xx` 等临时错误才重试；等待时间按指数增长并带随机抖动，`429` 的 `Retry-After` 作为等待下限。
- 平台明确拒绝提交、HTTP `4xx` 且非临时错误：不重复提交，直接通知失败原因并提示手动处理。
- 提交后无法确认签到状态：仍属可重试失败，继续有限次回查；达到上限才发最终失败通知。
- 数字码缺失或不是四位数字：直接转人工提醒，不提交，不再把原因归为可重试失败。
- 监控轮询遇到临时错误时同样退避；恢复成功后计数清零。成功提交后不会再次提交，退避时间与尝试次数写入 SQLite，重启后仍保留。

可在账号的 `sign` 下调整：

```yaml
sign:
  retry_max_attempts: 10
  retry_backoff_base_seconds: 30
  retry_backoff_max_seconds: 900
  retry_backoff_jitter: 0.2
```

可在 `watch` 下调整轮询错误退避：

```yaml
watch:
  poll_backoff_base_seconds: 30
  poll_backoff_max_seconds: 300
  poll_backoff_jitter: 0.2
```

## 只读体检

不想让一次检查真的提交签到或发送通知时，使用：

```bash
usst-rollcall poll-once --dry-run
```

它会显示每个当前签到的类型、平台状态和实际会被如何处理；对进行中的数字签到只会只读查询平台是否当前下发数字码，**不会调用提交接口**。该模式不发送通知、不写入签到状态或通知状态；若缓存登录态为空且配置了自动登录，仍可能登录以刷新会话缓存。

体检表里的 `Source` 列显示该签到由哪一路发现（`radar`、`timetable` 或两路都有）。课表查询需要先读取当前账号的课程列表，课程 id 在长驻进程中缓存 30 分钟；这是只读请求，不会提交签到。

## 多账号

编辑配置文件里的 `accounts`：

```yaml
accounts:
  - id: main
    name: 我的账号
    enabled: true
    session_file: sessions/main.json
    login:
      enabled: true
      username: "2023000001"
      password: "你的密码1"

  - id: friend
    name: 朋友账号
    enabled: true
    session_file: sessions/friend.json
    login:
      enabled: true
      username: "2023000002"
      password: "你的密码2"
```

运行所有账号：

```bash
usst-rollcall watch --all
```

每个账号可以单独配置通知和自动签到。

每个账号都配置自己的登录方式、通知方式和自动签到策略。

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `usst-rollcall where` | 查看配置文件位置 |
| `usst-rollcall version` | 查看当前安装版本 |
| `usst-rollcall --version` | 查看当前安装版本 |
| `usst-rollcall set-account` | 通过命令写入账号密码，并默认开启自动登录和自动签到 |
| `usst-rollcall accounts` | 查看账号列表 |
| `usst-rollcall login` | 使用配置中的账号密码重新登录并刷新 session |
| `usst-rollcall login-status` | 查看当前账号是否已配置自动登录、是否已有缓存 session |
| `usst-rollcall poll-once` | 立即检查一次签到 |
| `usst-rollcall poll-once --notify` | 检查一次，有新签到就通知 |
| `usst-rollcall poll-once --dry-run` | 只读体检：显示处理计划、探测是否可获取数字码，不提交、不发通知、不改状态库 |
| `usst-rollcall watch --all` | 持续监控所有启用账号 |
| `usst-rollcall watch --all --sign` | 持续监控所有启用账号，并临时开启自动签到 |
| `usst-rollcall watch` | 只持续监控默认账号 |
| `usst-rollcall notify-test` | 测试通知 |

## 延伸方向

以下内容**尚未实现**，只是后续可验证的方向：

- **雷达目标坐标自动读取**：如果平台在点名列表或详情接口里直接返回本次雷达签到的目标经纬度，程序就可以把它作为额外候选，减少手工维护坐标的需要。其他学校的公开项目报告过类似字段，但 USST 当前租户是否返回、字段结构如何，仍需在真实雷达签到场次中验证；在验证前，本地版只使用配置的 `radar_location` / `radar_locations` 和本机确认成功后的位置缓存。不采用根据距离反馈反推坐标的方案。

## 更新

如果使用 `uv tool` 安装：

```bash
uv tool upgrade usst-rollcall
```

如果使用 `pip` 安装：

```bash
pip install -U usst-rollcall
```

## 联系方式

有问题或建议可以联系：

```text
a.oxidizing172@aleeas.com
```

## 常见问题

### supervisor 里找不到 `usst-rollcall`

这是因为 supervisor 的 `PATH` 和你登录 shell 的 `PATH` 不一样。

解决方法：在 supervisor 启动命令里写完整路径，例如：

```bash
/root/.local/bin/usst-rollcall watch --all --sign
```

### 提示 401 或查询失败

通常是缓存 session 过期了，或者账号密码登录配置不完整。

先执行：

```bash
usst-rollcall set-account
usst-rollcall login
usst-rollcall login-status
```

如果还是失败，再检查对应账号下面的 `login.enabled`、`username` 和 `password`。

### 没收到通知

先运行：

```bash
usst-rollcall notify-test
```

如果测试通知也收不到，优先检查 Bark key、Gotify token 或邮箱配置。

## 许可证

本仓库延续上游的 [MIT License](LICENSE)，原始许可文本保持原样，版权声明为 `Copyright (c) 2026 Nitmi`。本地修改部分同样以 MIT 发布，修改者版权与上游基线记录在 [NOTICE](NOTICE) 中。
