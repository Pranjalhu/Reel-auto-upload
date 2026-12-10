#!/usr/bin/env bash
# Instagram Reel Upload Bot — Ubuntu VPS पर एक कमांड में इंस्टॉल + लाइव
# इस्तेमाल:  sudo bash install.sh
set -e
cd "$(dirname "$0")"
DIR="$(pwd)"
SERVICE=igbot

echo "📦 ज़रूरी पैकेज इंस्टॉल हो रहे हैं..."
apt-get update -y
apt-get install -y python3 python3-venv python3-pip ffmpeg software-properties-common

# instagrapi को Python 3.11+ चाहिए (Ubuntu 22.04 में 3.10 होता है)
PY=python3
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)'; then
  echo "🐍 Python 3.11 इंस्टॉल हो रहा है..."
  add-apt-repository -y ppa:deadsnakes/ppa
  apt-get update -y
  apt-get install -y python3.11 python3.11-venv
  PY=python3.11
fi

echo "🐍 Python environment..."
rm -rf venv
$PY -m venv venv
./venv/bin/pip install --upgrade pip -q
./venv/bin/pip install -r requirements.txt -q

if [ ! -f .env ]; then
  echo
  read -rp "🤖 Telegram BOT_TOKEN डालें: " BOT_TOKEN
  read -rp "🔢 API_ID (my.telegram.org से): " API_ID
  read -rp "🔑 API_HASH (my.telegram.org से): " API_HASH
  read -rp "🌐 Instagram proxy (नहीं है तो Enter दबाएँ): " IG_PROXY
  SECRET_KEY=$(./venv/bin/python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())")
  cat > .env <<EOF
BOT_TOKEN=$BOT_TOKEN
API_ID=$API_ID
API_HASH=$API_HASH
SECRET_KEY=$SECRET_KEY
INSTAGRAM_PROXY=$IG_PROXY
MAX_ACCOUNTS_PER_USER=10
MAX_PARALLEL_UPLOADS=3
EOF
  chmod 600 .env
  echo "✅ .env बन गई (SECRET_KEY अपने आप बनी — इसे कभी मत बदलना, वरना सेव अकाउंट खुलेंगे नहीं)"
fi

echo "⚙️ systemd सर्विस..."
cat > /etc/systemd/system/$SERVICE.service <<EOF
[Unit]
Description=Instagram Reel Upload Telegram Bot
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$DIR
ExecStart=$DIR/venv/bin/python $DIR/bot.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable $SERVICE
systemctl restart $SERVICE
sleep 4
systemctl --no-pager status $SERVICE | head -n 12
echo
echo "✅ बॉट लाइव है! Telegram में अपने बॉट को /start भेजें।"
echo "📜 लॉग देखने के लिए:  journalctl -u $SERVICE -f"
