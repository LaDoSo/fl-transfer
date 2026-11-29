"""Build standalone .app ZIPs on Windows, Linux or macOS with Python 3.13+ and Zig 0.15.2."""
from __future__ import annotations

import argparse
import hashlib
import os
import plistlib
import runpy
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
APP = "FL Transfer"
MIN_MACOS = "14.0"
PYTHON_RELEASE = "3.13.18"
PYTHON_SERIES = "3.13"
BUILD_TAG = "20261124"
PYOBJC = "12.2.2"
RUNTIMES = {
    "arm64": ("aarch64", "296f0903cccda15a5c9d3d8393cd2204718aeffd9b095a00f812d75c7b1c0967"),
    "x86_64": ("x86_64", "bb16e167ec9e38368118ce3e43ba2c7852fea2cdba16e1852555a8997747f78a"),
}
PYOBJC_PACKAGES = ["pyobjc-core"] + [f"pyobjc-framework-{name}" for name in
                                     ("ApplicationServices", "AVFoundation", "Cocoa", "CoreAudio",
                                      "CoreMedia", "CoreText", "Quartz")]
TKDND_RELEASE = "https://github.com/petasis/tkdnd/releases/download/tkdnd-release-test-v2.9.5"
TKDND_INTEL = "tkdnd-2.9.5-macOS-tcl9.0-x86_64-x64-14.2.1.tgz"
TKDND_INTEL_HASH = "156491344752f9f91601fc873a0f5803f866f17decb86c62fb65af0a6bd8a0dc"
LICENSES = {
    "Tcl.txt": ("tcltk/tcl/core-9-0-4", "c0a69a2bfd757361ec7e6143973b103c90409316b49e9c88db26ad6388e79f16"),
    "Tk.txt": ("tcltk/tk/core-9-0-4", "2cde822b93ca16ae535c954b7dfe658b4ad10df2a193628d1b358f1765e8b198"),
    "TkDND.txt": ("petasis/tkdnd/tkdnd-release-test-v2.9.5",
                  "86501f2f0b7dc0ade34deef0cfba930286ec28a12c63949c7417ef53f01aae88"),
}


def sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def fetch(url: str, path: Path, digest: str) -> Path:
    if path.is_file() and sha256(path) == digest:
        return path
    print(f"Downloading {path.name}", flush=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        download = Path(file.name)
        try:
            with urlopen(url, timeout=60) as response:
                shutil.copyfileobj(response, file)
        except BaseException:
            file.close()
            download.unlink(missing_ok=True)
            raise
    try:
        if sha256(download) != digest:
            raise ValueError(f"SHA-256 mismatch for {path.name}")
        download.replace(path)
    finally:
        download.unlink(missing_ok=True)
    return path


def runtime(arch: str, cache: Path) -> Path:
    target, digest = RUNTIMES[arch]
    asset = f"cpython-{PYTHON_RELEASE}%2B{BUILD_TAG}-{target}-apple-darwin-install_only_stripped.tar.gz"
    url = f"https://github.com/astral-sh/python-build-standalone/releases/download/{BUILD_TAG}/{asset}"
    return fetch(url, cache / f"runtime-{arch}.tar.gz", digest)


def pyobjc_wheels(cache: Path) -> list[Path]:
    folder = cache / "wheels"
    folder.mkdir(exist_ok=True)
    for package in PYOBJC_PACKAGES:
        prefix = package.lower().replace("-", "_")
        if not list(folder.glob(f"{prefix}-{PYOBJC}-cp313-*universal2.whl")):
            subprocess.run([sys.executable, "-m", "pip", "download", "--dest", str(folder),
                            "--platform", "macosx_11_0_arm64", "--python-version", PYTHON_SERIES,
                            "--only-binary=:all:", "--no-deps",
                            *[f"{name}=={PYOBJC}" for name in PYOBJC_PACKAGES]], check=True)
            break
    return [next(folder.glob(f"{name.lower().replace('-', '_')}-{PYOBJC}-cp313-*universal2.whl"))
            for name in PYOBJC_PACKAGES]


def is_runtime_file(member: tarfile.TarInfo) -> bool:
    if not member.isfile() or not member.name.startswith("python/lib/"):
        return False
    relative = Path(member.name).parts[2:]
    if relative[0] == f"python{PYTHON_SERIES}" and relative[1].startswith(
            ("config-", "ensurepip", "idlelib", "site-packages", "test", "turtledemo")):
        return False
    return Path(member.name).suffix not in (".a", ".pc", ".pyc")


def install_runtime(archive: Path, resources: Path, headers: Path, wheels: list[Path]) -> Path:
    with tarfile.open(archive) as tar:
        tar.extractall(resources, members=[m for m in tar.getmembers() if is_runtime_file(m)], filter="data")
        tar.extractall(headers, members=[m for m in tar.getmembers()
                                         if m.isfile() and m.name.startswith("python/include/")], filter="data")
    library = resources / "python" / "lib"
    packages = library / f"python{PYTHON_SERIES}" / "site-packages"
    for wheel in wheels:
        with ZipFile(wheel) as package:
            files = [name for name in package.namelist()
                     if not name.startswith("PyObjCTest/") and ".dSYM/" not in name]
            package.extractall(packages, members=files)
    for required in (f"libpython{PYTHON_SERIES}.dylib", "tcl9.0/init.tcl", "tk9.0/tk.tcl"):
        if not (library / required).is_file():
            raise ValueError(f"Python runtime is missing {required}")
    return library / f"libpython{PYTHON_SERIES}.dylib"


def install_dnd(resources: Path, arch: str, cache: Path) -> None:
    vendor = ROOT / "vendor"
    source = vendor / "tkinterdnd2"
    package = resources / "vendor" / "tkinterdnd2"
    package.mkdir(parents=True)
    for path in source.glob("*.py"):
        shutil.copyfile(path, package / path.name)
    tkdnd = package / "tkdnd"
    if arch == "arm64":
        shutil.copytree(source / "tkdnd" / "osx-arm64-tcl9", tkdnd / "osx-arm64-tcl9")
    else:
        asset = fetch(f"{TKDND_RELEASE}/{TKDND_INTEL}", cache / "tkdnd-x86_64-tcl9.tgz", TKDND_INTEL_HASH)
        destination = tkdnd / "osx-x64-tcl9"
        destination.mkdir(parents=True)
        with tarfile.open(asset) as archive:
            for member in archive:
                if member.isfile():
                    (destination / Path(member.name).name).write_bytes(archive.extractfile(member).read())
    license_file = vendor / "tkinterdnd2-0.7.0.dist-info" / "licenses" / "LICENSE"
    shutil.copyfile(license_file, package / "LICENSE")


def write_info(contents: Path, version: str) -> None:
    info = {
        "CFBundleDevelopmentRegion": "zh_CN",
        "CFBundleName": APP,
        "CFBundleDisplayName": APP,
        "CFBundleExecutable": APP,
        "CFBundleIdentifier": "com.ladoso.fltransfer",
        "CFBundleShortVersionString": version,
        "CFBundleVersion": version,
        "CFBundlePackageType": "APPL",
        "CFBundleIconFile": "FLTransfer.icns",
        "CFBundleDocumentTypes": [{"CFBundleTypeName": "FL Studio Project", "CFBundleTypeExtensions": ["flp"],
                                   "CFBundleTypeRole": "Viewer", "LSHandlerRank": "Alternate"}],
        "LSMinimumSystemVersion": MIN_MACOS,
        "NSHighResolutionCapable": True,
    }
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    icon = (HERE / "icon.png").read_bytes()
    if struct.unpack_from(">II", icon, 16) != (256, 256):
        raise ValueError("icon.png must be 256 × 256 px")
    icns = struct.pack(">4sI4sI", b"icns", len(icon) + 16, b"ic08", len(icon) + 8) + icon
    (contents / "Resources" / "FLTransfer.icns").write_bytes(icns)


def install_notices(resources: Path, cache: Path) -> None:
    licenses = resources / "Licenses"
    licenses.mkdir()
    cached = cache / "licenses"
    cached.mkdir(exist_ok=True)
    shutil.copyfile(HERE / "THIRD_PARTY_MAC.txt", licenses / "Notices.txt")
    for name, (ref, digest) in LICENSES.items():
        source = fetch(f"https://raw.githubusercontent.com/{ref}/license.terms", cached / name, digest)
        shutil.copyfile(source, licenses / name)


def zip_app(app: Path, output: Path) -> None:
    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(app.rglob("*")):
            if path.is_file():
                name = path.relative_to(app.parent).as_posix()
                info = ZipInfo(name)
                info.create_system = 3
                mode = 0o100755 if path.parent.name == "MacOS" or path.suffix in (".so", ".dylib") else 0o100644
                info.external_attr = mode << 16
                archive.writestr(info, path.read_bytes(), compress_type=ZIP_DEFLATED, compresslevel=6)
        archive.write(HERE / "USER_GUIDE_MAC.txt", "macOS 使用说明.txt")


def build(arch: str, cache: Path, output: Path, zig: list[str], signer: str | None, wheels: list[Path]) -> Path:
    version = runpy.run_path(str(ROOT / "src" / "fltransfer" / "__init__.py"))["__version__"]
    name = f"FL-Transfer-{version}-macos-{arch}.zip"
    with tempfile.TemporaryDirectory(prefix="fl-transfer-", dir=output) as scratch:
        work = Path(scratch)
        app = work / f"{APP}.app"
        contents = app / "Contents"
        resources = contents / "Resources"
        setup = resources / "packaging"
        setup.mkdir(parents=True)
        headers = work / "headers"
        dylib = install_runtime(runtime(arch, cache), resources, headers, wheels)
        install_dnd(resources, arch, cache)
        install_notices(resources, cache)
        shutil.copytree(ROOT / "src" / "fltransfer", resources / "src" / "fltransfer",
                        ignore=shutil.ignore_patterns("__pycache__"))
        for name_in_bundle in ("app.py", "icon.png"):
            shutil.copyfile(HERE / name_in_bundle, setup / name_in_bundle)
        write_info(contents, version)
        exe = contents / "MacOS" / APP
        exe.parent.mkdir()
        include = headers / "python" / "include" / f"python{PYTHON_SERIES}"
        target = RUNTIMES[arch][0]
        subprocess.run([*zig, "cc", "-target", f"{target}-macos.{MIN_MACOS}", "-O2", "-I", str(include),
                        str(HERE / "mac_launcher.c"), str(dylib),
                        "-Wl,-rpath,@executable_path/../Resources/python/lib", "-Wl,-headerpad,0x1000",
                        "-o", str(exe)], check=True)
        if signer:
            subprocess.run([signer, "sign", str(app)], check=True)
        staged = work / name
        zip_app(app, staged)
        dest = output / name
        os.replace(staged, dest)
    return dest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", choices=RUNTIMES, action="append", help="default: build both architectures")
    parser.add_argument("--cache", type=Path, default=Path(tempfile.gettempdir()) / "fl-transfer-macos")
    parser.add_argument("--output", type=Path, default=ROOT / "release")
    parser.add_argument("--zig", default=shutil.which("zig"), help="path to zig (or install ziglang with pip)")
    parser.add_argument("--rcodesign", help="path to rcodesign for ad-hoc signing of the app bundle")
    args = parser.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)
    args.output.mkdir(parents=True, exist_ok=True)
    wheels = pyobjc_wheels(args.cache)
    zig = [args.zig] if args.zig else [sys.executable, "-m", "ziglang"]
    for arch in args.arch or RUNTIMES:
        print(build(arch, args.cache, args.output.resolve(), zig, args.rcodesign, wheels), flush=True)


if __name__ == "__main__":
    main()
