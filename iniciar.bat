@echo off
setlocal
cd /d "%~dp0backend"

if not exist ".venv\Scripts\python.exe" (
  echo [1/2] Criando ambiente virtual Python em backend\.venv ...
  py -m venv .venv
  if errorlevel 1 (
    echo ERRO: Python nao encontrado. Instale o Python 3.11+ e tente novamente.
    pause
    exit /b 1
  )
  echo [2/2] Instalando dependencias do backend...
  .venv\Scripts\pip.exe install -r requirements.txt
  if errorlevel 1 (
    echo ERRO: Falha ao instalar dependencias do backend.
    pause
    exit /b 1
  )
)

echo.
echo Iniciando Restore DB2 (Local) em http://127.0.0.1:8000
echo Dica: se existir frontend\dist (gerado com npm run build), a UI abrira direto nessa URL.
echo Pressione CTRL+C para encerrar.
echo.

.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
endlocal
