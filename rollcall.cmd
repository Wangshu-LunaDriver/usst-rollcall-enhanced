@echo off
setlocal
if not defined USST_ROLLCALL_CONFIG_DIR set "USST_ROLLCALL_CONFIG_DIR=%~dp0..\usst-rollcall-data"
"%~dp0.venv\Scripts\usst-rollcall.exe" %*
