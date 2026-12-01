#!/bin/sh
# 生成公用网关 A ↔ 集群 B 后端之间的 mTLS 证书（私有 CA）。
#
# 用法（在任意有 openssl 的 Linux 主机上执行一次）：
#   sh deploy/gen-cluster-b-certs.sh [输出目录，默认 deploy/certs]
#
# 产物：
#   <out>/cluster-b/        → 拷到网关 A 的项目目录 deploy/certs/cluster-b/（gateway 容器挂载）
#       ca.crt client.crt client.key
#   <out>/cluster-b-server/ → 拷到集群 B 的项目目录 deploy/certs/cluster-b-server/（backend 容器挂载）
#       ca.crt server.crt server.key
#   <out>/cluster-b-ca/     → CA 私钥，离线保存，不要放到任何服务器上
#
# 私钥文件属主需与容器用户一致：网关 nginx 为 UID 101，后端 portal 为 UID 10001。
set -eu

out="${1:-deploy/certs}"
name="${CLUSTER_B_TLS_NAME:-cluster-b.starrail.internal}"
days="${CERT_DAYS:-825}"
umask 077
mkdir -p "$out/cluster-b-ca" "$out/cluster-b" "$out/cluster-b-server"

ca_key="$out/cluster-b-ca/ca.key"
ca_crt="$out/cluster-b-ca/ca.crt"
if [ ! -f "$ca_key" ]; then
  openssl req -x509 -newkey rsa:3072 -nodes -sha256 -days 3650 \
    -subj "/CN=StarRail Cluster-B mTLS CA" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "subjectKeyIdentifier=hash" \
    -keyout "$ca_key" -out "$ca_crt"
fi

ext="$out/.ext.cnf"
trap 'rm -f "$ext"' EXIT

# 服务端证书：集群 B 后端，SAN 为固定名称（与网关 proxy_ssl_name 一致，IP 变化不影响校验）。
printf 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName=DNS:%s\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n' "$name" > "$ext"
openssl req -newkey rsa:2048 -nodes -sha256 -subj "/CN=$name" \
  -keyout "$out/cluster-b-server/server.key" -out "$out/cluster-b-server/server.csr"
openssl x509 -req -sha256 -days "$days" -in "$out/cluster-b-server/server.csr" \
  -CA "$ca_crt" -CAkey "$ca_key" -CAcreateserial -extfile "$ext" \
  -out "$out/cluster-b-server/server.crt"

# 客户端证书：公用网关 A。
printf 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=clientAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n' > "$ext"
openssl req -newkey rsa:2048 -nodes -sha256 -subj "/CN=starrail-gateway-a" \
  -keyout "$out/cluster-b/client.key" -out "$out/cluster-b/client.csr"
openssl x509 -req -sha256 -days "$days" -in "$out/cluster-b/client.csr" \
  -CA "$ca_crt" -CAkey "$ca_key" -CAcreateserial -extfile "$ext" \
  -out "$out/cluster-b/client.crt"

cp "$ca_crt" "$out/cluster-b/ca.crt"
cp "$ca_crt" "$out/cluster-b-server/ca.crt"
rm -f "$out/cluster-b/client.csr" "$out/cluster-b-server/server.csr"
chmod 0644 "$out"/cluster-b/*.crt "$out"/cluster-b-server/*.crt
echo "done: $out/cluster-b (gateway A), $out/cluster-b-server (cluster B), $out/cluster-b-ca (offline)"
