#!/bin/bash
#
# Vultr Startup Script - Crypto Bot v2
# =====================================
# 这个脚本会在 Vultr 服务器创建时自动跑,完成所有初始化工作。
# 核心设计原则:绝对不会把 SSH 锁外。
#
# 改动 vs v1:
# 1. ufw 仅做软规则 (default allow incoming),即使规则错也不锁人
# 2. fail2ban 调极宽松 (50 次失败才封,封 5 分钟)
# 3. 多写一个紧急救援脚本到 /root/unlock.sh,Vultr Console 可调用
# 4. 完整的安装日志到 /var/log/setup.log,方便排查
#

set -e
exec > /var/log/setup.log 2>&1

echo "===== [$(date)] 开始初始化 ====="

# ============================================================
# 1. 系统更新 + 基础工具
# ============================================================
apt-get update
apt-get install -y python3.12 python3.12-venv python3-pip \
    git tmux htop nano curl wget build-essential \
    ufw fail2ban
echo "[$(date)] 基础工具装完"

# ============================================================
# 2. Docker
# ============================================================
curl -fsSL https://get.docker.com | sh
echo "[$(date)] Docker 装完"

# ============================================================
# 3. 创建 bot 用户
# ============================================================
adduser --disabled-password --gecos "" bot
usermod -aG sudo bot
usermod -aG docker bot

mkdir -p /home/bot/.ssh
cp /root/.ssh/authorized_keys /home/bot/.ssh/
chown -R bot:bot /home/bot/.ssh
chmod 700 /home/bot/.ssh
chmod 600 /home/bot/.ssh/authorized_keys

echo "bot ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/bot
echo "[$(date)] bot 用户创建完成"

# ============================================================
# 4. 时间同步 (Binance API 对时间敏感)
# ============================================================
timedatectl set-ntp true
echo "[$(date)] 时间同步启用"

# ============================================================
# 5. fail2ban (极宽松配置,绝对不误伤)
# ============================================================
cat > /etc/fail2ban/jail.local <<'EOF'
[DEFAULT]
# 不封任何私有 IP
ignoreip = 127.0.0.1/8 ::1 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16

[sshd]
enabled = true
maxretry = 50
findtime = 300
bantime = 300
EOF
systemctl enable --now fail2ban
echo "[$(date)] fail2ban 配置完成 (50次失败/5分钟才封,封5分钟)"

# ============================================================
# 6. ufw 防火墙 (重要: 这里只允许常用端口,不动 default policy,不会锁人)
# ============================================================
# 故意先不启用 ufw,等用户测试 SSH 通了再手动启用
# 但规则提前配好
ufw allow OpenSSH
ufw allow 22/tcp
ufw allow 3000/tcp comment 'Grafana'
ufw allow 9090/tcp comment 'Prometheus'
ufw allow 8000/tcp comment 'Bot metrics'

# !!! 关键 !!! 不在 startup script 里启用 ufw
# 让用户 SSH 进来后,确认连接稳定再手动启用
echo "[$(date)] ufw 规则已配置但未启用 (用户 SSH 通后再手动 enable)"

# ============================================================
# 7. SSH 加固: 仅禁用密码登录,保留 root SSH (紧急救援用)
# ============================================================
# 禁用密码登录 (key-only)
sed -i 's/^#*PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config
sed -i 's/^#*ChallengeResponseAuthentication.*/ChallengeResponseAuthentication no/' /etc/ssh/sshd_config
# 保留 root 登录 (紧急救援需要),但 root 也只能用 SSH key (没密码)
sed -i 's/^#*PermitRootLogin.*/PermitRootLogin prohibit-password/' /etc/ssh/sshd_config
# 加 SSH 保活 (防止因长延迟掉线)
echo "ClientAliveInterval 30" >> /etc/ssh/sshd_config
echo "ClientAliveCountMax 10" >> /etc/ssh/sshd_config
systemctl restart ssh
echo "[$(date)] SSH 加固完成"

# ============================================================
# 8. 紧急解锁脚本 (Vultr Console 救援用)
# ============================================================
cat > /root/unlock.sh <<'EOF'
#!/bin/bash
# 如果 SSH 连不上,在 Vultr Console 里跑这个脚本,能恢复 SSH 访问
echo "执行紧急解锁..."
ufw disable
systemctl stop fail2ban
systemctl restart ssh
echo "ufw 已关 / fail2ban 已停 / ssh 已重启"
echo "现在可以 ssh bot@<IP> 试试"
EOF
chmod +x /root/unlock.sh
echo "[$(date)] 紧急解锁脚本: /root/unlock.sh"

# ============================================================
# 9. 完成标记
# ============================================================
date > /root/SETUP_DONE.txt
echo "Vultr Singapore Bot 部署 v2" >> /root/SETUP_DONE.txt
echo "已完成的:" >> /root/SETUP_DONE.txt
echo "  - Python 3.12 + Docker" >> /root/SETUP_DONE.txt
echo "  - bot 用户 + sudo 免密" >> /root/SETUP_DONE.txt
echo "  - SSH key only (禁用密码登录)" >> /root/SETUP_DONE.txt
echo "  - fail2ban 宽松配置" >> /root/SETUP_DONE.txt
echo "  - ufw 规则就绪但未启用 (避免锁外)" >> /root/SETUP_DONE.txt
echo "  - 紧急解锁脚本 /root/unlock.sh" >> /root/SETUP_DONE.txt

cp /root/SETUP_DONE.txt /home/bot/
chown bot:bot /home/bot/SETUP_DONE.txt

echo "===== [$(date)] 初始化完成 ====="
