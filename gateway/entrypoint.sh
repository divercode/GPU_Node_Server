#!/bin/sh
set -eu

# 自定义配置渲染：只替换网关共享密钥与集群 B 转发协议，保留 Nginx 自己的 $host/$request_uri 等变量。
# 输出到 /tmp 以适配只读根文件系统与非 root worker。
secret="${PORTAL_PROXY_SECRET:?PORTAL_PROXY_SECRET is required}"
case "$secret" in
  *"|"*|*"&"*) echo "PORTAL_PROXY_SECRET must not contain | or &" >&2; exit 1 ;;
esac
mkdir -p /tmp/nginx/conf.d

# 集群 B：证书齐全时走 mTLS（网关出示客户端证书并校验 B 的服务端证书），否则明文 HTTP。
certs=/etc/nginx/certs/cluster-b
tls_inc=/tmp/nginx/cluster-b-tls.inc
if [ -f "$certs/ca.crt" ] && [ -f "$certs/client.crt" ] && [ -f "$certs/client.key" ]; then
  scheme=https
  cat > "$tls_inc" <<EOF
proxy_ssl_certificate $certs/client.crt;
proxy_ssl_certificate_key $certs/client.key;
proxy_ssl_trusted_certificate $certs/ca.crt;
proxy_ssl_verify on;
proxy_ssl_verify_depth 2;
proxy_ssl_name ${CLUSTER_B_TLS_NAME:-cluster-b.starrail.internal};
proxy_ssl_server_name on;
proxy_ssl_protocols TLSv1.2 TLSv1.3;
proxy_ssl_session_reuse on;
EOF
  echo "[portal] cluster-b upstream: mTLS enabled" >&2
else
  scheme=http
  : > "$tls_inc"
  echo "[portal] WARNING: cluster-b certs not found in $certs; proxying to cluster B over plain HTTP" >&2
fi

sed -e "s|\${PORTAL_PROXY_SECRET}|${secret}|g" \
    -e "s|__CLUSTER_B_SCHEME__|${scheme}|g" \
  /etc/nginx/portal.conf.template \
  > /tmp/nginx/conf.d/portal.conf
