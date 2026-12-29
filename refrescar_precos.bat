@echo off
REM Refresh RAPIDO e LEVE de precos dos mercados VTEX (reconsulta em lote os EANs ja
REM conhecidos via fq=alternateIds_Ean, ~40 por requisicao, poucos minutos). Poucas
REM requisicoes -> baixo risco de bloqueio, pode rodar com frequencia.
REM Agendado a cada 3h pra manter o preco sempre fresco entre as varreduras completas
REM diarias (coleta_rapidos.bat). O historico so cresce quando o preco MUDA (dedup no
REM inserir_preco), entao rodar 3/3h nao incha o banco.
REM Os mercados vao escritos: sem eles entraria o Pague Menos, que so pode ser acessado pela nuvem.
cd /d "%~dp0"
".venv\Scripts\python.exe" refrescar.py savegnago covabra atacadao oba
