param(
    [switch]$Once,
    [int]$IntervalMs = 1500
)

$ErrorActionPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

function ConvertTo-DoubleOrNull {
    param([string]$Value)
    if ([string]::IsNullOrWhiteSpace($Value)) { return $null }
    $trimmed = $Value.Trim()
    if ($trimmed -match '^(N/A|\[Not Supported\]|\[N/A\]|-)$') { return $null }
    $num = 0.0
    if ([double]::TryParse($trimmed, [System.Globalization.NumberStyles]::Float, [System.Globalization.CultureInfo]::InvariantCulture, [ref]$num)) {
        return $num
    }
    return $null
}

# Cache static hardware info once
$cpuInfo = Get-CimInstance -ClassName Win32_Processor | Select-Object -First 1 Name, NumberOfCores, NumberOfLogicalProcessors, MaxClockSpeed
$cpuName = if ($cpuInfo -and $cpuInfo.Name) { $cpuInfo.Name.Trim() } else { "Unknown CPU" }
$logicalCores = if ($cpuInfo -and $cpuInfo.NumberOfLogicalProcessors) { [int]$cpuInfo.NumberOfLogicalProcessors } else { [Environment]::ProcessorCount }
$baseClockMhz = if ($cpuInfo -and $cpuInfo.MaxClockSpeed) { [int]$cpuInfo.MaxClockSpeed } else { 0 }

$osStatic = Get-CimInstance -ClassName Win32_OperatingSystem | Select-Object LastBootUpTime
$bootTime = if ($osStatic -and $osStatic.LastBootUpTime) { $osStatic.LastBootUpTime } else { $null }

$prevProcCpu = @{}
$prevSampleTime = [DateTime]::UtcNow

function Get-TelemetrySnapshot {
    param([bool]$IncludeProcDelta)

    $nowUtc = [DateTime]::UtcNow
    $dtSec = ($nowUtc - $script:prevSampleTime).TotalSeconds

    # 1. CPU metrics (total + per-core)
    $procCounters = Get-CimInstance -ClassName Win32_PerfFormattedData_Counters_ProcessorInformation
    $totalRow = $procCounters | Where-Object { $_.Name -eq '_Total' } | Select-Object -First 1

    $cpuUtil = 0.0
    $cpuFreqMhz = $baseClockMhz
    if ($totalRow) {
        $rawUtil = if ($null -ne $totalRow.PercentProcessorUtility) { [double]$totalRow.PercentProcessorUtility } else { [double]$totalRow.PercentProcessorTime }
        $cpuUtil = [math]::Round([math]::Min(100.0, [math]::Max(0.0, $rawUtil)), 1)
        if ($totalRow.ActualFrequency -and [double]$totalRow.ActualFrequency -gt 0) {
            $cpuFreqMhz = [int]$totalRow.ActualFrequency
        } elseif ($totalRow.ProcessorFrequency -and [double]$totalRow.ProcessorFrequency -gt 0) {
            $cpuFreqMhz = [int]$totalRow.ProcessorFrequency
        }
    }

    $coreRows = $procCounters | Where-Object { $_.Name -match '^\d+,\d+$' } | Sort-Object {
        $parts = $_.Name.Split(',')
        ([int]$parts[0] * 10000) + [int]$parts[1]
    }
    $coresList = @()
    foreach ($c in $coreRows) {
        $v = if ($null -ne $c.PercentProcessorUtility) { [double]$c.PercentProcessorUtility } else { [double]$c.PercentProcessorTime }
        $coresList += [math]::Round([math]::Min(100.0, [math]::Max(0.0, $v)), 1)
    }

    # Thermal zones (0.1 K -> Celsius)
    $cpuTempC = $null
    $thermals = Get-CimInstance -ClassName Win32_PerfFormattedData_Counters_ThermalZoneInformation
    if ($thermals) {
        $temps = @()
        foreach ($tz in $thermals) {
            if ($tz.HighPrecisionTemperature -and [double]$tz.HighPrecisionTemperature -gt 2000) {
                $temps += (([double]$tz.HighPrecisionTemperature) - 2731.5) / 10.0
            } elseif ($tz.Temperature -and [double]$tz.Temperature -gt 200) {
                $temps += ([double]$tz.Temperature) - 273.15
            }
        }
        if ($temps.Count -gt 0) {
            $cpuTempC = [math]::Round(($temps | Measure-Object -Maximum).Maximum, 1)
        }
    }

    # 2. Memory metrics
    $osDyn = Get-CimInstance -ClassName Win32_OperatingSystem | Select-Object TotalVisibleMemorySize, FreePhysicalMemory
    $totalKb = if ($osDyn) { [double]$osDyn.TotalVisibleMemorySize } else { 0.0 }
    $freeKb = if ($osDyn) { [double]$osDyn.FreePhysicalMemory } else { 0.0 }
    $usedKb = [math]::Max(0.0, $totalKb - $freeKb)
    $memPct = if ($totalKb -gt 0) { [math]::Round(($usedKb / $totalKb) * 100.0, 1) } else { 0.0 }

    # 3. GPU metrics (nvidia-smi)
    $gpuObj = $null
    $gpuProcs = @()
    $nvsmiOut = & nvidia-smi --query-gpu=name,pstate,fan.speed,temperature.gpu,utilization.gpu,utilization.memory,memory.used,memory.total,power.draw,power.limit,clocks.current.graphics,clocks.current.memory --format=csv,noheader,nounits 2>$null
    if ($LASTEXITCODE -eq 0 -and $nvsmiOut) {
        $firstLine = ($nvsmiOut | Select-Object -First 1)
        if ($firstLine) {
            $cols = $firstLine -split ',\s*'
            if ($cols.Count -ge 12) {
                $memUsed = ConvertTo-DoubleOrNull $cols[6]
                $memTotal = ConvertTo-DoubleOrNull $cols[7]
                $memPctGpu = if ($null -ne $memUsed -and $null -ne $memTotal -and $memTotal -gt 0) {
                    [math]::Round(($memUsed / $memTotal) * 100.0, 1)
                } else { 0.0 }
                $gpuObj = [ordered]@{
                    name          = $cols[0].Trim()
                    pstate        = $cols[1].Trim()
                    fan_pct       = ConvertTo-DoubleOrNull $cols[2]
                    temp_c        = ConvertTo-DoubleOrNull $cols[3]
                    util_gpu      = ConvertTo-DoubleOrNull $cols[4]
                    util_mem      = ConvertTo-DoubleOrNull $cols[5]
                    mem_used_mb   = $memUsed
                    mem_total_mb  = $memTotal
                    mem_pct       = $memPctGpu
                    power_w       = ConvertTo-DoubleOrNull $cols[8]
                    power_limit_w = ConvertTo-DoubleOrNull $cols[9]
                    clock_gfx_mhz = ConvertTo-DoubleOrNull $cols[10]
                    clock_mem_mhz = ConvertTo-DoubleOrNull $cols[11]
                }
            }
        }

        $appLines = & nvidia-smi --query-compute-apps=pid,process_name,used_gpu_memory --format=csv,noheader,nounits 2>$null
        if ($LASTEXITCODE -eq 0 -and $appLines) {
            foreach ($line in $appLines) {
                if ([string]::IsNullOrWhiteSpace($line)) { continue }
                $ac = $line -split ',\s*'
                if ($ac.Count -ge 3) {
                    $gpuProcs += [ordered]@{
                        pid         = [int]($ac[0].Trim())
                        name        = [System.IO.Path]::GetFileName($ac[1].Trim())
                        gpu_mem_mb  = ConvertTo-DoubleOrNull $ac[2]
                    }
                }
            }
        }
    }

    # 4. RAPL Energy & Power metrics (Power in mW -> W, Energy in pWh)
    $energyMeters = Get-CimInstance -ClassName Win32_PerfFormattedData_PowerMeterCounter_EnergyMeter
    $pkgW = 0.0; $pkgEnergyPwh = 0.0; $raplTimeMs = 0
    $pp0W = 0.0; $pp0EnergyPwh = 0.0
    $pp1W = 0.0; $pp1EnergyPwh = 0.0
    $dramW = 0.0; $dramEnergyPwh = 0.0

    foreach ($em in $energyMeters) {
        switch ($em.Name) {
            'RAPL_Package0_PKG' {
                $pkgW = [math]::Round(([double]$em.Power) / 1000.0, 2)
                $pkgEnergyPwh = [double]$em.Energy
                $raplTimeMs = [int64]$em.Time
            }
            'RAPL_Package0_PP0' {
                $pp0W = [math]::Round(([double]$em.Power) / 1000.0, 2)
                $pp0EnergyPwh = [double]$em.Energy
            }
            'RAPL_Package0_PP1' {
                $pp1W = [math]::Round(([double]$em.Power) / 1000.0, 2)
                $pp1EnergyPwh = [double]$em.Energy
            }
            'RAPL_Package0_DRAM' {
                $dramW = [math]::Round(([double]$em.Power) / 1000.0, 2)
                $dramEnergyPwh = [double]$em.Energy
            }
        }
    }

    $powerObj = [ordered]@{
        cpu_pkg_w       = $pkgW
        cpu_pp0_w       = $pp0W
        cpu_pp1_w       = $pp1W
        dram_w          = $dramW
        pkg_energy_pwh  = $pkgEnergyPwh
        pkg_energy_wh   = [math]::Round($pkgEnergyPwh / 1e12, 4)
        pp0_energy_pwh  = $pp0EnergyPwh
        pp1_energy_pwh  = $pp1EnergyPwh
        dram_energy_pwh = $dramEnergyPwh
        rapl_time_ms    = $raplTimeMs
    }

    # 5. Top Processes
    $currProcCpu = @{}
    $procItems = @()
    $procs = Get-Process | Where-Object { $_.Id -ne 0 }
    foreach ($p in $procs) {
        $cpuSec = 0.0
        try {
            if ($null -ne $p.CPU) { $cpuSec = [double]$p.CPU }
        } catch {}
        $currProcCpu[$p.Id] = $cpuSec

        $cpuPct = $null
        if ($IncludeProcDelta -and $dtSec -gt 0.2 -and $script:prevProcCpu.ContainsKey($p.Id)) {
            $dCpu = $cpuSec - $script:prevProcCpu[$p.Id]
            if ($dCpu -ge 0) {
                $cpuPct = [math]::Round([math]::Min(100.0, ($dCpu / ($dtSec * $logicalCores)) * 100.0), 1)
            }
        }

        $memMb = [math]::Round(($p.WorkingSet64 / 1MB), 1)
        if ($memMb -ge 50 -or ($null -ne $cpuPct -and $cpuPct -ge 0.2)) {
            $procItems += [PSCustomObject]@{
                pid     = $p.Id
                name    = $p.ProcessName
                cpu_pct = $cpuPct
                cpu_s   = [math]::Round($cpuSec, 1)
                mem_mb  = $memMb
            }
        }
    }
    $script:prevProcCpu = $currProcCpu
    $script:prevSampleTime = $nowUtc

    if ($IncludeProcDelta) {
        $topProcs = $procItems | Sort-Object -Property @{Expression = { if ($null -eq $_.cpu_pct) { -1 } else { $_.cpu_pct } }; Descending = $true}, @{Expression = 'mem_mb'; Descending = $true} | Select-Object -First 8
    } else {
        $topProcs = $procItems | Sort-Object -Property mem_mb -Descending | Select-Object -First 8
    }

    $uptimeSec = if ($bootTime) { [math]::Round(((Get-Date) - $bootTime).TotalSeconds, 0) } else { [int64]($raplTimeMs / 1000) }

    return [ordered]@{
        ts        = [math]::Round(([DateTimeOffset]$nowUtc).ToUnixTimeMilliseconds() / 1000.0, 3)
        hostname  = $env:COMPUTERNAME
        uptime_s  = $uptimeSec
        cpu       = [ordered]@{
            name          = $cpuName
            logical_cores = $logicalCores
            base_freq_mhz = $baseClockMhz
            freq_mhz      = $cpuFreqMhz
            util_pct      = $cpuUtil
            temp_c        = $cpuTempC
            cores         = $coresList
        }
        mem       = [ordered]@{
            total_mb = [math]::Round($totalKb / 1024.0, 1)
            used_mb  = [math]::Round($usedKb / 1024.0, 1)
            free_mb  = [math]::Round($freeKb / 1024.0, 1)
            percent  = $memPct
        }
        gpu       = $gpuObj
        gpu_procs = @($gpuProcs)
        power     = $powerObj
        top_procs = @($topProcs)
    }
}

if ($Once) {
    $snap = Get-TelemetrySnapshot -IncludeProcDelta $false
    $json = $snap | ConvertTo-Json -Depth 6 -Compress
    Write-Output ("__TELEMETRY__:" + $json)
    exit 0
}

# Warm up process CPU baseline once
$null = Get-TelemetrySnapshot -IncludeProcDelta $false
Start-Sleep -Milliseconds 400

while ($true) {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    try {
        $snap = Get-TelemetrySnapshot -IncludeProcDelta $true
        $json = $snap | ConvertTo-Json -Depth 6 -Compress
        [Console]::Out.WriteLine("__TELEMETRY__:" + $json)
        [Console]::Out.Flush()
    } catch {
        [Console]::Error.WriteLine("Probe error: " + $_.Exception.Message)
    }
    $sw.Stop()
    $sleepMs = [math]::Max(200, $IntervalMs - [int]$sw.ElapsedMilliseconds)
    Start-Sleep -Milliseconds $sleepMs
}
