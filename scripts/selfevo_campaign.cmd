@echo off
setlocal
rem Detached launcher for the NL2Repo self-evolution campaign (dev build
rem 3.0.3-dev.sedfix1, with_learn + sequential_lineage). Session-independent
rem on purpose — same rationale as swechain_launch.sh.
for %%I in ("%~dp0..") do set "REPO=%%~fI"
cd /d "%REPO%" || exit /b 2

set "CFG=%~1"
if not defined CFG set "CFG=configs\nl2repo-ss-devsedfix1-selfevo.yaml"
if not exist "%CFG%" (
  echo config not found: "%CFG%" 1>&2
  exit /b 2
)
set "LOG_DIR=runs\_artifacts\logs\nl2repo"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%" || exit /b 2
set "LOG=%LOG_DIR%\selfevo-campaign.log"
echo [launcher] start cfg="%CFG%" %DATE% %TIME% >> "%LOG%"
py -3.12 -X utf8 -u -m sseval.run --config "%CFG%" --opencode-config-dir "configs\opencode" >> "%LOG%" 2>&1
set "RC=%ERRORLEVEL%"
echo [launcher] exited rc=%RC% at %DATE% %TIME% >> "%LOG%"
exit /b %RC%
