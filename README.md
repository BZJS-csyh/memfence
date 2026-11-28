# MemFence · PecoFence 桌面围栏脚本 / Desktop fence script

Windows 桌面管理围栏：**一个格子，顶部菜单切换「内存」与「流量」两页**。

- **内存页**：实时内存占用；识别「关窗后残留」「孤儿进程」「大内存后台」，勾选后手动清理；正在自更新的程序自动保护。
- **流量页**：今日 / 本周 / 本月用量与条形列表，可导出 Markdown 流量清单。

不是独立窗口，运行在 [PecoFence](https://pecofence.com) 的脚本围栏里，和桌面其他围栏同一套玻璃风格。

```
■ 内存　□ 流量          ← 顶部菜单，点击切换
可用 3.2 / 15.5 GB · 占用 79%
后台候选 2 个 · 合计 309 MB
[ ] Doubao.exe · 282 MB · 孤儿 · 3连
```

```
□ 内存　■ 流量
本月 ↓16 MB ↑49 MB
日均 65 MB · 峰值 11月 65 MB
周期：月 ›              ← 点击循环 月 → 周 → 日
───
11月   65 MB  ██████████
10月       —  —
导出本期清单
```

## 原理

**残留判定**（只读探测，绝不自动结束进程）：

1. 用 `EnumWindows` 收集可见窗口的 PID；
2. 候选 = 无可见窗口 + 不在黑名单 + 内存 ≥ 20 MB + 祖先链上没有活跃应用 + 父进程已不存在或只是 shell 壳（explorer 等）；
3. 给每个候选打理由：`关窗 N 分`（窗口消失超过 `GRACE` 秒）、`孤儿`（父进程退出或 PID 复用）、`大内存`（≥ `BIG_MB`），按优先级取第一条着色。

**更新保护**：候选目录内存在更新器进程（名字含 update / updater / bootstrapper / setup / installer / patch），或 `autoupdate|update|updater|package` 子目录近 10 分钟有写入 / 临时下载文件（`.downloading .part .crdownload`），就锁为「更新中受保护」——不可勾选、不进全选、清理时拒绝。避免清掉后台打断自更新。

**流量统计**：网卡计数器做差分并按天记账（Windows 的累计计数器跨重启不清零，绝对值不可信）。数据只存在本地。

## 安装

需要：PecoFence 0.4+、Python 3.13、`psutil`。

```powershell
# 1. 装依赖（装进 PecoFence 使用的解释器）
"C:\Program Files\Python313\python.exe" -m pip install --user psutil

# 2. 建脚本围栏
pecofence-cli fence create --tool script --script "D:\path\to\memfence.py" --title "内存 · 流量"

# 3. 改完脚本后热重载
pecofence-cli fence refresh <fence-id 前缀>
```

PecoFence 会用自身配置的 Python 运行 `.py`；若显示 `No module named 'psutil'`，说明依赖装到了另一个解释器，按第 1 步重装。

## 参数（脚本顶部）

| 参数 | 默认 | 含义 |
|---|---|---|
| `REFRESH` | 3.0 | 刷新间隔（秒） |
| `GRACE` | 30.0 | 窗口消失多久才算关窗残留 |
| `BIG_MB` | 300 | 大内存阈值 |
| `MAX_ROWS` | 12 | 候选最多显示行数 |
| `UPDATE_WINDOW` | 600 | 更新目录多久内有写入算「更新中」（秒） |
| `BLACKLIST` | 见脚本 | 永不结束的系统 / 安全 / 终端进程 |

## 数据与隐私

- 纯只读探测，仅在勾选后 `terminate()`；从不删除文件、不改注册表、不碰 Explorer。
- 勾选状态与流量账本写在 PecoFence 注入的 `PECOFENCE_DATA` 目录（`selected.json`、`net.json`）。
- 不联网、不上报、无遥测。
- 流量页导出写到脚本同目录的 `流量清单/`（已在 `.gitignore` 中忽略）。

## 已知限制

- 仅 Windows（依赖 `ctypes` / `EnumWindows` / `psutil`）。
- 无法取得逐进程精确流量：SRUM 数据库、ETW Kernel-Network、TCP EStats 都需要管理员权限。候选行里的「N 连」是活跃连接数，只能作代理参考。
- 流量历史从首次运行开始累计，无法回溯；「日均」按有记录天数计算。
- 更新保护靠名字与目录启发式，改名伪装的更新器不会被识别。

## 许可证

MIT
