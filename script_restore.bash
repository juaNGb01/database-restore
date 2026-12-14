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
KEEP_BACKUP=0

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
Uso: $0 [opcoes]

Sem opcoes, executa em modo interativo (terminal/PuTTY + WinSCP).

Opcoes:
  -d, --db <NOME>        Nome do banco de teste (ate 8 caracteres: A-Z, 0-9, _)
  -b, --backup <CAMINHO> Caminho completo do arquivo de backup (.001) ja transferido
  -y, --yes              Modo nao-interativo (confirma prompts automaticamente)
      --generate-only    Para apos gerar o redirect.clt (util para ajuste externo)
      --keep-backup      Mantem o arquivo .001 na area de staging apos o restore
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
    --keep-backup)
      KEEP_BACKUP=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERRO: Opcao desconhecida: $1"
      usage
      exit 1
      ;;
  esac
done

if [ -z "$NEW_DB" ]; then
  if [ "$NON_INTERACTIVE" -eq 1 ]; then
    echo "ERRO: Informe --db <NOME> no modo nao-interativo."
    exit 1
  fi
  read -rp "Nome da pasta/banco de teste (ate 8 caracteres): " NEW_DB
fi

NEW_DB="${NEW_DB^^}"
[[ "$NEW_DB" =~ ^[A-Z0-9_]{1,8}$ ]] || { echo "Nome invalido (use A-Z, 0-9, _)."; exit 1; }

if is_protected_db "$NEW_DB"; then
  echo "ERRO: O banco '$NEW_DB' esta na lista de bancos protegidos e nao pode ser sobrescrito."
  exit 1
fi

validate_staging_backup() {
  local candidate="$1"
  local resolved_staging resolved_bkp

  resolved_staging="$(readlink -f -- "$STAGING_DIR" 2>/dev/null || printf '%s' "$STAGING_DIR")"
  resolved_bkp="$(readlink -f -- "$candidate" 2>/dev/null || true)"

  [ -n "$resolved_bkp" ] && [ -f "$resolved_bkp" ] || {
    echo "ERRO: Backup informado nao encontrado: $candidate"
    return 1
  }
  [[ "$resolved_bkp" == "$resolved_staging"/* ]] || {
    echo "ERRO: O arquivo de backup deve estar dentro de $resolved_staging (recebido: $resolved_bkp)."
    return 1
  }
  [[ "$resolved_bkp" == *.001 ]] || {
    echo "ERRO: O arquivo de backup deve ter extensao .001 (recebido: $resolved_bkp)."
    return 1
  }
  if ls "$(dirname "$resolved_bkp")"/*.filepart >/dev/null 2>&1; then
    echo "ERRO: Existe arquivo .filepart incompleto em $(dirname "$resolved_bkp")."
    return 1
  fi

  RESOLVED_BKP="$resolved_bkp"
  return 0
}

# Valida previamente --backup (ou exige no modo não-interativo) antes de tocar no destino
RESOLVED_BKP=""
if [ -n "$BACKUP_ARG" ]; then
  validate_staging_backup "$BACKUP_ARG" || exit 1
elif [ "$NON_INTERACTIVE" -eq 1 ]; then
  echo "ERRO: Informe --backup <CAMINHO> no modo nao-interativo."
  exit 1
fi

# Trava de concorrência para evitar duas restaurações simultâneas no mesmo banco
if command -v flock >/dev/null 2>&1; then
  LOCK_FILE="/tmp/restore_db2_${NEW_DB}.lock"
  exec 200>"$LOCK_FILE"
  flock -n 200 || { echo "ERRO: Ja existe uma restauracao em andamento para $NEW_DB (lock: $LOCK_FILE)."; exit 1; }
fi

# Log completo por execução
LOG_DIR="$DEFAULT_LOG_DIR"
if ! mkdir -p "$LOG_DIR" 2>/dev/null || [ ! -w "$LOG_DIR" ]; then
  LOG_DIR="/tmp"
fi
LOG_FILE="$LOG_DIR/restore_${NEW_DB}_$(date +%Y%m%d_%H%M%S).log"
exec > >(tee -a "$LOG_FILE") 2>&1
echo "Log da execucao: $LOG_FILE"

# Variáveis com diretórios
DB_DIR="$BASE/$NEW_DB"
DB_DIR_LOG_EXTRACT="$DB_DIR/LOGS/LOG_EXTRACT"
DB_DIR_LOG_ROTATE="$DB_DIR/LOGS/LOG_ROTATE"
DB_DIR_LOG_ARCHIVE="$DB_DIR/LOG_ARCHIVE"
DB_DIR_DMS="$DB_DIR/DMS/DEFAULT"

# 1. Seleciona e valida o backup na área de staging (/db2/uploads) antes de mexer no destino
if [ -n "$RESOLVED_BKP" ]; then
  BKP_FILE="$RESOLVED_BKP"
else
  echo "------------------------------------------------------------------"
  echo "Envie o backup (.001) pelo WinSCP para a area de staging: $STAGING_DIR"
  echo "------------------------------------------------------------------"
  read -rp ">> Transferencia CONCLUIDA (ou arquivo ja disponivel em $STAGING_DIR)? [s/N] " r
  [[ "$r" =~ ^[sS]$ ]] || { echo "Abortado."; exit 0; }

  if ls "$STAGING_DIR"/*.filepart >/dev/null 2>&1; then
    echo "ERRO: Existe arquivo .filepart incompleto em $STAGING_DIR."
    exit 1
  fi

  mapfile -t STAGING_FILES < <(ls -t "$STAGING_DIR"/*.0.*.001 2>/dev/null)
  if [ "${#STAGING_FILES[@]}" -eq 0 ]; then
    echo "ERRO: Nenhum backup (.001) encontrado em $STAGING_DIR."
    exit 1
  elif [ "${#STAGING_FILES[@]}" -eq 1 ]; then
    SELECTED_BKP="${STAGING_FILES[0]}"
    echo "Backup selecionado automaticamente: $(basename "$SELECTED_BKP")"
  else
    echo "Backups encontrados em $STAGING_DIR (mais recente primeiro):"
    for idx in "${!STAGING_FILES[@]}"; do
      printf "  [%d] %s\n" "$((idx + 1))" "$(basename "${STAGING_FILES[$idx]}")"
    done
    read -rp ">> Selecione o numero do backup [1]: " BKP_CHOICE
    BKP_CHOICE="${BKP_CHOICE:-1}"
    if ! [[ "$BKP_CHOICE" =~ ^[0-9]+$ ]] || [ "$BKP_CHOICE" -lt 1 ] || [ "$BKP_CHOICE" -gt "${#STAGING_FILES[@]}" ]; then
      echo "ERRO: Selecao invalida."
      exit 1
    fi
    SELECTED_BKP="${STAGING_FILES[$((BKP_CHOICE - 1))]}"
  fi

  validate_staging_backup "$SELECTED_BKP" || exit 1
  BKP_FILE="$RESOLVED_BKP"
fi

[ -f "$BKP_FILE" ] || { echo "ERRO: Nenhum backup .001 encontrado em $STAGING_DIR."; exit 1; }
BKP_NAME=$(basename "$BKP_FILE")
OLD_BKP_NAME="${BKP_NAME%%.*}"
BKP_SRC_DIR=$(dirname "$BKP_FILE")

# 2. Remove pasta de teste anterior (se existir) e cria a estrutura
if [ -d "$DB_DIR" ]; then
  if [ "$NON_INTERACTIVE" -eq 1 ]; then
    echo ">> Pasta $DB_DIR ja existe. Removendo (modo nao-interativo)..."
  else
    read -rp ">> Pasta $DB_DIR ja existe. Apagar e recriar? [s/N] " r
    [[ "$r" =~ ^[sS]$ ]] || { echo "Abortado."; exit 0; }
  fi
  rm -rf "${DB_DIR:?}"
fi

mkdir -p "$DB_DIR" || exit 1
chmod 750 "$DB_DIR"
mkdir -p "$DB_DIR_LOG_ROTATE" || exit 1
for i in {01..04}; do
  mkdir -p "$DB_DIR_DMS${i}" || exit 1
done

## VALIDAÇÃO backup
# 4. Prova que o db2inst1 consegue ler e validar o arquivo enviado
echo "Backup origem: ${OLD_BKP_NAME} ($BKP_FILE)"

CK="/tmp/ckbkp_${NEW_DB}.out"
db2ckbkp -h "$BKP_FILE" | tee "$CK"

# Valida o modo do backup: offline (0) ou online (1) e extrai o timestamp
BKP_MODE_CODE=$(awk -F'-- *' '/Backup Mode/ {print $2; exit}' "$CK" | awk '{print $1}')
BKP_TIMESTAMP=$(awk -F'-- *' '/Timestamp/ {print $2; exit}' "$CK" | awk '{print $1}')

if [ "$BKP_MODE_CODE" = "1" ]; then
  echo "BACKUP MODE: ONLINE"
  mkdir -p "$DB_DIR_LOG_EXTRACT" || exit 1
elif [ "$BKP_MODE_CODE" = "0" ]; then
  echo "BACKUP MODE: OFFLINE"
  mkdir -p "$DB_DIR_LOG_ARCHIVE" || exit 1
else
  echo "ERRO: Nao foi possivel identificar o modo do backup em $CK"
  exit 1
fi

db2 uncatalog db "$NEW_DB"
db2 terminate


echo "------------------------------------------------------------------"
echo "Gerando redirect...."
echo "------------------------------------------------------------------"

cd "$DB_DIR" || exit 1

FROM_CLAUSE=()
if [ "$BKP_SRC_DIR" != "$DB_DIR" ]; then
  FROM_CLAUSE=(from "$BKP_SRC_DIR")
fi

TAKEN_AT_CLAUSE=()
if [ -n "$BKP_TIMESTAMP" ]; then
  TAKEN_AT_CLAUSE=(taken at "$BKP_TIMESTAMP")
fi

if [ "$BKP_MODE_CODE" = "1" ]; then
  db2 restore db "$OLD_BKP_NAME" "${FROM_CLAUSE[@]}" "${TAKEN_AT_CLAUSE[@]}" dbpath on "$DB_DIR" into "$NEW_DB" redirect generate script redirect.clt
else
  db2 restore db "$OLD_BKP_NAME" "${FROM_CLAUSE[@]}" "${TAKEN_AT_CLAUSE[@]}" dbpath on "$DB_DIR" into "$NEW_DB" newlogpath "$NEW_DB" redirect generate script redirect.clt
fi

[ -f redirect.clt ] || { echo "ERRO: Arquivo redirect.clt nao foi gerado."; exit 1; }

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
  read -rn 1 -p ">> Redirect ajustado automaticamente. Seguir com a restauracao? [s/N] " RESP
  echo ""
  echo "------------------------------------------------------------------"

  if [[ ! "$RESP" =~ ^[sS]$ ]]; then
    echo "Operacao abortada pelo usuario."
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
    echo "Restauracao via redirect concluida com sucesso (RC=$RC)."
    echo "=================================================================="
    break
  fi

  # Se RC >= 4, ocorreu erro (ex: path inválido, espaço em disco, permissão)
  echo "=================================================================="
  echo "ERRO na execucao do redirect (RC=$RC). Verifique a mensagem acima."
  echo "Arquivo para ajuste: $DB_DIR/redirect.clt"
  echo "=================================================================="

  # Limpa o estado "Restore Pending" antes de permitir uma nova tentativa
  echo "+ Limpando estado pendente do banco $NEW_DB antes de tentar novamente..."
  db2 "restore db $OLD_BKP_NAME abort" >/dev/null 2>&1
  db2 "drop db $NEW_DB" >/dev/null 2>&1

  if [ "$NON_INTERACTIVE" -eq 1 ]; then
    echo "ERRO: Falha no redirect em modo nao-interativo (RC=$RC)."
    exit $RC
  fi

  read -rn 1 -p ">> Redirect ajustado? [s] Rodar novamente | [N] Abortar: " RETRY
  echo ""

  if [[ ! "$RETRY" =~ ^[sS]$ ]]; then
    echo "Operacao abortada pelo usuario."
    exit $RC
  fi
done

if [ "$BKP_MODE_CODE" = "1" ]; then
  echo "------------------------------------------------------------------"
  echo ">> Rollforward do banco de dados $NEW_DB (backup ONLINE)"
  echo "------------------------------------------------------------------"

  db2 "rollforward db $NEW_DB to end of logs and complete overflow log path($DB_DIR_LOG_EXTRACT)"
  RF_RC=$?
  if [ $RF_RC -ge 4 ]; then
    echo "ERRO: Falha no rollforward de $NEW_DB (RC=$RF_RC). Backup mantido em $BKP_FILE."
    exit $RF_RC
  fi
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

if [ "$KEEP_BACKUP" -eq 1 ]; then
  echo "Backup mantido na area de staging (--keep-backup ativo): $BKP_FILE"
elif [ -f "$BKP_FILE" ]; then
  REMOVE_BKP=0
  if [ "$NON_INTERACTIVE" -eq 1 ]; then
    REMOVE_BKP=1
  else
    echo "------------------------------------------------------------------"
    read -rp ">> Remover backup do staging ($BKP_NAME)? [S/n] " CLEAN_RESP
    if [[ -z "$CLEAN_RESP" || "$CLEAN_RESP" =~ ^[sS]$ ]]; then
      REMOVE_BKP=1
    fi
  fi

  if [ "$REMOVE_BKP" -eq 1 ]; then
    if rm -f -- "$BKP_FILE"; then
      echo "Backup removido do staging: $BKP_FILE"
    else
      echo "AVISO: Nao foi possivel remover o backup do staging: $BKP_FILE"
    fi
  else
    echo "Backup mantido na area de staging: $BKP_FILE"
  fi
fi
