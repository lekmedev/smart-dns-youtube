#!/usr/bin/env bash
# Render mọi config template -> build/ (dnsmasq/nginx/traefik không đọc env nên
# phải sinh file thật). Chạy lại mỗi khi sửa .env.
set -euo pipefail
cd "$(dirname "$0")/.."

[ -f .env ] || { echo "Thiếu .env — copy từ .env.example trước"; exit 1; }
set -a; . ./.env; set +a

: "${RELAY_IP:?RELAY_IP chưa đặt trong .env}"
: "${LAN_DNS_IP:?LAN_DNS_IP chưa đặt trong .env}"
: "${DOMAINS:?DOMAINS chưa đặt trong .env}"
: "${SNI_BACKEND:?SNI_BACKEND chưa đặt trong .env}"
UPSTREAM_DNS="${UPSTREAM_DNS:-1.1.1.1 8.8.8.8}"
DOCKER_GATEWAY="${DOCKER_GATEWAY:-172.17.0.1}"
PRIMARY_NAME="${PRIMARY_NAME:-albania}"
EXTRA_GROUPS="${EXTRA_GROUPS:-}"

mkdir -p build

# ── 1. Danh sách nhóm: "tên|domains|backend" ────────────────────────────────
groups=()
groups+=("${PRIMARY_NAME}|${DOMAINS}|${SNI_BACKEND}")
for g in $EXTRA_GROUPS; do
  up=$(printf '%s' "$g" | tr '[:lower:]' '[:upper:]')
  dom_var="${up}_DOMAINS"; bck_var="${up}_BACKEND"
  dom="${!dom_var:-}"; bck="${!bck_var:-}"
  [ -n "$dom" ] || { echo "SAI: nhóm $g thiếu ${dom_var}"; exit 1; }
  [ -n "$bck" ] || { echo "SAI: nhóm $g thiếu ${bck_var}"; exit 1; }
  groups+=("${g}|${dom}|${bck}")
done

# ── 2. dnsmasq: upstream + address lines (mọi domain → RELAY_IP) ─────────────
upstream_lines=""
for s in $UPSTREAM_DNS; do upstream_lines="${upstream_lines}server=${s}"$'\n'; done

address_lines=""
all_domains=""
for grp in "${groups[@]}"; do
  IFS='|' read -r _name doms _backend <<<"$grp"
  for d in $doms; do
    address_lines="${address_lines}address=/${d}/${RELAY_IP}"$'\n'
    all_domains="${all_domains} ${d}"
  done
done

# Private DNS bật khi có PRIVATE_DNS_HOST: dnsmasq phải nghe trên docker bridge
# gateway để Traefik (trong container) query được DoT/DNS.
extra_listen=""
if [ -n "${PRIVATE_DNS_HOST:-}" ]; then
  extra_listen="listen-address=${DOCKER_GATEWAY}"
fi

render() {
  local src="$1" dst="$2"
  sed -e "s|__RELAY_IP__|${RELAY_IP}|g" \
      -e "s|__LAN_DNS_IP__|${LAN_DNS_IP}|g" \
      "$src" \
  | awk -v up="$upstream_lines" -v addr="$address_lines" -v xl="$extra_listen" '
      /__UPSTREAM_SERVERS__/ { printf "%s", up; next }
      /__ADDRESS_LINES__/    { printf "%s", addr; next }
      /__EXTRA_LISTEN__/     { if (xl != "") print xl; next }
      { print }
    ' > "$dst"
  echo "rendered $dst"
}

render config/dnsmasq-lan.conf   build/dnsmasq-lan.conf
render config/dnsmasq-relay.conf build/dnsmasq-relay.conf
cp config/sniproxy.conf build/sniproxy.conf
echo "rendered build/sniproxy.conf"

# ── 3. Traefik TCP routers/services: 1 router + 1 service mỗi nhóm ───────────
tcp_routers=""
tcp_services=""
for grp in "${groups[@]}"; do
  IFS='|' read -r name doms backend <<<"$grp"
  regex=""
  for d in $doms; do
    esc=$(printf "%s" "$d" | sed "s/\./\\\\./g")
    regex="${regex:+${regex}|}${esc}"
  done
  svc="sdns-${name}"
  tcp_routers="${tcp_routers}    ${svc}:
      entryPoints:
        - websecure
      rule: 'HostSNIRegexp(\`(?i)^(.+\.)?(${regex})$\`)'
      tls:
        passthrough: true
      service: ${svc}
"
  tcp_services="${tcp_services}    ${svc}:
      loadBalancer:
        servers:
          - address: \"${backend}\"
"
done

awk -v r="$tcp_routers" -v s="$tcp_services" '
  /__TCP_ROUTERS__/ { printf "%s", r; next }
  /__TCP_SERVICES__/ { printf "%s", s; next }
  { print }
' traefik/dynamic-tcp.tmpl > build/traefik-dynamic-tcp.yml
echo "rendered build/traefik-dynamic-tcp.yml"

# ── 4. Private DNS (DoT + DoH) — chỉ khi PRIVATE_DNS_HOST có trong .env ──────
if [ -n "${PRIVATE_DNS_HOST:-}" ]; then
  DOT_BACKEND="${DOT_BACKEND:-${DOCKER_GATEWAY}:53}"
  DOH_LISTEN="${DOH_LISTEN:-8053}"

  sed -e "s|__DOH_LISTEN__|${DOH_LISTEN}|g" \
      -e "s|__DOCKER_GATEWAY__|${DOCKER_GATEWAY}|g" \
      config/doh-server.conf > build/doh-server.conf
  echo "rendered build/doh-server.conf"

  sed -e "s|__PRIVATE_DNS_HOST__|${PRIVATE_DNS_HOST}|g" \
      -e "s|__DOT_BACKEND__|${DOT_BACKEND}|g" \
      -e "s|__DOH_LISTEN__|${DOH_LISTEN}|g" \
      traefik/dynamic-private-dns.tmpl > build/traefik-dynamic-private-dns.yml
  echo "rendered build/traefik-dynamic-private-dns.yml"
fi

# ── 5. Kiểm tra nhanh ────────────────────────────────────────────────────────
n=$(grep -c '^address=/' build/dnsmasq-lan.conf || true)
want=$(printf '%s\n' $all_domains | wc -l)
[ "$n" -eq "$want" ] || { echo "SAI: $n dòng address, cần $want"; exit 1; }
echo "OK: ${#groups[@]} nhóm, $n domain → $RELAY_IP"
