@echo off
REM Plano B, 1x por dia: a lista inteira das lojas de Campinas, com nome, foto e link (o que a nuvem
REM faz em coleta-vtex.yml). O --listas deixa de fora o Pague Menos, que so pode ser acessado pela nuvem.
cd /d "%~dp0"
set DELAY_SEGUNDOS=0.3
".venv\Scripts\python.exe" coletar.py --listas
".venv\Scripts\python.exe" manutencao.py
".venv\Scripts\python.exe" agrupar_equivalentes.py
