# Pawread 任务处理流程

本文说明从「用户提交」到「笔记完成」的完整流程：状态在哪儿、代码在哪儿跑、
谁负责推送。用于排查问题时快速定位。

---

## 一、两条入口

| 入口 | 接口 | 数据来源 |
|---|---|---|
| 上传 | `POST /api/tasks/upload` → `/api/upload/init` → `/api/upload/chunk` → `/api/upload/complete` | 用户本地文件 |
| 书名 | `POST /api/ingest` | 外部公共资源检索 |

两条入口最终都产生一个 `task_id`，进入同一条处理流水线。

---

## 二、状态存在哪里

| 存储 | 内容 | 性质 |
|---|---|---|
| Redis `pawread:task:{task_id}` HASH | 任务运行时状态：`state`、`detail`、`progress`、`error`、`note_id` | 权威来源 |
| Redis `pawread:task:{task_id}` HASH | 资源信息：`file`、`source`、`source_url`、`bytes`、`license` | 权威来源 |
| Redis `pawread:task:{task_id}:progress` | 块级进度（`chunk_done`/`chunk_total` 等） | 权威来源 |
| Redis `pawread:task:{task_id}:chunks` | 每块的完成状态，支持断点续传 | 权威来源 |
| 内存 `JobRunner._jobs` | 同一个 `Job` 对象，同时用于广播 | 副本 |
| MySQL `book` / `book_version` / `note` | 永久业务事实 | 权威来源 |

**没有 `task` 表**。任务跑完后 Redis 里的记录可以过期删除，
书和笔记留在 MySQL。

**资源信息不放在 `Job` 对象上。** `file`、`source`、`source_url`、
`bytes`、`license` 的权威数据在 Redis 的任务 HASH 里，
由 `task_state.write_resource()` 写、`task_state.read_resource()` 读。
`Job` 上如果再存一份同名字段，就有两处来源 ——
worker 线程写的是自己的那份，事件循环线程读的是 Redis 的那份，
两边会不一致。

`Job.to_dict()` 因此接受一个 `resource` 参数：
调用方先从 Redis 读出资源信息，再拼进要输出的字典。

---

## 三、线程模型 —— 这是关键

Tornado 是单线程事件循环。整个服务实际有**两类执行上下文**：

```
┌─────────────────────────────────────────────────────────┐
│ 事件循环线程（主线程）                                        │
│   · 接收 HTTP / WebSocket                                    │
│   · JobRunner._run() 消费任务队列                            │
│   · 所有 await 的地方                                        │
└─────────────────────────────────────────────────────────┘
          │                                    ▲
          │ run_in_executor(None, fn)         │ call_soon_threadsafe
          │ （丢进线程池）                      │ （投递回事件循环）
          ▼                                    │
┌─────────────────────────────────────────────────────────┐
│ 线程池 worker 线程                                          │
│   · _discover_and_download()  外网检索 + 下载              │
│   · _verify()                  文件校验                     │
│   · reader.read_chunks_resumable()  LLM 调用（包了 to_thread）│
└─────────────────────────────────────────────────────────┘
```

**为什么要有线程池**：外网检索、下载、LLM 调用都是同步阻塞的 IO。
直接放在事件循环里跑，整个服务会卡住 —— 期间所有 HTTP 请求无响应。

**线程之间怎么传状态**：

`Job` 对象是**同一个 Python 对象**被两个线程共同访问（`JobRunner._jobs` 里的那一个）。
worker 线程直接改它的 `job.state` / `job.progress` / `job.detail`。
Python 的属性赋值在 CPython 里是字节码级原子的，所以单个字段不会读到半截值。

`JobRunner` 用 `threading.RLock` 保护的是**集合操作**
（`_jobs` 字典、`_client_message_callbacks` 字典），不是 `Job` 的字段。

---

## 四、状态更新有两条路径

### 路径 A：事件循环线程（`_set_state`）

```python
async def _set_state(self, job, state, progress=None, detail=""):
    job.state = state
    job.detail = detail
    job.progress = progress
    await task_state.set_state(...)      # 写 Redis
    self._send_job_message(job)               # 推送
```

调用点：`_process()` 里的阶段切换、`_read()` 里的块级进度。
**Redis 写入和广播都在事件循环线程，安全。**

### 路径 B：线程池线程（`_set_state_sync`）

```python
def _set_state_sync(self, job, state, progress=0, detail=""):
    job.state = state
    job.progress = progress
    job.detail = detail
    self._write_state_async(job, ...)      # ← 投递回事件循环写 Redis
    self._send_job_message(job)                # ← 投递回事件循环推送
```

调用点：`_discover_and_download()`、`_verify()`。

**`_write_state_async` 做了正确的事** —— 它用
`asyncio.run_coroutine_threadsafe(coroutine, self._loop)` 把 Redis 写入
投递回事件循环。

**但紧挨着的 `_send_job_message` 没有做同样的处理** —— 它在 worker 线程直接调用。

### 资源信息的读写也在两个线程之间

`file`、`source`、`source_url`、`bytes`、`license` 存在 Redis 里，
worker 线程和事件循环线程都要读写：

| 场景 | 方法 | 线程 |
|---|---|---|
| 上传挂载、命中复用 | `task_state.write_resource()` | 事件循环（直接 `await`） |
| 下载成功、写许可 | `_write_resource_async()` | worker 线程（投递回事件循环） |
| 校验读文件路径 | `_read_resource_sync()` | worker 线程（投递回事件循环并等结果） |
| 落库、读书、推送 | `task_state.read_resource()` | 事件循环（直接 `await`） |

**写入必须等落地** —— `_write_resource_async()` 返回 future，
调用方 `future.result(timeout=10)` 等它完成。
否则「下载完写路径」和「校验时读路径」会竞态，
校验读到空路径就会误判成「没有文件可校验」。

---

## 五、已确认的缺陷：`_send_job_message` 在 worker 线程丢消息

### 现象

用书名提交一本书，WebSocket 只收到 1 条 `searching`，之后没有推送。
但同一时刻 `/api/jobs` 里任务状态已经是 `unavailable`。
**状态变了，前端永远看不到。**

上传路径不受影响 —— 它的状态变更全走路径 A。

### 成因

1. Tornado 的 `write_message` 只能在 IOLoop 线程调用。
   `pawread/web/api.py:807` 的 `_send_job` 从 worker 线程调用它 → 抛 `RuntimeError`。
2. `_send_job` 只捕获 `tornado.websocket.WebSocketClosedError`，
   `RuntimeError` 继续往上抛。
3. `pawread/web/jobs.py` 的 `except Exception: pass` **把它彻底吞掉** ——
   不记日志、不上报，消息凭空消失。

### 实测证据

```
--- 跨线程广播 ---
  广播线程: worker-1 · listeners=1
    回调抛异常: RuntimeError: There is no current event loop in thread 'worker-1'.
客户端收到跨线程消息: 0 条
```

同线程广播同样条件下：**1 条**，正常送达。

### 影响范围

搜索、下载、校验阶段的所有状态变更推不到前端：

- `正在检索资源`
- `正在下载候选 1/3`
- `正在校验内容`
- `未找到可下载的完整文件`
- `所有候选都下载或校验失败`

用户看到的是进度条卡在 `searching` 一直转，刷新后才发现早就失败了。

笔记阶段的块级进度走路径 A，不受影响。

---

## 六、修复方案

改 `pawread/web/jobs.py` 的 `_send_job_message`：把派发投递回事件循环线程。
`JobRunner` 已有 `self._loop`（`start()` 里 `asyncio.get_event_loop()` 赋值），
用 `loop.call_soon_threadsafe`。

实测：跨线程推送 **0 条 → 1 条**。

同时把 `_send_job_message` 里的 `except Exception: pass` 改成记日志 ——
任何推送故障都要可观测。

**边界**：`self._loop` 为 `None`（`start()` 没调过）或已关闭时，
回退到同步派发，否则 API 层创建的初始任务推不出去。

### 推送前先读资源信息

资源信息在 Redis，`Job` 对象不持有副本，所以推送前要先读一次 Redis
再拼进消息：

```python
async def send() -> None:
    """读资源信息后推送（在事件循环线程里跑）。"""
    try:
        resource = await task_state.read_resource(job.task_id)
    except Exception as exc:
        # 读不到资源信息也要推 —— 状态更新比资源信息重要。
        resource = {}
    deliver(job.to_dict(resource))

asyncio.run_coroutine_threadsafe(send(), loop)
```

**读失败不能丢掉整个推送** —— 资源信息缺失只是显示不全，
状态变化才是前端最需要的。

### 推送的归属隔离

WebSocket 客户端按连接 id 登记在 `_client_message_callbacks` 字典里。
**连接 id 是字典的键 —— 值里不再重复存一份**：

```python
{
    # 键是连接唯一标识："3f2a..."
    "owner_id": 42,               # 该连接登录的用户 id
    "callback": handler._send_job,
}
```

**用字典而不是列表**：注销时按 `connection_id` 精确删除，
不依赖绑定方法之间的相等性。连接标识只有键这一个来源 ——
值里再存一份就是重复数据，两个来源容易漂移。

**推送只发给任务所有者** —— 上传进度、下载进度、笔记生成进度
都是私有的。书籍本身可以是公共的（`PUBLIC_OWNER_ID = 0`），
但那是完成之后进入公共库的事，不影响处理过程状态的可见性。

`GET /api/jobs` 与 WebSocket 的初始快照同样按 `owner_id` 过滤。

---

## 七、完整状态机

```
阶段一 获取资源
  pending → uploading → uploading（分片进度）
                        → verified            上传成功，文件已就位
  pending → searching → downloading → verifying → verified
                        ↘ unavailable         没找到候选 / 候选全失败
                        ↘ failed

阶段二 用户确认（命中公共资源时）
  available                             列出候选版本，等用户点「✓」

阶段三 生成笔记
  noting（块级进度 0→100）→ noted
  noting ↘ cancelled                    用户中止
```

对应的 Redis 常量在 `pawread/web/task_state.py`：
`STATE_PENDING` / `STATE_UPLOADING` / `STATE_SEARCHING` / `STATE_DOWNLOADING` /
`STATE_VERIFYING` / `STATE_VERIFIED` / `STATE_AVAILABLE` / `STATE_NOTING` /
`STATE_NOTED` / `STATE_UNAVAILABLE` / `STATE_FAILED` / `STATE_CANCELLED`。

---

## 八、前端如何拿到状态

- `GET /api/jobs` —— 当前用户的全量快照
- `WS /ws/jobs` —— 连接时先发一次当前用户的快照，之后只推变化

`templates/task4.html` + `static/js/task4_adapter.js` 把这两路数据
渲染成任务卡片。

**已知缺口**：适配器里 `note: null`（`task4_adapter.js:175`），
从未填充块级数据。`renderStageNote` 读的是
`job.note.chunkDone` / `job.note.chunkTotal`（`task4.html:370`），
所以阶段二进度条恒为 0%。块计数实际在 Redis 里
（`:chunk_total`、`:chunks`），但没进 `/api/jobs` 的响应。
