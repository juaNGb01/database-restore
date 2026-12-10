#!/bin/bash
# script_restore_linux.bash - Automação de restauração de banco de teste IBM DB2
# Rodar de /db2/scripts como db2inst1 (modo interativo ou via parâmetros CLI)

BASE="/db2/DATABASES01"
STAGING_DIR="/db2/uploads"
DEFAULT_LOG_DIR="/db2/scripts/logs"
PROTECTED_DBS_FILE="/db2/scripts/protected_dbs.conf"
DEFAULT_PROTECTED_DBS=("SAMPLE" "TOOLSDB" "ADMIN" "SYSIBM" "PROD")

NEW_DB=""
BACKUP_ARG=""
NON_INTERACTIVE=0
GENERATE_ONLY=0

is_protected_db() {
  local candidate="$1"
  local item line

  for item in "${DEFAULT_PROTECTED_DBS[@]}"; do
    if [ "$candidate" = "$item" ]; then
      return 0
    fi
  done

  if [ -r "$PROTECTED_DBS_FILE" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
      line="${line%%#*}"
      line="$(printf '%s' "$line" | tr -d '[:space:]')"
      line="${line^^}"
      if [ -n "$line" ] && [ "$candidate" = "$line" ]; then
        return 0
      fi
    done < "$PROTECTED_DBS_FILE"
  fi

  return 1
}

usage() {
  cat <<EOF
Uso: $0 [opções]

Sem opções, executa em modo interativo (terminal/PuTTY + WinSCP).

Opções:
  -d, --db <NOME>        Nome do banco de teste (até 8 caracteres: A-Z, 0-9, _)
  -b, --backup <CAMINHO> Caminho completo do arquivo de backup (.001) já transferido
  -y, --yes              Modo não-interativo (confirma prompts automaticamente)
      --generate-only    Para após gerar o redirect.clt (útil para ajuste externo)
  -h, --help             Exibe esta ajuda
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -d|--db)
      [[ -n "${2:-}" ]] || { echo "ERRO: --db exige um valor."; exit 1; }
      NEW_DB="$2"
      shift 2
      ;;
    -b|--backup)
      [[ -n "${2:-}" ]] || { echo "ERRO: --backup exige um caminho."; exit 1; }
      BACKUP_ARG="$2"
      shift 2
      ;;
    -y|--yes)
      NON_INTERACTIVE=1
      shift
      ;;
    --generate-only)
      GENERATE_ONLY=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERRO: Opção desconhecida: $1"
      usage
      exit 1
      ;;
  esac
done

if [ -z "$NEW_DB" ]; then
  if [ "$NON_INTERACTIVE" -eq 1 ]; then
    echo "ERRO: Informe --db <NOME> no modo não-interativo."
    exit 1
  fi
  read -rp "Nome da pasta/banco de teste (até 8 caracteres): " NEW_DB
fi

NEW_DB="${NEW_DB^^}"
[[ "$NEW_DB" =~ ^[A-Z0-9_]{1,8}$ ]] || { echo "Nome inválido (use A-Z, 0-9, _)."; exit 1; }

if is_protected_db "$NEW_DB"; then
  echo "ERRO: O banco '$NEW_DB' está na lista de bancos protegidos e não pode ser sobrescrito."
  exit 1
fi

# Valida previamente --backup antes de remover qualquer diretório de destino
RESOLVED_BKP=""
if [ -n "$BACKUP_ARG" ]; then
  RESOLVED_STAGING="$(readlink -f -- "$STAGING_DIR" 2>/dev/null || printf '%s' "$STAGING_DIR")"
  RESOLVED_BKP="$(readlink -f -- "$BACKUP_ARG" 2>/dev/null || true)"

  [ -n "$RESOLVED_BKP" ] && [ -f "$RESOLVED_BKP" ] || {
    echo "ERRO: Backup informado não encontrado: $BACKUP_ARG"
    exit 1
  }
  [[ "$RESOLVED_BKP" == "$RESOLVED_STAGING"/* ]] || {
    echo "ERRO: O arquivo de backup deve estar dentro de $RESOLVED_STAGING (recebido: $RESOLVED_BKP)."
    exit 1
  }
  [[ "$RESOLVED_BKP" == *.001 ]] || {
    echo "ERRO: O arquivo de backup deve ter extensão .001 (recebido: $RESOLVED_BKP)."
    exit 1
  }
  if ls "$(dirname "$RESOLVED_BKP")"/*.filepart >/dev/null 2>&1; then
    echo "ERRO: Existe arquivo .filepart incompleto em $(dirname "$RESOLVED_BKP")."
    exit 1
  fi
fi

# Trava de concorrência para evitar duas restaurações simultâneas no mesmo banco
if command -v flock >/dev/null 2>&1; then
  LOCK_FILE="/tmp/restore_db2_${NEW_DB}.lock"
  exec 200>"$LOCK_FILE"
  flock -n 200 || { echo "ERRO: Já existe uma restauração em andamento para $NEW_DB (lock: $LOCK_FILE)."; exit 1; }
fi

# Log completo por execução
LOG_DIR="$DEFAULT_LOG_DIR"
if ! mkdir -p "$LOG_DIR" 2>/dev/null || [ ! -w "$LOG_DIR" ]; then
  LOG_DIR="/tmp"
fi
LOG_FILE="$LOG_DIR/restore_${NEW_DB}_$(date +%Y%m%d_%H%M%S).log"
exec > >(tee -a "$LOG_FILE") 2>&1
echo "Log da execução: $LOG_FILE"

# Variáveis com diretórios
DB_DIR="$BASE/$NEW_DB"
DB_DIR_LOG_EXTRACT="$DB_DIR/LOGS/LOG_EXTRACT"
DB_DIR_LOG_ROTATE="$DB_DIR/LOGS/LOG_ROTATE"
DB_DIR_LOG_ARCHIVE="$DB_DIR/LOG_ARCHIVE"
DB_DIR_DMS="$DB_DIR/DMS/DEFAULT"

# 1. Remove pasta de teste anterior (se existir) e cria a estrutura
if [ -d "$DB_DIR" ]; then
  if [ "$NON_INTERACTIVE" -eq 1 ]; then
    echo ">> Pasta $DB_DIR já existe. Removendo (modo não-interativo)..."
  else
    read -rp ">> Pasta $DB_DIR ja existe. Apagar e recriar? [s/N] " r
    [[ "$r" =~ ^[sS]$ ]] || { echo "Abortado."; exit 0; }
  fi
  rm -rf "${DB_DIR:?}"
fi

mkdir -p "$DB_DIR" || exit 1
mkdir -p "$DB_DIR_LOG_ROTATE" || exit 1
for i in {01..04}; do
  mkdir -p "$DB_DIR_DMS${i}" || exit 1
done

# 2. Recebe backup (via --backup já validado ou upload WinSCP)
if [ -n "$RESOLVED_BKP" ]; then
  BKP_FILE="$RESOLVED_BKP"
else
  if [ "$NON_INTERACTIVE" -eq 0 ]; then
    # Libera escrita para o WinSCP (usuário ubuntu)
    chgrp ubuntu "$DB_DIR" 2>/dev/null && chmod 775 "$DB_DIR" || chmod 777 "$DB_DIR"

    echo "------------------------------------------------------------------"
    echo "Envie o backup (.001) pelo WinSCP para: $DB_DIR"
    echo "------------------------------------------------------------------"
    read -rp ">> Transferência CONCLUÍDA? [s/N] " r
    [[ "$r" =~ ^[sS]$ ]] || { echo "Abortado."; exit 0; }
  fi

  # 3. Fecha a permissão da pasta e verifica integridade do upload
  chmod 750 "$DB_DIR"

  if ls "$DB_DIR"/*.filepart >/dev/null 2>&1; then
    echo "ERRO: Existe arquivo .filepart incompleto em $DB_DIR."
    exit 1
  fi

  BKP_FILE=$(ls -t "$DB_DIR"/*.0.*.001 2>/dev/null | head -1)
fi

[ -f "$BKP_FILE" ] || { echo "ERRO: Nenhum backup .001 encontrado em $DB_DIR."; exit 1; }
BKP_NAME=$(basename "$BKP_FILE")
OLD_BKP_NAME="${BKP_NAME%%.*}"
BKP_SRC_DIR=$(dirname "$BKP_FILE")

## VALIDAÇÃO backup
# 4. Prova que o db2inst1 consegue ler e validar o arquivo enviado
echo "Backup origem: ${OLD_BKP_NAME} ($BKP_FILE)"

CK="/tmp/ckbkp_${NEW_DB}.out"
db2ckbkp -h "$BKP_FILE" | tee "$CK"

# Valida o modo do backup: offline (0) ou online (1)
BKP_MODE_CODE=$(awk -F'-- *' '/Backup Mode/ {print $2; exit}' "$CK" | awk '{print $1}')

if [ "$BKP_MODE_CODE" = "1" ]; then
  echo "BACKUP MODE: ONLINE"
  mkdir -p "$DB_DIR_LOG_EXTRACT" || exit 1
elif [ "$BKP_MODE_CODE" = "0" ]; then
  echo "BACKUP MODE: OFFLINE"
  mkdir -p "$DB_DIR_LOG_ARCHIVE" || exit 1
else
  echo "ERRO: Não foi possível identificar o modo do backup em $CK"
  exit 1
fi

echo "------------------------------------------------------------------"
echo "Gerando redirect...."
echo "------------------------------------------------------------------"

cd "$DB_DIR" || exit 1

FROM_CLAUSE=()
if [ "$BKP_SRC_DIR" != "$DB_DIR" ]; then
  FROM_CLAUSE=(from "$BKP_SRC_DIR")
fi

if [ "$BKP_MODE_CODE" = "1" ]; then
  db2 restore db "$OLD_BKP_NAME" "${FROM_CLAUSE[@]}" dbpath on "$DB_DIR" into "$NEW_DB" redirect generate script redirect.clt
else
  db2 restore db "$OLD_BKP_NAME" "${FROM_CLAUSE[@]}" dbpath on "$DB_DIR" into "$NEW_DB" newlogpath "$NEW_DB" redirect generate script redirect.clt
fi

[ -f redirect.clt ] || { echo "ERRO: Arquivo redirect.clt não foi gerado."; exit 1; }

echo "------------------------------------------------------------------"
echo "Ajustando redirect.clt automaticamente..."
echo "------------------------------------------------------------------"

awk -v db_dir="$DB_DIR" \
    -v log_extract="$DB_DIR_LOG_EXTRACT/" \
    -v log_rotate="$DB_DIR_LOG_ROTATE/" \
    -v bkp_mode="$BKP_MODE_CODE" '
BEGIN {
  in_restore = 0
  in_stogroup = 0
  dms_idx = 0
}
function map_dms_path(line,    suffix) {
  if (match(line, /DMS\/DEFAULT[0-9]{2}/)) {
    suffix = substr(line, RSTART, RLENGTH)
  } else {
    suffix = sprintf("DMS/DEFAULT%02d", 4 - (dms_idx % 4))
    dms_idx++
  }
  sub(/\x27[^\x27]*\x27/, "\x27" db_dir "/" suffix "\x27", line)
  return line
}
{
  if ($0 ~ /^RESTORE[[:space:]]+DATABASE[[:space:]]+/) {
    in_restore = 1
    dms_idx = 0
  } else if (in_restore && $0 ~ /^[[:space:]]*;[[:space:]]*$/) {
    in_restore = 0
  }

  if ($0 ~ /^--[[:space:]]*SET[[:space:]]+STOGROUP[[:space:]]+PATHS[[:space:]]+FOR[[:space:]]+/) {
    in_stogroup = 1
    dms_idx = 0
    sub(/^--[[:space:]]*/, " ")
    print
    next
  }

  if (in_stogroup) {
    sub(/^--[[:space:]]*/, " ")
    if ($0 ~ /^[[:space:]]*(ON|,)[[:space:]]*\x27/) {
      $0 = map_dms_path($0)
    }
    if ($0 ~ /^[[:space:]]*;[[:space:]]*$/) {
      in_stogroup = 0
    }
    print
    next
  }

  if (in_restore) {
    if ($0 ~ /^--[[:space:]]*(ON|,)[[:space:]]*\x27/) {
      sub(/^--[[:space:]]*/, " ")
      $0 = map_dms_path($0)
    } else if (bkp_mode == "1" && $0 ~ /^(--[[:space:]]*)?LOGTARGET[[:space:]]+\x27/) {
      $0 = " LOGTARGET \x27" log_extract "\x27"
    } else if ($0 ~ /^(--[[:space:]]*)?NEWLOGPATH[[:space:]]+\x27/) {
      $0 = " NEWLOGPATH \x27" log_rotate "\x27"
    }
  }

  print
}' redirect.clt > redirect.clt.tmp && mv redirect.clt.tmp redirect.clt || {
  echo "ERRO: Falha ao ajustar redirect.clt."
  rm -f redirect.clt.tmp
  exit 1
}

chmod 777 redirect.clt

if [ "$GENERATE_ONLY" -eq 1 ]; then
  echo "Redirect gerado em: $DB_DIR/redirect.clt (--generate-only ativo, encerrando)."
  exit 0
fi

if [ "$NON_INTERACTIVE" -eq 0 ]; then
  echo "------------------------------------------------------------------"
  read -rn 1 -p ">> Redirect ajustado automaticamente. Seguir com a restauração? [s/N] " RESP
  echo ""
  echo "------------------------------------------------------------------"

  if [[ ! "$RESP" =~ ^[sS]$ ]]; then
    echo "Operação abortada pelo usuário."
    exit 0
  fi
fi

while true; do
  echo "+ Executando db2 -stvf $DB_DIR/redirect.clt ..."
  db2 -stvf "$DB_DIR/redirect.clt"
  RC=$?

  # No DB2: RC 0 = sucesso total; RC 1 ou 2 = warning (ex: container já existia, mas restaurou)
  if [ $RC -lt 4 ]; then
    echo "=================================================================="
    echo "Restauração via redirect concluída com sucesso (RC=$RC)."
    echo "=================================================================="
    break
  fi

  # Se RC >= 4, ocorreu erro (ex: path inválido, espaço em disco, permissão)
  echo "=================================================================="
  echo "ERRO na execução do redirect (RC=$RC). Verifique a mensagem acima."
  echo "Arquivo para ajuste: $DB_DIR/redirect.clt"
  echo "=================================================================="

  # Limpa o estado "Restore Pending" antes de permitir uma nova tentativa
  echo "+ Limpando estado pendente do banco $NEW_DB antes de tentar novamente..."
  db2 "restore db $OLD_BKP_NAME abort" >/dev/null 2>&1
  db2 "drop db $NEW_DB" >/dev/null 2>&1

  if [ "$NON_INTERACTIVE" -eq 1 ]; then
    echo "ERRO: Falha no redirect em modo não-interativo (RC=$RC)."
    exit $RC
  fi

  read -rn 1 -p ">> Redirect ajustado? [s] Rodar novamente | [N] Abortar: " RETRY
  echo ""

  if [[ ! "$RETRY" =~ ^[sS]$ ]]; then
    echo "Operação abortada pelo usuário."
    exit $RC
  fi
done

if [ "$BKP_MODE_CODE" = "1" ]; then
  echo "------------------------------------------------------------------"
  echo ">> Rollforward do banco de dados $NEW_DB (backup ONLINE)"
  echo "------------------------------------------------------------------"

  db2 "rollforward db $NEW_DB to end of logs and complete overflow log path($DB_DIR_LOG_EXTRACT)"
  db2 "rollforward db $NEW_DB stop"
else
  echo "------------------------------------------------------------------"
  echo ">> Backup OFFLINE: etapa de rollforward ignorada."
  echo "------------------------------------------------------------------"
fi

db2 "update db cfg for $NEW_DB using LOGARCHCOMPR2 OFF"
db2 "update db cfg for $NEW_DB using LOGARCHMETH2 OFF"
db2 "update db cfg for $NEW_DB using LOGARCHCOMPR1 OFF"
db2 "update db cfg for $NEW_DB using LOGARCHMETH1 OFF"

echo "------------------------------------------------------------------"
echo ">> Reduzir todo o banco no minimo"
echo "------------------------------------------------------------------"

db2 "update db cfg for $NEW_DB using DATABASE_MEMORY 100000 automatic PCKCACHESZ 50000 UTIL_HEAP_SZ 5000 LOCKLIST 5000 SHEAPTHRES_SHR 10000 SORTHEAP 5000 CATALOGCACHE_SZ 8000"
