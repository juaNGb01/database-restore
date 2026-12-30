# Restore IBM DB2 — Interface Local + Automação SSH/SFTP

Ferramenta interna da equipe para restauração de bancos de dados de teste **IBM DB2** no servidor Linux (`srv-implantacao-dblnx-hom-01-tf`), combinando:

* **Interface Web Local (React + TypeScript + Vite)** rodando na máquina do analista.
* **Backend Local (Python + FastAPI + SQLite)** conectando diretamente ao servidor Ubuntu via **SSH/SFTP** usando sua chave privada **`.ppk` (v2/v3)** ou **OpenSSH** — sem login corporativo e sem precisar subir servidor web no host DB2.
* **Script Validado no Servidor (`script_restore.bash` → `/db2/scripts/script_restore.sh`)** mantendo todas as 13 etapas de segurança, validação `db2ckbkp`, ajuste automático de `redirect.clt`, pré-checagem `--check-db` e trava `flock`.

---

## 1. Fluxo de Uso na Interface

1. **Conexão SSH (`.ppk`):** na aba **Conexão SSH (.ppk)**, informe o IP/host do servidor, porta (`22`), usuário (`ubuntu`) e o caminho local da sua chave `.ppk` (ou OpenSSH). Clique em **Salvar Configuração** e **Testar Conexão** para validar SSH, escrita em `/db2/uploads`, permissão `sudo` e espaço livre em disco.
2. **Passo 1 — Upload do Backup (`.001`):** selecione o arquivo `.001` na sua máquina. O backend faz **streaming direto HTTP → SFTP** (sem cópia temporária em disco local, com buffers TCP de 4 MiB + `TCP_NODELAY`), gravando em `/db2/uploads/<arquivo>.001.filepart` e renomeando atomicamente para `.001` ao concluir, exibindo progresso e velocidade em MB/s em tempo real.
3. **Passo 2 — Validação e Execução do Restore:** liberado somente após a conclusão do upload.
   * Valida o nome do banco em tempo real (`A-Z`, `0-9`, `_`, até 8 caracteres) e bloqueia nomes da lista de bancos protegidos.
   * Antes de iniciar, consulta o servidor (`GET /api/system/check-db` → `script_restore.sh --check-db`) para verificar se já existe pasta em `/db2/DATABASES01/<BANCO>` ou alias no catálogo DB2 (`db2 list db directory`).
   * **Se o banco já existir:** o backend bloqueia sobrescrita acidental (`HTTP 409`) e a UI exibe um diálogo de conflito com as opções de **alterar o nome do banco**, **deletar o antigo e restaurar por cima** (confirmação explícita) ou **cancelar**.
   * Permite marcar `--keep-backup` para manter o arquivo `.001` em `/db2/uploads` após o sucesso.
4. **Passo 3 — Acompanhamento ao Vivo (SSE) e Histórico:** console em tempo real com detecção automática de etapas, código de saída (`RC`), caminho do log remoto (`/db2/scripts/logs/...`), cancelamento seguro e histórico salvo localmente em SQLite (`backend/data/restore_local.db`).

---

## 2. Pré-requisitos no Servidor Linux (`srv-implantacao-dblnx-hom-01-tf`)

O provisionamento da Fase 1 (`infra/setup_host_security.sh`) configura o grupo compartilhado `db2restore`, permissões `2770` + Default ACL (`setfacl -d`) em `/db2/uploads`, leitura ACL de `/db2/scripts/protected_dbs.conf` e o script em `/db2/scripts/script_restore.sh`.

1. **Regra `sudoers` (`/etc/sudoers.d/restore_db2`):** autoriza `ubuntu` (e `restoreapi`) a executar apenas o script de restore como `db2inst1` sem senha (`infra/sudoers_restore_db2`). Valide com:
   ```bash
   sudo -u ubuntu sudo -n -u db2inst1 /db2/scripts/script_restore.sh --help
   ```
2. **Script atualizado no servidor:** mantenha `/db2/scripts/script_restore.sh` sincronizado com `script_restore.bash` (`root:db2iadm1`, `750`) para habilitar a pré-checagem completa `--check-db` (pasta + catálogo DB2). Caso o servidor esteja com a versão anterior do script, a UI faz fallback automático validando pela pasta `/db2/DATABASES01/<BANCO>`.

> **Observações validadas em campo (Fase 1):**
> * Após incluir `db2inst1` no grupo `db2restore`, reinicie a instância DB2 uma única vez (`su - db2inst1 -c "db2stop force && db2start"`) para o processo `db2sysc` reconhecer o grupo.
> * O `script_restore.sh` carrega `/home/db2inst1/sqllib/db2profile` automaticamente quando acionado via `sudo -n` sem shell de login.

---

## 3. Como Rodar Localmente

### 3.1 Backend (Python 3.11+ / FastAPI)

No PowerShell:
```powershell
cd backend
py -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

No Git Bash (`MINGW64`):
```bash
cd backend
./.venv/Scripts/python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

* **Modo simulado (sem conectar ao servidor DB2):** defina `RESTORE_API_MOCK_MODE=true` em `backend/.env` para testar upload, validação de banco existente (`TESTEX` simula conflito) e console SSE localmente.
* **Testes automatizados do backend:**
  ```powershell
  cd backend
  .\.venv\Scripts\pip.exe install -r requirements-dev.txt
  .\.venv\Scripts\python.exe -m pytest -v
  ```

### 3.2 Frontend (React + TypeScript + Vite)

```bash
cd frontend
npm install
npm run dev
```

Acesse `http://localhost:5173` (o Vite redireciona `/api/*` para `http://127.0.0.1:8000`).

### 3.3 Modo Simplificado para a Equipe (URL Única em `localhost:8000`)

Gere o build estático do frontend uma vez:

```bash
cd frontend
npm run build
```

O FastAPI serve automaticamente `frontend/dist` na raiz. Basta executar **`iniciar.bat`** na raiz do projeto e acessar **`http://127.0.0.1:8000`** no navegador (colegas que receberem a pasta já com `frontend/dist` precisam apenas de Python 3.11+ e sua chave `.ppk`).

---

## 4. Uso Manual / Contingência (PuTTY + WinSCP + CLI)

O fluxo manual original permanece 100% funcional como contingência ou para revisão manual de `redirect.clt`.

### Acesso com Chave `.ppk`
* **PuTTY:** conecte como `ubuntu` com a `.ppk` e alterne para a instância DB2 (`su db2inst1`).
* **WinSCP:** conecte como `ubuntu` com a mesma `.ppk` para enviar arquivos `.001` para `/db2/uploads`.

### Parâmetros CLI do `script_restore.sh`

| Parâmetro | Descrição |
| :--- | :--- |
| `-d`, `--db <NOME>` | Nome do banco de destino (até 8 caracteres: `A-Z`, `0-9`, `_`). |
| `-b`, `--backup <CAMINHO>` | Caminho completo do arquivo `.001` em `/db2/uploads`. |
| `-y`, `--yes` | Modo não-interativo (recria o banco se existir e não pausa). |
| `--generate-only` | Encerra após gerar e ajustar o `redirect.clt` para revisão manual. |
| `--keep-backup` | Mantém o arquivo `.001` em `/db2/uploads` após o sucesso. |
| `--check-db <NOME>` | Modo somente-leitura: verifica se o banco é protegido ou já existe (pasta/catálogo). |
| `-h`, `--help` | Exibe a ajuda dos parâmetros. |

Exemplo direto:
```bash
bash /db2/scripts/script_restore.sh --db MUNIAO --backup /db2/uploads/MUNIAO.0.db2inst1.DBPART000.YYYYMMDDHHMMSS.001 --yes
```

---

## 5. Estrutura do Repositório

| Caminho | Descrição |
| :--- | :--- |
| `script_restore.bash` | Script principal de restauração IBM DB2 em Bash (13 etapas + `--check-db`). |
| `infra/setup_host_security.sh` | Provisionamento de usuários, grupos, permissões, ACLs e sudoers no host Linux. |
| `infra/sudoers_restore_db2` | Template da regra `/etc/sudoers.d/restore_db2` (`ubuntu` e `restoreapi` → `db2inst1`). |
| `infra/protected_dbs.conf.example` | Modelo de `/db2/scripts/protected_dbs.conf`. |
| `backend/` | API local em FastAPI + Paramiko (suporte nativo `.ppk` v2/v3) + SQLite + testes `pytest`. |
| `frontend/` | Interface web em React + TypeScript + Vite (upload streaming, conflito de banco, console SSE e histórico). |
| `iniciar.bat` | Inicializador rápido para Windows (`http://127.0.0.1:8000`). |
| `DOCUMENTACAO_RESTORE_DB2.docx` | Documentação técnica viva do projeto (v2.0). |

---

## 6. Segurança, Logs e Concorrência

* **Bancos protegidos:** `SAMPLE`, `TOOLSDB`, `ADMIN`, `SYSIBM`, `PROD` + entradas extras em `/db2/scripts/protected_dbs.conf`.
* **Proteção contra sobrescrita acidental:** validação prévia no servidor (`--check-db`) + trava `overwrite=false` no backend (`HTTP 409`) exigindo decisão explícita do usuário.
* **Proteção contra path traversal:** validada no script via `readlink -f` (estritamente em `/db2/uploads`, extensão `.001`, sem `.filepart`).
* **Chave `.ppk` segura:** lida em memória pelo backend; nunca versionada no Git nem enviada para o servidor; passphrase opcional mantida apenas em memória.
* **Logs e `flock`:** log completo em `/db2/scripts/logs/restore_<BANCO>_<DATA_HORA>.log` e trava exclusiva em `/tmp/restore_db2_<BANCO>.lock`.
