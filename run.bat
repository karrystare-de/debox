@echo off
rem Open the debox notebook for a tenant, with this folder as the debox home.
rem Run it from your work folder (not from inside the debox source tree):
rem   C:\path\to\debox\run.bat TENANT
rem TENANT may be left out when exactly one tenant exists (or DEBOX_TENANT is set).
rem Temp files go to the tenant's temp\ folder.
setlocal
set "DEBOX_SRC=%~dp0"
set "DEBOX_HOME=%CD%"
rem debox resolves the tenant (and prints the fix when it cannot)
set "RESOLVED="
for /f "delims=" %%t in ('uv run --project "%DEBOX_SRC%." debox _tenant %1') do set "RESOLVED=%%t"
if not defined RESOLVED exit /b 2
set "DEBOX_TENANT=%RESOLVED%"
set "TEMP=%DEBOX_HOME%\tenants\%DEBOX_TENANT%\temp"
set "TMP=%TEMP%"
set "TMPDIR=%TEMP%"
if not exist "%TEMP%" mkdir "%TEMP%"
uv run --project "%DEBOX_SRC%." --extra data --extra notebook debox notebook start --wait
exit /b %ERRORLEVEL%
