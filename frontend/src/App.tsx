import { FormEvent, useEffect, useMemo, useRef, useState } from "react";
import {
  cancelJob,
  checkDbExists,
  ConnectionConfig,
  ConnectionTestResponse,
  DbCheckResponse,
  deleteJob,
  getConnectionConfig,
  getHealth,
  getJob,
  getProtectedDbs,
  getSystemDisk,
  HealthResponse,
  JobPublic,
  listJobs,
  saveConnectionConfig,
  startRestoreJob,
  SystemDiskResponse,
  testConnection,
  uploadBackupFile,
} from "./api";

type Tab = "restore" | "history" | "connection";

const DB_NAME_REGEX = /^[A-Z0-9_]{1,8}$/;
const BACKUP_FILE_REGEX = /^[A-Za-z0-9][A-Za-z0-9._-]{0,180}\.001$/;

function formatBytes(bytes: number): string {
  if (!bytes) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let val = bytes;
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx++;
  }
  return `${val.toFixed(idx >= 2 ? 2 : 0)} ${units[idx]}`;
}

function statusLabel(status: JobPublic["status"]): { text: string; cls: string } {
  switch (status) {
    case "uploading":
      return { text: "Enviando", cls: "info" };
    case "uploaded":
      return { text: "Upload concluido", cls: "ok" };
    case "running":
      return { text: "Restaurando...", cls: "warn" };
    case "succeeded":
      return { text: "Concluido", cls: "ok" };
    case "failed":
      return { text: "Falhou", cls: "err" };
    case "cancelled":
      return { text: "Cancelado", cls: "warn" };
  }
}

export default function App() {
  const [tab, setTab] = useState<Tab>("restore");
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [connStatus, setConnStatus] = useState<ConnectionTestResponse | null>(null);
  const [diskInfo, setDiskInfo] = useState<SystemDiskResponse | null>(null);
  const [diskRefreshing, setDiskRefreshing] = useState(false);
  const [protectedDbs, setProtectedDbs] = useState<string[]>([
    "ADMIN",
    "PROD",
    "SAMPLE",
    "SYSIBM",
    "TOOLSDB",
  ]);

  // Configuracao SSH
  const [connForm, setConnForm] = useState<ConnectionConfig>({
    host: "srv-implantacao-dblnx-hom-01-tf",
    port: 22,
    username: "ubuntu",
    key_path: "",
    has_passphrase_in_memory: false,
  });
  const [passphraseInput, setPassphraseInput] = useState("");
  const [connBusy, setConnBusy] = useState(false);
  const [connFeedback, setConnFeedback] = useState<{ ok: boolean; text: string } | null>(null);

  // Passo 1: Upload
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadPercent, setUploadPercent] = useState(0);
  const [uploadSpeedMb, setUploadSpeedMb] = useState(0);
  const [uploadSentBytes, setUploadSentBytes] = useState(0);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const uploadAbortRef = useRef<(() => void) | null>(null);

  // Passo 2 e 3: Job ativo + Restore + Console SSE
  const [activeJob, setActiveJob] = useState<JobPublic | null>(null);
  const [dbName, setDbName] = useState("");
  const [keepBackup, setKeepBackup] = useState(false);
  const [restoreError, setRestoreError] = useState<string | null>(null);
  const [checkingDb, setCheckingDb] = useState(false);
  const [dbCheckResult, setDbCheckResult] = useState<DbCheckResponse | null>(null);
  const [startingRestore, setStartingRestore] = useState(false);
  const [logLines, setLogLines] = useState<string[]>([]);
  const terminalRef = useRef<HTMLDivElement | null>(null);
  const dbNameInputRef = useRef<HTMLInputElement | null>(null);
  const confirmDialogRef = useRef<HTMLDialogElement | null>(null);

  // Historico
  const [history, setHistory] = useState<JobPublic[]>([]);
  const [historyError, setHistoryError] = useState<string | null>(null);

  const refreshHistory = async () => {
    try {
      const items = await listJobs();
      setHistory(items);
      setHistoryError(null);
    } catch (err) {
      setHistoryError(err instanceof Error ? err.message : "Erro ao carregar historico.");
    }
  };

  const refreshDisk = async () => {
    setDiskRefreshing(true);
    try {
      const disk = await getSystemDisk();
      setDiskInfo(disk);
    } catch {
      // ignora silenciosamente caso ainda nao haja conexao SSH valida
    } finally {
      setDiskRefreshing(false);
    }
  };

  useEffect(() => {
    void (async () => {
      try {
        const [h, cfg] = await Promise.all([getHealth(), getConnectionConfig()]);
        setHealth(h);
        setConnForm(cfg);
        await refreshHistory();
        if (h.mock_mode) {
          const t = await testConnection();
          setConnStatus(t);
          if (t.disk) setDiskInfo(t.disk);
          setProtectedDbs(await getProtectedDbs());
        }
      } catch {
        // backend pode ainda estar iniciando
      }
    })();
  }, []);

  // Auto-scroll do console
  useEffect(() => {
    const el = terminalRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [logLines]);

  // Assina SSE sempre que o job ativo entra em running/succeeded/failed/cancelled
  useEffect(() => {
    if (!activeJob || activeJob.status === "uploading" || activeJob.status === "uploaded") {
      return;
    }

    setLogLines([]);
    const es = new EventSource(`/api/jobs/${activeJob.id}/logs`);

    es.addEventListener("log", (ev) => {
      try {
        const payload = JSON.parse((ev as MessageEvent).data) as { line: string };
        setLogLines((prev) => [...prev, payload.line]);
      } catch {
        // ignora evento malformado
      }
    });

    es.addEventListener("stage", (ev) => {
      try {
        const payload = JSON.parse((ev as MessageEvent).data) as { stage: string };
        setActiveJob((prev) => (prev ? { ...prev, current_stage: payload.stage } : prev));
      } catch {
        // ignora
      }
    });

    es.addEventListener("done", async () => {
      es.close();
      try {
        const updated = await getJob(activeJob.id);
        setActiveJob(updated);
      } catch {
        // ignora
      }
      await Promise.all([refreshHistory(), refreshDisk()]);
    });

    es.onerror = () => {
      es.close();
    };

    return () => {
      es.close();
    };
  }, [activeJob?.id, activeJob?.status]);

  const normalizedDb = dbName.trim().toUpperCase();
  const dbValidationError = useMemo(() => {
    if (!normalizedDb) return null;
    if (!DB_NAME_REGEX.test(normalizedDb)) {
      return "Use apenas letras A-Z, digitos 0-9 e '_' (ate 8 caracteres).";
    }
    if (protectedDbs.includes(normalizedDb)) {
      return `O banco '${normalizedDb}' e protegido e nao pode ser sobrescrito.`;
    }
    return null;
  }, [normalizedDb, protectedDbs]);

  const handleSaveConnection = async (ev: FormEvent) => {
    ev.preventDefault();
    setConnBusy(true);
    setConnFeedback(null);
    try {
      const saved = await saveConnectionConfig({
        host: connForm.host,
        port: Number(connForm.port) || 22,
        username: connForm.username,
        key_path: connForm.key_path,
        passphrase: passphraseInput ? passphraseInput : undefined,
      });
      setConnForm(saved);
      setPassphraseInput("");
      setConnFeedback({ ok: true, text: "Configuracao salva localmente." });
    } catch (err) {
      setConnFeedback({
        ok: false,
        text: err instanceof Error ? err.message : "Erro ao salvar configuracao.",
      });
    } finally {
      setConnBusy(false);
    }
  };

  const handleTestConnection = async () => {
    setConnBusy(true);
    setConnFeedback(null);
    try {
      const res = await testConnection();
      setConnStatus(res);
      if (res.disk) setDiskInfo(res.disk);
      setConnFeedback({ ok: res.ok, text: res.message });
      if (res.ok) {
        setProtectedDbs(await getProtectedDbs());
      }
    } catch (err) {
      setConnFeedback({
        ok: false,
        text: err instanceof Error ? err.message : "Falha ao testar conexao.",
      });
    } finally {
      setConnBusy(false);
    }
  };

  const handleUpload = async () => {
    if (!selectedFile) return;
    if (!BACKUP_FILE_REGEX.test(selectedFile.name)) {
      setUploadError(
        "Nome de arquivo invalido. Selecione um backup DB2 com extensao .001 (sem espacos ou caracteres especiais)."
      );
      return;
    }

    setUploadError(null);
    setRestoreError(null);
    setUploading(true);
    setUploadPercent(0);
    setUploadSpeedMb(0);
    setUploadSentBytes(0);

    const { promise, abort } = uploadBackupFile(selectedFile, (info) => {
      setUploadPercent(info.percent);
      setUploadSpeedMb(info.mbPerSec);
      setUploadSentBytes(info.loadedBytes);
    });
    uploadAbortRef.current = abort;

    try {
      const job = await promise;
      setActiveJob(job);
      setLogLines([]);
      await Promise.all([refreshHistory(), refreshDisk()]);
    } catch (err) {
      setUploadError(err instanceof Error ? err.message : "Erro no upload.");
    } finally {
      setUploading(false);
      uploadAbortRef.current = null;
    }
  };

  const handleRequestRestore = async () => {
    if (!activeJob || !normalizedDb || dbValidationError) return;
    setRestoreError(null);
    setCheckingDb(true);
    try {
      const check = await checkDbExists(normalizedDb);
      if (check.protected) {
        setRestoreError(check.message);
        return;
      }
      setDbCheckResult(check);
      confirmDialogRef.current?.showModal();
    } catch (err) {
      setRestoreError(
        err instanceof Error ? err.message : "Falha ao verificar se o banco ja existe no servidor."
      );
    } finally {
      setCheckingDb(false);
    }
  };

  const handleChangeDbName = () => {
    confirmDialogRef.current?.close();
    setDbCheckResult(null);
    setTimeout(() => {
      dbNameInputRef.current?.focus();
      dbNameInputRef.current?.select();
    }, 0);
  };

  const handleConfirmRestore = async (overwrite: boolean) => {
    confirmDialogRef.current?.close();
    if (!activeJob || !normalizedDb || dbValidationError) return;

    setRestoreError(null);
    setStartingRestore(true);
    try {
      const running = await startRestoreJob(activeJob.id, normalizedDb, keepBackup, overwrite);
      setActiveJob(running);
      setDbCheckResult(null);
      await refreshHistory();
    } catch (err) {
      setRestoreError(err instanceof Error ? err.message : "Falha ao iniciar restore.");
    } finally {
      setStartingRestore(false);
    }
  };

  const handleCancelActive = async () => {
    if (!activeJob) return;
    try {
      await cancelJob(activeJob.id);
    } catch {
      // ignora
    }
  };

  const openJobFromHistory = (job: JobPublic) => {
    setActiveJob(job);
    if (job.db_name) setDbName(job.db_name);
    setTab("restore");
  };

  const handleDeleteHistory = async (jobId: string) => {
    try {
      await deleteJob(jobId);
      if (activeJob?.id === jobId) {
        setActiveJob(null);
        setLogLines([]);
      }
      await refreshHistory();
    } catch (err) {
      setHistoryError(err instanceof Error ? err.message : "Erro ao remover item.");
    }
  };

  const canConfigureRestore = activeJob?.status === "uploaded";
  const canStartRestore =
    canConfigureRestore &&
    Boolean(normalizedDb) &&
    !dbValidationError &&
    !checkingDb &&
    !startingRestore;

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <h1>Restore IBM DB2</h1>
          <p>Ferramenta local da equipe — Upload SFTP + Execucao remota via SSH</p>
        </div>
        <div className="status-strip">
          {health?.mock_mode && <span className="badge info">Modo Simulado</span>}
          {connStatus ? (
            <span className={`badge ${connStatus.ok ? "ok" : "err"}`}>
              {connStatus.ok
                ? `Conectado: ${connStatus.server_hostname ?? connForm.host}`
                : "Conexao pendente"}
            </span>
          ) : (
            <span className="badge warn">Conexao nao testada</span>
          )}
          {diskInfo?.uploads.exists && (
            <span className="badge">
              /db2/uploads: {diskInfo.uploads.free_gb.toFixed(1)} GiB livres
            </span>
          )}
          {diskInfo?.databases.exists && (
            <span className="badge">
              /db2/DATABASES01: {diskInfo.databases.free_gb.toFixed(1)} GiB livres
            </span>
          )}
          <button
            type="button"
            className="btn btn-sm"
            disabled={diskRefreshing}
            title="Atualizar espaco livre em disco no servidor"
            onClick={() => void refreshDisk()}
          >
            {diskRefreshing ? "Atualizando..." : "↻ Disco"}
          </button>
        </div>
      </header>

      <nav className="tabs" aria-label="Secoes principais">
        <button
          type="button"
          className={`tab-btn ${tab === "restore" ? "active" : ""}`}
          onClick={() => setTab("restore")}
        >
          Novo Restore
        </button>
        <button
          type="button"
          className={`tab-btn ${tab === "history" ? "active" : ""}`}
          onClick={() => {
            setTab("history");
            void refreshHistory();
          }}
        >
          Historico ({history.length})
        </button>
        <button
          type="button"
          className={`tab-btn ${tab === "connection" ? "active" : ""}`}
          onClick={() => setTab("connection")}
        >
          Conexao SSH (.ppk)
        </button>
      </nav>

      {tab === "restore" && (
        <>
          <div className="grid-2">
            {/* PASSO 1: UPLOAD */}
            <section className="card">
              <div className="card-header">
                <h2>1. Enviar Backup (.001)</h2>
                <span className="step-pill">Staging: /db2/uploads</span>
              </div>

              <div className="dropzone">
                <div>Selecione o arquivo de backup IBM DB2 (`.001`)</div>
                <input
                  type="file"
                  accept=".001"
                  disabled={uploading || activeJob?.status === "running"}
                  onChange={(e) => {
                    setSelectedFile(e.target.files?.[0] ?? null);
                    setUploadError(null);
                  }}
                />
                {selectedFile && (
                  <p className="hint" style={{ marginTop: 10, marginBottom: 0 }}>
                    Selecionado: <strong className="mono">{selectedFile.name}</strong> (
                    {formatBytes(selectedFile.size)})
                  </p>
                )}
              </div>

              {uploading && (
                <div>
                  <div className="progress-track">
                    <div className="progress-fill" style={{ width: `${uploadPercent}%` }} />
                  </div>
                  <div className="hint">
                    Enviando em streaming direto para /db2/uploads ({uploadPercent}% ·{" "}
                    {formatBytes(uploadSentBytes)}
                    {selectedFile ? ` / ${formatBytes(selectedFile.size)}` : ""} ·{" "}
                    {uploadSpeedMb.toFixed(1)} MB/s)
                  </div>
                </div>
              )}

              {uploadError && <div className="alert err">{uploadError}</div>}

              {activeJob?.status === "uploaded" && (
                <div className="alert ok">
                  Upload concluido: <span className="mono">{activeJob.backup_filename}</span> (
                  {formatBytes(activeJob.backup_size_bytes)}). Pronto para restaurar no Passo 2.
                </div>
              )}

              <div className="actions">
                <button
                  type="button"
                  className="btn primary"
                  disabled={!selectedFile || uploading || activeJob?.status === "running"}
                  onClick={handleUpload}
                >
                  {uploading ? "Enviando..." : "Enviar Backup"}
                </button>
                {uploading && (
                  <button
                    type="button"
                    className="btn danger"
                    onClick={() => uploadAbortRef.current?.()}
                  >
                    Cancelar Upload
                  </button>
                )}
              </div>
            </section>

            {/* PASSO 2: EXECUTAR RESTORE */}
            <section className={`card ${!canConfigureRestore ? "locked" : ""}`}>
              <div className="card-header">
                <h2>2. Executar Restore</h2>
                <span className="step-pill">
                  {canConfigureRestore ? "Liberado" : "Aguardando upload"}
                </span>
              </div>

              <div className="field">
                <label htmlFor="db-name-input">Nome do banco de destino (ate 8 caracteres)</label>
                <input
                  ref={dbNameInputRef}
                  id="db-name-input"
                  type="text"
                  maxLength={8}
                  placeholder="Ex.: MUNIAO"
                  value={dbName}
                  disabled={!canConfigureRestore}
                  onChange={(e) => {
                    setDbName(e.target.value.toUpperCase());
                    setDbCheckResult(null);
                  }}
                />
                {dbValidationError ? (
                  <span className="hint error">{dbValidationError}</span>
                ) : (
                  <span className="hint">
                    Permitido: A-Z, 0-9 e _. Protegidos: {protectedDbs.join(", ")}.
                  </span>
                )}
              </div>

              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={keepBackup}
                  disabled={!canConfigureRestore}
                  onChange={(e) => setKeepBackup(e.target.checked)}
                />
                <span>Manter arquivo .001 em /db2/uploads apos sucesso (--keep-backup)</span>
              </label>

              {restoreError && <div className="alert err">{restoreError}</div>}

              <div className="actions">
                <button
                  type="button"
                  className="btn primary"
                  disabled={!canStartRestore}
                  onClick={() => void handleRequestRestore()}
                >
                  {checkingDb
                    ? "Verificando banco..."
                    : startingRestore
                      ? "Iniciando..."
                      : "Iniciar Restore"}
                </button>
                {activeJob?.status === "running" && (
                  <button type="button" className="btn danger" onClick={handleCancelActive}>
                    Cancelar Execucao
                  </button>
                )}
              </div>
            </section>
          </div>

          {/* PASSO 3: CONSOLE AO VIVO */}
          {activeJob && (
            <section className="card">
              <div className="card-header">
                <h2>
                  3. Acompanhamento {activeJob.db_name ? `— ${activeJob.db_name}` : ""}
                </h2>
                <div className="actions">
                  {activeJob.current_stage && (
                    <span className="step-pill">{activeJob.current_stage}</span>
                  )}
                  <span className={`badge ${statusLabel(activeJob.status).cls}`}>
                    {statusLabel(activeJob.status).text}
                    {activeJob.exit_code !== null ? ` (RC=${activeJob.exit_code})` : ""}
                  </span>
                </div>
              </div>

              {activeJob.error_message && (
                <div className="alert err">{activeJob.error_message}</div>
              )}

              {activeJob.remote_log_path && (
                <div className="hint" style={{ marginBottom: 10 }}>
                  Log no servidor: <span className="mono">{activeJob.remote_log_path}</span>
                </div>
              )}

              <div className="terminal" ref={terminalRef}>
                {logLines.length > 0
                  ? logLines.join("\n")
                  : activeJob.status === "uploaded"
                    ? "Upload concluido. Informe o nome do banco no Passo 2 e clique em 'Iniciar Restore'."
                    : "Aguardando saida do script_restore.sh..."}
              </div>
            </section>
          )}
        </>
      )}

      {tab === "history" && (
        <section className="card">
          <div className="card-header">
            <h2>Historico Local de Execucoes</h2>
            <button type="button" className="btn" onClick={() => void refreshHistory()}>
              Atualizar
            </button>
          </div>

          {historyError && <div className="alert err">{historyError}</div>}

          {history.length === 0 ? (
            <p className="hint">Nenhum upload ou restore registrado ainda nesta maquina.</p>
          ) : (
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Banco</th>
                    <th>Backup (.001)</th>
                    <th>Status</th>
                    <th>RC</th>
                    <th>Criado em</th>
                    <th>Acoes</th>
                  </tr>
                </thead>
                <tbody>
                  {history.map((job) => {
                    const st = statusLabel(job.status);
                    return (
                      <tr key={job.id}>
                        <td>
                          <strong>{job.db_name ?? "—"}</strong>
                        </td>
                        <td className="mono">{job.backup_filename}</td>
                        <td>
                          <span className={`badge ${st.cls}`}>{st.text}</span>
                        </td>
                        <td className="mono">{job.exit_code ?? "—"}</td>
                        <td>{new Date(job.created_at).toLocaleString("pt-BR")}</td>
                        <td>
                          <div className="actions">
                            <button
                              type="button"
                              className="btn"
                              onClick={() => openJobFromHistory(job)}
                            >
                              Abrir
                            </button>
                            <button
                              type="button"
                              className="btn danger"
                              disabled={job.status === "running" || job.status === "uploading"}
                              onClick={() => void handleDeleteHistory(job.id)}
                            >
                              Remover
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {tab === "connection" && (
        <section className="card">
          <div className="card-header">
            <h2>Conexao SSH com o Servidor Ubuntu</h2>
            <span className="step-pill">Suporte a chave .ppk e OpenSSH</span>
          </div>

          {connFeedback && (
            <div className={`alert ${connFeedback.ok ? "ok" : "err"}`}>{connFeedback.text}</div>
          )}

          <form onSubmit={handleSaveConnection}>
            <div className="grid-2">
              <div className="field">
                <label htmlFor="ssh-host">Host do servidor</label>
                <input
                  id="ssh-host"
                  type="text"
                  required
                  value={connForm.host}
                  onChange={(e) => setConnForm({ ...connForm, host: e.target.value })}
                />
              </div>

              <div className="field">
                <label htmlFor="ssh-port">Porta SSH</label>
                <input
                  id="ssh-port"
                  type="number"
                  min={1}
                  max={65535}
                  required
                  value={connForm.port}
                  onChange={(e) =>
                    setConnForm({ ...connForm, port: Number(e.target.value) || 22 })
                  }
                />
              </div>
            </div>

            <div className="grid-2">
              <div className="field">
                <label htmlFor="ssh-user">Usuario SSH</label>
                <input
                  id="ssh-user"
                  type="text"
                  required
                  value={connForm.username}
                  onChange={(e) => setConnForm({ ...connForm, username: e.target.value })}
                />
              </div>

              <div className="field">
                <label htmlFor="ssh-pass">
                  Passphrase da chave (opcional — mantida apenas em memoria)
                </label>
                <input
                  id="ssh-pass"
                  type="password"
                  placeholder={
                    connForm.has_passphrase_in_memory
                      ? "Passphrase ja carregada em memoria"
                      : "Deixe em branco se a chave nao tiver senha"
                  }
                  value={passphraseInput}
                  onChange={(e) => setPassphraseInput(e.target.value)}
                />
              </div>
            </div>

            <div className="field">
              <label htmlFor="ssh-key">Caminho completo da chave privada (.ppk ou OpenSSH)</label>
              <input
                id="ssh-key"
                type="text"
                placeholder="Ex.: C:\Users\seu.usuario\chaves\servidor_db2.ppk"
                value={connForm.key_path}
                onChange={(e) => setConnForm({ ...connForm, key_path: e.target.value })}
              />
              <span className="hint">
                A chave e lida localmente pelo backend em memoria; nunca e enviada para o servidor
                nem versionada no Git.
              </span>
            </div>

            <div className="actions">
              <button type="submit" className="btn primary" disabled={connBusy}>
                Salvar Configuracao
              </button>
              <button
                type="button"
                className="btn"
                disabled={connBusy}
                onClick={handleTestConnection}
              >
                {connBusy ? "Testando..." : "Testar Conexao"}
              </button>
            </div>
          </form>
        </section>
      )}

      <dialog ref={confirmDialogRef} className="confirm-dialog">
        {dbCheckResult?.exists ? (
          <>
            <h3>Banco ja existente: {normalizedDb}</h3>
            <div className="alert err" style={{ marginBottom: 12 }}>
              <strong>Atencao:</strong> {dbCheckResult.message}
            </div>
            <p>
              Voce pode <strong>alterar o nome do banco</strong> para preservar o ambiente atual, ou{" "}
              <strong>deletar o banco antigo e restaurar por cima</strong> a partir de{" "}
              <strong className="mono">{activeJob?.backup_filename}</strong>.
            </p>
            <div className="actions">
              <button type="button" className="btn primary" onClick={handleChangeDbName}>
                Alterar Nome do Banco
              </button>
              <button
                type="button"
                className="btn danger"
                onClick={() => void handleConfirmRestore(true)}
              >
                Deletar Antigo e Restaurar ({normalizedDb})
              </button>
              <button
                type="button"
                className="btn"
                onClick={() => confirmDialogRef.current?.close()}
              >
                Cancelar
              </button>
            </div>
          </>
        ) : (
          <>
            <h3>Confirmar Restauracao</h3>
            <p>
              O banco <strong className="mono">{normalizedDb}</strong> sera restaurado a partir de{" "}
              <strong className="mono">{activeJob?.backup_filename}</strong> no servidor{" "}
              <strong>{connForm.host}</strong>.
            </p>
            {dbCheckResult && !dbCheckResult.catalog_checked && (
              <div className="alert info" style={{ marginBottom: 12 }}>
                Verificacao realizada pela pasta <span className="mono">/db2/DATABASES01</span>{" "}
                (atualize <span className="mono">script_restore.sh</span> no servidor para validar
                tambem o catalogo DB2).
              </div>
            )}
            <div className="actions">
              <button
                type="button"
                className="btn primary"
                onClick={() => void handleConfirmRestore(false)}
              >
                Confirmar e Restaurar
              </button>
              <button
                type="button"
                className="btn"
                onClick={() => confirmDialogRef.current?.close()}
              >
                Cancelar
              </button>
            </div>
          </>
        )}
      </dialog>
    </div>
  );
}
