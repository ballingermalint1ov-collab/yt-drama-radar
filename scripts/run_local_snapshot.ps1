# Zero-dependency Windows PowerShell 5.1 local snapshot runner
# Mirrors cloud/scraper/yt_radar_pipeline.py identically using keyless YouTube InnerTube.

$ErrorActionPreference = "Continue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $ScriptDir
$SeedPath = Join-Path $RootDir "cloud\scraper\seed_keywords.json"
$DomesticPath = Join-Path $RootDir "cloud\scraper\domestic_pool.json"
$PoolPath = Join-Path $RootDir "data\channels_pool.json"
$DataDir = Join-Path $RootDir "data"
$SnapDir = Join-Path $DataDir "snapshots"
$ExtDir = Join-Path $RootDir "chrome-extension"

New-Item -ItemType Directory -Force -Path $DataDir, $SnapDir, $ExtDir | Out-Null

function Write-Utf8NoBom($Path, $Text) {
    $enc = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Text, $enc)
}

function Read-JsonUtf8($Path) {
    $raw = [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
    return ($raw | ConvertFrom-Json)
}

function Make-Sp($sort, $uploadDate, $duration) {
    $inner = New-Object System.Collections.Generic.List[byte]
    if ($uploadDate -gt 0) { $inner.Add(0x08); $inner.Add([byte]$uploadDate) }
    $inner.Add(0x10); $inner.Add(0x01)
    if ($duration -gt 0) { $inner.Add(0x18); $inner.Add([byte]$duration) }
    $outer = New-Object System.Collections.Generic.List[byte]
    if ($sort -gt 0) { $outer.Add(0x08); $outer.Add([byte]$sort) }
    $outer.Add(0x12); $outer.Add([byte]$inner.Count); $outer.AddRange($inner)
    return [Convert]::ToBase64String($outer.ToArray())
}

$SP_WEEK_LONG = Make-Sp 3 3 2   # >20m, week, views
$SP_WEEK_MED  = Make-Sp 3 3 3   # 4-20m, week, views
$SP_TODAY_LONG = Make-Sp 3 2 2  # >20m, today, views
$SP_TODAY_ALL  = Make-Sp 3 2 0  # today, views

function Parse-DurationSec($txt) {
    if (-not $txt) { return 0 }
    $ms = [regex]::Matches($txt, '\d+')
    if ($ms.Count -eq 3) { return ([int]$ms[0].Value * 3600 + [int]$ms[1].Value * 60 + [int]$ms[2].Value) }
    if ($ms.Count -eq 2) { return ([int]$ms[0].Value * 60 + [int]$ms[1].Value) }
    if ($ms.Count -eq 1) { return [int]$ms[0].Value }
    return 0
}

function Format-Duration($sec) {
    $s = [Math]::Max(0, [int]$sec)
    $h = [Math]::Floor($s / 3600)
    $m = [Math]::Floor(($s % 3600) / 60)
    $r = $s % 60
    if ($h -gt 0) { return ("{0}:{1:D2}:{2:D2}" -f [int]$h, [int]$m, [int]$r) }
    return ("{0}:{1:D2}" -f [int]$m, [int]$r)
}

function Format-Views($v) {
    $val = [double]$v
    if ($val -ge 100000000) { return ("{0:N2}亿" -f ($val / 100000000)) }
    if ($val -ge 10000) { return ("{0:N1}万" -f ($val / 10000)) }
    return ("{0:N0}" -f [int64]$val)
}

function Parse-ViewsText($txt) {
    if (-not $txt) { return [int64]0 }
    $clean = ($txt -replace '[,\s]', '').ToLower()
    $m = [regex]::Match($clean, '(\d+(?:\.\d+)?)(k|m|b)?')
    if (-not $m.Success) { return [int64]0 }
    $num = [double]$m.Groups[1].Value
    $suf = $m.Groups[2].Value
    if ($suf -eq 'k') { $num *= 1000 }
    elseif ($suf -eq 'm') { $num *= 1000000 }
    elseif ($suf -eq 'b') { $num *= 1000000000 }
    return [int64]$num
}

function Is-OldPubText($txt) {
    if (-not $txt) { return $false }
    $low = $txt.ToLower()
    if ($low -match 'month|year|月前|年前') { return $true }
    $mw = [regex]::Match($low, '(\d+)\s*(week|周|週)')
    if ($mw.Success -and ([int]$mw.Groups[1].Value -gt 1)) { return $true }
    $md = [regex]::Match($low, '(\d+)\s*(day|天|日)')
    if ($md.Success -and ([int]$md.Groups[1].Value -gt 9)) { return $true }
    return $false
}

function Extract-VideoRenderers($node, [System.Collections.Generic.List[object]]$list) {
    if ($null -eq $node) { return }
    if ($node -is [System.Collections.IEnumerable] -and -not ($node -is [string])) {
        foreach ($x in $node) { Extract-VideoRenderers $x $list }
        return
    }
    if ($node.PSObject -and $node.PSObject.Properties) {
        $vr = $node.PSObject.Properties["videoRenderer"]
        if ($vr -and $vr.Value) { $list.Add($vr.Value) }
        foreach ($p in $node.PSObject.Properties) {
            if ($p.Name -ne "videoRenderer" -and $p.Value -isnot [string] -and $p.Value -isnot [ValueType]) {
                Extract-VideoRenderers $p.Value $list
            }
        }
    }
}

$Headers = @{
    "User-Agent" = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    "Accept-Language" = "en-US,en;q=0.9"
    "Origin" = "https://www.youtube.com"
    "Referer" = "https://www.youtube.com/"
}

function Search-InnerTube($query, $sp, $hl, $gl, $langHint) {
    $out = @()
    $bodyObj = @{
        context = @{ client = @{ clientName = "WEB"; clientVersion = "2.20260101.00.00"; hl = $hl; gl = $gl } }
        query = $query
        params = $sp
    }
    $bodyJson = [System.Text.Encoding]::UTF8.GetBytes(($bodyObj | ConvertTo-Json -Depth 6 -Compress))
    try {
        $res = Invoke-RestMethod -Uri "https://www.youtube.com/youtubei/v1/search?prettyPrint=false" -Method Post -ContentType "application/json; charset=utf-8" -Headers $Headers -Body $bodyJson -TimeoutSec 15
        $vrs = New-Object System.Collections.Generic.List[object]
        Extract-VideoRenderers $res.contents.twoColumnSearchResultsRenderer $vrs
        foreach ($v in $vrs) {
            $vid = $v.videoId
            if (-not $vid) { continue }
            $durTxt = ""
            if ($v.lengthText -and $v.lengthText.simpleText) { $durTxt = $v.lengthText.simpleText }
            $durSec = Parse-DurationSec $durTxt
            if ($durSec -lt 600) { continue }
            $pubTxt = ""
            if ($v.publishedTimeText -and $v.publishedTimeText.simpleText) { $pubTxt = $v.publishedTimeText.simpleText }
            if (Is-OldPubText $pubTxt) { continue }
            $title = ""
            if ($v.title -and $v.title.runs) { $title = (($v.title.runs | ForEach-Object { $_.text }) -join "") }
            $viewsTxt = ""
            if ($v.viewCountText) {
                if ($v.viewCountText.simpleText) { $viewsTxt = $v.viewCountText.simpleText }
                elseif ($v.viewCountText.runs) { $viewsTxt = (($v.viewCountText.runs | ForEach-Object { $_.text }) -join "") }
            }
            $chName = ""
            $chId = ""
            if ($v.ownerText -and $v.ownerText.runs) {
                $chName = (($v.ownerText.runs | ForEach-Object { $_.text }) -join "")
                if ($v.ownerText.runs[0].navigationEndpoint.browseEndpoint.browseId) {
                    $chId = $v.ownerText.runs[0].navigationEndpoint.browseEndpoint.browseId
                }
            }
            $out += [PSCustomObject]@{
                video_id = $vid
                title = $title.Trim()
                channel_name = $chName.Trim()
                channel_id = $chId.Trim()
                duration_sec = $durSec
                views_hint = Parse-ViewsText $viewsTxt
                pub_text = $pubTxt
                lang_hint = $langHint
                discovery = "search"
            }
        }
    } catch {
        # continue politely
    }
    return $out
}

function Get-VideoDetails($vid) {
    $bodyObj = @{
        context = @{ client = @{ clientName = "WEB"; clientVersion = "2.20260101.00.00"; hl = "en"; gl = "US" } }
        videoId = $vid
    }
    $bodyJson = [System.Text.Encoding]::UTF8.GetBytes(($bodyObj | ConvertTo-Json -Depth 6 -Compress))
    try {
        $res = Invoke-RestMethod -Uri "https://www.youtube.com/youtubei/v1/player?prettyPrint=false" -Method Post -ContentType "application/json; charset=utf-8" -Headers $Headers -Body $bodyJson -TimeoutSec 12
        $vd = $res.videoDetails
        $mf = $res.microformat.playerMicroformatRenderer
        if (-not $vd -or -not $vd.videoId) { return $null }
        $pubIso = ""
        if ($mf -and $mf.publishDate) { $pubIso = $mf.publishDate }
        elseif ($mf -and $mf.uploadDate) { $pubIso = $mf.uploadDate }
        $w = 0; $h = 0
        if ($mf -and $mf.embed) {
            if ($mf.embed.width) { $w = [int]$mf.embed.width }
            if ($mf.embed.height) { $h = [int]$mf.embed.height }
        }
        if ($w -eq 0 -or $h -eq 0) {
            try {
                $oe = Invoke-RestMethod -Uri "https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v=$vid&format=json" -TimeoutSec 8
                if ($oe.width) { $w = [int]$oe.width }
                if ($oe.height) { $h = [int]$oe.height }
            } catch {}
        }
        $kw = @()
        if ($vd.keywords) { $kw = @($vd.keywords) }
        $desc = ""
        if ($vd.shortDescription) {
            $desc = $vd.shortDescription
            if ($desc.Length -gt 1200) { $desc = $desc.Substring(0, 1200) }
        }
        $views = [int64]0
        if ($vd.viewCount) { $views = [int64]$vd.viewCount }
        elseif ($mf -and $mf.viewCount) { $views = [int64]$mf.viewCount }
        $dur = 0
        if ($vd.lengthSeconds) { $dur = [int]$vd.lengthSeconds }
        return [PSCustomObject]@{
            video_id = $vid
            title = [string]$vd.title
            channel_id = [string]$vd.channelId
            channel_name = [string]$vd.author
            publish_iso = $pubIso
            view_count = $views
            duration_sec = $dur
            width = $w
            height = $h
            description = $desc
            keywords = $kw
        }
    } catch {
        return $null
    }
}

function Detect-Language($title, $desc, $chName, $hint) {
    $t = "$title $chName"
    $full = "$title $($desc.Substring(0, [Math]::Min(300, $desc.Length))) $chName"
    if ($t -match '[\u0900-\u097f]') { return "HI" }
    if ($t -match '[\u3040-\u30ff]') { return "JA" }
    if ($t -match '[\uac00-\ud7af]') { return "KO" }
    if ($t -match '[\u0e00-\u0e7f]') { return "TH" }
    if ($t -match '[\u0600-\u06ff]') { return "AR" }
    if ($t -match '[\u4e00-\u9fff]') { return "ZH" }
    if ($full -match '(?i)phim\s*ngắn|thuyết\s*minh|vietsub|[ăâđêôơưĂÂĐÊÔƠƯ]') { return "VI" }
    if ($full -match '(?i)\b(tagalog|pinagtabuyan|tinulak|bilyonaryo|mayaman|kasal|anak|asawa|kwento|mahirap|dalaga|estranghero|pinili|dukha|tagapagmana|pala|siya|nila|alam)\b') { return "TL" }
    if ($full -match '(?i)\b(drama\s*corto|miniserie|español|millonario|esposa|venganza|película)\b|[ñ¿¡]') { return "ES" }
    if ($full -match '(?i)\b(novela|bilionário|português|dublado|vingança|completo)\b|[ãõç]') { return "PT" }
    if ($full -match '(?i)\b(sub\s*indo|drama\s*pendek|miliarder|suami|istri|menikah|balas\s*dendam)\b') { return "ID" }
    if ($hint -and $hint -ne "EN" -and $title -match '(?i)\b(the|her|his|she|he|billionaire|ceo|wife|husband|revenge|full)\b') { return "EN" }
    if ($hint) { return $hint }
    return "EN"
}

function Test-ShortDrama($detail, $seedCfg, $langHint) {
    $dur = [int]$detail.duration_sec
    $w = [int]$detail.width
    $h = [int]$detail.height
    if ($dur -lt 600) { return @{ ok = $false; score = -99 } }
    if ($w -gt 0 -and $h -gt 0 -and $w -le $h) { return @{ ok = $false; score = -99 } }

    $title = [string]$detail.title
    $tLow = $title.ToLower()
    $kwStr = ($detail.keywords -join " ")
    $descPart = $detail.description.Substring(0, [Math]::Min(400, $detail.description.Length))
    $combined = "$title $($detail.channel_name) $kwStr $descPart".ToLower()

    $titleAndCh = "$title $($detail.channel_name)".ToLower()
    foreach ($pat in $seedCfg.noise_exclude_patterns) {
        if ($titleAndCh -match "(?i)$pat") { return @{ ok = $false; score = -50 } }
        if ($pat.StartsWith("\b(telugu|") -and ($combined -match "(?i)$pat")) { return @{ ok = $false; score = -50 } }
    }

    $score = 0
    foreach ($pat in $seedCfg.short_drama_boost_patterns) {
        if ($tLow -match "(?i)$pat") { $score += 3 }
        elseif ($combined -match "(?i)$pat") { $score += 1 }
    }
    if ($dur -gt 14400) { $score -= 2 }
    if ($dur -ge 600 -and $dur -le 10800) { $score += 1 }
    if ($langHint -in @("ZH","ES","PT","ID","TH","JA","KO","VI") -and $score -ge 1) { $score += 1 }
    return @{ ok = ($score -ge 3); score = $score }
}

function Classify-Genres($detail, $seedCfg) {
    $scores = @{}
    $title = [string]$detail.title
    $kw = ($detail.keywords -join " ")
    $desc = $detail.description.Substring(0, [Math]::Min(500, $detail.description.Length))
    $tLow = $title.ToLower(); $kwLow = $kw.ToLower(); $dLow = $desc.ToLower()

    foreach ($prop in $seedCfg.genre_rules.PSObject.Properties) {
        $g = $prop.Name
        $pts = 0
        foreach ($pat in $prop.Value) {
            if ($pat -match '[\\\[\(\|\^\$]') {
                try {
                    if ($title -match "(?i)$pat") { $pts += 4 }
                    elseif ($kw -match "(?i)$pat") { $pts += 2 }
                    elseif ($desc -match "(?i)$pat") { $pts += 1 }
                } catch {}
            } else {
                $pLow = $pat.ToLower()
                if ($tLow.Contains($pLow)) { $pts += 4 }
                elseif ($kwLow.Contains($pLow)) { $pts += 2 }
                elseif ($dLow.Contains($pLow)) { $pts += 1 }
            }
        }
        if ($pts -gt 0) { $scores[$g] = $pts }
    }
    $ranked = @($scores.GetEnumerator() | Sort-Object @{Expression={$_.Value};Descending=$true}, @{Expression={$_.Name};Ascending=$true} | Select-Object -First 3 | ForEach-Object { $_.Name })
    if ($ranked.Count -eq 0) { return @("都市", "逆袭") }
    if ($ranked.Count -eq 1) {
        $fb = if ($ranked[0] -ne "豪门") { "豪门" } else { "逆袭" }
        return @($ranked[0], $fb)
    }
    return $ranked
}

function Build-GenreStats($items) {
    $counts = @{}
    $viewsMap = @{}
    $ranksMap = @{}
    $titlesMap = @{}
    $total = [Math]::Max(1, @($items).Count)

    foreach ($it in @($items)) {
        foreach ($g in @($it.genres)) {
            if (-not $counts.ContainsKey($g)) {
                $counts[$g] = 0; $viewsMap[$g] = [int64]0; $ranksMap[$g] = @(); $titlesMap[$g] = @()
            }
            $counts[$g]++
            $viewsMap[$g] += [int64]$it.views
            $ranksMap[$g] += [int]$it.rank
            $titlesMap[$g] += [string]$it.title
        }
    }
    $ordered = @($counts.Keys | Sort-Object @{Expression={$counts[$_]};Descending=$true}, @{Expression={$viewsMap[$_]};Descending=$true}, @{Expression={$_};Ascending=$true})
    $out = @()
    $idx = 1
    foreach ($g in $ordered) {
        $out += [PSCustomObject]@{
            rank = $idx
            genre = $g
            count = [int]$counts[$g]
            share_pct = [Math]::Round(($counts[$g] * 100.0 / $total), 1)
            total_views = [int64]$viewsMap[$g]
            total_views_display = (Format-Views $viewsMap[$g])
            drama_ranks = @($ranksMap[$g] | Select-Object -First 10)
            sample_titles = @($titlesMap[$g] | Select-Object -First 3)
        }
        $idx++
    }
    return $out
}

function Make-Top3Cards($stats, $label) {
    $medals = @("最爆火 Top 1", "第二火 Top 2", "第三火 Top 3")
    $cards = @()
    $top = @($stats | Select-Object -First 3)
    for ($i = 0; $i -lt $top.Count; $i++) {
        $r = $top[$i]
        $st = (@($r.sample_titles | Select-Object -First 2 | ForEach-Object { if ($_.Length -gt 32) { $_.Substring(0, 32) } else { $_ } }) -join " / ")
        if (-not $st) { $st = "—" }
        $cards += [PSCustomObject]@{
            rank = ($i + 1)
            badge = $medals[$i]
            genre = $r.genre
            count = $r.count
            share_pct = $r.share_pct
            total_views = $r.total_views
            total_views_display = $r.total_views_display
            drama_ranks = @($r.drama_ranks)
            summary = "${label}共上榜 $($r.count) 部（渗透率 $($r.share_pct)%），累计播放 $($r.total_views_display)，代表作：${st}。"
        }
    }
    return $cards
}

Write-Host "[1/5] Loading seed config & domestic pool..."
$seedCfg = Read-JsonUtf8 $SeedPath
$domesticPool = @(Read-JsonUtf8 $DomesticPath)
$poolData = Read-JsonUtf8 $PoolPath

$nowUtc = [DateTimeOffset]::UtcNow
$shTz = [TimeZoneInfo]::FindSystemTimeZoneById("China Standard Time")
$nowSh = [TimeZoneInfo]::ConvertTime($nowUtc, $shTz)
$dateStr = $nowSh.ToString("yyyy-MM-dd")

$candidates = @{}
$queries = @($seedCfg.search_queries)
Write-Host "[2/5] Scanning $($queries.Count) multilingual queries via keyless YouTube InnerTube..."
$qi = 0
foreach ($qObj in $queries) {
    $qi++
    foreach ($spEntry in @(
        @{ name="wl"; sp=$SP_WEEK_LONG },
        @{ name="wm"; sp=$SP_WEEK_MED },
        @{ name="tl"; sp=$SP_TODAY_LONG }
    )) {
        $rows = @(Search-InnerTube $qObj.q $spEntry.sp $qObj.hl $qObj.gl $qObj.lang_hint)
        foreach ($r in $rows) {
            $vid = $r.video_id
            if (-not $candidates.ContainsKey($vid) -or $r.views_hint -gt $candidates[$vid].views_hint) {
                $candidates[$vid] = $r
            }
        }
        Start-Sleep -Milliseconds 120
    }
    Write-Host "  [$qi/$($queries.Count)] '$($qObj.q)' -> unique candidates: $($candidates.Count)"
}

$orderedCands = @($candidates.Values | Sort-Object @{Expression={$_.views_hint};Descending=$true} | Select-Object -First 220)
Write-Host "[3/5] Verifying horizontal (w>h) + >=10m + exact publishDate for $($orderedCands.Count) candidates..."
$verified = New-Object System.Collections.Generic.List[object]
$vi = 0
foreach ($c in $orderedCands) {
    $vi++
    $det = Get-VideoDetails $c.video_id
    if (-not $det) { continue }
    if (-not $det.publish_iso) { continue }
    $pubDto = $null
    try { $pubDto = [DateTimeOffset]::Parse($det.publish_iso).ToUniversalTime() } catch { continue }
    $hoursAgo = ($nowUtc - $pubDto).TotalHours
    if ($hoursAgo -lt -2 -or $hoursAgo -gt 168.5) { continue }

    $chk = Test-ShortDrama $det $seedCfg $c.lang_hint
    if (-not $chk.ok) { continue }
    $views = [int64]$det.view_count
    if ($views -le 0) { $views = [int64]$c.views_hint }
    if ($views -le 0 -or $det.duration_sec -lt 600) { continue }

    $lang = Detect-Language $det.title $det.description $det.channel_name $c.lang_hint
    $genres = @(Classify-Genres $det $seedCfg)
    $pubSh = [TimeZoneInfo]::ConvertTime($pubDto, $shTz)
    $w = if ($det.width -gt 0) { $det.width } else { 1280 }
    $h = if ($det.height -gt 0) { $det.height } else { 720 }
    $syn = ($det.description.Substring(0, [Math]::Min(180, $det.description.Length)) -replace '\s+', ' ').Trim()

    $verified.Add([PSCustomObject]@{
        rank = 0
        video_id = $det.video_id
        url = "https://www.youtube.com/watch?v=$($det.video_id)"
        thumbnail = "https://i.ytimg.com/vi/$($det.video_id)/hqdefault.jpg"
        title = $det.title.Trim()
        channel_id = $det.channel_id
        channel_name = $det.channel_name.Trim()
        publish_date = $pubSh.ToString("yyyy-MM-dd HH:mm")
        publish_iso = $pubDto.ToString("o")
        hours_ago = [Math]::Round([Math]::Max(0.0, $hoursAgo), 1)
        language = $lang
        views = $views
        views_display = (Format-Views $views)
        duration_sec = [int]$det.duration_sec
        duration_display = (Format-Duration $det.duration_sec)
        width = $w
        height = $h
        is_horizontal = $true
        aspect_label = "${w}x${h}"
        genres = $genres
        match_score = [int]$chk.score
        discovery = $c.discovery
        synopsis = $syn
    })
    if ($vi % 40 -eq 0) { Write-Host "  verified progress: $vi/$($orderedCands.Count) -> kept $($verified.Count)" }
    Start-Sleep -Milliseconds 80
}

$allSorted = @($verified | Sort-Object @{Expression={$_.views};Descending=$true})
$top30_7d = @()
$rk = 1
foreach ($it in @($allSorted | Select-Object -First 30)) {
    $copy = $it | Select-Object *
    $copy.rank = $rk
    $top30_7d += $copy
    $rk++
}

$top30_3d_src = @($allSorted | Where-Object { $_.hours_ago -le 72.0 } | Select-Object -First 30)
$top30_3d = @()
$rk = 1
foreach ($it in $top30_3d_src) {
    $copy = $it | Select-Object *
    $copy.rank = $rk
    $top30_3d += $copy
    $rk++
}

Write-Host "[4/5] Analyzing genres, 3d vs 7d rising stars, and domestic top-3 (3d=$($top30_3d.Count), 7d=$($top30_7d.Count))..."
$stats3d = @(Build-GenreStats $top30_3d)
$stats7d = @(Build-GenreStats $top30_7d)
$top3_3d = @(Make-Top3Cards $stats3d "近3天")
$top3_7d = @(Make-Top3Cards $stats7d "近7天")

$most7 = if ($stats7d.Count -gt 0) { $stats7d[0] } else { $null }
$most3 = if ($stats3d.Count -gt 0) { $stats3d[0] } else { $null }
$overallSum = ""
if ($most7 -and $most3) {
    $overallSum = "近7天 Top $($top30_7d.Count) 榜单中「$($most7.genre)」出现最多（$($most7.count) 部，占 $($most7.share_pct)%，累计播放 $($most7.total_views_display)）；近3天 Top $($top30_3d.Count) 榜单中「$($most3.genre)」居首（$($most3.count) 部，占 $($most3.share_pct)%，累计播放 $($most3.total_views_display)）。注意每部剧支持多标签（2–3 个题材），各题材渗透率总和可超过 100%。"
}

$set3 = @($top3_3d | ForEach-Object { $_.genre })
$set7 = @($top3_7d | ForEach-Object { $_.genre })
$sameSet = (($set3 | Sort-Object) -join "|") -eq (($set7 | Sort-Object) -join "|")
$sameOrder = ($set3 -join "|") -eq ($set7 -join "|")

$map3 = @{}; foreach ($x in $stats3d) { $map3[$x.genre] = $x }
$map7 = @{}; foreach ($x in $stats7d) { $map7[$x.genre] = $x }

$rising = @()
foreach ($g in $set3) {
    if ($set7 -notcontains $g) {
        $r3 = $map3[$g]
        $r7 = if ($map7.ContainsKey($g)) { $map7[$g] } else { $null }
        $delta = [Math]::Round($r3.share_pct - $(if ($r7) { $r7.share_pct } else { 0 }), 1)
        $jump = if ($r7) { $r7.rank - $r3.rank } else { $stats7d.Count + 1 - $r3.rank }
        $reason = if ($r7) { "近3天强势闯入 Top $($r3.rank)（占 $($r3.share_pct)%），相比7天榜第 $($r7.rank) 名飙升 $jump 位！" } else { "近3天强势闯入 Top $($r3.rank)（占 $($r3.share_pct)%），7天主榜尚未上榜，属典型新冒头爆点！" }
        $rising += [PSCustomObject]@{
            genre = $g; tier = "新晋前三黑马"
            rank_3d = $r3.rank; rank_7d = $(if ($r7) { $r7.rank } else { $null }); rank_jump = $jump
            share_3d = $r3.share_pct; share_7d = $(if ($r7) { $r7.share_pct } else { 0 }); delta_share_pct = $delta
            count_3d = $r3.count; count_7d = $(if ($r7) { $r7.count } else { 0 }); reason = $reason
        }
    }
}
if ($rising.Count -lt 3) {
    $cands = @()
    foreach ($r3 in @($stats3d | Select-Object -First 10)) {
        $g = $r3.genre
        if (@($rising | Where-Object { $_.genre -eq $g }).Count -gt 0) { continue }
        $r7 = if ($map7.ContainsKey($g)) { $map7[$g] } else { $null }
        $delta = [Math]::Round($r3.share_pct - $(if ($r7) { $r7.share_pct } else { 0 }), 1)
        $jump = if ($r7) { $r7.rank - $r3.rank } else { 5 }
        if ($delta -ge 4.0 -or $jump -ge 2) {
            $cands += [PSCustomObject]@{ delta = $delta; jump = $jump; r3 = $r3; r7 = $r7 }
        }
    }
    foreach ($cd in @($cands | Sort-Object @{Expression={$_.delta};Descending=$true}, @{Expression={$_.jump};Descending=$true} | Select-Object -First (3 - $rising.Count))) {
        $rising += [PSCustomObject]@{
            genre = $cd.r3.genre; tier = "增速飙升题材"
            rank_3d = $cd.r3.rank; rank_7d = $(if ($cd.r7) { $cd.r7.rank } else { $null }); rank_jump = $cd.jump
            share_3d = $cd.r3.share_pct; share_7d = $(if ($cd.r7) { $cd.r7.share_pct } else { 0 }); delta_share_pct = $cd.delta
            count_3d = $cd.r3.count; count_7d = $(if ($cd.r7) { $cd.r7.count } else { 0 })
            reason = "近3天占比 $($cd.r3.share_pct)%（较7天提升 +$($cd.delta)%），排名由第 $(if ($cd.r7) { $cd.r7.rank } else { '—' }) 跃升至第 $($cd.r3.rank)。"
        }
    }
}

$cooling = @()
foreach ($g in $set7) {
    if ($set3 -notcontains $g) {
        $cooling += [PSCustomObject]@{
            genre = $g; rank_7d = $map7[$g].rank
            rank_3d = $(if ($map3.ContainsKey($g)) { $map3[$g].rank } else { $null })
            share_7d = $map7[$g].share_pct
            share_3d = $(if ($map3.ContainsKey($g)) { $map3[$g].share_pct } else { 0 })
        }
    }
}

$verdict = ""
if ($sameSet) {
    if ($sameOrder) {
        $verdict = "是同一批爆火题材，且前三顺位完全一致（$($set3 -join ' → ')）。说明本周头部情绪需求稳固，建议围绕三大题材加码欧美横屏产能；" + $(if ($rising.Count -gt 0) { "同时重点盯防中腰部增速题材「$($rising[0].genre)」。" } else { "暂无明显黑马取代头部。" })
    } else {
        $verdict = "是同一批爆火题材（集合均为 $($set7 -join ' / ')），但内部名次已洗牌：近7天为 $($set7 -join ' → ')，近3天变为 $($set3 -join ' → ')。「$($set3[0])」正在近3天抢占第一热度。"
    }
} else {
    $newNames = @($rising | Where-Object { $_.tier -eq "新晋前三黑马" } | ForEach-Object { $_.genre })
    $dropNames = @($cooling | ForEach-Object { $_.genre })
    $verdict = "不是同一批爆火题材！近7天前三为「$($set7 -join ' / ')」，近3天前三洗牌为「$($set3 -join ' / ')」。后起之秀为「$($newNames -join '、')」，挤下了7天主榜中的「$($dropNames -join '、')」。建议重点抢抓新晋黑马题材窗口！"
}

# Domestic Top 3 x 15 (5 hongguo + 5 hema + 5 douyin = 45 unique)
$platforms = @("红果短剧", "河马剧场", "抖音")
$usedTitles = New-Object 'System.Collections.Generic.HashSet[string]'
$domGroups = @()
$basisGenres = if ($set7.Count -ge 3) { @($set7 | Select-Object -First 3) } else { @($set3 | Select-Object -First 3) }

$grIdx = 1
foreach ($tg in $basisGenres) {
    $selected = @()
    $pCounts = [ordered]@{ "红果短剧" = 0; "河马剧场" = 0; "抖音" = 0 }
    foreach ($plat in $platforms) {
        $exact = @($domesticPool | Where-Object { $_.platform -eq $plat -and -not $usedTitles.Contains($_.title) -and (@($_.genres) -contains $tg) } | Sort-Object @{Expression={if (@($_.genres)[0] -eq $tg) {0} else {1}};Ascending=$true}, @{Expression={[int]$_.heat_score};Descending=$true})
        $picks = @($exact | Select-Object -First 5)
        if ($picks.Count -lt 5) {
            $pickedTitles = @($picks | ForEach-Object { $_.title })
            $rel = @($domesticPool | Where-Object { $_.platform -eq $plat -and -not $usedTitles.Contains($_.title) -and ($pickedTitles -notcontains $_.title) } | Sort-Object @{Expression={[int]$_.heat_score};Descending=$true})
            $picks += @($rel | Select-Object -First (5 - $picks.Count))
        }
        foreach ($item in $picks) {
            [void]$usedTitles.Add([string]$item.title)
            $selected += $item
            $pCounts[$plat]++
        }
    }
    $domGroups += [PSCustomObject]@{
        genre_rank = $grIdx
        genre = $tg
        target_count = 15
        actual_count = $selected.Count
        platform_split = $pCounts
        dramas = $selected
    }
    $grIdx++
}

# Update channel pool
$chMap = @{}
foreach ($ch in @($poolData.channels)) {
    if ($ch.channel_id) { $chMap[$ch.channel_id] = $ch }
}
foreach ($it in $allSorted) {
    if (-not $it.channel_id) { continue }
    if ($chMap.ContainsKey($it.channel_id)) {
        $chMap[$it.channel_id].hits = ([int]$chMap[$it.channel_id].hits + 1)
        $chMap[$it.channel_id].last_seen = $dateStr
    } else {
        $chMap[$it.channel_id] = [PSCustomObject]@{
            channel_id = $it.channel_id
            channel_name = $it.channel_name
            language = $it.language
            discovered_at = $dateStr
            last_seen = $dateStr
            hits = 1
        }
    }
}
$newPoolList = @($chMap.Values | Sort-Object @{Expression={[int]$_.hits};Descending=$true}, @{Expression={$_.last_seen};Descending=$true} | Select-Object -First 250)
$newPool = [PSCustomObject]@{ updated_at = $nowSh.ToString("yyyy-MM-dd HH:mm:ss"); channels = $newPoolList }

$report = [PSCustomObject]@{
    meta = [PSCustomObject]@{
        date = $dateStr
        generated_at = $nowSh.ToString("yyyy-MM-dd HH:mm:ss")
        timezone = "Asia/Shanghai"
        data_mode = "local_live"
        engine = "YouTube InnerTube Keyless (No API Quota)"
        min_duration_sec = 600
        orientation = "horizontal (width > height)"
        candidates_scanned = $candidates.Count
        verified_total = $allSorted.Count
        channel_pool_size = $newPoolList.Count
        source_summary = "面向 YouTube 全网公开频道 $($queries.Count) 组多语种关键词矩阵实时抓取，严格过滤 >=10 分钟横屏（width>height）短剧。"
    }
    yt_top30_3d = $top30_3d
    yt_top30_7d = $top30_7d
    genre_analysis = [PSCustomObject]@{
        overall_summary = $overallSum
        most_frequent_7d = $(if ($most7) { $most7.genre } else { "" })
        most_frequent_3d = $(if ($most3) { $most3.genre } else { "" })
        top3_3d = $top3_3d
        top3_7d = $top3_7d
        all_stats_3d = $stats3d
        all_stats_7d = $stats7d
    }
    trend_comparison = [PSCustomObject]@{
        is_same_batch = $sameSet
        exact_order_match = $sameOrder
        top3_3d_names = $set3
        top3_7d_names = $set7
        verdict = $verdict
        rising_stars = $rising
        cooling_genres = $cooling
    }
    domestic_top3_adaptation = [PSCustomObject]@{
        basis = "基于 YouTube 近 7 天（主盘）最爆火前三题材匹配国内红果短剧 / 河马剧场 / 抖音高热爆剧"
        total_dramas = (@($domGroups | ForEach-Object { $_.actual_count }) | Measure-Object -Sum).Sum
        groups = $domGroups
    }
}

Write-Host "[5/5] Writing JSON & Markdown outputs..."
$reportJson = $report | ConvertTo-Json -Depth 12
Write-Utf8NoBom (Join-Path $DataDir "latest_report.json") $reportJson
Write-Utf8NoBom (Join-Path $SnapDir "$dateStr.json") $reportJson
Write-Utf8NoBom (Join-Path $ExtDir "fallback_report.json") $reportJson
Write-Utf8NoBom $PoolPath ($newPool | ConvertTo-Json -Depth 6)

$snapDates = @(Get-ChildItem $SnapDir -Filter "*.json" | Where-Object { $_.BaseName -match '^\d{4}-\d{2}-\d{2}$' } | Sort-Object Name -Descending | Select-Object -First 60 -ExpandProperty BaseName)
$histIdx = [PSCustomObject]@{ updated_at = $nowSh.ToString("yyyy-MM-dd HH:mm:ss"); dates = $snapDates; latest = $dateStr }
Write-Utf8NoBom (Join-Path $DataDir "history_index.json") ($histIdx | ConvertTo-Json -Depth 5)

# Markdown summary
$md = New-Object System.Collections.Generic.List[string]
$md.Add("# YouTube 横屏短剧每日情报雷达 · $dateStr")
$md.Add("")
$md.Add("- 生成时间：$($report.meta.generated_at)（北京时间）")
$md.Add("- 筛选口径：全频道公开搜索 | 横屏 (width>height) | 时长 >= 10 分钟 | 免 API 配额")
$md.Add("- 覆盖数量：近 3 天 **$($top30_3d.Count)** 部 / 近 7 天 **$($top30_7d.Count)** 部 | 沉淀频道池 **$($newPoolList.Count)** 个")
$md.Add("")
$md.Add("## 一、近 3 天 vs 近 7 天爆火题材对比")
$md.Add("- 是否为同一批：$(if ($sameSet) { '是' } else { '否（已洗牌）' })")
$md.Add("- 结论：$verdict")
$md.Add("")
$md.Add("## 二、题材分类与 Top 3 总结")
$md.Add($overallSum)
$md.Add("")
$md.Add("### 近 3 天最爆火 Top 3")
foreach ($c in $top3_3d) { $md.Add("- **$($c.badge)：$($c.genre)** — $($c.summary)") }
$md.Add("")
$md.Add("### 近 7 天最爆火 Top 3")
foreach ($c in $top3_7d) { $md.Add("- **$($c.badge)：$($c.genre)** — $($c.summary)") }
Write-Utf8NoBom (Join-Path $DataDir "latest_report.md") ($md -join "`n")

Write-Host "DONE! 3d=$($top30_3d.Count) | 7d=$($top30_7d.Count) | pool=$($newPoolList.Count) | domestic=$($report.domestic_top3_adaptation.total_dramas) | Top3(3d)=$($set3 -join ',') | Top3(7d)=$($set7 -join ',') | Same=$sameSet"
