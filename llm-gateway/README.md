# 断网比赛的 LLM 网关

选手在 Blueberry 的 **LLM** 页面从白名单下拉列表选择服务商地址，也可手动填写客户端原用的 HTTPS Base URL，例如 `https://api.deepseek.com/v1`。不要附加 `/chat/completions` 等接口路径或 API Key。确认审计范围后点击「添加并生成个人地址」。两种方式都需要通过白名单校验。

在「已添加的地址」中复制个人 Base URL 到客户端，保留原来的 API Key。使用同一账号再次打开页面，可查看并复制仍在有效期内的地址。每个服务商 ID 只保留最近一次添加的记录。地址过期后需重新添加。

网关接受 `Authorization: Bearer …` 和 `X-Api-Key`，也允许客户端同时发送两者。`/v1/messages` 优先转发 `X-Api-Key`，只有 Bearer 时保留 Bearer。其他接口优先转发 Bearer，只有 `X-Api-Key` 时将其转换为 Bearer。网关只向上游发送一个鉴权头，不会换用另一份密钥重试。两份密钥在审计中都会脱敏。重复同名鉴权头或密钥格式错误会返回 401。

赛前即可配置并测试 AI，测试请求同样计费并接受审计。个人地址签发后立即生效，开赛后可继续使用，比赛结束时失效。地址与选手和服务商绑定，请勿分享。未配置结束时间时，地址有效期为 12 小时。已签发地址按签发时的时间校验，修改比赛时间后如需立即撤销旧地址，请同时轮换 Web 和网关的签名密钥。

Claude Code 使用 DeepSeek 时，在页面添加 `https://api.deepseek.com/anthropic`，将生成的个人 Base URL 原样填入 `ANTHROPIC_BASE_URL`。Claude Code 会自动添加 `/v1/messages`。保留原有的 DeepSeek 模型和 API Key 配置。在断网环境中可设置 `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`。

单个网关进程对同一选手的所有服务商合计限制为 4 个在途请求，超出直接返回 HTTP 429。流式请求一直计数到结束或断开。请只运行一个网关实例。单次请求上限 8 MiB，非流式回复上限 16 MiB，单行 SSE 上限 8 MiB，单次请求最长 10 分钟，比赛结束时中止未完成的上游调用。

## 配置

在项目根目录的 `.env` 中选择一种网关入口。`LLM_PUBLIC_URL` 填选手能访问的协议、主机和端口，不加 `/llm` 或 `/v1`。`LLM_LISTEN` 指定宿主机绑定的 IP 和端口，默认只监听 `127.0.0.1:11453`。主站地址单独配置。

### 临时赛场内网直连

将两处 IP 换成服务器的赛场内网地址，无需域名、证书或反向代理。只向比赛网络开放该端口。

```dotenv
LLM_PUBLIC_URL=http://192.168.10.20:11453
LLM_LISTEN=192.168.10.20:11453
```

**仅在可信的隔离网络中使用 HTTP。** 选手客户端和网关之间会明文传输 API Key、个人地址和对话内容。建议使用临时限额密钥。网关到服务商仍使用 HTTPS。部分浏览器客户端可能会阻止 HTTPS 页面调用 HTTP 网关。

### HTTPS 反向代理

```dotenv
LLM_PUBLIC_URL=https://ai.ctf.example
LLM_LISTEN=127.0.0.1:11453
```

公网或不可信网络请使用 HTTPS。网关直连端口只提供 HTTP。将 [Nginx 配置片段](../deploy/llm.nginx) 或 [Caddy 配置片段](../deploy/llm.caddy) 引入网关域名的 HTTPS 站点。网关入口和主站均应部署受客户端信任的证书。关闭所有中间层对个人 URL、请求头和正文的日志采集，避免 URL 出现在错误报告中。

### 部署

1. 在 `.env` 分别设置 `LLM_SIGNING_KEY`、`LLM_AUDIT_PASSWORD` 和 `LLM_AUDIT_READER_PASSWORD`。每个值独立运行一次 `openssl rand -hex 32` 生成。新建环境时 `env-gen.py` 会生成这三个值。不要覆盖已有的 `.env`。
2. 在 [providers.json](providers.json) 中核对选手可填的地址、上游和接口。只配置主办方核验过的 HTTPS 地址，限制该文件的写权限。网关只向配置的上游转发，不跟随重定向。
3. 在主机上准备 `llm-audit/`，Web 只读挂载，网关可写。网关禁用了全部 Linux capabilities，运行用户必须能写入该目录及选手子目录。默认用户为 `0:0`，新目录可用 `sudo install -d -m 0700 -o 0 -g 0 llm-audit` 创建。若目录属于普通用户，在 `.env` 中将 `LLM_GATEWAY_USER` 设为对应的 UID 和 GID，例如 `LLM_GATEWAY_USER=1000:1000`。保持 `cap_drop: [ALL]`，不要开放全员写权限。
4. 从项目根目录校验配置并构建。网关默认使用 `GOPROXY=https://goproxy.cn|https://proxy.golang.org|direct`，下载失败时依次回退，可在 `.env` 中覆盖。Web 原有入口会执行 `flask init-db`，仅构建不会运行它。

```sh
docker compose -f docker-compose.yml -f compose.llm.yml config --quiet
docker compose -f docker-compose.yml -f compose.llm.yml build web llm_gateway
```

首次启用审计时，请先获得数据库变更授权。确认目标是正在运行的 Blueberry PostgreSQL 18 实例，将与 `.env` 一致的两个审计密码导出为当前 shell 环境变量，再从项目根目录执行一次 [初始化脚本](../deploy/llm-audit.sql)。脚本在同一事务内创建 `audit` schema、四张表、网关写入账号和后台只读账号。服务启动不会自动运行此脚本。

```sh
docker compose -f docker-compose.yml -f compose.llm.yml exec -T \
  -e LLM_AUDIT_PASSWORD -e LLM_AUDIT_READER_PASSWORD \
  db psql -X -U postgres -d blueberry < deploy/llm-audit.sql
```

完成初始化后按项目流程使用两个 Compose 文件启动服务。网关通过内部网络 `llm_db` 访问 `db`，使用 `blueberry_audit` 账号，连接池上限 8。Web 的审计查询使用 `blueberry_audit_reader` 账号，每个进程上限 2 个连接。独立部署时网关通过 `PGHOST`、`PGDATABASE`、`PGUSER` 和 `PGPASSWORD` 指定连接，Web 通过 `LLM_AUDIT_HOST` 指定数据库主机，默认是 `db`。

网关启动时会检查审计根目录，无法写入时会报告运行 UID 并退出。向网关直连端口发送 `GET /healthz`，返回 204 表示可以在该目录创建、写入和删除临时文件，失败时返回 503。此检查不访问数据库或已有选手子目录。若独立部署网关，需要在两台主机上使用相同签名密钥、白名单和同步时钟，并向主站提供审计目录的只读挂载。

收到 `SIGTERM` 或 `SIGINT` 后，网关停止接收新连接，等待在途请求自然结束。20 秒后会取消剩余上游请求，并预留最多 7 秒关闭响应文件和更新审计状态。Compose 的停机宽限期为 30 秒。

通过赛场防火墙限制选手、靶机及主站出网，仅允许网关访问所需服务商。Compose 不会配置赛场防火墙。网关拒绝已知的服务端搜索、远程媒体地址及内置联网工具，普通函数调用和内嵌数据仍可用。赛前请核对服务商实际可用工具。新站每人默认最多 2 个靶机，已有站点按后台 Site 配置执行，排队中的实例也计数。

## 白名单和 Mock

Web 在每次打开页面和添加时读取 [providers.json](providers.json)，按 HTTPS 主机、端口和路径匹配。主机名忽略大小写，默认端口为 443，允许末尾多一个斜杠。带账号、查询参数或片段的地址会被拒绝。只有匹配到唯一一个服务商的地址才会出现在下拉列表中并允许签发。校验过程不会访问选手填写的地址，也不会写入数据库。

Web 在 `web/instance/llm/` 按账号和服务商保存匹配到的白名单地址及有效时间，不保存 API Key 或完整的个人地址。请确保 Web 对目录有读写权限，迁移主机时保留该目录。轮换签名密钥后，选手需重新添加地址。

- `urls` 列出选手可以填写的 Base URL。省略时只接受 `base`，设为 `[]` 可暂停该服务商的新签发。
- `base` 是网关实际请求的 HTTPS 上游地址，末尾不加斜杠。`routes` 指定允许追加的接口路径。
- 只改 `urls` 时，Web 读到新文件后即生效，已签发地址仍然有效。增删服务商或调整 `base`、`routes` 后需重启网关。若编辑器通过替换文件保存，Docker 的单文件挂载可能仍指向旧文件，需重新挂载并核对两个容器中的配置。

在隔离测试环境中，可用下面的配置让选手填入 `https://client.example.invalid/v1`，由网关转发到测试服务器。请替换 `base` 为网关可访问且证书受信任的 Mock 地址，用测试密钥联调。使用独立的服务商 ID，避免已签发的正式地址将真实 API Key 转发到 Mock。

```json
{
  "local-mock": {
    "name": "Mock",
    "urls": ["https://client.example.invalid/v1"],
    "base": "https://mock.example.invalid:8443/v1",
    "routes": ["chat/completions"]
  }
}
```

## 审计

管理员在 **Manage → LLM Audit** 中按选手和服务商筛选。默认按同一选手的首条非配置消息归组，点击时间可查看共享历史、分叉、工具调用和回复。分支页列出每条路径末端的最近一次请求，切换到「本对话全部请求」可逐次检查重试和中间状态。分组依据消息内容，相同的开场白可能归入同一组。只有配置的请求单独列出。

网关在转发前提交请求审计，传输期间不占用数据库连接。PostgreSQL 的 `audit.messages` 和 `audit.metadata` 按选手与内容哈希去重，使用 Zstd 压缩。行内 system 和 developer 消息保留原始位置，工具定义独立存放。每条普通消息与父节点共同确定 `audit.nodes` 中的节点，每次调用在 `audit.requests` 中保留独立记录。新增后缀超过 128 条且新消息正文少于一半时，按顺序保存未建树部分的消息哈希，限制大范围改写造成的写入。单次最多新增 4096 个节点，超出部分也按顺序引用。超过 32768 条的输入数组随配置整体压缩。

响应保存在 `llm-audit/<选手 ID>/<请求 ID>.jsonl.zst`，时间、服务商、HTTP 状态和耗时在数据库中。完整下载由后台拼接还原后的请求和响应文件。用 `zstd -dc 文件名.jsonl.zst` 解压，首行包含接口和脱敏请求，之后是上游响应或按顺序保存的 SSE 事件，末行包含耗时。备份和清理时需要同时处理数据库和响应目录。

不记录鉴权头、Cookie 或个人 URL。正文中的本次密钥和常见密钥字段会脱敏，无法保证识别附件或编码文本中的其他秘密。审计包含敏感对话，赛前需向选手说明用途、访问范围和保留期限。文件不会自动删除。请监控剩余磁盘，按比赛约定执行清理。无法开始记录时网关返回 503，传输中途发生存储故障或进程异常退出可能留下未完成的记录。

## 测试

在 `llm-gateway/` 下使用 Go 1.26 执行 `go test -race ./...`。自动测试使用本地模拟上游，不需要服务商密钥。

Web 测试在项目根目录执行 `python3 tests/test_llm.py -v`，使用 Web 镜像中的 Python 依赖和模拟业务数据库。端到端用例会写入审计表，仅在全新的隔离测试库运行。先在测试库 `blueberry` 执行上述审计脚本，设置 `PGHOST=127.0.0.1`、`PGDATABASE=blueberry`、`PGUSER=blueberry_audit`、`PGPASSWORD`、`LLM_AUDIT_HOST=127.0.0.1` 和 `LLM_AUDIT_READER_PASSWORD`。设置 `TEST_GATEWAY` 为网关可执行文件的绝对路径，`SSL_CERT_FILE` 和 `TEST_TLS_KEY` 分别指向用于本地回环测试的证书和私钥。证书须包含 `127.0.0.1`，测试使用端口 11453。

可选的真实联调仅在 Linux 测试机上运行。先在 `llm-gateway/` 执行 `CGO_ENABLED=0 go test -c -o gateway.test .`，再从项目根目录执行 `bash tests/deepseek.sh`。在隐藏提示中输入临时 Key。默认测试 `deepseek-flash`，可用环境变量 `DEEPSEEK_TEST_MODEL` 指定其他模型 ID。测试先查询模型列表，找不到指定 ID 时会列出可用 ID 并停止。匹配成功后请求两次 DeepSeek Chat Completions，分别验证普通和流式响应，每次最多输出 12 个 token。测试审计写入内存临时目录，结束时自动清理。联调结束后请撤销临时 Key。
