$ErrorActionPreference = 'Stop'

# PyInstaller writes progress to stderr; $LASTEXITCODE is the only reliable signal.
py -m PyInstaller --version
if ($LASTEXITCODE -ne 0) { throw "缺少打包依赖。请先执行 py -m pip install -r requirements-build.txt" }

py .\generate_icon.py
if ($LASTEXITCODE -ne 0) { throw "生成图标失败" }

py -m PyInstaller --noconfirm --clean XLikesMediaArchiver.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败" }

Copy-Item -Force .\install_task.ps1 .\dist\XLikesMediaArchiver\install_task.ps1
Copy-Item -Force .\uninstall_task.ps1 .\dist\XLikesMediaArchiver\uninstall_task.ps1
Write-Host "已生成 dist\XLikesMediaArchiver\XLikesMediaArchiver.exe（含 Web 资源、icon.ico 与任务计划脚本）"
