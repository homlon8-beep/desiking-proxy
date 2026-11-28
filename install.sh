#!/data/data/com.termux/files/usr/bin/bash
set -e
pkg install -y git python python-cryptography 2>/dev/null
rm -rf ~/desiking-proxy
git clone https://github.com/homlon8-beep/desiking-proxy ~/desiking-proxy
grep -q 'alias proxy=' ~/.bashrc 2>/dev/null || echo 'alias proxy="cd ~/desiking-proxy && python proxy.py"' >> ~/.bashrc
echo ""
echo "DONE! Close and reopen Termux, then type: proxy"
