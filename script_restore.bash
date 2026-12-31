#!/bin/bash
# ==============================================================================
# script_restore.bash - Automacao de restauracao de banco de teste IBM DB2
# ==============================================================================
# Execucao: rodar a partir de /db2/scripts como usuario db2inst1.
# Modos suportados:
#   - Interativo (terminal/PuTTY + WinSCP usando /db2/uploads como staging)
#   - Nao-interativo / CLI (via parametros --db, --backup, --yes)
# ==============================================================================

# ------------------------------------------------------------------------------
# AMBIENTE DB2 (suporte a execucao via sudo sem login shell)
# ------------------------------------------------------------------------------
if ! command -v db2 >/dev/null 2>&1; then
  if [ -f "/home/db2inst1/sqllib/db2profile" ]; then
    # shellcheck disable=SC1091
    . "/home/db2inst1/sqllib/db2profile"
  elif [ -f "${HOME:-}/sqllib/db2profile" ]; then
    # shellcheck disable=SC1091
    . "${HOME}/sqllib/db2profile"
  fi
fi

# ------------------------------------------------------------------------------
# CONFIGURACOES E CONSTANTES GLOBAIS
# ------------------------------------------------------------------------------
BASE="/db2/DATABASES01"                           # Diretorio raiz onde os bancos sao restaurados
STAGING_DIR="/db2/uploads"                        # Area de staging obrigatoria para arquivos .001
DEFAULT_LOG_DIR="/db2/scripts/logs"               # Diretorio padrao de logs (fallback: /tmp)
PROTECTED_DBS_FILE="/db2/scripts/protected_dbs.conf"
DEFAULT_PROTECTED_DBS=("SAMPLE" "TOOLSDB" "ADMIN" "SYSIBM" "PROD")

# Variaveis preenchidas via argumentos CLI ou prompts interativos
NEW_DB=""
BACKUP_ARG=""
CHECK_DB=""
NON_INTERACTIVE=0
GENERATE_ONLY=0
KEEP_BACKUP=0
RECREATE_EXISTING=0

# ------------------------------------------------------------------------------
# FUNCOES AUXILIARES
# ------------------------------------------------------------------------------

# Verifica se o nome de banco informado consta na lista de bancos protegidos
# (lista fixa em DEFAULT_PROTECTED_DBS ou arquivo externo PROTECTED_DBS_FILE).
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

# Verifica se ja existe um alias de banco catalogado na instancia DB2 atual.
db_exists_in_catalog() {
  local db_name="$1"
  command -v db2 >/dev/null 2>&1 || return 1
  db2 list db directory 2>/dev/null | awk -F'=' -v target="$db_name" '
    /Database alias/ {
      gsub(/[[:space:]]/, "", $2)
      if (toupper($2) == toupper(target)) found = 1
    }
    END { exit !found }
  '
}

# Valida que o arquivo de backup existe, esta estritamente dentro de STAGING_DIR
# (protecao contra path traversal), possui extensao .001 e nao ha upload
# incompleto (.filepart) no diretorio.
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

# Exibe a ajuda de uso do script.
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
      --check-db <NOME>  Verifica apenas se o banco e protegido ou ja existe (pasta/catalogo)
  -h, --help             Exibe esta ajuda
EOF
}

# ------------------------------------------------------------------------------
# ETAPA 1: LEITURA DOS PARAMETROS CLI
# ------------------------------------------------------------------------------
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
    --check-db)
      [[ -n "${2:-}" ]] || { echo "ERRO: --check-db exige um nome de banco."; exit 1; }
      CHECK_DB="$2"
      shift 2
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

# Modo somente-leitura para pre-validacao pela aplicacao (pasta + catalogo DB2 + protegidos)
if [ -n "$CHECK_DB" ]; then
  CHECK_DB="${CHECK_DB^^}"
  if ! [[ "$CHECK_DB" =~ ^[A-Z0-9_]{1,8}$ ]]; then
    echo "ERRO: Nome invalido (use A-Z, 0-9, _ com ate 8 caracteres)."
    exit 1
  fi
  PROT=0
  DIR_EX=0
  CAT_EX=0
  is_protected_db "$CHECK_DB" && PROT=1
  [ -d "$BASE/$CHECK_DB" ] && DIR_EX=1
  db_exists_in_catalog "$CHECK_DB" && CAT_EX=1
  printf 'DB_CHECK db=%s protected=%d dir_exists=%d catalog_exists=%d\n' "$CHECK_DB" "$PROT" "$DIR_EX" "$CAT_EX"
  exit 0
fi

# ------------------------------------------------------------------------------
# ETAPA 2: DEFINICAO E VALIDACAO DO NOME DO BANCO DE DESTINO
# Valida formato (ate 8 chars), lista de bancos protegidos e conflito de
# pasta ou catalogo DB2 existente (permitindo recriar ou trocar o nome).
# ------------------------------------------------------------------------------
while true; do
  if [ -z "$NEW_DB" ]; then
    if [ "$NON_INTERACTIVE" -eq 1 ]; then
      echo "ERRO: Informe --db <NOME> no modo nao-interativo."
      exit 1
    fi
    read -rp "Nome da pasta/banco de teste (ate 8 caracteres): " NEW_DB
  fi

  NEW_DB="${NEW_DB^^}"
  if ! [[ "$NEW_DB" =~ ^[A-Z0-9_]{1,8}$ ]]; then
    echo "ERRO: Nome invalido (use A-Z, 0-9, _ com ate 8 caracteres)."
    [ "$NON_INTERACTIVE" -eq 1 ] && exit 1
    NEW_DB=""
    continue
  fi

  if is_protected_db "$NEW_DB"; then
    echo "ERRO: O banco '$NEW_DB' esta na lista de bancos protegidos e nao pode ser sobrescrito."
    [ "$NON_INTERACTIVE" -eq 1 ] && exit 1
    NEW_DB=""
    continue
  fi

  TARGET_DIR="$BASE/$NEW_DB"
  DIR_EXISTS=0
  CATALOG_EXISTS=0
  [ -d "$TARGET_DIR" ] && DIR_EXISTS=1
  db_exists_in_catalog "$NEW_DB" && CATALOG_EXISTS=1

  if [ "$DIR_EXISTS" -eq 1 ] || [ "$CATALOG_EXISTS" -eq 1 ]; then
    if [ "$DIR_EXISTS" -eq 1 ] && [ "$CATALOG_EXISTS" -eq 1 ]; then
      EXIST_MSG="Pasta $TARGET_DIR e banco '$NEW_DB' no catalogo DB2 ja existem."
    elif [ "$DIR_EXISTS" -eq 1 ]; then
      EXIST_MSG="Pasta $TARGET_DIR ja existe."
    else
      EXIST_MSG="Banco '$NEW_DB' ja existe no catalogo DB2."
    fi

    if [ "$NON_INTERACTIVE" -eq 1 ]; then
      echo ">> $EXIST_MSG Recriando (modo nao-interativo)..."
      RECREATE_EXISTING=1
      break
    fi

    echo "------------------------------------------------------------------"
    echo ">> ATENCAO: $EXIST_MSG"
    echo "   [1] Apagar e recriar com o mesmo nome ($NEW_DB)"
    echo "   [2] Alterar o nome do banco de destino"
    echo "   [3] Abortar"
    echo "------------------------------------------------------------------"
    read -rp ">> Escolha uma opcao [1/2/3] (padrao: 3): " EXIST_OPT
    case "$EXIST_OPT" in
      1)
        RECREATE_EXISTING=1
        break
        ;;
      2)
        NEW_DB=""
        RECREATE_EXISTING=0
        continue
        ;;
      *)
        echo "Abortado."
        exit 0
        ;;
    esac
  else
    RECREATE_EXISTING=0
    break
  fi
done

# ------------------------------------------------------------------------------
# ETAPA 3: PRE-VALIDACAO DO BACKUP (MODO CLI / NAO-INTERATIVO)
# Valida --backup antes de adquirir lock, abrir log ou alterar o destino.
# ------------------------------------------------------------------------------
RESOLVED_BKP=""
if [ -n "$BACKUP_ARG" ]; then
  validate_staging_backup "$BACKUP_ARG" || exit 1
elif [ "$NON_INTERACTIVE" -eq 1 ]; then
  echo "ERRO: Informe --backup <CAMINHO> no modo nao-interativo."
  exit 1
fi

# ------------------------------------------------------------------------------
# ETAPA 4: TRAVA DE CONCORRENCIA (FLOCK) E INICIALIZACAO DO LOG
# Impede duas restauracoes simultaneas para o mesmo banco de destino e grava
# toda a saida da execucao em arquivo de log com timestamp.
# ------------------------------------------------------------------------------
if command -v flock >/dev/null 2>&1; then
  LOCK_FILE="/tmp/restore_db2_${NEW_DB}.lock"
  exec 200>"$LOCK_FILE"
  flock -n 200 || { echo "ERRO: Ja existe uma restauracao em andamento para $NEW_DB (lock: $LOCK_FILE)."; exit 1; }
fi

LOG_DIR="$DEFAULT_LOG_DIR"
if ! mkdir -p "$LOG_DIR" 2>/dev/null || [ ! -w "$LOG_DIR" ]; then
  LOG_DIR="/tmp"
fi
LOG_FILE="$LOG_DIR/restore_${NEW_DB}_$(date +%Y%m%d_%H%M%S).log"
exec > >(tee -a "$LOG_FILE") 2>&1
echo "Log da execucao: $LOG_FILE"

# Encerra processos filhos e limpa estado pendente caso o restore seja cancelado (SIGINT/SIGTERM/SIGHUP)
cleanup_on_cancel() {
  trap - INT TERM HUP
  echo ""
  echo "=================================================================="
  echo "OPERACAO CANCELADA (sinal recebido). Encerrando processos filhos..."
  echo "=================================================================="
  pkill -TERM -P $$ 2>/dev/null || true
  if [ -n "${OLD_BKP_NAME:-}" ] && [ -n "${NEW_DB:-}" ]; then
    db2 "restore db $OLD_BKP_NAME abort" >/dev/null 2>&1 || true
  fi
  exit 130
}
trap cleanup_on_cancel INT TERM HUP

# Diretorios de destino derivados do nome final do banco
DB_DIR="$BASE/$NEW_DB"
DB_DIR_LOG_EXTRACT="$DB_DIR/LOGS/LOG_EXTRACT"
DB_DIR_LOG_ROTATE="$DB_DIR/LOGS/LOG_ROTATE"
DB_DIR_LOG_ARCHIVE="$DB_DIR/LOG_ARCHIVE"
DB_DIR_DMS="$DB_DIR/DMS/DEFAULT"

# ------------------------------------------------------------------------------
# ETAPA 5: SELECAO E VALIDACAO DO BACKUP NA AREA DE STAGING (/db2/uploads)
# Executa antes de remover qualquer pasta/banco anterior para evitar perda de
# ambiente caso o usuario aborte ou o backup esteja invalido/incompleto.
# ------------------------------------------------------------------------------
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

# ------------------------------------------------------------------------------
# ETAPA 6: LIMPEZA DE AMBIENTE ANTERIOR E CRIACAO DA ESTRUTURA DE PASTAS
# Remove o banco do catalogo DB2 (drop/uncatalog + terminate) e apaga o
# diretorio anterior caso o usuario tenha optado por recriar, criando em
# seguida os diretorios de logs e DMS/DEFAULT01..04 com permissao 750.
# ------------------------------------------------------------------------------
if [ "$RECREATE_EXISTING" -eq 1 ]; then
  if db_exists_in_catalog "$NEW_DB"; then
    echo ">> Removendo banco '$NEW_DB' existente do catalogo DB2..."
    db2 "deactivate db $NEW_DB" >/dev/null 2>&1 || true
    db2 "drop db $NEW_DB" >/dev/null 2>&1 || true
    db2 "uncatalog db $NEW_DB" >/dev/null 2>&1 || true
    db2 terminate >/dev/null 2>&1 || true
  fi
  if [ -d "$DB_DIR" ]; then
    echo ">> Removendo pasta anterior: $DB_DIR"
    rm -rf "${DB_DIR:?}"
  fi
fi

mkdir -p "$DB_DIR" || exit 1
chmod 750 "$DB_DIR"
mkdir -p "$DB_DIR_LOG_ROTATE" || exit 1
for i in {01..04}; do
  mkdir -p "$DB_DIR_DMS${i}" || exit 1
done

# ------------------------------------------------------------------------------
# ETAPA 7: VALIDACAO DA IMAGEM DE BACKUP (db2ckbkp)
# Confirma leitura/integridade do .001, identifica se o backup e ONLINE (1)
# ou OFFLINE (0) e extrai o Timestamp para evitar ambiguidade no staging.
# ------------------------------------------------------------------------------
echo "Backup origem: ${OLD_BKP_NAME} ($BKP_FILE)"

CK="/tmp/ckbkp_${NEW_DB}.out"
db2ckbkp -h "$BKP_FILE" | tee "$CK"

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

# ------------------------------------------------------------------------------
# ETAPA 8: GERACAO DO SCRIPT DE RESTORE REDIRECIONADO (redirect.clt)
# Usa FROM <staging> e TAKEN AT <timestamp> para gerar o redirect.clt exato
# dentro do diretorio do banco de destino.
# ------------------------------------------------------------------------------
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

# ------------------------------------------------------------------------------
# ETAPA 9: AJUSTE AUTOMATICO DO redirect.clt VIA AWK
# Descomenta e redireciona os caminhos ON/STOGROUP para DMS/DEFAULT04..01,
# LOGTARGET para LOGS/LOG_EXTRACT (ONLINE) e NEWLOGPATH para LOGS/LOG_ROTATE.
# ------------------------------------------------------------------------------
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

# Permite encerrar aqui quando --generate-only for informado (revisao externa)
if [ "$GENERATE_ONLY" -eq 1 ]; then
  echo "Redirect gerado em: $DB_DIR/redirect.clt (--generate-only ativo, encerrando)."
  exit 0
fi

# ------------------------------------------------------------------------------
# ETAPA 10: EXECUCAO DO RESTORE (db2 -stvf redirect.clt)
# No modo interativo, pausa para conferencia do redirect.clt. Em caso de erro
# (RC >= 4), aborta o estado pendente, remove o banco parcial e permite retry.
# ------------------------------------------------------------------------------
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

  # No DB2: RC 0 = sucesso total; RC 1 ou 2 = warning (restauracao concluida)
  if [ $RC -lt 4 ]; then
    echo "=================================================================="
    echo "Restauracao via redirect concluida com sucesso (RC=$RC)."
    echo "=================================================================="
    break
  fi

  # RC >= 4 indica erro (ex: path invalido, espaco em disco, permissao)
  echo "=================================================================="
  echo "ERRO na execucao do redirect (RC=$RC). Verifique a mensagem acima."
  echo "Arquivo para ajuste: $DB_DIR/redirect.clt"
  echo "=================================================================="

  # Limpa o estado "Restore Pending" antes de permitir nova tentativa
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

# ------------------------------------------------------------------------------
# ETAPA 11: REDUCAO DE MEMORIA DO BANCO (PRE-ROLLFORWARD)
# Reduz parametros de memoria antes do rollforward para evitar SQL1643C quando
# o backup vem de um ambiente com DATABASE_MEMORY maior que a instancia local.
# ------------------------------------------------------------------------------
echo "------------------------------------------------------------------"
echo ">> Reduzir todo o banco no minimo (pre-rollforward)"
echo "------------------------------------------------------------------"

db2 "update db cfg for $NEW_DB using DATABASE_MEMORY 100000 automatic PCKCACHESZ 50000 UTIL_HEAP_SZ 5000 LOCKLIST 5000 SHEAPTHRES_SHR 10000 SORTHEAP 5000 CATALOGCACHE_SZ 8000"

# ------------------------------------------------------------------------------
# ETAPA 12: ROLLFORWARD (APENAS BACKUPS ONLINE)
# Aplica os logs extraidos em LOGS/LOG_EXTRACT. Em caso de erro (RC >= 4),
# encerra preservando o arquivo .001 no staging.
# ------------------------------------------------------------------------------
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

# ------------------------------------------------------------------------------
# ETAPA 13: POS-RESTAURACAO (DESATIVACAO DE LOG ARCHIVE PARA TESTE)
# Desativa arquivamento de logs apos o rollforward concluido.
# ------------------------------------------------------------------------------
db2 "update db cfg for $NEW_DB using LOGARCHCOMPR2 OFF"
db2 "update db cfg for $NEW_DB using LOGARCHMETH2 OFF"
db2 "update db cfg for $NEW_DB using LOGARCHCOMPR1 OFF"
db2 "update db cfg for $NEW_DB using LOGARCHMETH1 OFF"

# ------------------------------------------------------------------------------
# ETAPA 14: LIMPEZA SEGURA DO BACKUP NA AREA DE STAGING
# Remove somente o arquivo .001 utilizado apos sucesso total (ou mantem se
# --keep-backup estiver ativo ou o usuario optar por manter no modo interativo).
# ------------------------------------------------------------------------------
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
