# BGP 平滑重启（Graceful Restart）双邻居转发演练

一个用 FastAPI 做的双邻居 IPv4 演练服务：验证主 BGP 邻居在平滑重启期间，
本机转发面还能不能继续转发、暂留（stale）路由如何参与选路、End-of-RIB /
宽限到期时怎么清理，以及探测包实际落到了哪个邻居。

在此基础上新增了**下一跳递归解析（recursive next-hop resolution）**：
`POST /neighbours/{name}/announce` 现在带可选标记 `"recursive": true`，
表示这条业务路由的下一跳还要靠另一条（或一串）路由才能到达。`/lookup` 与
`/probe` 在链上每一层都按原选路顺序（最长前缀 → 邻居优先级 → 最近接收 →
邻居名）逐个试候选，直到找到**未加标记的普通路由**作为链尾；候选成环、
断链（下一跳无路由匹配）或整链间接跳超过 8 个时，在**当前这一层**继续试
下一个候选。查路返回命中的业务前缀、逐跳路由和链尾出站邻居；探测向链尾
邻居的本地 UDP 端点实发并报告实际收包者；没有可用链就不发。整条链在模型
锁内从同一份路由状态解析，重宣 / 撤回 / 宽限清理生效后的下一次查路或探测
立即使用新状态。普通路由（`recursive=false`，默认）行为与之前完全一致。

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
```

服务监听 `http://localhost:8000`，交互式文档在 <http://localhost:8000/docs>。

> 本交付/评测环境里没有 Docker/Compose 运行时（没有 `docker` 可执行文件、
> 没有 `/var/run/docker.sock`、也没有 podman），因此 Compose 没能在这里
> 实际拉起。`docker-compose.yml` 已做 YAML 校验，`.dockerignore` 已排除
> `.venv`/`__pycache__`/`.git` 等构建噪声；镜像只 `COPY requirements.txt`
> 与 `app/`，新增功能没有引入任何新依赖。首次在有 Docker 的机器上运行时
> 请留意构建日志。下面的“交付前实测”是用与 Dockerfile 相同的启动命令
> （`uvicorn app.main:app --host 0.0.0.0 --port 8000`）在本地干净 venv
> 中跑通的。

### 本地直接跑

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

## 演练流程（全部可在 `/docs` 里点出来）

1. **录入邻居**：`POST /setup` 一次设置主/备两家；或用 `POST /neighbours` 分别录入。
   字段：`name`、`address`、`priority`（同前缀时优先级高者胜）、`primary`、
   `grace_seconds`。
   - 为了让“实收邻居”是真实证据，两家邻居地址必须不同。
   - 地址若用 `127.0.0.1` / `127.0.0.2` 这类本机回环地址，探测包会真正发往
     该 next hop 地址并被该邻居端点收下；用诸如 `10.0.0.1` 的地址时没有本地
     路由，退回回环端点并在响应的 `udp_mode` 里写明（见“已知限制”）。
2. **录入前缀**：`POST /neighbours/{name}/announce`，body `{"prefix": "...", "next_hop": "..."}`。
   可选 `"recursive": true` 把该路由标记为“下一跳需递归解析”（详见下节）；
   不带或为 `false` 时就是普通路由，照常直接转发。重宣同一前缀会整体替换
   表项（包括标记），下一次查路/探测立即生效。
3. **模拟主邻居重启**：`POST /neighbours/{name}/restart?grace_seconds=30`。
   主邻居原有路由全部变成暂留（stale），继续参与选路；会话代次 +1。
4. 期间：
   - `POST /neighbours/{name}/announce` 在当前会话上重宣：立即生效（暂留路由变刷新）。
   - 带旧会话代次（`session` 字段）的 announce / withdraw / end-of-rib：**被忽略**
     （响应 `applied=false`，计数 +1），不影响任何表项。
   - `POST /neighbours/{name}/withdraw` 在当前会话撤回。
   - `POST /neighbours/{name}/end-of-rib`：本轮仍未刷新的暂留路由**一次性全部退出选路**。
   - `POST /clock/advance`：推进演练时钟，宽限到期同样一次性清理未刷新暂留路由。
5. **探测**：`POST /probe`，body `{"destination": "10.10.4.5"}`。
   按最长前缀匹配，同前缀按邻居优先级；选不出路由则返回 `sent=false, reason="no route"`。
   命中的业务路由若带 `recursive=true` 但整条链不可用（候选全成环 / 断链 /
   超 8 间接跳），返回 `sent=false, reason="no usable recursive chain"` 且
   **不发任何 UDP 包**。有可用链时经本地 UDP 真实发包到**链尾出站邻居**的
   端点，返回：
   `selected_neighbour`（命中业务前缀的通告邻居，保持旧语义）、
   `next_hop`（业务路由的 BGP 下一跳）、`recursive`、
   `egress_neighbour` / `egress_next_hop`（链尾出站邻居与其下一跳）、
   `chain_hops` / `indirect_hops`、`resolution.hops`（逐跳路由）、
   `resolution.fallbacks`（被跳过候选及 `loop` / `unresolvable` /
   `max_indirect_hops` / `chain_unresolved` 原因）、`used_stale_route`、
   `received_neighbour`（端点实际收到者）、`udp_mode` 等。
   `GET /lookup?destination=...` 返回同样的 `matched`（命中业务前缀）与
   `resolution`（链与回退轨迹），但不发包。

其余观测接口：`GET /state`（邻居/路由/stats/事件流，路由表项含 `recursive`）、
`GET /events`、`GET /receipts`（UDP 端点实收记录，含 `chain` / `chain_hops`）、
`GET /health`、`POST /reset`。

## 递归下一跳解析：在 `/docs` 试跑三个场景

下面的序列也被 `scripts/rehearse_recursion.py` 自动化（对运行中的服务逐项
断言并打印 PASS/FAIL）。为了让“实际收包者”是真实证据，三个邻居都用本机
回环地址 `127.0.0.1` / `127.0.0.2` / `127.0.0.3`（Linux 上整个
`127.0.0.0/8` 都在 lo 上，端点会真实绑定到对应地址）。

先在 `/docs` 里依次调用（或用脚本）：

```bash
# 0) 重置并录入三家邻居（/setup 只收主/备，第三家用 /neighbours 加）
curl -X POST localhost:8000/reset
curl -X POST localhost:8000/setup -H 'Content-Type: application/json' -d '{
  "primary": {"name":"primary","address":"127.0.0.1","priority":100,"primary":true,"grace_seconds":30},
  "secondary": {"name":"backup","address":"127.0.0.2","priority":50}}'
curl -X POST localhost:8000/neighbours -H 'Content-Type: application/json' \
  -d '{"name":"relay","address":"127.0.0.3","priority":30}'
```

### 场景 A：间接转发（递归成功，包落到第三家 relay）

```bash
# 业务前缀：下一跳 10.1.1.1 不是直连地址，打开递归标记
curl -X POST localhost:8000/neighbours/primary/announce -H 'Content-Type: application/json' \
  -d '{"prefix":"10.10.0.0/16","next_hop":"10.1.1.1","recursive":true}'
# 传输前缀：relay 的普通路由覆盖 10.1.1.0/24，链尾下一跳 127.0.0.3
curl -X POST localhost:8000/neighbours/relay/announce -H 'Content-Type: application/json' \
  -d '{"prefix":"10.1.1.0/24","next_hop":"127.0.0.3"}'
curl "localhost:8000/lookup?destination=10.10.4.5"
curl -X POST localhost:8000/probe -H 'Content-Type: application/json' \
  -d '{"destination":"10.10.4.5"}'
```

预期：`resolution.hops` 为
`[primary 10.10.0.0/16 via 10.1.1.1 (recursive), relay 10.1.1.0/24 via
127.0.0.3 (tail)]`，`egress_neighbour=relay`；probe 的
`received_neighbour=relay`、`udp_mode="next-hop (local address)"`、
`udp.next_hop_matches_receiver=true`，即 UDP 实发到 `127.0.0.3:<端口>`
并被 relay 端点收下。

### 场景 B：环路回退（最佳候选成环，同层试下一条普通路由）

```bash
curl -X POST localhost:8000/neighbours/primary/announce -H 'Content-Type: application/json' \
  -d '{"prefix":"10.30.0.0/16","next_hop":"10.3.3.1","recursive":true}'
# 优先级最高的 10.3.3.0/24 候选自己是递归路由，下一跳 10.3.3.2 仍落在同一 /24，
# 解析时会再次选中它 -> 成环
curl -X POST localhost:8000/neighbours/primary/announce -H 'Content-Type: application/json' \
  -d '{"prefix":"10.3.3.0/24","next_hop":"10.3.3.2","recursive":true}'
# 同前缀、低优先级的普通路由 -> 回退目标
curl -X POST localhost:8000/neighbours/backup/announce -H 'Content-Type: application/json' \
  -d '{"prefix":"10.3.3.0/24","next_hop":"127.0.0.2"}'
curl "localhost:8000/lookup?destination=10.30.9.9"
curl -X POST localhost:8000/probe -H 'Content-Type: application/json' \
  -d '{"destination":"10.30.9.9"}'
```

预期：`fallbacks` 里有一条 `reason="loop"`（候选
`primary 10.3.3.0/24` 已在链上）；最终链尾是 backup 的普通路由，
probe `egress_neighbour=backup`、`received_neighbour=backup`。
同理可构造断链（递归候选的下一跳无任何路由匹配，`reason="unresolvable"`）
或 9 个间接跳（`reason="max_indirect_hops"`，上限 8）的回退；全部候选都
失败时 probe 返回 `sent=false, reason="no usable recursive chain"`。

### 场景 C：宽限期结束后的改道（递归链随 stale 清理切换链尾）

```bash
# 业务路由（递归）与主用传输路由都在 primary；backup 有同前缀传输兜底
curl -X POST localhost:8000/neighbours/primary/announce -H 'Content-Type: application/json' \
  -d '{"prefix":"10.40.0.0/16","next_hop":"10.4.4.1","recursive":true}'
curl -X POST localhost:8000/neighbours/primary/announce -H 'Content-Type: application/json' \
  -d '{"prefix":"10.4.4.0/24","next_hop":"127.0.0.1"}'
curl -X POST localhost:8000/neighbours/backup/announce -H 'Content-Type: application/json' \
  -d '{"prefix":"10.4.4.0/24","next_hop":"127.0.0.2"}'
curl -X POST localhost:8000/probe -H 'Content-Type: application/json' \
  -d '{"destination":"10.40.7.7"}'          # 链尾 primary，实收 primary
curl -X POST "localhost:8000/neighbours/primary/restart?grace_seconds=30"
curl -X POST localhost:8000/probe -H 'Content-Type: application/json' \
  -d '{"destination":"10.40.7.7"}'          # 暂留传输路由仍选 primary（used_stale_route=true）
# 只在新会话重宣业务路由（刷新它），primary 的传输 /24 保持 stale
curl -X POST localhost:8000/neighbours/primary/announce -H 'Content-Type: application/json' \
  -d '{"prefix":"10.40.0.0/16","next_hop":"10.4.4.1","recursive":true}'
curl -X POST localhost:8000/clock/advance -H 'Content-Type: application/json' -d '{"seconds":31}'
curl -X POST localhost:8000/probe -H 'Content-Type: application/json' \
  -d '{"destination":"10.40.7.7"}'          # 宽限清理后链尾改到 backup，实收 backup
```

预期：推进时钟后 `/clock/advance` 的 `expired` 中 primary 撤回了
`10.4.4.0/24`（而刷新过的 `10.40.0.0/16` 保留）；随后 lookup/probe 的
`egress_neighbour` 变为 `backup`，UDP 实际由 `127.0.0.2` 的端点收下。
用 `POST /neighbours/primary/end-of-rib` 或活动会话撤回传输路由也会产生
同样的即时改道。

## 交付前实测

```bash
.venv/bin/python -m pytest -q                       # 44 passed（原 29 + 递归新增 15）
.venv/bin/python scripts/rehearse.py                 # 对运行中的服务跑 GR 完整演练，全部 PASS
.venv/bin/python scripts/rehearse_recursion.py       # 递归三场景 + 回退/无链/改道，全部 PASS
```

`scripts/rehearse.py` 在运行中的服务上覆盖：基线最长前缀选路、同前缀优先级、
重启后暂留路由继续转发、新会话重宣立即生效、旧会话消息被忽略、活动会话撤回
后按最长前缀回退、无路由时报“未发送”、宽限期到 / End-of-RIB 的一次性清理、
刷新过的路由在 End-of-RIB 后仍然保留、清理期间备用邻居更新照常生效，
以及 UDP 实收端点归属。

`scripts/rehearse_recursion.py` 覆盖本次新增能力（每个断言都对运行中的
uvicorn + 真实 loopback UDP 端点执行）：

- **间接转发**：`recursive=true` 业务 `/16`（下一跳 `10.1.1.1`）经 relay
  的普通 `10.1.1.0/24` 解析到链尾 `127.0.0.3`，probe 实发并由 relay 端点
  收下（`udp_mode="next-hop (local address)"`，`next_hop_matches_receiver=true`，
  回执携带完整 `chain`）；
- **环路回退**：最高优先级的递归 `10.3.3.0/24` 候选自环（下一跳落在自身
  前缀），记录 `loop` 回退原因，同层改用 backup 的普通路由，probe 由
  `127.0.0.2` 端点收下；
- **断链/无链**：递归候选下一跳无路由时 `unresolvable` 并回退到下一条业务
  候选；纯环无普通出口时 `sent=false, reason="no usable recursive chain"`
  且回执数不增加（确实未发包）；
- **宽限期结束改道**：重启后暂留的 primary 传输路由仍支撑递归链（实收
  primary）；只刷新业务路由、推进 31s 触发宽限清理删除 stale 传输 `/24`
  后，同一业务前缀的链尾切换到 backup，probe 实际由 backup 收下；
- **普通路由不回归**：`recursive=false` 路由仍为单跳链、直接转发。

模型层测试另覆盖：8 间接跳边界放行、第 9 跳触发 `max_indirect_hops` 并在
同层回退到普通兄弟候选、无出口深度链整体不可用、撤回 / 重宣翻转标记 /
宽限清理后 `resolve` 立即反映新状态、非法目的地址 400 等。

本次会话的实际执行记录：

- 环境无 Docker，使用 `python3 -m venv --without-pip` + get-pip 引导后安装
  `requirements.txt` / `requirements-dev.txt`（fastapi 0.115.6、uvicorn
  0.32.1、pytest 8.3.4、httpx 0.28.1）；
- `pytest -q`：**44 passed**（改动前基线为 29 passed，未修改任何旧测试）；
- 以 Dockerfile 同款命令启动 `uvicorn app.main:app --host 127.0.0.1
  --port 8000` 后，`scripts/rehearse.py` 与 `scripts/rehearse_recursion.py`
  均全部检查 PASS；`/docs` 与 `/openapi.json` 正常，`AnnounceIn` 已含
  `recursive` 字段及其说明。

## 已知限制 / 待补项

- **Compose 未在本环境实测**：见上文，环境无 Docker/Compose/容器运行时。
  已做 YAML 校验与本地同款 uvicorn 实测；在有 Docker 的机器上首次
  `docker compose up --build` 仍需留意镜像构建（依赖均为固定版本）。
- **只支持 IPv4**：前缀、目的地与 next_hop 都按 IPv4 校验；没有 IPv6、
  没有真实 BGP 报文（不是 BGP 协议栈，只是行为级模型，便于演示与测试）。
- **递归解析是行为级模型**：链解析在一次 `resolve` 调用内持锁完成，保证
  同一份状态；环检测以“`(邻居, 前缀)` 路由表项身份已在链上”为准，深度上限
  固定 8 个间接（带标记）跳。真实 BGP 的递归下一跳还会涉及 RIB/FIB 分离、
  下一跳自身的协议来源与 BFD/可达性等，这里均未建模。
- **next_hop 与实际收包地址**：真正收发依赖能绑定到本地地址。用回环地址
  （`127.0.0.x`）时是真实 next-hop 投递（递归场景的链尾均使用回环地址，
  证据完整）；用诸如 `10.0.0.1` 的非本机地址时没有本地路由，退回回环
  端点，响应里的 `udp_mode="loopback endpoint"`、
  `next_hop_matches_receiver=false` 会明确标出，不能当成真实链路证据。
- **重启只针对主邻居**：`/restart` 对非主邻居返回 400；同一时刻只允许一次宽限期。
- **新会话更新“立即生效”不校验 BGP 语法**：announce/withdraw 只带代次与
  递归标记，不带 path-attribute；优先级由邻居配置决定，不来自路由属性。
- **并发**：模型内部有锁且整条链解析原子，但同一请求内的“解析→UDP 发包”
  不是原子的，极端并发下解析与发包瞬间的拓扑变化可能不一致（演练场景可接受）。
- **后续可补**：把递归三场景并入 `scripts/rehearse.py` 的一键流程或加
  `make`/CI 目标；为递归解析增加 Prometheus 指标/事件流记录；在有 Docker
  的环境补跑 `docker compose up` 与容器内 rehearsal。
