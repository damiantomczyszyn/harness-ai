#!/usr/bin/env python3
"""Offline VSIX packager dla rozszerzenia VS Code harness-ai (100% Python stdlib, ZERO npm/vsce).

Tworzy standardowy pakiet OPC (.vsix), który można zainstalować bezpośrednio w VS Code:
    code --install-extension vscode-extension/dist/harness-ai-vscode-4.3.0.vsix --force
albo w VS Code: Extensions -> ... -> Install from VSIX...
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

EXT_DIR = Path(__file__).resolve().parent
INCLUDE_FILES = (
    "package.json",
    "extension.js",
    "command_builder.js",
    "review_engine.js",
    "native/cdp_client.js",
    "native/sandbox.js",
    "native/agent_runner.js",
    "README.md",
    "media/icon.svg",
)

CONTENT_TYPES_XML = """<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension=".json" ContentType="application/json" />
  <Default Extension=".js" ContentType="application/javascript" />
  <Default Extension=".md" ContentType="text/markdown" />
  <Default Extension=".svg" ContentType="image/svg+xml" />
  <Default Extension=".vsixmanifest" ContentType="text/xml" />
</Types>
"""


def render_manifest(pkg: dict) -> str:
    ext_id = escape(str(pkg["name"]))
    publisher = escape(str(pkg["publisher"]))
    version = escape(str(pkg["version"]))
    display = escape(str(pkg.get("displayName", ext_id)))
    desc = escape(str(pkg.get("description", "")))
    engine = escape(str((pkg.get("engines") or {}).get("vscode", "^1.85.0")))
    categories = escape(",".join(pkg.get("categories") or ["Other"]))
    return f"""<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011">
  <Metadata>
    <Identity Language="en-US" Id="{ext_id}" Version="{version}" Publisher="{publisher}" />
    <DisplayName>{display}</DisplayName>
    <Description xml:space="preserve">{desc}</Description>
    <Categories>{categories}</Categories>
    <Properties>
      <Property Id="Microsoft.VisualStudio.Code.Engine" Value="{engine}" />
      <Property Id="Microsoft.VisualStudio.Code.ExtensionDependencies" Value="" />
      <Property Id="Microsoft.VisualStudio.Code.ExtensionPack" Value="" />
      <Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="ui,workspace" />
    </Properties>
  </Metadata>
  <Installation>
    <InstallationTarget Id="Microsoft.VisualStudio.Code" />
  </Installation>
  <Dependencies />
  <Assets>
    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true" />
    <Asset Type="Microsoft.VisualStudio.Services.Content.Details" Path="extension/README.md" Addressable="true" />
  </Assets>
</PackageManifest>
"""


def build_vsix(ext_dir: Path = EXT_DIR, out_path: Path | None = None) -> Path:
    pkg_path = ext_dir / "package.json"
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    for rel in INCLUDE_FILES:
        if not (ext_dir / rel).is_file():
            raise FileNotFoundError(f"Brak wymaganego pliku rozszerzenia: {ext_dir / rel}")

    if out_path is None:
        out_path = ext_dir / "dist" / f"{pkg['name']}-{pkg['version']}.vsix"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES_XML)
        zf.writestr("extension.vsixmanifest", render_manifest(pkg))
        for rel in INCLUDE_FILES:
            zf.write(ext_dir / rel, arcname=f"extension/{rel}")
    return out_path


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Buduje lokalny pakiet .vsix rozszerzenia VS Code bez npm/vsce.")
    p.add_argument("--out", type=Path, default=None, help="Docelowa ścieżka pliku .vsix")
    args = p.parse_args(argv)
    out = build_vsix(EXT_DIR, args.out)
    print(f"[VSIX] Zbudowano pakiet ({out.stat().st_size} B): {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
