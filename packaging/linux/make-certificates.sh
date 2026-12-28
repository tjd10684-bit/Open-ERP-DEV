#!/usr/bin/env bash
# Makes the HTTPS certificate the Open ERP server shows to desktops (docs/linux-server-install.md).
#
#     sudo bash packaging/linux/make-certificates.sh 192.168.1.50
#
# Give the fixed address desktops use to reach the server. The first run also creates the shop's
# own certificate authority (CA) in /etc/open-erp/ca. Each PC trusts its certificate,
# /etc/open-erp/tls/shop-ca.crt: Open ERP saves it from the connection code printed at the end,
# which holds the address and the CA's fingerprint. Run the script again for a new address (PCs
# then need the new code), or before the server certificate expires (825 days), then restart the
# API. The CA stays the same, so its fingerprint in the code does too.
#
# The CA can vouch only for private network addresses (10.x.x.x, 172.16-31.x.x, 192.168.x.x and
# Tailscale's 100.64-127.x.x), never for websites or other names. Even someone who stole its key
# could not use the PCs' trust in it to impersonate other sites.
set -euo pipefail

address="${1:-}"
# Set OPEN_ERP_CONFIG_DIR only to try the script out in another folder.
config="${OPEN_ERP_CONFIG_DIR:-/etc/open-erp}"
group="${OPEN_ERP_GROUP:-openerp}"
ca="$config/ca"
tls="$config/tls"

fail() {
    echo "$*" >&2
    exit 1
}

# Shows openssl's own message only when it fails.
run_openssl() {
    local output
    if ! output=$(openssl "$@" 2>&1); then
        echo "$output" >&2
        fail "openssl $1 failed. The server's current certificate, if any, was not changed."
    fi
}

if [[ ! $address =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]]; then
    fail "Give the server's IP address, for example: sudo bash $0 192.168.1.50"
fi
octets=()
for octet in "${BASH_REMATCH[@]:1}"; do
    (( 10#$octet <= 255 )) || fail "$address is not an IP address."
    octets+=($((10#$octet)))
done
address="${octets[0]}.${octets[1]}.${octets[2]}.${octets[3]}"
first=${octets[0]}
second=${octets[1]}
if ! (( first == 10 || (first == 172 && second >= 16 && second <= 31) || (first == 192 && second == 168)
        || (first == 100 && second >= 64 && second <= 127) )); then
    fail "$address is not a private network address (10.x.x.x, 172.16-31.x.x, 192.168.x.x or 100.64-127.x.x)."
fi
if [[ -z ${OPEN_ERP_CONFIG_DIR:-} && $EUID -ne 0 ]]; then
    fail "Run it as root: sudo bash $0 $address"
fi

umask 077
mkdir -p "$ca" "$tls"
chmod 755 "$config" "$tls"
chmod 700 "$ca"

if [[ ! -f $ca/shop-ca.crt ]]; then
    cat > "$ca/shop-ca.cnf" <<EOF
[req]
distinguished_name = subject
x509_extensions = ca
prompt = no
[subject]
CN = Open ERP shop CA ($(hostname))
[ca]
basicConstraints = critical, CA:TRUE, pathlen:0
keyUsage = critical, keyCertSign, cRLSign
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
nameConstraints = critical, permitted;IP:10.0.0.0/255.0.0.0, permitted;IP:172.16.0.0/255.240.0.0, permitted;IP:192.168.0.0/255.255.0.0, permitted;IP:100.64.0.0/255.192.0.0, permitted;DNS:invalid
EOF
    run_openssl req -x509 -new -newkey rsa:3072 -noenc -sha256 -days 3650 -config "$ca/shop-ca.cnf" \
        -keyout "$ca/shop-ca-key.new" -out "$ca/shop-ca.new"
    mv -f "$ca/shop-ca-key.new" "$ca/shop-ca-key.pem"
    mv -f "$ca/shop-ca.new" "$ca/shop-ca.crt"
    echo "Created the shop certificate authority in $ca (valid for 10 years)."
fi

cat > "$tls/server.cnf" <<EOF
[req]
distinguished_name = subject
prompt = no
[subject]
CN = Open ERP server
[server]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = IP:$address
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
EOF
run_openssl req -new -newkey rsa:3072 -noenc -config "$tls/server.cnf" \
    -keyout "$tls/server-key.new" -out "$tls/server.csr"
run_openssl x509 -req -sha256 -days 825 -in "$tls/server.csr" -CA "$ca/shop-ca.crt" -CAkey "$ca/shop-ca-key.pem" \
    -CAserial "$ca/shop-ca.srl" -CAcreateserial -extfile "$tls/server.cnf" -extensions server \
    -out "$tls/server.new"
run_openssl verify -x509_strict -CAfile "$ca/shop-ca.crt" -purpose sslserver -verify_ip "$address" "$tls/server.new"

chgrp "$group" "$tls/server-key.new" || fail "Create the $group account first (docs/linux-server-install.md)."
chmod 640 "$tls/server-key.new"
chmod 644 "$tls/server.new"
mv -f "$tls/server-key.new" "$tls/server-key.pem"
mv -f "$tls/server.new" "$tls/server.pem"
cp -f "$ca/shop-ca.crt" "$tls/shop-ca.crt"
chmod 644 "$tls/shop-ca.crt"
rm -f "$tls/server.csr" "$tls/server.cnf"

fingerprint=$(openssl x509 -in "$tls/shop-ca.crt" -noout -fingerprint -sha256 | cut -d= -f2 | tr -d : | tr 'A-F' 'a-f')
expires=$(openssl x509 -in "$tls/server.pem" -noout -enddate | cut -d= -f2)
# The connection code holds the address and port desktops use; 443 is left out, as in an https:// address.
port=8443
if [[ -r $config/api.env ]]; then
    setting=$(grep -E '^OPEN_ERP_PORT=[0-9]{1,5}$' "$config/api.env" | tail -n 1 || true)
    if [[ -n $setting ]]; then
        port=$((10#${setting#OPEN_ERP_PORT=}))
    fi
fi
server=$address
if (( port != 443 )); then
    server="$address:$port"
fi
cat <<EOF
Server certificate for $address, valid until $expires:
    $tls/server.pem and $tls/server-key.pem
Restart the API to use it: sudo systemctl restart open-erp-api

Connection code for new PCs. It is not secret: send it to whoever sets up a PC, who pastes it
into Open ERP (Private Server, Connection Code...):
    open-erp://$server?ca-sha256=$fingerprint
PCs that already trust the shop certificate need nothing new. To trust it by hand instead,
install $tls/shop-ca.crt on the PC; "certutil -dump shop-ca.crt" must show this fingerprint:
    Cert Hash(sha256): $fingerprint
EOF
