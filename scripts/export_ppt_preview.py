"""Export every slide of a PPTX file to high-res PNGs via Windows PowerPoint COM."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PPTX = ROOT / "docs" / "course" / "开源社区实践作业-任务三-答辩PPT-优化v3.pptx"
DEFAULT_OUT = ROOT / "docs" / "course" / "ppt_assets_v3" / "rendered_slides"


def export_slides(pptx_path: Path = DEFAULT_PPTX, out_dir: Path = DEFAULT_OUT) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.png"):
        old.unlink()

    ps_script = f"""
$ErrorActionPreference = 'Stop'
$ppt = New-Object -ComObject PowerPoint.Application
try {{
    $pres = $ppt.Presentations.Open('{str(pptx_path.resolve())}', $true, $false, $false)
    try {{
        $i = 1
        foreach ($slide in $pres.Slides) {{
            $outFile = Join-Path '{str(out_dir.resolve())}' ("slide_" + $i.ToString("00") + ".png")
            $slide.Export($outFile, "PNG", 1920, 1080)
            $i++
        }}
        Write-Output ("EXPORTED:" + ($i - 1))
    }} finally {{
        $pres.Close()
    }}
}} finally {{
    $ppt.Quit()
    [System.Runtime.Interopservices.Marshal]::ReleaseComObject($ppt) | Out-Null
}}
"""
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        check=True,
    )
    print(res.stdout.strip())
    return sorted(out_dir.glob("slide_*.png"))


if __name__ == "__main__":
    p = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PPTX
    o = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_OUT
    files = export_slides(p, o)
    print(f"Exported {len(files)} slides to {o}")
