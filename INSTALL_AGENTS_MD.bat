@echo off
REM Installs AGENTS.md from docs\REPO-RULES.md. Run by double-clicking.
cd /d "%~dp0"
if not exist "docs\REPO-RULES.md" (
  echo Draft not found: docs\REPO-RULES.md
  pause
  exit /b 1
)
copy /y "docs\REPO-RULES.md" "AGENTS.md" >nul
echo Created AGENTS.md
git add AGENTS.md docs\REPO-RULES.md
git commit -m "Add AGENTS.md so future sessions inherit the repo rules"
echo.
echo Done. AGENTS.md is committed locally. Push when you want it on GitHub.
pause
