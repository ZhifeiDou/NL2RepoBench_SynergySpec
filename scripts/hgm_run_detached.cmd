@echo off
setlocal
rem Detached launcher for the /synspec-hgm run exercise. Session-independent:
rem launched via Start-Process -WindowStyle Hidden so it survives the Claude
rem harness's per-tool process cap (the reason the first attempt died at
rem eval-started). The inner hgm_exercise.sh runs a fresh --rm container with
rem the canonical ss_build mounts and drives `opencode run --command
rem synspec-hgm "run --budget 3 --seed 0"`, timeout 5400s, then rm -f cleanup.
for %%I in ("%~dp0..") do set "REPO=%%~fI"
if not defined SSEVAL_WSL_DISTRO set "SSEVAL_WSL_DISTRO=Ubuntu"
for /f "usebackq delims=" %%I in (`wsl -d "%SSEVAL_WSL_DISTRO%" -- wslpath -a "%REPO%\scripts\hgm_exercise.sh"`) do set "WSL_SCRIPT=%%I"
if not defined WSL_SCRIPT (
  echo could not translate the repository path through WSL 1>&2
  exit /b 2
)
wsl -d "%SSEVAL_WSL_DISTRO%" -- bash "%WSL_SCRIPT%" synspec-hgm hgm-run.log 5400 "run --budget 3 --seed 0. Do not ask questions. Do not use subagents. Keep all work inside /workspace."
exit /b %ERRORLEVEL%
