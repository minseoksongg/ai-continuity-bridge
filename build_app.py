"""Build standalone Windows desktop executable AIContinuityBridge.exe via PyInstaller."""
from __future__ import annotations

import hashlib
import pathlib
import shutil
import struct
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from scripts.generate_icons import write_png


def recycle_path(target: pathlib.Path) -> None:
    """Move disposable build artifacts to Windows Recycle Bin instead of forced deletion."""
    if not target.exists():
        return
    tachyon_root = pathlib.Path("C:/Dev/a1tudio")
    if (tachyon_root / "core" / "win_recycle.py").is_file():
        if str(tachyon_root) not in sys.path:
            sys.path.insert(0, str(tachyon_root))
        from core.win_recycle import recycle_path as _win_recycle  # type: ignore

        _win_recycle(target)
        return
    # Fallback via Shell.Application Namespace(10) Recycle Bin
    ps = (
        f"$sh = New-Object -ComObject Shell.Application; "
        f"$rb = $sh.Namespace(10); "
        f"$rb.MoveHere('{str(target)}', 0x14); Start-Sleep -Milliseconds 300"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=False)


def build_multi_res_ico(ico_path: pathlib.Path) -> None:
    """Create a crisp multi-resolution (16, 32, 48, 256) Windows .ico file."""
    sizes = (16, 32, 48, 256)
    png_blobs: list[tuple[int, bytes]] = []
    with tempfile.TemporaryDirectory() as td:
        tdir = pathlib.Path(td)
        for sz in sizes:
            p = tdir / f"icon-{sz}.png"
            write_png(p, sz)
            png_blobs.append((sz, p.read_bytes()))

    header = struct.pack("<HHH", 0, 1, len(png_blobs))
    offset = 6 + 16 * len(png_blobs)
    entries = bytearray()
    payload = bytearray()
    for sz, blob in png_blobs:
        dim_byte = 0 if sz >= 256 else sz
        entries.extend(
            struct.pack("<BBBBHHII", dim_byte, dim_byte, 0, 0, 1, 32, len(blob), offset)
        )
        payload.extend(blob)
        offset += len(blob)

    ico_path.write_bytes(header + bytes(entries) + bytes(payload))
    print(f"Generated {ico_path} ({ico_path.stat().st_size:,} bytes)")


def main() -> int:
    app_name = "AIContinuityBridge"
    ico_path = ROOT / "app.ico"
    build_multi_res_ico(ico_path)

    # Recycle obsolete verify_e2e.py test script so repository holds zero test code
    old_test = ROOT / "scripts" / "verify_e2e.py"
    if old_test.is_file():
        recycle_path(old_test)

    dist_dir = ROOT / "dist"
    work_dir = ROOT / "build"
    spec_file = ROOT / f"{app_name}.spec"
    target_exe = ROOT / f"{app_name}.exe"

    for p in (dist_dir, work_dir, spec_file):
        if p.exists():
            recycle_path(p)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        app_name,
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(work_dir),
        "--specpath",
        str(ROOT),
        "--paths",
        str(ROOT),
        "--icon",
        str(ico_path),
        "--collect-all",
        "webview",
        "--collect-all",
        "pythonnet",
        "--collect-all",
        "clr_loader",
        "--add-data",
        f"{ROOT / 'daemon' / 'static'};daemon/static",
        "--add-data",
        f"{ico_path};.",
        str(ROOT / "app.py"),
    ]

    print("Running PyInstaller packaging...")
    res = subprocess.run(cmd, cwd=str(ROOT))
    if res.returncode != 0:
        print(f"PyInstaller failed with exit code {res.returncode}")
        return res.returncode

    built_exe = dist_dir / f"{app_name}.exe"
    if not built_exe.is_file():
        print("Expected built .exe missing!")
        return 1

    if target_exe.is_file():
        subprocess.run(
            ["taskkill", "/f", "/im", target_exe.name],
            capture_output=True,
        )
        time.sleep(0.8)
        recycle_path(target_exe)

    shutil.copy2(built_exe, target_exe)
    recycle_path(dist_dir)
    recycle_path(work_dir)
    recycle_path(spec_file)

    size = target_exe.stat().st_size
    sha = hashlib.sha256(target_exe.read_bytes()).hexdigest()
    print(f"BUILD_OK: {target_exe}")
    print(f"EXE_BYTES: {size}")
    print(f"EXE_SHA256: {sha}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
