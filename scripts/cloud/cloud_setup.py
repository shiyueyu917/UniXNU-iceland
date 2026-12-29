import os
import pathlib
import platform
import shutil
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from cloud_common import (
    GPU_PINS, PINS, log, run, git_checkout, download_private, safe_extract_tar,
    sha256_file, FW_RELEASE, FW_ASSET,
)


def brew_ensure():
    env = dict(os.environ, NONINTERACTIVE="1", HOMEBREW_NO_AUTO_UPDATE="1")
    run(["brew", "tap", "blacktop/tap"], check=False)
    specs = [
        ("ipsw", "blacktop/tap/ipsw"),
        ("dtc", "dtc"),
        ("mcopy", "mtools"),
        ("lzfse", "lzfse"),
        ("llvm-objcopy", "llvm"),
    ]
    for binary, formula in specs:
        if shutil.which(binary) is None:
            # also check brew prefix opt path for llvm
            run(["brew", "install", formula], env=env)
        else:
            log(f"{binary} already present: {shutil.which(binary)}")

    llvm_prefix_rc, out = run(["brew", "--prefix", "llvm"], check=False)
    if llvm_prefix_rc == 0:
        p = out.strip().splitlines()[-1].strip()
        if p:
            env_add_path = str(pathlib.Path(p) / "bin")
            with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as f:
                f.write(f"PATH={env_add_path}:{os.environ.get('PATH', '')}\n")
            log(f"added llvm bin to PATH: {env_add_path}")


def rust_targets():
    if shutil.which("rustup"):
        run(["rustup", "target", "add", "arm64e-apple-darwin", "arm64-apple-darwin"], check=False)
    else:
        log("WARNING: rustup not found in PATH")


def main():
    ws = pathlib.Path(os.environ["GITHUB_WORKSPACE"]).resolve()
    log(f"platform={platform.platform()} arch={platform.machine()} python={sys.version}")
    run(["uname", "-a"], check=False)
    run(["xcodebuild", "-version"], check=False)
    run(["python3", "--version"])
    run(["git", "--version"])

    # 1. Core checkout at WS/app/UniXNU with needed submodules for fallback paths
    core_dir = ws / "app" / "UniXNU"
    git_checkout(PINS["core"][0], PINS["core"][1], core_dir,
                 submodules=["drivers/QcomGeniSpi", "drivers/Adreno740", "drivers/AdrenoMetal"])

    # 2. SoC local feed at WS/app/UniXNU-sm8850-common (sibling of device repo)
    soc_dir = ws / "app" / "UniXNU-sm8850-common"
    git_checkout(PINS["soc"][0], PINS["soc"][1], soc_dir)

    # 3. Sheng checkout at WS/checkouts/UniXNU-sheng with its driver submodules
    sheng_dir = ws / "checkouts" / "UniXNU-sheng"
    git_checkout(PINS["sheng"][0], PINS["sheng"][1], sheng_dir, submodules="ALL")

    # Symlink checkouts/UniXNU -> ../app/UniXNU
    co_uni = ws / "checkouts" / "UniXNU"
    (ws / "checkouts").mkdir(parents=True, exist_ok=True)
    if co_uni.is_symlink() or co_uni.exists():
        if co_uni.is_symlink() or co_uni.is_file():
            co_uni.unlink()
    if not co_uni.exists():
        os.symlink(str(core_dir), str(co_uni))

    # 4. UEFI checkout (git clone needed for submodules & commit date)
    uefi_dir = ws / "uefi-iceland"
    git_checkout(PINS["uefi"][0], PINS["uefi"][1], uefi_dir, submodules=[
        "Common/Mu",
        "Common/Mu_OEM_Sample",
        "Silicium-ACPI",
        "Silicon/Silicium/OpensslPkg/Library/OpensslLib/openssl",
    ])

    # 5. NativeMetal A840 checkout
    nm_dir = ws / "NativeMetal-a840"
    git_checkout(PINS["nm"][0], PINS["nm"][1], nm_dir)

    # 6. Firmware from private release
    fw_tmp = ws / ".fw-download"
    fw_tmp.mkdir(parents=True, exist_ok=True)
    log("downloading private firmware tarball via gh release download...")
    download_private(FW_RELEASE, [FW_ASSET], fw_tmp)
    fw_tgz = fw_tmp / FW_ASSET
    if not fw_tgz.is_file() or fw_tgz.stat().st_size < 10000:
        raise RuntimeError("firmware tarball download failed or too small")
    safe_extract_tar(fw_tgz, ws)

    gpu_dir = ws / "inputs" / "gpu-fw"
    for fn, eh in GPU_PINS.items():
        p = gpu_dir / fn
        if not p.is_file() or sha256_file(p) != eh:
            raise RuntimeError(f"GPU firmware pin mismatch for {p}")
    log("all 4 GPU firmware hashes verified on runner")

    touch_fw = ws / "inputs" / "touch-fw" / "FW_NT36536_HUAXING.img"
    if not touch_fw.is_file() or touch_fw.stat().st_size <= 0x2A0:
        raise RuntimeError("touch firmware missing or too small")

    ngpu_dir = ws / "firmware-runtime-ngpu"
    for rel in ["bt/brhbtfw20.tlv", "bt/brhbtnv20.bin", "wifi/peach/bdwlan.elf", "wifi/peach/regdb.bin"]:
        if not (ngpu_dir / rel).is_file():
            raise RuntimeError(f"runtime ngpu firmware missing: {rel}")
    log("all build and runtime firmware staged and verified")

    brew_ensure()
    rust_targets()

    env_updates = {
        "NATIVE_METAL_DIR": str(nm_dir),
        "UNIXNU_UEFI": str(uefi_dir),
        "ICELAND_GPU_FW_DIR": str(gpu_dir),
        "UNIXNU_UNIQUE_CHIP_ID": "00000001",
    }
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as f:
        for k, v in env_updates.items():
            f.write(f"{k}={v}\n")
    log(f"cloud_setup complete: device={ws / 'app/UniXNU-iceland'} ws_root={ws}")


if __name__ == "__main__":
    main()
