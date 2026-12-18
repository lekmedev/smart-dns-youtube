#!/usr/bin/env bash
# Lấy WireGuard config của PIA cho 1 region và sinh file env cho Gluetun custom provider.
# Gluetun KHÔNG hỗ trợ native PIA WireGuard (chỉ OpenVPN), nên phải đi đường addKey API.
#
# Dùng:  PIA_USER=... PIA_PASSWORD=... ./scripts/pia-wg-config.sh Albania
# Ra:    build/pia-<slug>.env   (dùng làm env_file cho compose/creek-vpn-egress.yml)
set -euo pipefail
cd "$(dirname "$0")/.."
REGION="${1:-Albania}"
: "${PIA_USER:?đặt PIA_USER (username dạng p1234567)}"
: "${PIA_PASSWORD:?đặt PIA_PASSWORD}"

mkdir -p build
SLUG=$(printf '%s' "$REGION" | tr '[:upper:] ' '[:lower:]-')

# 1) keypair (dùng wg của hệ thống, không cần thư viện python)
PRIV=$(wg genkey)
PUB=$(printf '%s' "$PRIV" | wg pubkey)

# 2) token
TOKEN=$(curl -sk -m 25 -X POST https://www.privateinternetaccess.com/api/client/v2/token \
  -d "username=$PIA_USER" -d "password=$PIA_PASSWORD" \
  | python3 -c 'import sys,json;print(json.load(sys.stdin).get("token",""))')
[ -n "$TOKEN" ] || { echo "Không lấy được token — kiểm tra PIA_USER/PIA_PASSWORD"; exit 1; }

# 3) server WireGuard của region
SRV=$(curl -s -m 25 https://serverlist.piaservers.net/vpninfo/servers/v6 \
  | head -1 \
  | REGION="$REGION" python3 -c '
import sys,json,os
reg=os.environ["REGION"].lower()
d=json.load(sys.stdin)
hit=[r for r in d["regions"] if r["name"].lower()==reg or r.get("country","").lower()==reg]
if not hit: sys.exit("region không có trong list PIA: "+os.environ["REGION"])
wg=hit[0]["servers"]["wg"]
print(wg[0]["ip"] if wg else "")
')
[ -n "$SRV" ] || { echo "Region $REGION không có server WireGuard"; exit 1; }

# 4) đăng ký pubkey -> peer ip + server key
ADD=$(curl -sk -m 25 -G "https://$SRV:1337/addKey" \
  --data-urlencode "pt=$TOKEN" --data-urlencode "pubkey=$PUB" --data-urlencode "username=$PIA_USER")
PEER=$(printf '%s' "$ADD" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("peer_ip",""))')
SKEY=$(printf '%s' "$ADD" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("server_key",""))')
SPORT=$(printf '%s' "$ADD" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("server_port",1337))')
SIP=$(printf '%s' "$ADD" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("server_ip",""))')
[ -n "$PEER" ] && [ -n "$SKEY" ] || { echo "addKey thất bại: $ADD"; exit 1; }

OUT="build/pia-$SLUG.env"
umask 077
cat > "$OUT" <<EOF
# PIA WireGuard — region: $REGION
# Gluetun custom provider (PIA không có native WireGuard trong Gluetun)
VPN_SERVICE_PROVIDER=custom
VPN_TYPE=wireguard
VPN_ENDPOINT_IP=$SIP
VPN_ENDPOINT_PORT=$SPORT
WIREGUARD_PUBLIC_KEY=$SKEY
WIREGUARD_PRIVATE_KEY=$PRIV
WIREGUARD_ADDRESSES=$PEER/32
EOF

echo "OK → $OUT"
echo "  endpoint : $SIP:$SPORT"
echo "  peer ip  : $PEER"
echo "  kiểm tra : docker compose -f compose/creek-vpn-egress.yml --env-file $OUT up -d --force-recreate"
echo "             ./scripts/verify.sh"
echo
echo "LƯU Ý: key này gắn với account PIA — đừng commit (build/ đã gitignore)."
