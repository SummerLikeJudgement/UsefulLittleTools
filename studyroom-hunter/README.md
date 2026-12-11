# 华师空间预约

`field-hunter` 使用华东师范大学统一身份认证。它可以查询指定日期的门户空间，并在设定的北京时间提交一笔空间预约。

## 安装

在本目录中使用 Python 3.12 或更新版本和 uv。
```shell
uv sync --locked
uv run playwright install chromium
```

## 登录与会话缓存
在 `.env` 填写 `ECNU_USERNAME` 与 `ECNU_PASSWORD`。登录时会打开 Chromium。若要求额外登录验证，请在浏览器内按提示完成。

```shell
uv run main.py login
```

`login` 主动登录并将门户会话保存在 `.cache/session.json`。运行 `list` 或 `book` 时会先尝试复用当前账号的缓存。首次运行、缓存无法读取或门户拒绝会话时，程序会打开浏览器登录并更新缓存，缓存保存门户令牌和 Cookie。

## 查询空间/时间（list）
在 `.env` 填写 `BOOKING_DATE`，格式为 `YYYY-MM-DD`。留空时查询北京时间当天。

```shell
uv run main.py list # 默认查询门户空间菜单中的全部类别，逐类列出空间和可用时段
uv run main.py list --groups # 显示门户菜单上的类别
uv run main.py list --group "研究室" # 按类别名称或关键词查空间和可用时段
```

## 预约空间/时间（book）
1. 运行 `uv run main.py list` 查看校区、空间名称、`ROOM_ID` 与可用时段，从中选取空间和时间
2. 复制所需房间的 `ROOM_ID`，填写 `BOOKING_DATE`、`START_TIME` 和 `END_TIME`。使用起止时间取同一天的 `HH:MM`。固定时段选择输出中的完整区间。
3. 按门户的开放预约时刻填写 `RELEASE_AT`，格式为 `YYYY-MM-DD HH:MM:SS`。例如，若 12 月 1 日 08:00 开放预约 12 月 2 日的时段，两个日期分别填入 `RELEASE_AT` 和 `BOOKING_DATE`。
4. 按房间表单要求填写 `BOOKING_PURPOSE` 和 `BOOKING_MEMO`。需要多人预约时，在 `PARTICIPANT_IDS` 填入同行人员的学号或工号，用逗号分隔。登录账号会自动计入参与者。
5. 运行 `uv run main.py book`，保持电脑在线并让终端继续运行。程序通常在开约前 5 分钟准备会话，到点后按 `ROOM_ID` 重新查询目标时段。若启动时已过开约时刻，则会话就绪后立即查询。只有目标仍可预约时才提交。

预约成功时会显示实际预约的空间和时间，以及站点返回的预约编号。若提交结果不明确，工具会查询一次「我的预约」。看到「结果未知」时，请先在门户确认预约状态。

若某个空间要求在预约时完成验证码、上传材料或选择跨日时段，请在门户操作。[空间预约入口](https://studyroom.ecnu.edu.cn/)
