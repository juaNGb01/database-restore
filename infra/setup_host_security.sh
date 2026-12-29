#!/bin/bash
# infra/setup_host_security.sh
# Provisiona usuários, grupos, permissões de diretórios e regra sudoers no servidor Linux (Fase 1).
# Deve ser executado como root (ex.: sudo bash infra/setup_host_security.sh).

# -e: interrompe em caso de erro | -u: erro em variável não definida | -o pipefail: falha se qualquer comando de pipe falhar
set -euo pipefail

# Definição dos usuários, grupos e caminhos usados na operação de restore
API_USER="restoreapi"               # Usuário dedicado do backend FastAPI (sem shell interativo)
DB2_USER="db2inst1"                 # Usuário dono da instância IBM DB2
DB2_GROUP="$(id -gn "$DB2_USER" 2>/dev/null || echo "db2iadm1")" # Grupo primário do DB2 (ex.: db2iadm1)
UPLOAD_USER="ubuntu"                # Usuário usado em uploads manuais via WinSCP
SHARED_GROUP="db2restore"           # Grupo compartilhado para troca de arquivos entre API, ubuntu e DB2
SCRIPTS_DIR="/db2/scripts"          # Diretório dos scripts de automação
LOGS_DIR="/db2/scripts/logs"        # Diretório de logs das execuções de restore
UPLOADS_DIR="/db2/uploads"          # Diretório de staging dos arquivos de backup (.001)
SUDOERS_DST="/etc/sudoers.d/restore_db2" # Arquivo final de regra sudoers
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)" # Diretório absoluto onde este script está localizado

# Garante que o script seja executado com privilégios de administrador (UID 0)
if [ "$(id -u)" -ne 0 ]; then
  echo "ERRO: Execute este script como root (sudo bash $0)."
  exit 1
fi

echo "[1/5] Criando grupo compartilhado '$SHARED_GROUP' e usuário de serviço '$API_USER'..."
# Cria o grupo de sistema compartilhado caso ainda não exista
if ! getent group "$SHARED_GROUP" >/dev/null; then
  groupadd --system "$SHARED_GROUP"
fi

# Cria o usuário de serviço sem diretório home e sem shell de login (/usr/sbin/nologin)
if ! id -u "$API_USER" >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin --gid "$SHARED_GROUP" "$API_USER"
fi

# Adiciona o usuário da instância DB2 ao grupo compartilhado para ler uploads e gravar logs acessíveis à API
if id -u "$DB2_USER" >/dev/null 2>&1; then
  usermod -aG "$SHARED_GROUP" "$DB2_USER"
else
  echo "AVISO: Usuário '$DB2_USER' não encontrado neste host."
fi

# Adiciona o usuário ubuntu ao grupo compartilhado para permitir envio de backups via WinSCP em /db2/uploads
if id -u "$UPLOAD_USER" >/dev/null 2>&1; then
  usermod -aG "$SHARED_GROUP" "$UPLOAD_USER"
else
  echo "AVISO: Usuário '$UPLOAD_USER' não encontrado neste host."
fi

echo "[2/5] Ajustando permissões de $SCRIPTS_DIR e $LOGS_DIR..."
# Garante a existência dos diretórios de scripts e logs
mkdir -p "$SCRIPTS_DIR" "$LOGS_DIR"

# Restringe /db2/scripts: somente root altera, grupo DB2 lê/executa, demais sem acesso (750)
chown root:"$DB2_GROUP" "$SCRIPTS_DIR"
chmod 750 "$SCRIPTS_DIR"

# Aplica a mesma proteção (750 root:db2iadm1) nos scripts de restore presentes no servidor
for f in "$SCRIPTS_DIR/script_restore.sh" "$SCRIPTS_DIR/script_restore_linux.bash"; do
  if [ -f "$f" ]; then
    chown root:"$DB2_GROUP" "$f"
    chmod 750 "$f"
  fi
done

# Permite que db2inst1 grave logs e o grupo db2restore (incluindo restoreapi) leia os logs (750)
chown "$DB2_USER":"$SHARED_GROUP" "$LOGS_DIR"
chmod 750 "$LOGS_DIR"

echo "[3/5] Configurando lista de bancos protegidos ($SCRIPTS_DIR/protected_dbs.conf)..."
# Copia o arquivo modelo apenas se ainda não houver um protected_dbs.conf configurado no servidor
if [ ! -f "$SCRIPTS_DIR/protected_dbs.conf" ] && [ -f "$SCRIPT_DIR/protected_dbs.conf.example" ]; then
  cp "$SCRIPT_DIR/protected_dbs.conf.example" "$SCRIPTS_DIR/protected_dbs.conf"
fi

# Protege a lista de bancos críticos: somente root edita, grupo DB2 lê (640)
if [ -f "$SCRIPTS_DIR/protected_dbs.conf" ]; then
  chown root:"$DB2_GROUP" "$SCRIPTS_DIR/protected_dbs.conf"
  chmod 640 "$SCRIPTS_DIR/protected_dbs.conf"
  # Permite que o grupo compartilhado db2restore (ubuntu / restoreapi) leia a lista de bancos protegidos
  if command -v setfacl >/dev/null 2>&1; then
    setfacl -m "g:${SHARED_GROUP}:rx" "$SCRIPTS_DIR"
    setfacl -m "g:${SHARED_GROUP}:r" "$SCRIPTS_DIR/protected_dbs.conf"
  fi
fi

echo "[4/5] Ajustando permissões de staging em $UPLOADS_DIR..."
# Garante o diretório de staging e aplica SGID (2770): novos arquivos herdam o grupo db2restore
mkdir -p "$UPLOADS_DIR"
chown "$API_USER":"$SHARED_GROUP" "$UPLOADS_DIR"
chmod 2770 "$UPLOADS_DIR"

# Aplica Default ACL (se setfacl estiver disponível) para garantir rw ao grupo db2restore
# mesmo quando WinSCP ou FastAPI criarem arquivos com permissão 600
if command -v setfacl >/dev/null 2>&1; then
  setfacl -m "g:${SHARED_GROUP}:rwX" "$UPLOADS_DIR"
  setfacl -d -m "g:${SHARED_GROUP}:rwX" "$UPLOADS_DIR"
fi

echo "[5/5] Instalando e validando regra sudoers em $SUDOERS_DST..."
# Copia a regra para um temporário e valida a sintaxe com visudo antes de instalar em /etc/sudoers.d
TMP_SUDOERS="$(mktemp)"
cp "$SCRIPT_DIR/sudoers_restore_db2" "$TMP_SUDOERS"
chmod 0440 "$TMP_SUDOERS"
visudo -cf "$TMP_SUDOERS"

# Move o arquivo validado para /etc/sudoers.d com dono root:root e permissão obrigatória 0440
mv "$TMP_SUDOERS" "$SUDOERS_DST"
chown root:root "$SUDOERS_DST"
chmod 0440 "$SUDOERS_DST"

echo "Concluído. Teste as permissões com:"
echo "  sudo -u $UPLOAD_USER sudo -n -u $DB2_USER $SCRIPTS_DIR/script_restore.sh --help"
echo "  sudo -u $API_USER sudo -n -u $DB2_USER $SCRIPTS_DIR/script_restore.sh --help"
