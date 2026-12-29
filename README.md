# Restore IBM DB2 — Interface Local + Automação SSH/SFTP

Ferramenta interna da equipe para facilitar a restauração de bancos de dados de teste **IBM DB2** no servidor Linux (`srv-implantacao-dblnx-hom-01-tf`), combinando:

* **Interface Web Local (React + TypeScript + Vite)** rodando na máquina do analista.
* **Backend Local (Python + FastAPI + SQLite)** conectando diretamente ao servidor Ubuntu via **SSH/SFTP** usando sua chave privada **`.ppk`** (ou OpenSSH) — sem login corporativo e sem precisar subir servidor web no host DB2.
* **Script Validado no Servidor (`script_restore.bash` → `/db2/scripts/script_restore.sh`)** mantendo todas as 13 etapas de segurança, validação `db2ckbkp`, ajuste automático de `redirect.clt` e `flock`.

---

## 1. Como Funciona o Fluxo na UI

1. **Conexão SSH (`.ppk`):** na aba *Conexão SSH*, informe host (`srv-implantacao-dblnx-hom-01-tf`), porta (`22`), usuário (`ubuntu`) e o caminho local da sua chave `.ppk` (ou OpenSSH). Clique em **Salvar** e **Testar Conexão** para validar SSH, escrita em `/db2/uploads`, permissão `sudo` e espaço em disco.
2. **Passo 1 — Upload do Backup (`.001`):** selecione o arquivo `.001` na sua máquina. O backend local envia via SFTP para `/db2/uploads/<arquivo>.001.filepart` e renomeia atomicamente para `.001` ao concluir.
3. **Passo 2 — Executar Restore:** somente após o upload concluir, informe o nome do banco de destino (até 8 caracteres `A-Z`, `0-9`, `_`, com validação contra bancos protegidos), escolha se deseja manter o backup (`--keep-backup`) e confirme a restauração.
4. **Passo 3 — Acompanhamento ao Vivo (SSE):** acompanhe o log em tempo real, a etapa atual e o código de retorno (`RC`), com histórico salvo localmente em SQLite (`backend/data/restore_local.db`).

---

## 2. Pré-requisito no Servidor Linux (Ajuste Único da Fase 1)

O provisionamento da Fase 1 (`infra/setup_host_security.sh`) já configura o grupo compartilhado `db2restore`, permissões `2770` + Default ACL (`setfacl -d`) em `/db2/uploads` e o script em `/db2/scripts/script_restore.sh`.

Para permitir que o usuário `ubuntu` acione o script via SSH sem senha (além de `restoreapi`), atualize `/etc/sudoers.d/restore_db2` a partir de `infra/sudoers_restore_db2` (ou execute novamente `sudo bash infra/setup_host_security.sh`) e valide no servidor:

```bash
sudo -u ubuntu sudo -n -u db2inst1 /db2/scripts/script_restore.sh --help
```

> **Observações já validadas em campo (Fase 1):**
> * Após incluir `db2inst1` no grupo `db2restore`, reinicie a instância DB2 uma única vez (`su - db2inst1 -c "db2stop force && db2start"`) para o processo `db2sysc` reconhecer o grupo.
> * O `script_restore.sh` carrega `/home/db2inst1/sqllib/db2profile` automaticamente quando executado via `sudo -n` sem shell de login.

---

## 3. Como Rodar Localmente (Desenvolvimento e Uso Diário)

### 3.1 Backend (Python 3.11+ / FastAPI)

```powershell
cd backend
py -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

* **Modo simulado (sem conectar ao servidor DB2):** defina `RESTORE_API_MOCK_MODE=true` em `backend/.env` para testar upload, validações e console SSE localmente.
* **Testes automatizados do backend:**
  ```powershell
  cd backend
  .\.venv\Scripts\pip.exe install -r requirements-dev.txt
  .\.venv\Scripts\python.exe -m pytest -v
  ```

### 3.2 Frontend (React + TypeScript + Vite)

```powershell
cd frontend
npm install
npm run dev
```

Acesse `http://localhost:5173`. O Vite redireciona automaticamente `/api/*` para `http://127.0.0.1:8000`.

### 3.3 Modo Simplificado para a Equipe (URL Única em `localhost:8000`)

Depois de gerar o build estático do frontend uma única vez:

```powershell
cd frontend
npm run build
```

O próprio FastAPI passa a servir a interface compilada (`frontend/dist`) na raiz. Basta executar **`iniciar.bat`** na raiz do projeto e abrir **`http://127.0.0.1:8000`** no navegador (os colegas da equipe não precisam instalar Node.js se receberem a pasta já com `frontend/dist`).

---

## 4. Uso Manual / Contingência (PuTTY + WinSCP + CLI)

O fluxo manual original continua 100% funcional como contingência ou para revisão manual de `redirect.clt`.

### Acesso com Chave `.ppk`
* **PuTTY:** conecte como `ubuntu` usando sua `.ppk` e alterne para a instância DB2 (`su db2inst1`).
* **WinSCP:** conecte como `ubuntu` usando a mesma `.ppk` para enviar arquivos `.001` para `/db2/uploads`.

### Execução Interativa ou por Parâmetros (`script_restore.sh`)

| Parâmetro | Descrição |
| :--- | :--- |
| `-d`, `--db <NOME>` | Nome do banco de destino (até 8 caracteres: `A-Z`, `0-9`, `_`). |
| `-b`, `--backup <CAMINHO>` | Caminho completo do arquivo `.001` em `/db2/uploads`. |
| `-y`, `--yes` | Modo não-interativo (recria o banco se existir e não pausa). |
| `--generate-only` | Encerra após gerar e ajustar o `redirect.clt` para revisão manual. |
| `--keep-backup` | Mantém o arquivo `.001` em `/db2/uploads` após o sucesso. |
| `-h`, `--help` | Exibe a ajuda dos parâmetros. |

Exemplo direto:
```bash
bash /db2/scripts/script_restore.sh --db MUNIAO --backup /db2/uploads/MUNIAO.0.db2inst1.DBPART000.YYYYMMDDHHMMSS.001 --yes
```

---

## 5. Segurança, Logs e Concorrência

* **Bancos protegidos:** `SAMPLE`, `TOOLSDB`, `ADMIN`, `SYSIBM`, `PROD` + entradas extras em `/db2/scripts/protected_dbs.conf`.
* **Proteção contra path traversal:** validada no script via `readlink -f` (arquivos estritamente em `/db2/uploads`, extensão `.001`, sem `.filepart`).
* **Chave `.ppk` segura:** nunca copiada para o repositório; passphrase opcional fica apenas em memória durante a sessão.
* **Logs e `flock`:** log completo em `/db2/scripts/logs/restore_<BANCO>_<DATA_HORA>.log` e trava exclusiva em `/tmp/restore_db2_<BANCO>.lock`.
