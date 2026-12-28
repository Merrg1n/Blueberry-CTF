# 跑马场

单服务 Compose 样例，入口为 80 端口，动态 flag 使用 `FLAG1`。

```bash
docker compose build
docker compose up -d
```

预览地址：`http://127.0.0.1:24007`。

Blueberry 的 Docker config：

```json
{"compose_file":"runma/docker-compose.yml"}
```

实例类型为 private。添加一个动态 flag 任务，checker 为：

```python
def check(s):
    return s == dynamic_flag
```

平台按用户注入 `FLAG1`、分配入口端口，并为实例创建独立网络。
