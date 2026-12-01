#Requires -Version 7
<#
.SYNOPSIS
    Pre-seed the embedding model into the copilot-kb-models volume using the host's network and certificate store.
.DESCRIPTION
    Behind a TLS-inspecting corporate proxy the container cannot download from huggingface.co. This downloads the
    model files with curl (which uses the OS trust store) and copies them into the volume in the Hugging Face cache
    layout fastembed reads. Safe to re-run. Only needed when the API reports embeddings "unavailable".
#>
$ErrorActionPreference = 'Stop'
$repo = 'Qdrant/bge-small-en-v1.5-onnx-Q' # what fastembed maps BAAI/bge-small-en-v1.5 to
$rev = 'aa8f8b060edb00e03bfdd08813a2949946c8ba55'
$files = 'config.json', 'model_optimized.onnx', 'special_tokens_map.json', 'tokenizer.json', 'tokenizer_config.json'

$root = Join-Path ([IO.Path]::GetTempPath()) "kb-model-$([guid]::NewGuid().ToString('N'))"
$model = Join-Path $root "models--$($repo -replace '/', '--')"
$snap = Join-Path $model "snapshots/$rev"
New-Item -ItemType Directory -Force $snap, (Join-Path $model 'refs') | Out-Null
try {
    Set-Content (Join-Path $model 'refs/main') $rev -NoNewline
    foreach ($f in $files) {
        curl.exe -fsSL --ssl-no-revoke "https://huggingface.co/$repo/resolve/$rev/$f" -o (Join-Path $snap $f)
        if ($LASTEXITCODE) { throw "download failed: $f" }
    }
    docker volume create copilot-kb-models | Out-Null
    docker run --rm -u root -v "${root}:/src:ro" -v copilot-kb-models:/data/models copilot-kb-api:latest `
        sh -c 'cp -r /src/. /data/models/ && chown -R kb /data/models'
    if ($LASTEXITCODE) { throw 'copy into volume failed' }
    Write-Host 'Model seeded. The API loads it within a minute.'
}
finally {
    Remove-Item -Recurse -Force $root -ErrorAction SilentlyContinue
}
