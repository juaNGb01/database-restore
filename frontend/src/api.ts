export type JobStatus =
  | "uploading"
  | "uploaded"
  | "running"
  | "succeeded"
  | "failed"
  | "cancelled";

export interface HealthResponse {
  status: "ok";
  environment: string;
  mock_mode: boolean;
}

export interface ConnectionConfig {
  host: string;
  port: number;
  username: string;
  key_path: string;
  has_passphrase_in_memory: boolean;
}

export interface ConnectionConfigUpdate {
  host: string;
  port: number;
  username: string;
  key_path: string;
  passphrase?: string | null;
}

export interface DiskUsageInfo {
  path: string;
  exists: boolean;
  total_bytes: number;
  used_bytes: number;
  free_bytes: number;
  free_gb: number;
  used_percent: number;
}

export interface SystemDiskResponse {
  uploads: DiskUsageInfo;
  databases: DiskUsageInfo;
  min_free_disk_gb: number;
  restore_disk_multiplier: number;
}

export interface ConnectionTestResponse {
  ok: boolean;
  message: string;
  mock_mode: boolean;
  server_hostname: string | null;
  sudo_ok: boolean;
  uploads_writable: boolean;
  disk: SystemDiskResponse | null;
}

export interface DbCheckResponse {
  db_name: string;
  protected: boolean;
  dir_exists: boolean;
  catalog_exists: boolean;
  catalog_checked: boolean;
  exists: boolean;
  message: string;
}

export interface JobPublic {
  id: string;
  db_name: string | null;
  backup_filename: string;
  remote_backup_path: string;
  backup_size_bytes: number;
  upload_bytes_sent: number;
  upload_percent: number;
  status: JobStatus;
  current_stage: string | null;
  exit_code: number | null;
  remote_log_path: string | null;
  keep_backup: boolean;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  error_message: string | null;
}

async function parseJson<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let detail = `Erro HTTP ${res.status}`;
    try {
      const body = await res.json();
      if (body?.detail) {
        detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
      }
    } catch {
      // ignora erro de parse
    }
    throw new Error(detail);
  }
  return (await res.json()) as T;
}

export async function getHealth(): Promise<HealthResponse> {
  return parseJson<HealthResponse>(await fetch("/api/health"));
}

export async function getConnectionConfig(): Promise<ConnectionConfig> {
  return parseJson<ConnectionConfig>(await fetch("/api/connection"));
}

export async function saveConnectionConfig(
  payload: ConnectionConfigUpdate
): Promise<ConnectionConfig> {
  const res = await fetch("/api/connection", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return parseJson<ConnectionConfig>(res);
}

export async function testConnection(): Promise<ConnectionTestResponse> {
  const res = await fetch("/api/connection/test", { method: "POST" });
  return parseJson<ConnectionTestResponse>(res);
}

export async function getSystemDisk(): Promise<SystemDiskResponse> {
  return parseJson<SystemDiskResponse>(await fetch("/api/system/disk"));
}

export async function getProtectedDbs(): Promise<string[]> {
  return parseJson<string[]>(await fetch("/api/system/protected-dbs"));
}

export async function checkDbExists(dbName: string): Promise<DbCheckResponse> {
  return parseJson<DbCheckResponse>(
    await fetch(`/api/system/check-db?name=${encodeURIComponent(dbName)}`)
  );
}

export async function listJobs(): Promise<JobPublic[]> {
  return parseJson<JobPublic[]>(await fetch("/api/jobs"));
}

export async function getJob(jobId: string): Promise<JobPublic> {
  return parseJson<JobPublic>(await fetch(`/api/jobs/${jobId}`));
}

export interface UploadProgressInfo {
  percent: number;
  loadedBytes: number;
  totalBytes: number;
  mbPerSec: number;
}

export function uploadBackupFile(
  file: File,
  onProgress: (info: UploadProgressInfo) => void
): { promise: Promise<JobPublic>; abort: () => void } {
  const xhr = new XMLHttpRequest();
  const startedAt = performance.now();
  let lastSampleTime = startedAt;
  let lastSampleBytes = 0;
  let lastMbPerSec = 0;

  const promise = new Promise<JobPublic>((resolve, reject) => {
    xhr.open("POST", "/api/jobs/upload");
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.setRequestHeader("X-Filename", encodeURIComponent(file.name));

    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable && ev.total > 0) {
        const now = performance.now();
        const deltaSec = (now - lastSampleTime) / 1000;
        if (deltaSec >= 0.5) {
          const deltaBytes = Math.max(0, ev.loaded - lastSampleBytes);
          lastMbPerSec = deltaBytes / (1024 * 1024) / deltaSec;
          lastSampleTime = now;
          lastSampleBytes = ev.loaded;
        }
        const pct = Math.min(99, Math.round((ev.loaded / ev.total) * 100));
        onProgress({
          percent: pct,
          loadedBytes: ev.loaded,
          totalBytes: ev.total,
          mbPerSec: lastMbPerSec,
        });
      }
    };

    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          const elapsedSec = Math.max(0.1, (performance.now() - startedAt) / 1000);
          onProgress({
            percent: 100,
            loadedBytes: file.size,
            totalBytes: file.size,
            mbPerSec: file.size / (1024 * 1024) / elapsedSec,
          });
          resolve(JSON.parse(xhr.responseText) as JobPublic);
        } catch {
          reject(new Error("Resposta invalida do servidor apos upload."));
        }
      } else {
        let msg = `Falha no upload (HTTP ${xhr.status})`;
        try {
          const err = JSON.parse(xhr.responseText);
          if (err?.detail) msg = String(err.detail);
        } catch {
          // mantem msg padrao
        }
        reject(new Error(msg));
      }
    };

    xhr.onerror = () => reject(new Error("Erro de rede ao enviar arquivo para o backend."));
    xhr.onabort = () => reject(new Error("Upload cancelado."));
    xhr.send(file);
  });

  return { promise, abort: () => xhr.abort() };
}

export async function startRestoreJob(
  jobId: string,
  dbName: string,
  keepBackup: boolean,
  overwrite = false
): Promise<JobPublic> {
  const res = await fetch(`/api/jobs/${jobId}/start`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      db_name: dbName,
      keep_backup: keepBackup,
      overwrite,
    }),
  });
  return parseJson<JobPublic>(res);
}

export async function cancelJob(jobId: string): Promise<void> {
  await parseJson(await fetch(`/api/jobs/${jobId}/cancel`, { method: "POST" }));
}

export async function deleteJob(jobId: string): Promise<void> {
  const res = await fetch(`/api/jobs/${jobId}`, { method: "DELETE" });
  if (!res.ok) {
    await parseJson(res);
  }
}
