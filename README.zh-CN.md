# Pawread

**把一份书单，变成一整套逐章详尽读书笔记。**

贴一份书名列表。Pawread 联网找到每一本书、下载下来、校验拿到的确实是你要的那本、
按章切分，然后让 LLM 逐章读完并写出详尽笔记。每本书一个 Markdown 文件，
带目录，原文引句原样保留。

<!-- 截图放 docs/images/。放好后在这里引用：

![网页界面](docs/images/ui-library.png)
![生成的笔记](docs/images/note-sample.png)

-->

## 快速开始

```bash
git clone https://github.com/Topaz1618/Pawread.git
cd Pawread
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

brew install poppler tesseract        # 文本抽取与 OCR

cp config/env.example config/env.local   # 填 key
```

填 `DASHSCOPE_API_KEY` 给模型，`SMARTPROXY_ACCOUNT` / `SMARTPROXY_PASSWORD`
给代理。网页服务的绑定地址与端口用 `PAWREAD_HOST` 和 `PAWREAD_PORT`。

然后：

```bash
python3 -m pawread.cli --list-file books.txt    # 完整流程
python3 server.py                               # 网页界面
```

笔记写到 `notes/<书名>.md`。

---

## 登录

网页界面支持 Google 登录。未登录时顶栏显示 **登录** 按钮，已登录时显示头像菜单。

在 `config/env.local`（或 `config/env.prod`）里配这几项：

| 变量 | 含义 |
|---|---|
| `PAWREAD_GOOGLE_CLIENT_ID` | Google OAuth 客户端 ID。没配时回退到 `GOOGLE_CLIENT_ID`。 |
| `PAWREAD_GOOGLE_CLIENT_SECRET` | Google OAuth 客户端密钥。没配时回退到 `GOOGLE_SECRET`。 |
| `PAWREAD_GOOGLE_REDIRECT_URI` | 必须与 Google Cloud Console 登记的回调地址一致。没配时回退到 `PAWREAD_REDIRECT_URI`。 |
| `PAWREAD_COOKIE_SECRET` | 会话 cookie 的签名密钥。**请填固定值** —— 留空的话服务重启会让所有已登录会话失效。 |
| `PAWREAD_DATABASE_URL` | MySQL 连接地址。没配时用 `DATABASE_*` 那几个变量拼。 |

本地开发指向 `http://127.0.0.1:8026/user/callback`，生产环境用
`https://book.codepaw.cloud/user/callback`。

用户记录存在 `pawread` 库的 `user` 表里 —— 与 codepaw 家族其它服务同构。建表：

```bash
mysql -h 127.0.0.1 -u root pawread < data/schema.sql
```

会话 cookie 里只存用户 id，昵称与头像每次请求都从库里读。

---

## 用法

```bash
python3 -m pawread.cli --help
```

| 参数 | 含义 |
|---|---|
| `--list-file PATH` | 从文件读书名，每行一个 |
| `--builtin-list` | 用 `data/booklist.json` 里的内置清单 |
| `--only N [N ...]` | 只处理指定序号的条目 |
| `--no-discover` | 跳过下载，直接读磁盘上已有的文件 |
| `--no-read` | 到下载与校验为止 |
| `--max-chapters N` | 每本书最多读几章 |
| `--tier NAME` | `test` / `standard` / `quality` / `max` |

```bash
python3 -m pawread.cli --builtin-list --only 6 --only 12
python3 tools/demo_read.py --book "Thinking in Systems" --chapters 3
```

---

## 来源

| 来源 | 合规分级 | 说明 |
|---|---|---|
| `archive.org` | open lending | 主来源。受借阅限制的条目下载不了。 |
| `openlibrary.org` | open lending | 指向 Internet Archive 的扫描件。 |
| `gutenberg.org` | public domain | 版权过期图书。 |
| `donellameadows.org` | publisher | 作者官方发布的《增长的极限》扫描版。 |
| `scottberkun.com` | publisher | 作者官方发布的《Making Things Happen》。 |
| `pacounderhill.com` | publisher | 出版社官方书目页。 |
| `otexts.com` | publisher | 《Forecasting: Principles and Practice》官方站。 |
| `order.poorcharliesalmanack.com` | publisher | 《Poor Charlie's Almanack》官方订购页 —— 不是免费下载。 |
| `books.google.com` | reference | 只有元数据，且限流。默认关闭。 |

---

## 依赖

Python 3.9+、`requests`、`tornado`（仅网页界面需要）、`SQLAlchemy` + `PyMySQL`
（仅登录需要），以及 poppler 的 `pdftotext` / `pdfinfo` / `pdftoppm`，
图像扫描件还需要 `tesseract`。

---

## 测试

```bash
python3 -m unittest discover -s tests -v
```

登录相关测试把 Google 与数据库都打了桩，不会碰真实的 `pawread` 库。
数据库层的测试跑在临时库 `pawread_test` 上，跑完自动删除；
MySQL 连不上时整组跳过（不算失败）。

数据库测试启动前会硬校验连接目标：必须是本机 `127.0.0.1` / `localhost`
上的 `pawread_test`。目标为 `pawread`、远程主机或未知库名时直接报错，
不会执行任何清表操作。显式指定测试库：

```bash
PAWREAD_DATABASE_URL='mysql+asyncmy://root:12345678@127.0.0.1/pawread_test?charset=utf8mb4' \
python3 -m pytest tests/test_db.py -v
```

---

## License

MIT，见 [`LICENSE`](LICENSE)。
