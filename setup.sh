#!/data/data/com.termux/files/usr/bin/bash
# DesiKing Proxy — one-command setup for Termux
set -e

echo "[*] Installing dependencies..."
pkg install -y python openssl 2>/dev/null || true
pip install cryptography 2>/dev/null || pip install --break-system-packages cryptography

echo "[*] Installing CA certificate..."
cp proxy_ca.pem /sdcard/Download/DesiKing_ProxyCA_v2.cer
echo ""
echo "================================================"
echo "  MANUAL STEP: Install the CA certificate"
echo "  Go to: Settings → Security → Install Certificate → CA Certificate"
echo "  Pick: /sdcard/Download/DesiKing_ProxyCA_v2.cer"
echo "================================================"
echo ""
echo "[*] Setup done. Run proxy with:"
echo "    cd $(pwd) && python proxy.py"
echo ""
echo "[*] Or just run: ./run.sh"
