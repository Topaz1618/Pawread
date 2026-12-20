# Welcome Gift / A-B 测试命令手册

测试阶段的完整命令集，用于随时查看状态、重置数据、调整余额与倒计时、切换领取状态和 A/B 分组。

脚本位于 `tools/` 目录，全部只按 id 精确操作单条数据，不做批量删除或批量更新。

先进入项目目录：

```bash
cd /Users/topaz/Projects/Pawread-new-user-token-grant
```

## 0. 拿到 claim_id

领取凭证的 id 即 Redis key `pawread:welcome:claim:{claim_id}` 的后缀。

列出所有领取凭证：

```bash
redis-cli --scan --pattern 'pawread:welcome:claim:*'
```

查看某个凭证的原始内容：

```bash
redis-cli HGETALL pawread:welcome:claim:<claim_id>
```

其他来源：

- 浏览器 DevTools → Application → Cookies → `pawread_welcome_grant`（签名 Cookie）。
- `python tools/inspect_test_user.py --user-id 10`：不传 `--claim-id` 时扫描全部凭证，输出里 `redis.all_claims` 列出每条的 `claim_id`、`bound_user_id` 和 `status`，`redis.claims` 只列绑定到该用户的完整凭证数据。

只列出全部 claim id：

```bash
python tools/inspect_test_user.py --user-id 10 --json | python -c "import json,sys; [print(c['claim_id'], c['status'], c['bound_user_id']) for c in json.load(sys.stdin)['redis']['all_claims']]"
```

## 1. 查看状态（只读）

查看用户 10 在 MySQL 和 Redis 中的全部原始记录：

```bash
python tools/inspect_test_user.py --user-id 10
```

输出纯 JSON，便于保存和对比：

```bash
python tools/inspect_test_user.py --user-id 10 --json
```

同时查看某个访客的 A/B 分组：

```bash
python tools/inspect_test_user.py --user-id 10 --visitor-id <visitor_id>
```

查看指定的领取凭证：

```bash
python tools/inspect_test_user.py --user-id 10 --claim-id <claim_id>
```

## 2. 重置前后对比

重置前保存快照：

```bash
python tools/inspect_test_user.py --user-id 10 --json > /tmp/before.json
```

执行重置（会修改数据）：

```bash
python tools/reset_test_user.py --user-id 10 --apply --clear-quota
```

重置后再保存：

```bash
python tools/inspect_test_user.py --user-id 10 --json > /tmp/after.json
```

对比差异（`-` 为删除，`+` 为新增）：

```bash
diff -u /tmp/before.json /tmp/after.json
```

只预览会删什么，不改数据：

```bash
python tools/reset_test_user.py --user-id 10
```

连 `user` 行一起删除（彻底还原为未注册）：

```bash
python tools/reset_test_user.py --user-id 10 --apply --clear-quota --delete-user
```

只删某条领取凭证：

```bash
python tools/reset_test_user.py --user-id 10 --claim-id <claim_id> --apply
```

删除某访客的 A/B 分组字段：

```bash
python tools/reset_test_user.py --user-id 10 --visitor-id <visitor_id> --apply
```

## 3. 调整余额

查看当前余额：

```bash
python tools/adjust_test_quota.py --user-id 10
```

设为 1000：

```bash
python tools/adjust_test_quota.py --user-id 10 --set-tokens 1000 --apply
```

增加 500：

```bash
python tools/adjust_test_quota.py --user-id 10 --add-tokens 500 --apply
```

清空：

```bash
python tools/adjust_test_quota.py --user-id 10 --clear-tokens --apply
```

## 4. 调整领取状态与倒计时

`--claim-state expired` 会把 `expires_at` 改到过去，服务端据此判为 expired：

```bash
python tools/adjust_test_quota.py --claim-id <claim_id> --claim-state expired --apply
```

改为已领取：

```bash
python tools/adjust_test_quota.py --claim-id <claim_id> --claim-state claimed --apply
```

改为未领取：

```bash
python tools/adjust_test_quota.py --claim-id <claim_id> --claim-state unclaimed --apply
```

剩余时间设为 0 秒（立即到期）：

```bash
python tools/adjust_test_quota.py --claim-id <claim_id> --expires-in 0 --apply
```

剩余时间设为 20 分钟：

```bash
python tools/adjust_test_quota.py --claim-id <claim_id> --expires-in 1200 --apply
```

调整凭证额度：

```bash
python tools/adjust_test_quota.py --claim-id <claim_id> --token-amount 1000 --apply
```

先只读预览（不加 `--apply`）：

```bash
python tools/adjust_test_quota.py --claim-id <claim_id> --expires-in 0
```

## 5. 浏览器端（在 `/design/token` 控制台执行）

查看当前本地状态：

```js
PawreadTest.state()
```

倒计时立即过期：

```js
await PawreadTest.setCountdownRemainingSeconds(0)
```

恢复 B 组 20 分钟：

```js
await PawreadTest.setCountdownRemainingSeconds(1200)
```

恢复 A 组 1 小时：

```js
await PawreadTest.setCountdownRemainingSeconds(3600)
```

切到过期界面：

```js
await PawreadTest.setClaimState('expired')
```

恢复未领取：

```js
await PawreadTest.setClaimState('unclaimed')
```

手动指定分组并刷新：

```js
await PawreadTest.setAssignment({ countdown: 'B', cta: 'B', login: 'B' })
```

在 A/B 之间轮换：

```js
await PawreadTest.cycleAssignment()
```

清除分组缓存并重新随机：

```js
await PawreadTest.resetAssignment()
```

全部重来（清本地存储、Cookie 并重置服务端分组）：

```js
await PawreadTest.clearStorage()
```

## 6. HTTP 测试接口（服务需以 `PAWREAD_TEST_MODE=1` 启动）

设置用户余额：

```bash
curl -s -X POST localhost:8000/api/test/grant-quota -H 'Content-Type: application/json' -d '{"user_id":10,"user_tokens":1000}'
```

查询用户余额：

```bash
curl -s 'localhost:8000/api/test/quota-state?user_id=10'
```

设置当前浏览器访客的领取状态：

```bash
curl -s -X POST localhost:8000/api/test/welcome-state -H 'Content-Type: application/json' -d '{"claim_state":"expired"}'
```

设置当前访客的 A/B 分组：

```bash
curl -s -X POST localhost:8000/api/test/ab-assignment -H 'Content-Type: application/json' -d '{"assignment":{"countdown":"B","cta":"B","login":"B"}}'
```

删除当前访客的分组：

```bash
curl -s -X POST localhost:8000/api/test/ab-assignment/reset -H 'Content-Type: application/json' -d '{"visitor_id":"<visitor_id>"}'
```

## 7. 常规测试

运行欢迎流程与倒计时相关测试：

```bash
PAWREAD_ALLOW_DB_TESTS=1 PAWREAD_DATABASE_URL='mysql+asyncmy://root:12345678@127.0.0.1/pawread_test?charset=utf8mb4' python -m pytest tests/test_welcome_verification.py tests/test_welcome_flow.py tests/test_welcome_countdown_logic.py tests/test_token_countdown_persistence.py tests/test_design_page_login.py tests/test_auth.py -q
```

## 8. 测试用书籍

| 书名 | 路径 | 能否抽取文本 |
|---|---|---|
| High Output Management | `books/High_Output_Management.pdf` | 不能：扫描件，无文字层，243 页仅抽出 243 个字符 |
| The Psychology of Money | `books/The_Psychology_of_Money.pdf` | 能：约 66 万字符 |

检查任意 PDF 是否有文字层：

```bash
/opt/homebrew/bin/pdftotext books/<file>.pdf - | wc -c
```

字符数接近页数的（每页一个换页符）说明是扫描件，无法用于生成笔记的测试。
