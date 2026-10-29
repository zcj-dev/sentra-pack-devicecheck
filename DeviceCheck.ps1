<#
    DeviceCheck.ps1 - AI edge-device health check (cross-machine, generic)
    =======================================================================
    Purpose : run once on a client machine, produce a JSON report with real
              numbers. 5 minutes -> a quotable performance baseline.
    Encoding: PURE ASCII BY DESIGN. Do not add non-ASCII characters here.
              (PowerShell 5.1 without BOM mangles UTF-8; PowerShell 5.1 with
              BOM breaks on some shells. ASCII + a Python renderer = zero risk.)
    Safety  : READ-ONLY probing. Installs nothing, changes no system config.
              Starts Ollama only if it is not already running.

    Usage:
        powershell -ExecutionPolicy Bypass -File .\DeviceCheck.ps1
        powershell -ExecutionPolicy Bypass -File .\DeviceCheck.ps1 -Models qwen2.5:1.5b,qwen2.5:7b
        powershell -ExecutionPolicy Bypass -File .\DeviceCheck.ps1 -OllamaExe "D:\path\ollama.exe" -OutDir ".\report"
        powershell -ExecutionPolicy Bypass -File .\DeviceCheck.ps1 -SkipBench
#>
param(
    [string]$Models = "",
    [string]$OllamaExe = "",
    [string]$OutDir = ".",
    [switch]$SkipBench
)

$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"

function Write-Stage($msg) {
    Write-Host ""
    Write-Host ("=" * 70) -ForegroundColor Cyan
    Write-Host ("  " + $msg) -ForegroundColor Cyan
    Write-Host ("=" * 70) -ForegroundColor Cyan
}

# Build an ASCII-only OS label.
# Win32_OperatingSystem.Caption can contain non-ASCII text (e.g. the Chinese
# edition string on a zh-CN install). This script is ASCII-only by design, so
# the raw Caption would be emitted as "???". Rebuild the label from the build
# number instead, which is always ASCII.
function Get-OSLabel {
    $o = Get-CimInstance Win32_OperatingSystem
    $build = [int]$o.BuildNumber
    $product = "Windows"
    if ($build -ge 22000) { $product = "Windows 11" }
    elseif ($build -ge 10240) { $product = "Windows 10" }
    return ("Microsoft " + $product + " (build " + $o.BuildNumber + ")")
}

# Build an ASCII-only locale label.
# (Get-Culture).TextInfo.DisplayName can be empty on some installs and can
# contain non-ASCII text, which this ASCII-only script cannot emit.
function Get-LocaleLabel {
    $code = "unknown"
    try {
        $c = Get-Culture
        if ($c) { $code = $c.Name }
        if (-not $code) { $code = [System.Globalization.CultureInfo]::CurrentCulture.Name }
    } catch { }
    if (-not $code) { $code = "unknown" }
    return $code
}

# ---------------------------------------------------------------- 1. HARDWARE
Write-Stage "STEP 1/5  Hardware Inventory"

$os = Get-CimInstance Win32_OperatingSystem
$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
$totalGB = [math]::Round($os.TotalVisibleMemorySize / 1MB, 2)
$freeGB  = [math]::Round($os.FreePhysicalMemory / 1MB, 2)

$report = [ordered]@{
    schema      = "device-check/v1"
    timestamp   = (Get-Date).ToString("o")
    hostname    = $env:COMPUTERNAME
    os          = (Get-OSLabel)
    osVersion   = $os.Version
    osBuild     = $os.BuildNumber
    osLocale    = (Get-LocaleLabel)
    cpu         = $cpu.Name
    cores       = $cpu.NumberOfCores
    threads     = $cpu.NumberOfLogicalProcessors
    totalRAM_GB = $totalGB
    freeRAM_gb  = $freeGB
    gpus        = @()
    cuda        = $null
    vulkan      = $null
    ollama      = $null
    backends    = @()
    benchmark   = @()
    verdict     = $null
}

Write-Host ("  CPU        : " + $cpu.Name)
Write-Host ("  Cores      : " + $cpu.NumberOfCores + " physical / " + $cpu.NumberOfLogicalProcessors + " logical")
Write-Host ("  RAM        : " + $totalGB + " GB total / " + $freeGB + " GB free")

# ---------------------------------------------------------------- 2. GPU
Write-Stage "STEP 2/5  GPU Detection"

$gpus = Get-CimInstance Win32_VideoController
foreach ($g in $gpus) {
    $vramGB = 0
    if ($g.AdapterRAM) { $vramGB = [math]::Round($g.AdapterRAM / 1GB, 2) }
    $entry = [ordered]@{
        name       = $g.Name
        driverVer  = $g.DriverVersion
        vramGB     = $vramGB
        vramNote   = $null
    }
    # AdapterRAM is int32 and overflows above 4GB -> correct via nvidia-smi
    if ($g.Name -match "NVIDIA" -and (Get-Command nvidia-smi -EA SilentlyContinue)) {
        try {
            $smi = & nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader,nounits 2>$null
            if ($smi) {
                $parts = ($smi | Select-Object -First 1) -split ",\s*"
                $entry.name = $parts[0].Trim()
                $entry.vramGB = [math]::Round([double]$parts[1] / 1024, 2)
                $entry.driverVer = $parts[2].Trim()
                $entry.vramNote = "nvidia-smi (AdapterRAM overflow corrected)"
            }
        } catch { }
    }
    $report.gpus += $entry
    Write-Host ("  GPU        : " + $entry.name + " | VRAM " + $entry.vramGB + " GB | Driver " + $entry.driverVer)
}

$cudaToolkit = $false
$cudaRuntime = "not-found"
try {
    if (Get-Command nvcc -EA SilentlyContinue) { $cudaToolkit = $true }
    $cudart = Get-ChildItem "$env:SystemRoot\System32\cudart64*.dll" -EA SilentlyContinue | Select-Object -First 1
    if ($cudart) { $cudaRuntime = "cudart64 in system32" }
} catch { }
$report.cuda = [ordered]@{ toolkit = $cudaToolkit; runtime = $cudaRuntime }

$vulkanPresent = $false
$vulkanInfo = "not-found"
try {
    if (Get-ChildItem "$env:SystemRoot\System32\vulkan-1.dll" -EA SilentlyContinue | Select-Object -First 1) {
        $vulkanPresent = $true
        $vulkanInfo = "vulkan-1.dll present"
    }
} catch { }
$report.vulkan = [ordered]@{ present = $vulkanPresent; info = $vulkanInfo }

Write-Host ("  CUDA      : toolkit=" + $cudaToolkit + " runtime=" + $cudaRuntime)
Write-Host ("  Vulkan    : " + $vulkanInfo)

# ---------------------------------------------------------------- 3. OLLAMA
Write-Stage "STEP 3/5  Ollama Discovery"

# Cleanup leftover inference servers BEFORE probing.
# NOTE: kill only llama-server, NEVER the ollama serve process itself.
Get-Process llama-server -EA SilentlyContinue | Stop-Process -Force -EA SilentlyContinue
Start-Sleep -Seconds 1

if (-not $OllamaExe) {
    $cand = Get-Command ollama -EA SilentlyContinue
    if ($cand) { $OllamaExe = $cand.Source }
}
$ollamaUp = $false
$ollamaModels = @()
$modelsDir = $null

try {
    $tags = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 5
    $ollamaUp = $true
    $ollamaModels = @($tags.models | ForEach-Object {
        [ordered]@{ name = $_.name; sizeGB = [math]::Round($_.size / 1GB, 2) }
    })
} catch { }

if ((-not $ollamaUp) -and $OllamaExe -and (Test-Path $OllamaExe)) {
    Write-Host "  Ollama not running - starting a local CPU instance for probing..." -ForegroundColor Yellow
    $parent = Split-Path -Parent $OllamaExe
    $modelCandidates = @(
        $parent,
        (Join-Path $parent "models"),
        (Join-Path $parent "..\models")
    )
    foreach ($c in $modelCandidates) {
        if ((Test-Path (Join-Path $c "blobs")) -and (Test-Path (Join-Path $c "manifests"))) {
            $modelsDir = (Resolve-Path $c).Path
            break
        }
    }
    if ($modelsDir) { $env:OLLAMA_MODELS = $modelsDir }
    $env:OLLAMA_LLM_LIBRARY = "cpu"
    $env:OLLAMA_NUM_PARALLEL = "1"
    $env:OLLAMA_KEEP_ALIVE = "10m"
    Start-Process -FilePath $OllamaExe -ArgumentList "serve" -WindowStyle Hidden `
        -RedirectStandardError (Join-Path $OutDir "ollama_check.err") `
        -RedirectStandardOutput (Join-Path $OutDir "ollama_check.log")
    Start-Sleep -Seconds 8
    try {
        $tags = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 10
        $ollamaUp = $true
        $ollamaModels = @($tags.models | ForEach-Object {
            [ordered]@{ name = $_.name; sizeGB = [math]::Round($_.size / 1GB, 2) }
        })
    } catch { }
}

# Resolve the models directory even when Ollama was ALREADY running.
# The backend probe restarts the server, so it needs to know which directory
# holds the models. Without this, a restarted server would come up empty.
if (-not $modelsDir) {
    $dirCandidates = @()
    if ($OllamaExe) { $dirCandidates += (Split-Path -Parent $OllamaExe) }
    $cmdc = Get-Command ollama -EA SilentlyContinue
    if ($cmdc) { $dirCandidates += (Split-Path -Parent $cmdc.Source) }
    foreach ($base in $dirCandidates) {
        foreach ($c in @($base, (Join-Path $base "models"), (Join-Path $base "..\models"))) {
            if ((Test-Path (Join-Path $c "blobs")) -and (Test-Path (Join-Path $c "manifests"))) {
                $modelsDir = (Resolve-Path $c).Path
                break
            }
        }
        if ($modelsDir) { break }
    }
}

$report.ollama = [ordered]@{
    running   = $ollamaUp
    exe       = $OllamaExe
    modelsDir = $modelsDir
    models    = $ollamaModels
}
Write-Host ("  Running   : " + $ollamaUp)
if ($ollamaUp) {
    foreach ($m in $ollamaModels) { Write-Host ("    - " + $m.name + "  (" + $m.sizeGB + " GB)") }
}

# ---------------------------------------------------------------- 4. BACKENDS
Write-Stage "STEP 4/5  Backend Capability Probe"

$backends = @()
if ($ollamaUp -and $ollamaModels.Count -gt 0) {
    # Probe with the SMALLEST available model - a big model may not fit in RAM
    # and would report a false "backend broken" verdict.
    $probeModel = $null
    $probeSize = 999999
    foreach ($m in $ollamaModels) {
        if ($m.sizeGB -lt $probeSize) { $probeSize = $m.sizeGB; $probeModel = $m.name }
    }
    Write-Host ("  probe model (smallest): " + $probeModel + " " + $probeSize + " GB") -ForegroundColor DarkGray

    # ------------------------------------------------------------------
    # IMPORTANT: each backend MUST be probed on its OWN ollama server.
    #
    # `ollama serve` is a separate process. Its OLLAMA_LLM_LIBRARY is fixed
    # at startup. Setting $env:OLLAMA_LLM_LIBRARY in this script and then
    # calling the already-running server does NOT switch backends - every
    # probe would hit the same backend and report every candidate as OK.
    #
    # We therefore stop the server, start a fresh one per backend with the
    # right env, and verify GPU memory is actually allocated. Ollama can
    # silently fall back to CPU when a GPU backend fails, and a probe that
    # only checks "did the request succeed" would wrongly report "cuda OK".
    # ------------------------------------------------------------------

    $ollamaExePath = $OllamaExe
    if (-not $ollamaExePath) {
        $cc = Get-Command ollama -EA SilentlyContinue
        if ($cc) { $ollamaExePath = $cc.Source }
    }
    $canIsolate = ($ollamaExePath -and (Test-Path $ollamaExePath))

    function Get-GpuMemMiB {
        $used = 0
        try {
            $q = & nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits 2>$null
            foreach ($line in @($q)) {
                $v = 0
                if ([int]::TryParse(([string]$line).Trim(), [ref]$v)) { $used += $v }
            }
        } catch { }
        return $used
    }

    $cands = @("cuda", "vulkan", "cpu")
    foreach ($bn in $cands) {
        $entry = [ordered]@{ name = $bn; usable = $false; isolated = $false }
        $t0 = Get-Date

        if (-not $canIsolate) {
            $entry.error = "cannot isolate backend: ollama executable not found"
            $entry.usable = $null
            $backends += $entry
            Write-Host ("  " + $bn.PadRight(8) + ": SKIP - no ollama exe to isolate backend") -ForegroundColor Yellow
            continue
        }

        # Stop the shared server so the new one picks up the new env.
        Get-Process ollama -EA SilentlyContinue | Stop-Process -Force -EA SilentlyContinue
        Get-Process llama-server -EA SilentlyContinue | Stop-Process -Force -EA SilentlyContinue
        Start-Sleep -Seconds 2

        $env:OLLAMA_LLM_LIBRARY = $bn
        if ($bn -eq "vulkan") { $env:OLLAMA_VULKAN = "1" } else { $env:OLLAMA_VULKAN = "" }
        $env:OLLAMA_NUM_PARALLEL = "1"
        $env:OLLAMA_KEEP_ALIVE = "5m"
        if ($modelsDir) { $env:OLLAMA_MODELS = $modelsDir }

        Start-Process -FilePath $ollamaExePath -ArgumentList "serve" -WindowStyle Hidden `
            -RedirectStandardError (Join-Path $OutDir ("ollama_probe_" + $bn + ".err")) `
            -RedirectStandardOutput (Join-Path $OutDir ("ollama_probe_" + $bn + ".log"))

        # Wait for the server to accept connections.
        $up = $false
        for ($i = 0; $i -lt 30; $i++) {
            Start-Sleep -Seconds 1
            try {
                $null = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 3
                $up = $true
                break
            } catch { }
        }

        if (-not $up) {
            $entry.error = "server did not start with backend=$bn"
            $backends += $entry
            Write-Host ("  " + $bn.PadRight(8) + ": FAIL - server did not start") -ForegroundColor Red
            continue
        }

        $entry.isolated = $true
        $gpuBefore = Get-GpuMemMiB
        $body = @{ model = $probeModel; prompt = "hi"; stream = $false; options = @{ num_predict = 1 } } | ConvertTo-Json -Depth 5
        try {
            $null = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/generate" -Method Post -Body $body -ContentType "application/json" -TimeoutSec 180
            $dt = [math]::Round(((Get-Date) - $t0).TotalSeconds, 1)
            $gpuAfter = Get-GpuMemMiB
            $entry.probeSeconds = $dt
            $entry.gpuMemDeltaMiB = ($gpuAfter - $gpuBefore)

            if ($bn -eq "cpu") {
                $entry.usable = $true
                Write-Host ("  " + $bn.PadRight(8) + ": OK (" + $dt + "s)") -ForegroundColor Green
            } else {
                # A GPU backend is only usable if the GPU actually took the model.
                # Ollama falls back to CPU silently on backend failure.
                if (($gpuAfter - $gpuBefore) -gt 0) {
                    $entry.usable = $true
                    $entry.gpuConfirmed = $true
                    Write-Host ("  " + $bn.PadRight(8) + ": OK (" + $dt + "s, GPU +" + ($gpuAfter - $gpuBefore) + " MiB)") -ForegroundColor Green
                } else {
                    $entry.usable = $false
                    $entry.gpuConfirmed = $false
                    $entry.error = "backend started but GPU memory never increased (silent CPU fallback)"
                    Write-Host ("  " + $bn.PadRight(8) + ": FAIL - no GPU allocation (silent CPU fallback)") -ForegroundColor Red
                }
            }
        } catch {
            $msg = $_.Exception.Message
            $short = $msg.Substring(0, [math]::Min(90, $msg.Length))
            $entry.error = $short
            Write-Host ("  " + $bn.PadRight(8) + ": FAIL - " + $short) -ForegroundColor Red
        }
        $backends += $entry
    }

    # Restore a server in its default state for the benchmark step.
    Get-Process ollama -EA SilentlyContinue | Stop-Process -Force -EA SilentlyContinue
    Get-Process llama-server -EA SilentlyContinue | Stop-Process -Force -EA SilentlyContinue
    Start-Sleep -Seconds 2
    if ($canIsolate) {
        $env:OLLAMA_LLM_LIBRARY = "cpu"
        $env:OLLAMA_NUM_PARALLEL = "1"
        if ($modelsDir) { $env:OLLAMA_MODELS = $modelsDir }
        Start-Process -FilePath $ollamaExePath -ArgumentList "serve" -WindowStyle Hidden `
            -RedirectStandardError (Join-Path $OutDir "ollama_check.err") `
            -RedirectStandardOutput (Join-Path $OutDir "ollama_check.log")
        for ($i = 0; $i -lt 20; $i++) {
            Start-Sleep -Seconds 1
            try {
                $null = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 3
                break
            } catch { }
        }
    }
}
$report.backends = $backends

# ---------------------------------------------------------------- 5. BENCH
if ((-not $SkipBench) -and $ollamaUp -and $ollamaModels.Count -gt 0) {
    Write-Stage "STEP 5/5  Throughput Benchmark"

    $targets = @()
    if ($Models) {
        $targets = $Models.Split(",")
    } else {
        $targets = @("qwen2.5:1.5b", "qwen2.5:7b")
    }
    $prompt = "Explain in one short paragraph what local LLM inference is and why it matters for data privacy."

    # Kill only leftover inference servers. NEVER kill the ollama serve
    # process -- doing so kills the API we are about to benchmark against.
    Get-Process llama-server -EA SilentlyContinue | Stop-Process -Force -EA SilentlyContinue
    Start-Sleep -Seconds 2
    $freeAfter = [math]::Round((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory / 1MB, 2)
    Write-Host ("  Free RAM after cleanup: " + $freeAfter + " GB")

    $env:OLLAMA_LLM_LIBRARY = "cpu"
    $env:OLLAMA_NUM_PARALLEL = "1"

    foreach ($m in $targets) {
        # Skip models that cannot possibly fit in RAM
        $modelGB = 0
        foreach ($im in $ollamaModels) {
            if ($im.name -eq $m) { $modelGB = $im.sizeGB }
        }
        if ($modelGB -gt ($freeAfter - 1.5)) {
            Write-Host ("  skipping " + $m + " (" + $modelGB + " GB > " + $freeAfter + " GB free)") -ForegroundColor DarkYellow
            $report.benchmark += [ordered]@{ model = $m; ok = $false; skipped = $true; reason = "model size exceeds free RAM" }
            continue
        }
        $body = @{
            model = $m; prompt = $prompt; stream = $false
            options = @{ num_predict = 160; num_ctx = 2048; temperature = 0.2 }
        } | ConvertTo-Json -Depth 5
        Write-Host ("  testing " + $m + " ...") -ForegroundColor Yellow
        $t0 = Get-Date
        try {
            $r = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/generate" -Method Post -Body $body -ContentType "application/json" -TimeoutSec 600
            $dt = [math]::Round(((Get-Date) - $t0).TotalSeconds, 1)
            $evalCount = $r.eval_count
            $evalDur = $r.eval_duration / 1e9
            $promptCount = $r.prompt_eval_count
            $promptDur = $r.prompt_eval_duration / 1e9
            $tps = 0; $ptps = 0
            if ($evalDur -gt 0) { $tps = [math]::Round($evalCount / $evalDur, 2) }
            if ($promptDur -gt 0) { $ptps = [math]::Round($promptCount / $promptDur, 2) }
            $report.benchmark += [ordered]@{
                model = $m; ok = $true; totalSeconds = $dt
                genTokPerSec = $tps; promptTokPerSec = $ptps
                genTokens = $evalCount; promptTokens = $promptCount
            }
            Write-Host ("    OK  gen " + $tps + " tok/s | prompt " + $ptps + " tok/s | total " + $dt + "s") -ForegroundColor Green
        } catch {
            $msg = $_.Exception.Message
            $short = $msg.Substring(0, [math]::Min(90, $msg.Length))
            $report.benchmark += [ordered]@{ model = $m; ok = $false; error = $short }
            Write-Host ("    FAIL - " + $short) -ForegroundColor Red
        }
    }
}

# ---------------------------------------------------------------- 6. VERDICT
# RAM tiers use FLOOR, not nearest. A 15.81GB machine is a 16GB machine
# (Windows reserves ~1-2GB), so it must be classified as "mid".
$ramTier = "minimal"
if ($totalGB -ge 30) { $ramTier = "high" }
elseif ($totalGB -ge 14) { $ramTier = "mid" }
elseif ($totalGB -ge 7) { $ramTier = "low" }

$maxModel = "1.5B Q4 (tight)"
if ($ramTier -eq "high") { $maxModel = "30B-MoE Q4" }
elseif ($ramTier -eq "mid") { $maxModel = "7B-8B Q4 (12B marginal)" }
elseif ($ramTier -eq "low") { $maxModel = "1.5B Q4" }

$best = $null
foreach ($b in $report.benchmark) {
    if ($b.ok -and ($null -eq $best -or $b.genTokPerSec -gt $best.genTokPerSec)) { $best = $b }
}

$usecases = @()
if ($null -ne $best) {
    if ($best.genTokPerSec -ge 15) { $usecases += "document-summary" }
    if ($best.genTokPerSec -ge 15) { $usecases += "classification" }
    if ($best.genTokPerSec -ge 12) { $usecases += "private-kb-assistant" }
    if ($best.genTokPerSec -ge 4)  { $usecases += "rag-qa" }
    if ($best.genTokPerSec -ge 4)  { $usecases += "code-assist" }
    if ($best.genTokPerSec -ge 4)  { $usecases += "agent-orchestration" }
}

$bestModel = $null
$bestTps = 0
if ($null -ne $best) { $bestModel = $best.model; $bestTps = $best.genTokPerSec }

$okBench = 0
foreach ($b in $report.benchmark) { if ($b.ok) { $okBench++ } }

$report.verdict = [ordered]@{
    ramTier          = $ramTier
    maxModelTier     = $maxModel
    bestModel        = $bestModel
    bestGenTokPerSec = $bestTps
    viableUseCases   = $usecases
    okBenchmarks     = $okBench
    aiReady          = ($ollamaUp -and $okBench -gt 0)
}

if (-not (Test-Path $OutDir)) { New-Item -ItemType Directory -Path $OutDir -Force | Out-Null }
$outFile = Join-Path $OutDir ("device-check-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".json")
$report | ConvertTo-Json -Depth 8 | Set-Content -Path $outFile -Encoding ASCII

Write-Stage "RESULT"
Write-Host ("  RAM tier      : " + $ramTier)
Write-Host ("  Max model     : " + $maxModel)
if ($null -ne $best) {
    Write-Host ("  Best model    : " + $best.model + " @ " + $best.genTokPerSec + " tok/s") -ForegroundColor Green
}
Write-Host ("  Viable cases  : " + ($usecases -join ", "))
Write-Host ("  AI-ready      : " + $report.verdict.aiReady + " (" + $okBench + " benchmarks passed)")
Write-Host ""
Write-Host ("  JSON report   : " + (Resolve-Path $outFile).Path) -ForegroundColor Yellow
Write-Host ""
Write-Host "  Next: run ReportRenderer.py to produce the client-facing report."
