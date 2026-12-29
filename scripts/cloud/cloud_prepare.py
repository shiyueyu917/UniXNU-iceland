import gzip
import hashlib
import json
import os
import pathlib
import plistlib
import re
import shutil
import subprocess
import sys
import tarfile
import traceback

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from cloud_common import log, run, upload_private, sha256_file

PREP_RELEASE = "iceland-prep-inputs"
LAB_USER = "unixnu"
LAB_PASSWORD = "unixnu1234"


def main():
    ws = pathlib.Path(os.environ["GITHUB_WORKSPACE"]).resolve()
    core = ws / "app" / "UniXNU"
    device = ws / "app" / "UniXNU-iceland"
    out_root = core / "out"
    art = ws / "cloud-artifacts"
    art.mkdir(parents=True, exist_ok=True)

    os.environ["NATIVE_METAL_DIR"] = str(ws / "NativeMetal-a840")
    os.environ["UNIXNU_UEFI"] = str(ws / "uefi-iceland")
    os.environ["UNIXNU_UNIQUE_CHIP_ID"] = "00000001"

    # 1. defconfig + fetch + tree + ipsw small components
    run(["python3", "./unixnu", "defconfig", "iceland_macos_defconfig", "-D", str(device), "--out", str(out_root)],
        cwd=core, log_file=art / "prepare-defconfig.log")

    run(["python3", "./unixnu", "tree", "-D", str(device), "--out", str(out_root)],
        cwd=core, log_file=art / "prepare-tree.log")

    run(["python3", "./unixnu", "ipsw", "fetch", "-D", str(device), "--out", str(out_root)],
        cwd=core, log_file=art / "prepare-ipsw-fetch.log")

    # 2. Build Python context and kernelcache (checks kernelcache pin on macOS)
    sys.path.insert(0, str(core / "scripts"))
    from unixnu.config import Context
    from unixnu import cli as ucli
    from unixnu.ipsw import Ipsw, kernelcache as ipsw_kernelcache
    from unixnu.runtime import seed_uuid as runtime_seed_uuid

    ns = ucli.parser().parse_args([
        "build", "runtime", "-D", str(device), "--out", str(out_root),
        "--uefi", str(ws / "uefi-iceland"), "--unique-chip-id", "00000001",
    ])
    ctx = Context(ns)
    src = Ipsw(ctx)
    kc = ipsw_kernelcache(ctx, src)
    log(f"kernelcache.decompressed verified at {kc} sha256={sha256_file(kc)}")

    # 3. Ensure all root windows images are decrypted/cached on macOS now
    windows = ctx.board.get("userdata", {}).get("windows", [])
    log(f"configured userdata windows: {windows}")
    for w in windows:
        comp = w["component"]
        img = src.disk_image(comp)
        log(f"window {w['name']} ({comp}) cached disk image: {img.name} size={img.stat().st_size} sha256={sha256_file(img)}")

    # 4. Generate initial APFS Data seed with pinned defconfig UUID
    os_img = src.disk_image("OS")
    config_text = ctx.config_path.read_text()
    m = re.search(r'^CONFIG_XNU_OWNER_DATA_VOLUME_UUID="([^"]+)"', config_text, re.M)
    expected_uuid = m.group(1) if m else "0D5A03BA-A045-4978-B6C0-F38FEBD8EC96"
    log(f"target Data volume UUID: {expected_uuid}")

    seed_work = ws / "seed-work"
    if seed_work.exists():
        shutil.rmtree(seed_work)
    seed_work.mkdir(parents=True)

    base_dbr = seed_work / "base.dbr"
    spec = ctx.board.get("payload", {}).get("runtime", {})
    seed_tool = ctx.tree / spec.get("data_seed_tool", "scripts/make-macos-data-seed.py")
    data_gib = int(spec.get("data_gib", 128))

    user_json = json.dumps({"name": LAB_USER, "password": LAB_PASSWORD}) + "\n"
    seed_cmd = [
        "sudo", "-n", sys.executable, str(seed_tool), str(os_img), str(base_dbr),
        "--gib", str(data_gib), "--skip-setup", "--user-stdin", "--auto-login",
        "--volume-uuid", expected_uuid,
    ]
    run(seed_cmd, input_text=user_json, log_file=art / "make-data-seed.log")

    # 5. Inject runtime ngpu firmware into Data seed volume
    import importlib.util
    pr_path = ctx.tree / "drivers" / "DarwinBoot" / "Test" / "packed_ramdisk.py"
    spec_mod = importlib.util.spec_from_file_location("pr_cloud", pr_path)
    pr = importlib.util.module_from_spec(spec_mod)
    spec_mod.loader.exec_module(pr)

    blob = base_dbr.read_bytes()
    logical, extents = pr.regions(blob)
    raw_path = seed_work / "raw.img"
    with open(raw_path, "wb") as f:
        f.truncate(logical)
        for off, data in extents:
            f.seek(off)
            f.write(data)

    mnt = seed_work / "mnt"
    mnt.mkdir()
    attach_out = subprocess.check_output([
        "sudo", "-n", "hdiutil", "attach", "-imagekey", "diskimage-class=CRawDiskImage",
        "-readonly", "-nobrowse", "-noverify", "-nomount", "-plist", str(raw_path),
    ], text=True)
    info = plistlib.loads(attach_out.encode("utf-8"))
    entities = [e for e in info.get("system-entities", []) if e.get("dev-entry")]
    whole_dev = entities[0]["dev-entry"]
    vol_dev = next((e["dev-entry"] for e in entities if e.get("potentially-mountable")), entities[-1]["dev-entry"])
    run(["sudo", "-n", "diskutil", "mount", "-mountPoint", str(mnt), vol_dev], check=True)
    try:
        root_entries = os.listdir(mnt)
        log(f"Data seed mounted root entries: {root_entries}")
        var_root = (mnt / "private" / "var") if (mnt / "private").is_dir() else (mnt / "var")
        dst_fw = var_root / "ngpu" / "firmware"
        run(["sudo", "-n", "mkdir", "-p", str(dst_fw)], check=True)
        src_fw = ws / "firmware-runtime-ngpu"
        for sub in ["bt", "wifi"]:
            run(["sudo", "-n", "ditto", str(src_fw / sub), str(dst_fw / sub)], check=True)
        run(["sudo", "-n", "chown", "-R", "root:wheel", str(dst_fw)], check=True)
        run(["sudo", "-n", "chmod", "-R", "a+rX", str(dst_fw)], check=True)
        listing = subprocess.check_output(["sudo", "-n", "find", str(dst_fw), "-type", "f"], text=True)
        log(f"injected Data seed firmware files:\n{listing}")
        (art / "injected-firmware-list.txt").write_text(listing, encoding="utf-8")
    finally:
        run(["sudo", "-n", "diskutil", "unmount", str(mnt)], check=False)
        run(["sudo", "-n", "hdiutil", "detach", whole_dev], check=False)

    final_dbr = ws / "final-data" / "data.dbr"
    final_dbr.parent.mkdir(parents=True, exist_ok=True)
    pr.pack(raw_path, final_dbr)
    _ = pr.regions(final_dbr.read_bytes())
    actual_uuid = runtime_seed_uuid(ctx.tree, final_dbr)
    log(f"repacked data.dbr UUID={actual_uuid} size={final_dbr.stat().st_size}")
    if actual_uuid != expected_uuid:
        raise RuntimeError(f"seed UUID {actual_uuid} != expected {expected_uuid}")

    # 6. Build GPU addon + trust cache via official ./unixnu build runtime
    run([
        "python3", "./unixnu", "build", "runtime",
        "-D", str(device), "--out", str(out_root),
        "--uefi", str(ws / "uefi-iceland"),
        "--data-ramdisk", str(final_dbr),
        "--gpu-backend", "native",
        "--unique-chip-id", "00000001",
    ], cwd=core, env={"NATIVE_METAL_DIR": str(ws / "NativeMetal-a840")},
        log_file=art / "build-runtime.log", check=True)

    inputs_json = json.loads((ctx.work / "runtime" / "inputs.json").read_text())
    gpu_addon_path = pathlib.Path(inputs_json["inputs"]["gpu_addon"]["path"])
    trust_path = pathlib.Path(inputs_json["inputs"]["trust_cache"]["path"])
    log(f"runtime built gpu_addon={gpu_addon_path} trust_cache={trust_path}")

    # 7. Package outputs
    stage = ws / "prep-stage"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir()

    # Bundle small seed + gpu addon + trust cache
    small_tar = stage / "seed-and-gpu.tar"
    with tarfile.open(small_tar, "w") as tf:
        tf.add(final_dbr, arcname="data.dbr")
        tf.add(gpu_addon_path, arcname="gpuaddon.bin")
        tf.add(trust_path, arcname="owner-trust-cache.bundle")
    meta_small = {
        "data_volume_uuid": actual_uuid,
        "files": {p.name: p.stat().st_size for p in [final_dbr, gpu_addon_path, trust_path]},
    }
    (stage / "seed-and-gpu-meta.json").write_text(json.dumps(meta_small, indent=2), encoding="utf-8")

    # Tar ipsw cache excluding .aea archives and intermediate kernelcache lzfse/fat files
    ipsw_cache_dir = src.cache  # out_root / 'ipsw' / build
    log(f"ipsw cache dir to pack: {ipsw_cache_dir}")
    files_listed = []
    for p in sorted(ipsw_cache_dir.rglob("*")):
        if not p.is_file():
            continue
        if p.name.endswith(".aea") or p.name in ("kernelcache.lzfse", "kernelcache.fat") or p.suffix == ".partial":
            continue
        files_listed.append((p, p.relative_to(ipsw_cache_dir).as_posix()))
    (stage / "ipsw-cache-files.json").write_text(
        json.dumps({rel: {"size": p.stat().st_size, "sha256": sha256_file(p)} for p, rel in files_listed}, indent=2),
        encoding="utf-8",
    )
    big_tar = stage / "ipsw-cache.tar"
    with tarfile.open(big_tar, "w") as tf:
        for p, rel in files_listed:
            tf.add(p, arcname=rel)
    big_tar_size = big_tar.stat().st_size
    log(f"ipsw-cache.tar size={big_tar_size} ({big_tar_size / 1024**3:.2f} GiB)")

    # Split big_tar into 1700 MiB parts for 2 GiB release asset limit
    part_paths = []
    part_sz = 1700 * 1024 * 1024
    part_no = 0
    with open(big_tar, "rb") as bf:
        while True:
            chunk = bf.read(part_sz)
            if not chunk:
                break
            pp = stage / f"ipsw-cache.tar.part-{part_no:03d}"
            pp.write_bytes(chunk)
            part_paths.append(pp)
            part_no += 1
    big_tar.unlink()
    (stage / "ipsw-cache-parts.json").write_text(
        json.dumps({p.name: {"size": p.stat().st_size, "sha256": sha256_file(p)} for p in part_paths}, indent=2),
        encoding="utf-8",
    )

    uploads = [
        small_tar,
        stage / "seed-and-gpu-meta.json",
        stage / "ipsw-cache-files.json",
        stage / "ipsw-cache-parts.json",
    ] + part_paths

    upload_private(PREP_RELEASE, uploads, title="iceland WSL2 build prebuilt inputs")

    summary = {
        "data_volume_uuid": actual_uuid,
        "kernelcache_sha256": sha256_file(kc),
        "parts_count": len(part_paths),
        "seed_and_gpu_sha256": sha256_file(small_tar),
    }
    (art / "prepare-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    upload_private(PREP_RELEASE, [art / "prepare-summary.json"], title="iceland WSL2 build prebuilt inputs")
    log("PREPARE ALL DONE: " + json.dumps(summary))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        traceback.print_exc()
        log(f"PREPARE FAILED: {e}")
        try:
            art = pathlib.Path(os.environ.get("GITHUB_WORKSPACE", ".")) / "cloud-artifacts"
            art.mkdir(exist_ok=True)
            up = [p for p in art.glob("*") if p.is_file() and p.suffix in (".log", ".txt", ".json")]
            if up:
                upload_private("iceland-prep-failed-logs", up, title="iceland prepare failed logs")
        except Exception as up_e:
            log(f"failed log upload error: {up_e}")
        sys.exit(1)
