@echo off
rem pptx-craft CLI entry shim (Windows).
rem - Explicit "node <script>" form keeps Windows Script Host from taking over .js files.
rem - %~dp0 pins the entry to this file's directory, so the invocation is cwd-independent.
rem - Use this shim instead of hand-typing relative paths when the shell/cwd varies;
rem   if PATH resolves a different node than expected, replace `node` with the absolute
rem   node path printed by: node "%~dp0packages\cli\dist\cli.js" check-env
node "%~dp0packages\cli\dist\cli.js" %*
exit /b %ERRORLEVEL%
