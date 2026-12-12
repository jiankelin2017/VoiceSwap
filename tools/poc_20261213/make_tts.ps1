param(
  [string]$Out = "D:\插件\VoiceSwap\tools\poc_20261213\out\prompt_ab.wav",
  [string]$Voice = "Microsoft Huihui Desktop",
  [string]$Text = "今天我们讨论星澜科技的玄武岩纤维项目，重点看澜舟大模型的推理延迟和显存占用。"
)
$ErrorActionPreference = "Stop"
New-Item -ItemType Directory -Path (Split-Path -Parent $Out) -Force | Out-Null
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.SelectVoice($Voice)
$s.Rate = 0
$s.SetOutputToWaveFile($Out)
$s.Speak($Text)
$s.Dispose()
Get-Item -LiteralPath $Out | Select-Object FullName, Length
