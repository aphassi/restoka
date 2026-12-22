#!/usr/bin/env bash
# Provision a dedicated PostgreSQL cluster or reissue its server certificate.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
state="${RESTOKA_CLOUD_PG_STATE:?Set RESTOKA_CLOUD_PG_STATE to a new absolute directory outside the repo}"
port="${RESTOKA_CLOUD_PG_PORT:-55434}"
name="${RESTOKA_CLOUD_PG_NAME:-cloud_01}"
[[ "$name" =~ ^[a-z0-9_]{1,36}$ ]]
container="restoka-beauty-cloud-pg"
volume="restoka-beauty-cloud-data"
if [[ "$name" != cloud_01 ]]; then
    container+="-$name"
    volume+="-$name"
fi
database="restoka_web_clean_$name"
ssl_dir="/var/lib/postgresql/data/restoka-tls"
[[ "$state" = /* && ! -L "$state" ]]
case "$state/" in "$PWD/"*) exit 2 ;; esac

install_server_cert() {
    local host="$1"
    [[ "$host" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]]
    openssl req -new -newkey rsa:3072 -nodes -subj "/CN=$host" \
        -keyout "$state/server.key" -out "$state/server.csr"
    printf 'subjectAltName=DNS:%s,DNS:localhost,IP:127.0.0.1\nextendedKeyUsage=serverAuth\n' "$host" > "$state/server.ext"
    openssl x509 -req -in "$state/server.csr" -CA "$state/ca.crt" -CAkey "$state/ca.key" \
        -CAcreateserial -days 90 -sha256 -extfile "$state/server.ext" -out "$state/server.crt"
    docker exec -u postgres "$container" mkdir -p "$ssl_dir"
    for file in ca.crt server.crt server.key; do
        docker exec -i -u postgres "$container" sh -c 'umask 077; cat > "$1"' sh "$ssl_dir/$file" < "$state/$file"
    done
}

case "${1:-}" in
certificate)
    install_server_cert "${2:?Use the allocated ngrok hostname without its port}"
    docker exec -u postgres "$container" pg_ctl reload
    exit
    ;;
init) ;;
*) echo "Usage: $0 init | certificate <ngrok-hostname>" >&2; exit 2 ;;
esac

.venv/bin/python -c "import openpyxl, psycopg, sqlalchemy"
if docker container inspect "$container" >/dev/null 2>&1 || docker volume inspect "$volume" >/dev/null 2>&1; then
    echo "Dedicated container or volume already exists." >&2
    exit 2
fi
mkdir -m 700 "$state"
openssl req -new -x509 -newkey rsa:3072 -nodes -days 365 -sha256 -subj '/CN=Restoka dedicated PostgreSQL CA' \
    -keyout "$state/ca.key" -out "$state/ca.crt"
printf 'extendedKeyUsage=clientAuth\n' > "$state/client.ext"
for identity in cloud local; do
    openssl req -new -newkey rsa:3072 -nodes -subj "/CN=restoka_$identity" \
        -keyout "$state/$identity.key" -out "$state/$identity.csr"
    openssl x509 -req -in "$state/$identity.csr" -CA "$state/ca.crt" -CAkey "$state/ca.key" \
        -CAcreateserial -days 90 -sha256 -extfile "$state/client.ext" -out "$state/$identity.crt"
done
admin=$(openssl rand -hex 32)
local_password=$(openssl rand -hex 32)
cloud_password=$(openssl rand -hex 32)
printf '%s\n' "$cloud_password" > "$state/cloud-password"
printf 'export RESTOKA_WEB_DATABASE_URL=postgresql+psycopg://restoka_local:%s@127.0.0.1:%s/%s\n' \
    "$local_password" "$port" "$database" > "$state/local.env"
POSTGRES_PASSWORD="$admin" docker run -d --name "$container" -p "127.0.0.1:$port:5432" \
    -e "POSTGRES_DB=$database" -e POSTGRES_PASSWORD \
    -v "$volume:/var/lib/postgresql/data" postgres:17 >/dev/null
for attempt in {1..60}; do
    if docker exec "$container" pg_isready -h 127.0.0.1 -q; then break; fi
    sleep 1
done
install_server_cert localhost
docker exec -i -u postgres "$container" psql -X -v ON_ERROR_STOP=1 -d "$database" <<SQL
ALTER SYSTEM SET ssl = on;
ALTER SYSTEM SET ssl_cert_file = '$ssl_dir/server.crt';
ALTER SYSTEM SET ssl_key_file = '$ssl_dir/server.key';
ALTER SYSTEM SET ssl_ca_file = '$ssl_dir/ca.crt';
ALTER SYSTEM SET ssl_min_protocol_version = 'TLSv1.2';
REVOKE ALL ON DATABASE "$database" FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE ROLE restoka_cloud LOGIN PASSWORD '$cloud_password' CONNECTION LIMIT 6;
CREATE ROLE restoka_local LOGIN PASSWORD '$local_password' CONNECTION LIMIT 6;
GRANT CONNECT ON DATABASE "$database" TO restoka_cloud, restoka_local;
GRANT USAGE ON SCHEMA public TO restoka_cloud, restoka_local;
SQL

RESTOKA_WEB_DATABASE_URL="postgresql+psycopg://postgres:$admin@127.0.0.1:$port/$database" \
    .venv/bin/python -m database.import_salon --init-clean
docker exec -i -u postgres "$container" psql -X -v ON_ERROR_STOP=1 -d "$database" <<'SQL'
GRANT SELECT ON ALL TABLES IN SCHEMA public TO restoka_cloud, restoka_local;
GRANT UPDATE (id) ON organizations TO restoka_cloud, restoka_local;
GRANT UPDATE ON organization_policies, supplier_offers TO restoka_cloud, restoka_local;
GRANT INSERT, UPDATE ON purchase_orders, business_events, approval_requests, conversations
    TO restoka_cloud, restoka_local;
GRANT INSERT ON messages TO restoka_cloud, restoka_local;
GRANT INSERT ON supplier_offers TO restoka_local;
ALTER ROLE postgres PASSWORD NULL;
SQL

docker exec -i -u postgres "$container" sh -c 'cat > "$PGDATA/pg_hba.conf"' <<HBA
local all postgres peer
hostssl $database restoka_cloud 0.0.0.0/0 scram-sha-256 clientcert=verify-full
hostssl $database restoka_cloud ::/0 scram-sha-256 clientcert=verify-full
hostssl $database restoka_local 0.0.0.0/0 scram-sha-256 clientcert=verify-full
hostssl $database restoka_local ::/0 scram-sha-256 clientcert=verify-full
HBA
docker restart "$container" >/dev/null
{
    printf 'export PGSSLMODE=verify-full PGCHANNELBINDING=require PGGSSENCMODE=disable\n'
    printf 'export PGSSLROOTCERT=%q PGSSLCERT=%q PGSSLKEY=%q\n' \
        "$state/ca.crt" "$state/local.crt" "$state/local.key"
} >> "$state/local.env"
echo "Beauty Studio initialized. Local connection configuration: $state/local.env"
