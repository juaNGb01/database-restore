#!/bin/bash
# infra/setup_host_security.sh
# Executar como root no servidor Linux para preparar permissões da Fase 1.
set -euo pipefail

API_USER="restoreapi"
DB2_USER="db2inst1"
UPLOAD_USER="ubuntu"
SHARED_GROUP="db2restore"
SCRIPTS_DIR="/db2/scripts"
LOGS_DIR="/db2/scripts/logs"
UPLOADS_DIR="/db2/uploads"
SUDOERS_DST="/etc/sudoers.d/restore_db2"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

if [ "$(id -u)" -ne 0 ]; then
  echo "ERRO: Execute este script como root (sudo bash $0)."
  exit 1
fi

echo "[1/5] Criando grupo compartilhado '$SHARED_GROUP' e usuário de serviço '$API_USER'..."
if ! getent group "$SHARED_GROUP" >/dev/null; then
  groupadd --system "$SHARED_GROUP"
fi

if ! id -u "$API_USER" >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin --gid "$SHARED_GROUP" "$API_USER"
fi

if id -u "$DB2_USER" >/dev/null 2>&1; then
  usermod -aG "$SHARED_GROUP" "$DB2_USER"
else
  echo "AVISO: Usuário '$DB2_USER' não encontrado neste host."
fi

if id -u "$UPLOAD_USER" >/dev/null 2>&1; then
  usermod -aG "$SHARED_GROUP" "$UPLOAD_USER"
else
  echo "AVISO: Usuário '$UPLOAD_USER' não encontrado neste host."
fi

echo "[2/5] Ajustando permissões de $SCRIPTS_DIR e $LOGS_DIR..."
mkdir -p "$SCRIPTS_DIR" "$LOGS_DIR"
chown root:"$DB2_USER" "$SCRIPTS_DIR"
chmod 750 "$SCRIPTS_DIR"

for f in "$SCRIPTS_DIR/script_restore.sh" "$SCRIPTS_DIR/script_restore_linux.bash"; do
  if [ -f "$f" ]; then
    chown root:"$DB2_USER" "$f"
    chmod 750 "$f"
  fi
done

chown "$DB2_USER":"$SHARED_GROUP" "$LOGS_DIR"
chmod 750 "$LOGS_DIR"

echo "[3/5] Configurando lista de bancos protegidos ($SCRIPTS_DIR/protected_dbs.conf)..."
if [ ! -f "$SCRIPTS_DIR/protected_dbs.conf" ] && [ -f "$SCRIPT_DIR/protected_dbs.conf.example" ]; then
  cp "$SCRIPT_DIR/protected_dbs.conf.example" "$SCRIPTS_DIR/protected_dbs.conf"
fi
if [ -f "$SCRIPTS_DIR/protected_dbs.conf" ]; then
  chown root:"$DB2_USER" "$SCRIPTS_DIR/protected_dbs.conf"
  chmod 640 "$SCRIPTS_DIR/protected_dbs.conf"
fi

echo "[4/5] Ajustando permissões de staging em $UPLOADS_DIR..."
mkdir -p "$UPLOADS_DIR"
chown "$API_USER":"$SHARED_GROUP" "$UPLOADS_DIR"
chmod 2770 "$UPLOADS_DIR"

echo "[5/5] Instalando e validando regra sudoers em $SUDOERS_DST..."
TMP_SUDOERS="$(mktemp)"
cp "$SCRIPT_DIR/sudoers_restore_db2" "$TMP_SUDOERS"
chmod 0440 "$TMP_SUDOERS"
visudo -cf "$TMP_SUDOERS"
mv "$TMP_SUDOERS" "$SUDOERS_DST"
chown root:root "$SUDOERS_DST"
chmod 0440 "$SUDOERS_DST"

echo "Concluído. Teste a permissão com:"
echo "  sudo -u $API_USER sudo -n -u $DB2_USER $SCRIPTS_DIR/script_restore.sh --help"
