"""Creates a Windows Desktop shortcut (.lnk) carrying the store name and shop logo."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from config_loader import BASE_DIR, load_settings
from product_images import ensure_shop_logo_files


def _sanitize_filename(name: str) -> str:
    invalid = '<>:"/\\|?*'
    cleaned = "".join("_" if ch in invalid else ch for ch in name).strip()
    return cleaned or "Buffet POS"


def build_shortcut_spec(desktop_dir: Path | None = None) -> dict[str, str]:
    """Compute shortcut path, target pythonw executable, launcher script, and icon path."""
    settings = load_settings()
    ico_path, _ = ensure_shop_logo_files()
    custom_icon = settings.get("project_icon_path")
    if custom_icon:
        cand = Path(custom_icon)
        if not cand.is_absolute():
            cand = BASE_DIR / cand
        if cand.is_file():
            ico_path = cand

    desktop = desktop_dir or (Path.home() / "Desktop")
    shortcut_name = _sanitize_filename(settings.get("project_name", "Buffet POS"))
    lnk_path = desktop / f"{shortcut_name}.lnk"

    py_exe = Path(sys.executable)
    pythonw = py_exe.with_name("pythonw.exe")
    target_exe = str(pythonw if pythonw.is_file() else py_exe)

    return {
        "lnk_path": str(lnk_path),
        "target_exe": target_exe,
        "arguments": f'"{BASE_DIR / "launch_pos.pyw"}"',
        "working_dir": str(BASE_DIR),
        "icon_path": str(ico_path),
        "description": settings.get("project_name", "Buffet POS"),
    }


def create_desktop_shortcut(desktop_dir: Path | None = None) -> Path:
    """Create the Windows Desktop shortcut via WScript.Shell."""
    if os.name != "nt":
        raise RuntimeError("Desktop .lnk shortcut creation is supported on Windows only.")

    spec = build_shortcut_spec(desktop_dir=desktop_dir)
    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{spec['lnk_path']}'); "
        f"$sc.TargetPath = '{spec['target_exe']}'; "
        f"$sc.Arguments = '{spec['arguments'].replace(chr(39), chr(39)*2)}'; "
        f"$sc.WorkingDirectory = '{spec['working_dir']}'; "
        f"$sc.IconLocation = '{spec['icon_path']},0'; "
        f"$sc.Description = '{spec['description'].replace(chr(39), chr(39)*2)}'; "
        "$sc.Save()"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
        check=True,
    )
    return Path(spec["lnk_path"])


if __name__ == "__main__":
    created = create_desktop_shortcut()
    print(f"Created desktop shortcut: {created}")
