@echo off
title Blackglass
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0open_lab.ps1" %*
if errorlevel 1 pause
