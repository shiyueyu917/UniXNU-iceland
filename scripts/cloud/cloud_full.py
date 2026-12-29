import gzip
import importlib.util
import json
import os
import pathlib
import plistlib
import shutil
import subprocess
import sys
import tarfile
import traceback

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from cloud_common import (
    log, run, upload_private, download_private, sha256_file,
    CACHE_RELEASE, OUTPUT_RELEASE,
)

DATA_GIB = 128
LAB_USER = "unixnu"
LAB_PASSWORD = "unixnu1234"


def load_packed_ramdisk(tree):
    p = pathlib.Path(tree) / "drivers" / "DarwinBoot" / "Test" / "packed_ramdisk.py"
    spec = importlib.util.spec_from_file_location("packed_ramdisk_cloud", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def seed_volume_uuid(pr, seed_path):
    blob = pathlib.Path(seed_path).read_bytes()
    logical, extents = pr.regions(blob)
    uuids = set()
    # scan first extents for APSB superblock signature
    for off, data in extents[:64]:
        mv = bytes(data)
        for at in range(0, max(0, len(mv) - 4096 + 1), 4096):
            blk = mv[at:at + 4096]
            if blk[32:36] == b"APSB":
                uuids.add(str(__import__("uuid").UUID(bytes=blk[240:256])).upper())
    log(f"seed logical={logical} APFS volume uuids in header extents: {uuids}")
    return uuids


def unpack_packed_to_raw(pr, packed_path, raw_path):
    blob = pathlib.Path(packed_path).read_bytes()
    logical, extents = pr.regions(blob)
    with open(raw_path, "wb") as f:
        f.truncate(logical)
        for off, data in extents:
            f.seek(off)
            f.write(data)
    log(f"unpacked {packed_path} -> raw {raw_path} logical={logical} extents={len(extents)}")


def make_data_seed(ctx, ws, out_seed):
    import plistlib as pl
    sys.path.insert(0, str(ws / "app" / "UniXNU" / "scripts"))
    from unixnu.ipsw import Ipsw

    # Ensure tree assembled (scripts/ and drivers/ links available)
    core = ws / "app" / "UniXNU"
    device = ws / "app" / "UniXNU-iceland"
    run(["python3", "./unixnu", "tree", "-D", str(device), "--uefi", str(ws / "uefi-iceland"), "--out", str(core / "out")], cwd=core, check=True)
    ctx.tree = pathlib.Path(ctx.work) / "tree"

    pr = load_packed_ramdisk(ctx.tree)
    work = ws / "seed-work"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)

    base_packed = work / "base.dbr"
    spec = ctx.board.get("payload", {}).get("runtime", {})
    seed_tool = ctx.tree / spec.get("data_seed_tool", "scripts/make-macos-data-seed.py")

    log("resolving/downloading OS disk image from IPSW via range requests...")
    src = Ipsw(ctx)
    os_img = src.disk_image("OS")
    log(f"OS image ready: {os_img} size={os_img.stat().st_size}")

    payload_spec = spec.get("data_gib", DATA_GIB)
    gib = int(payload_spec)
    user_json = json.dumps({"name": LAB_USER, "password": LAB_PASSWORD}) + "\n"
    cmd = [
        "sudo", "-n", sys.executable, str(seed_tool), str(os_img), str(base_packed),
        "--gib", str(gib), "--skip-setup", "--user-stdin", "--auto-login",
    ]
    rc, out = run(cmd, input_text=user_json, check=False, log_file=ws / "cloud-artifacts" / "data-seed.log")
    if rc != 0:
        raise RuntimeError(f"make-macos-data-seed failed rc={rc}")

    # Unpack to raw sparse APFS container
    raw_path = work / "raw.img"
    unpack_packed_to_raw(pr, base_packed, raw_path)

    mnt = work / "mnt"
    mnt.mkdir()
    attach_out = subprocess.check_output([
        "sudo", "-n", "hdiutil", "attach", "-imagekey", "diskimage-class=CRawDiskImage",
        "-readonly", "-nobrowse", "-noverify", "-nomount", "-plist", str(raw_path),
    ], text=True)
    info = pl.loads(attach_out.encode("utf-8"))
    devs = [e.get("dev-entry") for e in info.get("system-entities", []) if e.get("dev-entry")]
    log(f"attached raw image entities: {devs}")
    whole_dev = devs[0]
    vol_dev = None
    for e in info.get("system-entities", []):
        if e.get("potentially-mountable") and e.get("dev-entry"):
            vol_dev = e["dev-entry"]
            break
    if vol_dev is None:
        vol_dev = devs[-1]
    run(["sudo", "-n", "diskutil", "mount", "-mountPoint", str(mnt), vol_dev], check=True)
    try:
        entries = os.listdir(mnt)
        log(f"mounted Data seed root entries: {entries[:40]}")
        if (mnt / "private").is_dir():
            var_root = mnt / "private" / "var"
        else:
            var_root = mnt / "var"
        dst_fw = var_root / "ngpu" / "firmware"
        run(["sudo", "-n", "mkdir", "-p", str(dst_fw)])
        # Copy bt/ and wifi/ trees into var/ngpu/firmware/ preserving relative layout
        src_fw = ws / "firmware-runtime-ngpu"
        for sub in ["bt", "wifi"]:
            run(["sudo", "-n", "ditto", str(src_fw / sub), str(dst_fw / sub)], check=True)
        run(["sudo", "-n", "chown", "-R", "root:wheel", str(dst_fw)], check=True)
        run(["sudo", "-n", "chmod", "-R", "a+rX", str(dst_fw)], check=True)
        verify_list = subprocess.check_output(["sudo", "-n", "find", str(dst_fw), "-type", "f"], text=True)
        log(f"injected firmware files into Data seed:\n{verify_list}")
    finally:
        run(["sudo", "-n", "diskutil", "unmount", str(mnt)], check=False)
        run(["sudo", "-n", "hdiutil", "detach", whole_dev], check=False)

    pr.pack(raw_path, out_seed)
    # Verify packed format readable
    _ = pr.regions(out_seed.read_bytes())
    log(f"repacked data.dbr size={out_seed.stat().st_size} sha256={sha256_file(out_seed)}")
    seed_volume_uuid(pr, out_seed)
    return out_seed


def main():
    ws = pathlib.Path(os.environ["GITHUB_WORKSPACE"]).resolve()
    core = ws / "app" / "UniXNU"
    device = ws / "app" / "UniXNU-iceland"
    art = ws / "cloud-artifacts"
    art.mkdir(parents=True, exist_ok=True)

    sys.path.insert(0, str(core / "scripts"))
    from unixnu.config import Context
    from unixnu import cli as ucli

    # 1. Obtain prebuilt Ath12k objects (fallback: build locally)
    ath_dir = ws / "ath12k-wifi-macos27"
    ath_dl = ws / ".ath-cache-dl"
    got_ath = download_private(CACHE_RELEASE, ["ath12k-wifi-macos27.tar.gz"], ath_dl)
    if got_ath and (ath_dl / "ath12k-wifi-macos27.tar.gz").is_file():
        import tarfile as tf
        with tf.open(ath_dl / "ath12k-wifi-macos27.tar.gz", "r:gz") as t:
            t.extractall(ath_dir)
        log(f"reused cached Ath12k objects: {len(list(ath_dir.glob('*.o')))} files")
    else:
        log("cached Ath12k objects not available; building locally...")
        run([
            "python3",
            str(ws / "checkouts" / "UniXNU-sheng" / "scripts" / "build-ath12k-wifi.py"),
            str(ws / "checkouts" / "UniXNU-sheng" / "drivers" / "Ath12kWifi"),
            str(ath_dir),
        ], env={"PYTHONPATH": str(core / "scripts"), "UNIXNU_XNU_ARCH": "arm64e", "UNIXNU_IOS_VERSION": "27.0"})

    # 2. Context for ipsw/data seed paths
    ns = ucli.parser().parse_args([
        "release", "-D", str(device), "--uefi", str(ws / "uefi-iceland"),
        "--out", str(core / "out"), "--unique-chip-id", "00000001",
    ])
    ctx = Context(ns)

    seed_dl = ws / ".seed-cache-dl"
    seed_path = ws / "seed-preserved" / "data.dbr"
    seed_path.parent.mkdir(parents=True, exist_ok=True)
    got_seed = download_private(CACHE_RELEASE, ["data.dbr.gz"], seed_dl)
    if got_seed and (seed_dl / "data.dbr.gz").is_file():
        log("reusing preserved data.dbr from private cache")
        seed_path.write_bytes(gzip.decompress((seed_dl / "data.dbr.gz").read_bytes()))
    else:
        log("generating first-install data.dbr with ngpu firmware injected...")
        make_data_seed(ctx, ws, seed_path)
        gz_out = ws / "data.dbr.gz"
        gz_out.write_bytes(gzip.compress(seed_path.read_bytes(), compresslevel=6))
        upload_private(CACHE_RELEASE, [gz_out], title="iceland cloud cache")

    # 3. Run full ./unixnu release
    release_cmd = [
        "python3", "./unixnu", "release",
        "-D", str(device),
        "--uefi", str(ws / "uefi-iceland"),
        "--out", str(core / "out"),
        "--data-ramdisk", str(seed_path),
        "--unique-chip-id", "00000001",
    ]
    log("starting ./unixnu release ...")
    rc, _ = run(release_cmd, cwd=core, env={"ICELAND_ATH12K_OBJS_DIR": str(ath_dir)},
                log_file=art / "release-run.log", check=False)

    # 4. Collect logs and outputs, upload binaries ONLY to private release
    out_work = ctx.work
    logs_dir = out_work / "logs"
    tar_logs = art / "build-logs.tar.gz"
    with tarfile.open(tar_logs, "w:gz") as tf:
        if logs_dir.is_dir():
            for p in sorted(logs_dir.rglob("*")):
                if p.is_file():
                    tf.add(p, arcname=p.relative_to(logs_dir).as_posix())
        if (art / "release-run.log").is_file():
            tf.add(art / "release-run.log", arcname="release-run.log")

    uploads = [tar_logs]
    candidates = [
        out_work / "boot" / "boot.img",
        out_work / "package.manifest.json",
        out_work / "kernel" / "kernel.macho",
        out_work / "payload" / "payload.json",
        out_work / "device-tree" / "hardware.dtb",
    ]
    produced = []
    for c in candidates:
        if c.is_file():
            uploads.append(c)
            produced.append(f"{c.name}: {c.stat().st_size}B sha256={sha256_file(c)}")

    summary = art / "full-build-summary.json"
    summary.write_text(json.dumps({
        "rc": rc, "output_dir": str(out_work), "produced": produced,
    }, indent=2), encoding="utf-8")
    uploads.append(summary)

    upload_private(OUTPUT_RELEASE if rc == 0 else "iceland-failed-logs", uploads,
                   title="iceland latest build output" if rc == 0 else "iceland failed build logs")

    if rc != 0:
        raise RuntimeError(f"./unixnu release failed with rc={rc} (logs uploaded to private release)")
    log("FULL BUILD SUCCESS: " + "\n".join(produced))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        traceback.print_exc()
        log(f"FULL BUILD ERROR: {e}")
        sys.exit(1)
