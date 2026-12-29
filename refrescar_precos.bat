@echo off
REM Plano B, de 3 em 3 horas: acerta os precos e tira do app o que a loja nao vende mais (o que a nuvem
REM faz em refresh-vtex.yml). O --leve deixa de fora o Pague Menos, que so pode ser acessado pela nuvem.
cd /d "%~dp0"
set DELAY_SEGUNDOS=0.3
".venv\Scripts\python.exe" coletar.py --leve
