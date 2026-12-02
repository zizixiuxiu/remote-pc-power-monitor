# 跨主机硬件遥测、实时功耗与累计电量监控 · Remote PC Power Monitor

[中文](#中文) · [English](#english)

## 中文

通过 SSH 长连接持续采集远程 Windows 主机 CPU / RAM / GPU、实时整机功耗（Watt）与累计用电量（Wh / kWh）的轻量级硬件遥测监控看板。

### 核心特性
- **低开销实时采样**：基于 [hw_probe.ps1](./hw_probe.ps1) 单会话流式输出，支持 CPU 核心频率、GPU 负载与多源功耗读数。
- **跨重启电量累计**：[pc_monitor.py](./pc_monitor.py) 自动将 `Wh / kWh` 累计电能持久化到本地 JSON，断连重连后无缝续算。
- **纯单文件可视化控制台**：[index.html](./index.html) 零前端构建依赖，开箱即用。

### 快速启动

```bash
cp hosts.example.json hosts.json
# 修改 hosts.json 中的目标 IP、SSH 用户与密钥路径
python3 pc_monitor.py --host win
```

---

## English

A low-overhead real-time hardware telemetry, power draw (W), and cumulative energy (Wh / kWh) dashboard for remote Windows workstations over SSH.

```bash
cp hosts.example.json hosts.json
python3 pc_monitor.py --host win
```
