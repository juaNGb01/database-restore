# Documentação de Uso — `script_restore_linux.bash`

Guia rápido para restauração semiautomatizada de bancos de dados **IBM DB2** de teste utilizando o script `script_restore_linux.bash`.

---

## 1. Ferramentas Necessárias (Acesso com Chave `.ppk`)

Para acessar o servidor Linux e transferir os arquivos de backup utilizando sua chave privada `.ppk`:

* **PuTTY** — Acesso SSH ao terminal do servidor.
  * Em *Connection > SSH > Auth > Credentials*, selecione o arquivo `.ppk` em *Private key file for authentication*.
  * Conecte com o usuário do servidor (ex.: `ubuntu`) e, em seguida, alterne para o usuário da instância DB2:
    ```bash
    su db2inst1
    ```
* **WinSCP** — Transferência de arquivos (upload do backup `.001` para `/db2/uploads`) e edição do `redirect.clt` (se preferir editar pelo Windows).
  * Na tela de login, acesse *Advanced > SSH > Authentication* e selecione o mesmo arquivo `.ppk` em *Private key file*.
  * Conecte com o usuário `ubuntu` (membro do grupo `db2restore`, com permissão de escrita na área de staging `/db2/uploads`).

---

## 2. Pré-requisitos no Servidor

* O script esta localizado em `/db2/scripts/` (deve ser executado como usuário `db2inst1`).
* Diretório base configurado no script: `/db2/DATABASES01`.
* Área de staging para backups (usada tanto no modo interativo quanto por parâmetros): `/db2/uploads`.
* Arquivo de backup no padrão DB2 (`*.0.*.001`) pronto para envio via WinSCP.

---

## 3. Passo a Passo de Execução

1. **Acesse o servidor via PuTTY** com a chave `.ppk` e mude para o usuário `db2inst1`.
2. **Execute o script**:
   ```bash
      bash /db2/scripts/script_restore.sh
   ```
3. **Informe o nome do banco de teste**:
   * Digite até **8 caracteres** (`A-Z`, `0-9`, `_`). O script converte automaticamente para maiúsculas.
   * Se a pasta `/db2/DATABASES01/<BANCO>` ou o alias no catálogo DB2 já existir, o script oferece três opções: **[1]** apagar e recriar com o mesmo nome, **[2]** alterar o nome do banco de destino ou **[3]** abortar.
4. **Envie e selecione o backup na área de staging (`/db2/uploads`)**:
   * Quando o script pausar exibindo o caminho de staging (`/db2/uploads`), faça o upload do arquivo `.001` via **WinSCP** (caso ainda não esteja lá).
   * Aguarde a conclusão total da transferência (sem arquivos `.filepart`) e responda `s` no PuTTY.
   * Se houver apenas um arquivo `.001` em `/db2/uploads`, ele é selecionado automaticamente; se houver mais de um, o script lista os arquivos (do mais recente ao mais antigo) para você escolher.
   * Só após validar o backup o script remove o ambiente anterior (caso tenha escolhido recriar, limpando também o catálogo DB2 com `drop`/`uncatalog` + `terminate`) e cria a estrutura de pastas (`LOGS/LOG_ROTATE` e `DMS/DEFAULT01` a `DEFAULT04`) com permissão `750`.
5. **Validação automática, geração e ajuste do `redirect.clt`**:
   * O script valida o backup com `db2ckbkp -h` (saída salva em `/tmp/ckbkp_<BANCO>.out`), identifica se o backup é **ONLINE** (`LOGS/LOG_EXTRACT`) ou **OFFLINE** (`LOG_ARCHIVE`) e gera o arquivo `redirect.clt` na pasta do banco.
   * Em seguida, o próprio script ajusta o `redirect.clt` automaticamente via `awk` gravando em `redirect.clt.tmp` e substituindo o arquivo original com `mv` (mantendo apenas o `redirect.clt` final na pasta):
     * Descomenta e aponta os caminhos `ON` do `RESTORE DATABASE` para `/db2/DATABASES01/<BANCO>/DMS/DEFAULT04..01`.
     * Descomenta e aponta `LOGTARGET` para `/db2/DATABASES01/<BANCO>/LOGS/LOG_EXTRACT/` (apenas em backups **ONLINE**).
     * Descomenta e aponta `NEWLOGPATH` para `/db2/DATABASES01/<BANCO>/LOGS/LOG_ROTATE/`.
     * Descomenta o bloco `SET STOGROUP PATHS` e aponta os caminhos para `/db2/DATABASES01/<BANCO>/DMS/DEFAULT04..01`.
6. **Conferência (modo interativo) e execução do restore**:
   * No modo interativo, o script pausa na pergunta `>> Redirect ajustado automaticamente. Seguir com a restauração? [s/N]` caso você queira conferir ou editar `/db2/DATABASES01/<BANCO>/redirect.clt` antes de continuar; pressione `s` para iniciar o restore.
   * *Em caso de erro (`RC >= 4`)*: o script limpa o estado pendente (`restore abort` e `drop db`) e permite ajustar o `redirect.clt` e tentar novamente (no modo `--yes`, encerra retornando o código de erro).
7. **Finalização automática e limpeza do staging**:
   * Concluído o restore (`RC < 4`), o script executa o `rollforward` apenas quando o backup é **ONLINE** (em backups **OFFLINE**, essa etapa é ignorada), desativa o arquivamento de logs (`LOGARCHMETH1/2` e `LOGARCHCOMPR1/2` para `OFF`) e reduz os parâmetros de memória do banco para valores mínimos de teste.
   * Ao final (somente em caso de sucesso), no modo interativo pergunta se deseja remover o arquivo `.001` utilizado de `/db2/uploads` (`[S/n]`, padrão `S`); no modo `--yes`, remove automaticamente (exceto se `--keep-backup` for informado). Em caso de erro ou `--generate-only`, o arquivo é sempre mantido.

---

## 4. Execução por Parâmetros (Modo Não-Interativo / Staging em `/db2/uploads`)

O script também pode ser executado passando todas as informações por argumento (útil para automação ou integração com backend), mantendo o diretório `/db2/uploads` como área de staging para os arquivos `.001`.

### Opções disponíveis

| Parâmetro | Descrição |
| :--- | :--- |
| `-d`, `--db <NOME>` | Nome do banco de destino (até 8 caracteres: `A-Z`, `0-9`, `_`). |
| `-b`, `--backup <CAMINHO>` | Caminho completo do arquivo `.001` em `/db2/uploads`. |
| `-y`, `--yes` | Modo não-interativo (recria a pasta do banco se existir e não pausa aguardando confirmação). |
| `--generate-only` | Encerra após gerar o `redirect.clt`, permitindo edição antes do restore. |
| `--keep-backup` | Mantém o arquivo `.001` em `/db2/uploads` após a conclusão do restore. |
| `-h`, `--help` | Exibe a ajuda dos parâmetros. |

### Exemplos (usando backup `MUNIAO` em `/db2/uploads`)

* **Execução direta (sem pausa para editar o `redirect.clt`):**
  ```bash
  bash /db2/scripts/script_restore.sh --db MUNIAO --backup /db2/uploads/<NOME BANCO>.0.db2inst1.DBPART000.YYYYMMDDHHMMSS.001 --yes
  ```
* **Gerar apenas o `redirect.clt` para revisão antes do restore:**
  ```bash
  bash /db2/scripts/script_restore.sh --db MUNIAO --backup /db2/uploads/<NOME BANCO>.0.db2inst1.DBPART000.YYYYMMDDHHMMSS.001 --yes --generate-only
  ```

> [!IMPORTANT]
> * `--backup` deve apontar para o **arquivo `.001`** (não apenas para a pasta `/db2/uploads`). O script extrai o nome original do banco automaticamente a partir do trecho antes do primeiro ponto (`.`) no nome do arquivo.
> * Mantenha o `.001` fora de `/db2/DATABASES01/<BANCO>` ao usar `--yes`, pois o script remove e recria a pasta de destino antes de iniciar o restore.

---

## 5. Logs e Controle de Concorrência

* **Log completo por execução**: toda a saída do script é gravada em `/db2/scripts/logs/restore_<BANCO>_<DATA_HORA>.log` (com fallback para `/tmp` caso a pasta de logs não tenha permissão de escrita).
* **Trava de concorrência (`flock`)**: o script cria um bloqueio em `/tmp/restore_db2_<BANCO>.lock` para impedir que duas restaurações simultâneas rodem para o mesmo banco.

---

## 6. Segurança e Endurecimento do Host (Fase 1)

* **Lista de bancos protegidos**: antes de remover qualquer diretório, o script verifica se o nome informado está bloqueado na lista padrão (`SAMPLE`, `TOOLSDB`, `ADMIN`, `SYSIBM`, `PROD`) ou em `/db2/scripts/protected_dbs.conf` (modelo em `infra/protected_dbs.conf.example`).
* **Validação contra *path traversal***: em ambos os modos (interativo e `--backup`), o script resolve o caminho real (`readlink -f`) e valida que o arquivo está estritamente dentro de `/db2/uploads/`, termina em `.001` e não possui `.filepart` antes de tocar em `/db2/DATABASES01/<BANCO>`.
* **Provisionamento no servidor Linux (`infra/`)**:
  * `infra/setup_host_security.sh`: cria o usuário sem shell `restoreapi` e o grupo `db2restore` (incluindo `db2inst1` e `ubuntu`), aplica permissões `750` em `/db2/scripts` (`root:db2iadm1`), `2770` + Default ACL (`setfacl -d`) em `/db2/uploads` (garantindo acesso do grupo mesmo em uploads `600`), e instala `/etc/sudoers.d/restore_db2` validando com `visudo -cf`.
  * `infra/sudoers_restore_db2`: regra de menor privilégio permitindo que `restoreapi` execute apenas o script de restore como `db2inst1`.
  * **Observação pós-setup**: após incluir `db2inst1` no grupo `db2restore`, reinicie a instância DB2 uma única vez (`su - db2inst1 -c "db2stop force && db2start"`) para que o processo `db2sysc` reconheça o novo grupo. O script também carrega `/home/db2inst1/sqllib/db2profile` automaticamente quando acionado via `sudo` sem shell de login.
