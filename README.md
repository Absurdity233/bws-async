# bws-async

BW乐园自动预约脚本,基于 asyncio + httpx,目标是高并发、低抖动、配置驱动。

## 特性

- **并发抢票**:单任务派 N 个协程在 T-0 同时 POST,任一成功立刻取消其余
- **HTTP/2 + 连接池**:所有任务共享 `httpx.AsyncClient`,复用 TCP/TLS
- **busy-wait 抢占**:开抢前最后 10ms 切忙等,绕过事件循环调度抖动
- **多 NTP 源**:`ntp.aliyun.com` / `time.pool.aliyun.com` / `cn.ntp.org.cn` / `time.windows.com` 任一成功即用
- **指数退避**:风控 (`-412`) / 限频 (`-509`) 退避 2→4→8→...→60s
- **全局停止**:`-101` / `-111` 触发 `stop_event`,所有任务立即结束
- **可配置**:活动日期/URL/并发数全部走 `config.json` 或 CLI 参数,跨届无需改代码
- **模块化**:9 个模块按职责拆分,类型化 dataclass 替代松散 dict

## 安装

```bash
git clone https://github.com/Absurdity233/bws-async
cd bws-async
python -m venv venv
# Windows
venv\Scripts\activate
# Linux/macOS
source venv/bin/activate
pip install -r requirements.txt
```

需要 Python 3.10+。

## 使用

```bash
python main.py                       # 使用 ./config.json
python main.py --config other.json   # 指定配置文件
python main.py --concurrency 5       # 单任务并发协程数(默认 3)
python main.py --retry-interval 0.1  # 重试间隔(秒)
python main.py --no-ntp              # 跳过 NTP 校时(调试)
```

启动后按提示完成 **登录 → 选日期 → 选类型 → 选项目 → 确认启动**。脚本会自动等到开抢时刻并发请求。

## 配置文件

`config.json` 字段说明:

| 字段 | 说明 |
| --- | --- |
| `year` | 活动年份(B 站接口参数) |
| `act_days` | 可预约日期数组 |
| `reserve_types` | 预约类型,通常 `[0, 1]`(活动+商品) |
| `endpoints.*` | 各接口 URL |
| `referer` | 请求头 Referer |
| `ntp_hosts` | NTP 服务器列表,按顺序 fallback |
| `concurrency_per_task` | 单任务并发协程数 |
| `risk_backoff_initial` / `risk_backoff_max` | 风控指数退避起始/上限(秒) |

## 项目结构

```
bws-async/
├── config.json          # 活动配置
├── main.py              # 入口 + CLI
└── bws/
    ├── config.py        # 类型化 Config
    ├── errors.py        # 错误码 + Outcome 分类
    ├── utils.py         # cookie / csrf / headers
    ├── timesync.py      # 多 NTP 源 + 异步预校时
    ├── api.py           # httpx.AsyncClient 封装
    ├── auth.py          # 扫码 / 粘贴 / JSON 三种登录
    ├── reserve.py       # 抢票核心(并发 / 退避 / 取消)
    └── ui.py            # rich 表格交互
```

## 免责声明

- 本项目仅供学习交流,使用产生的任何后果由使用者自行承担
- 完全免费开源,如有人向您收费,请联系卖家退款

## License

MIT
