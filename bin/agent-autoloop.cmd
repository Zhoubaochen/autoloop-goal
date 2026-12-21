@echo off
setlocal
set PYTHONPATH=%~dp0..
rem 优先用项目自带的 venv：hub 就跑在这个解释器里，连接器插件也在同一个进程里加载，
rem 用系统 python 会因为缺 flask/atlassian 之类的依赖直接失败。
set "VENVPY=%~dp0..\.venv\Scripts\python.exe"
if exist "%VENVPY%" (
  "%VENVPY%" -m autoloop %*
  exit /b %ERRORLEVEL%
)
python -m autoloop %*
