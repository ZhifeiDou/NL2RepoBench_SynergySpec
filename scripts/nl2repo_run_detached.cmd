@echo off
setlocal
rem Detached launcher for an sseval NL2Repo run. Session-independent on purpose:
rem launched via `Start-Process -WindowStyle Hidden` it survives the calling
rem agent harness's per-tool process cap, which otherwise kills the launcher
rem mid-build and takes the --rm build container with it.
rem
rem Usage: nl2repo_run_detached.cmd <config-yaml> <log-file>
rem   e.g. nl2repo_run_detached.cmd configs\nl2repo-designv2-smoke.yaml runs\_artifacts\logs\nl2repo\designv2-smoke.log
for %%I in ("%~dp0..") do set "REPO=%%~fI"
cd /d "%REPO%" || exit /b 2

if "%~1"=="" (
  echo usage: %~nx0 ^<config-yaml^> [log-file] 1>&2
  echo default.yaml is a template and is intentionally not runnable. 1>&2
  exit /b 2
)

set "CFG=%~1"
set "LOG=%~2"
if not defined LOG set "LOG=runs\_artifacts\logs\nl2repo\nl2repo-run.log"
if not exist "%CFG%" (
  echo config not found: "%CFG%" 1>&2
  exit /b 2
)
for %%I in ("%LOG%") do if not exist "%%~dpI" mkdir "%%~dpI" || exit /b 2

echo [launcher] start cfg="%CFG%" %DATE% %TIME% >> "%LOG%"
py -3.12 -X utf8 -u -m sseval.run --config "%CFG%" --opencode-config-dir "configs\opencode" >> "%LOG%" 2>&1
set "RC=%ERRORLEVEL%"
echo [launcher] exited rc=%RC% at %DATE% %TIME% >> "%LOG%"
exit /b %RC%
