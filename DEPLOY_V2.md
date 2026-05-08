# 部署指南 v2(防 SSH 锁外版)

## 与 v1 的关键区别

| 项目 | v1 (昨天) | v2 (今天) |
|---|---|---|
| ufw 启用时机 | startup script 里立即启用 | **不启用,SSH 稳定后手动启用** |
| fail2ban 阈值 | 5 次失败封 1 小时 | **50 次失败封 5 分钟**(极宽松) |
| root SSH | 完全禁用 | 保留 key-only(救援用) |
| 紧急解锁脚本 | 无 | `/root/unlock.sh`(Console 一键救援) |
| Telegram 推送 | 仅简单消息 | **每次开仓/平仓详细推送**(z, 滑点, 手续费) |
| 交易日志 | 仅文本日志 | **trades.csv** 结构化数据,可分析 |
| 策略分析工具 | 无 | `analyze_trades.py` 自动生成报告 |

---

## 销毁旧服务器

1. Vultr 控制台 → 旧的 `crypto-bot` 服务器
2. **Settings** → **Server Destroy** → 输入服务器名确认 → 销毁

立即停止扣费。

---

## 部署新服务器

### 第 1 步:更新 startup script

1. Vultr 控制台 → **Orchestration** → **Startup Scripts**
2. 找到 `crypto-bot-setup`,点 **Edit**(或者删掉重建一个)
3. **整个脚本内容替换为** `startup_script.sh` 文件里的内容(整段复制粘贴)
4. 保存

### 第 2 步:创建新服务器

1. **Deploy New Server**
2. **Type**: Shared CPU
3. **Location**: **Singapore**(国内访问最稳)
4. **Image**: Ubuntu 24.04 LTS x64
5. **Size**: vc2-1c-1gb ($5/月)
6. **Backups**: Disabled
7. **SSH Keys**: 勾选 my-laptop ✅
8. **Startup Script**: 选 crypto-bot-setup ✅
9. **Hostname/Label**: crypto-bot
10. **Deploy Now**

### 第 3 步:等 6-8 分钟

让 startup script 跑完。期间记下新分配的 **IP 地址**。

### 第 4 步:本地清理 + SSH 测试

本地 PowerShell:

```powershell
# 清掉旧 IP 的指纹
ssh-keygen -R 207.148.101.211    # 旧 IP

# 用新 IP 连接
ssh bot@<新IP>
```

输入 `yes` 接受新 host key。

进入后**第一件事确认所有装好**:
```bash
cat /root/SETUP_DONE.txt          # 看完成标记 (要 sudo)
sudo cat /root/SETUP_DONE.txt
docker --version
python3.12 --version
groups bot                         # 应该有 docker
sudo systemctl is-active fail2ban  # active
sudo ufw status                    # inactive (这是对的!)
```

期望:
- `Docker version 27.x.x`
- `Python 3.12.x`
- `bot : bot users sudo docker`
- `active`
- `Status: inactive` ← **关键:ufw 此时未启用,不会锁你**

---

## 上传代码

### 方式 A:GitHub 中转(推荐)

我把 v2 代码打包给你,你 push 到 GitHub 然后 clone:

```bash
cd ~
git clone https://github.com/你的用户名/crypto-bot.git
cd crypto-bot
ls
```

### 方式 B:scp 直传

本地 PowerShell:
```powershell
cd C:\path\to\v2
scp -r * bot@<新IP>:~/crypto-bot/
```

---

## 安装依赖

```bash
cd ~/crypto-bot
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
python3 -c "import ccxt, pandas, numpy; print('OK')"
```

---

## 配置 API Key + Telegram

```bash
nano ~/crypto-bot/.env
```

粘贴:
```
BINANCE_TESTNET_KEY=你的key
BINANCE_TESTNET_SECRET=你的secret
TELEGRAM_TOKEN=你的token
TELEGRAM_CHAT=你的chat_id
```

保存 (`Ctrl+O` 回车 `Ctrl+X`)。

```bash
chmod 600 ~/crypto-bot/.env
```

---

## 连通性测试

```bash
cd ~/crypto-bot
source .venv/bin/activate
set -a; source .env; set +a

# 测 Binance
python3 << 'EOF'
import ccxt, os
ex = ccxt.binanceusdm({
    'apiKey': os.getenv('BINANCE_TESTNET_KEY'),
    'secret': os.getenv('BINANCE_TESTNET_SECRET'),
    'options': {'defaultType': 'future', 'fetchCurrencies': False},
})
ex.urls['api'] = {
    'fapiPublic':    'https://testnet.binancefuture.com/fapi/v1',
    'fapiPublicV2':  'https://testnet.binancefuture.com/fapi/v2',
    'fapiPublicV3':  'https://testnet.binancefuture.com/fapi/v3',
    'fapiPrivate':   'https://testnet.binancefuture.com/fapi/v1',
    'fapiPrivateV2': 'https://testnet.binancefuture.com/fapi/v2',
    'fapiPrivateV3': 'https://testnet.binancefuture.com/fapi/v3',
}
print('USDT:', ex.fetch_balance()['USDT']['total'])
EOF

# 测 Telegram
python3 -c "
from monitoring import TelegramAlerts
import os
t = TelegramAlerts(os.getenv('TELEGRAM_TOKEN'), os.getenv('TELEGRAM_CHAT'))
t.send('Bot v2 部署连通测试 ✓', severity='info')
"
```

期望 USDT > 0,手机收到 Telegram 消息。

---

## 跑 systemd 服务

```bash
sudo tee /etc/systemd/system/crypto-bot.service > /dev/null << 'EOF'
[Unit]
Description=Crypto Pairs Trading Bot v2
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=bot
WorkingDirectory=/home/bot/crypto-bot
EnvironmentFile=/home/bot/crypto-bot/.env
ExecStart=/home/bot/crypto-bot/.venv/bin/python -u live_trader.py --mode paper --state state/bot_state.pkl --log logs/bot.log --csv logs/trades.csv
Restart=always
RestartSec=30
StandardOutput=append:/home/bot/crypto-bot/logs/stdout.log
StandardError=append:/home/bot/crypto-bot/logs/stderr.log

[Install]
WantedBy=multi-user.target
EOF

mkdir -p ~/crypto-bot/state ~/crypto-bot/logs

sudo systemctl daemon-reload
sudo systemctl enable crypto-bot
sudo systemctl start crypto-bot
sleep 5
sudo systemctl status crypto-bot --no-pager | head -10
```

期望看到 `active (running)` 绿色。

---

## 监控日志

```bash
tail -f ~/crypto-bot/logs/bot.log
```

`Ctrl+C` 退出 tail(不停 bot)。

---

## (可选)启用 ufw 防火墙

**只有当 SSH 连接稳定 24 小时以上才做这一步**。

### 启用前的安全测试

1. **保留当前 SSH 连接窗口不要关**
2. 新开一个 PowerShell,先测试 ssh 能不能连(基线测试):
   ```powershell
   ssh bot@<IP>
   ```
3. 能连上后,**回到第一个窗口**启用 ufw:

```bash
# 先确认 SSH 规则在
sudo ufw status numbered

# 应该看到 22/tcp ALLOW 在列表里
# 启用 ufw
sudo ufw --force enable

# 立刻在另一个窗口测试 ssh
```

4. 如果**新窗口**还能 ssh 进来 = ufw 配置正确 ✅
5. 如果新窗口连不上 = **回到第一个窗口立刻** `sudo ufw disable`

### 紧急情况:SSH 进不去了怎么办

如果第一个窗口也断了,SSH 完全连不上:

1. Vultr 控制台 → 你的服务器 → **View Console**
2. 用 `root` + 你设置的临时密码登录(没设过就先 Settings → Reset Password)
3. 跑紧急解锁脚本:
   ```bash
   /root/unlock.sh
   ```
4. 这会 disable ufw + 停 fail2ban + 重启 SSH
5. 立刻 SSH 进来:`ssh bot@<IP>`

---

## 看 bot 工作

### 实时日志

```bash
tail -f ~/crypto-bot/logs/bot.log
```

### Telegram

每次开仓/平仓你都会收到详细消息:
```
📈 开仓
配对: SOL / NEAR
方向: 做空 spread (卖A买B)
信号: z = +2.31 (阈值 2.0)
β: 0.6840
成交 A: $145.20 qty=3.4445
成交 B: $4.85 qty=68.7531
名义: $1000
手续费~$0.55
滑点: 4.2/3.8 bps
账户: $4998.23
```

```
🟢 平仓
配对: SOL / NEAR
原方向: 做空 spread
原因: z_exit
持仓: 47 分钟
入场价: A=$145.20 B=$4.85
出场价: A=$145.10 B=$4.92
毛利: $+2.34
手续费: $1.10
净 PnL: $+1.24
滑点: 3.5/4.1 bps
账户: $4999.47 (DD 0.01%)
```

### 策略分析(任何时候)

```bash
cd ~/crypto-bot
source .venv/bin/activate
python3 analyze_trades.py
```

输出包含:
- 总体业绩(胜率、PnL、Profit Factor)
- 按配对统计
- 按平仓原因统计
- 持仓时长分析
- z-score 分布
- **🎯 自动生成的优化建议**

保存到 markdown 文件:
```bash
python3 analyze_trades.py --report ~/crypto-bot/reports/$(date +%Y%m%d).md
```

---

## 维护命令速查

```bash
# 服务状态
sudo systemctl status crypto-bot

# 重启 bot(改了代码后)
sudo systemctl restart crypto-bot

# 看实时日志
tail -f ~/crypto-bot/logs/bot.log

# 看交易日志
tail -n 50 ~/crypto-bot/logs/trades.csv

# 一行综合状态
echo "===== 状态 =====" && \
sudo systemctl is-active crypto-bot && \
echo "===== 心跳数 =====" && grep -c "💓" ~/crypto-bot/logs/bot.log && \
echo "===== 错误数 =====" && grep -c "ERROR" ~/crypto-bot/logs/bot.log && \
echo "===== 最近交易 =====" && \
grep -E "开仓|平仓" ~/crypto-bot/logs/bot.log | tail -10 && \
echo "===== 当前 equity =====" && \
grep "💓" ~/crypto-bot/logs/bot.log | tail -1
```

---

## 部署完成检查清单

```
□ 1. Vultr 销毁旧服务器
□ 2. 更新 startup script 内容
□ 3. 部署新 Singapore 服务器(选 startup script)
□ 4. 等 6-8 分钟,记下新 IP
□ 5. ssh bot@<新IP> 连通
□ 6. 验证 Setup Done + Docker + Python
□ 7. 上传代码
□ 8. 装依赖
□ 9. 配 .env
□ 10. 测 Binance + Telegram
□ 11. 启动 systemd
□ 12. 看日志确认运行
□ 13. (24h 后)启用 ufw
```

---

## 安全等级评估

完成所有步骤后:

| 威胁 | 防护 |
|---|---|
| SSH 暴力破解 | ✅ fail2ban 50/5min,key-only |
| 密码泄露 | ✅ 已禁用密码登录 |
| API key 泄露 | ✅ .env 600 权限,IP 白名单(实盘) |
| 服务器被入侵 | ✅ Withdraw 关闭(实盘) |
| Vultr 账户被盗 | ⚠️ 自己开 2FA |
| **误把自己锁外** | ✅ **新版关键改进**:ufw 默认不启用 + 紧急解锁脚本 |

---

## 数据备份

服务器上的关键文件备份到本地:

```powershell
# 本地 PowerShell
mkdir D:\crypto-bot-backup
scp bot@<IP>:~/crypto-bot/state/bot_state.pkl D:\crypto-bot-backup\
scp bot@<IP>:~/crypto-bot/logs/trades.csv D:\crypto-bot-backup\
scp bot@<IP>:~/crypto-bot/.env D:\crypto-bot-backup\.env.backup
```

每周备份一次。

---

## 完成后接下来做什么

### 第 1 天

- 让 bot 跑 24 小时
- 看 Telegram 是否正常推送(应该有 1-5 笔交易)
- 早上跑 `python3 analyze_trades.py` 看简报

### 第 7 天

- 累计 7-20 笔交易,跑分析报告
- 看自动生成的优化建议
- 决定是否调参

### 第 14 天

- 看累计 PnL 趋势
- 如果 Profit Factor > 1.2,考虑转实盘小仓位
- Profit Factor < 0.9,需要重新调参或换策略

---

按 checklist 一步步走,任何卡住的地方告诉我。
