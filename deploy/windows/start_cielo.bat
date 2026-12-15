@echo off
setlocal
REM Inicia o servidor de Conferência Cielo na rede interna (porta 8080)
cd /d "%~dp0..\.."
set PORT=8080
if not "%~1"=="" set PORT=%~1

python server.py --host 0.0.0.0 --port %PORT% --data-dir "%~dp0..\..\data" --log-file "%~dp0..\..\data\server.log"
endlocal
