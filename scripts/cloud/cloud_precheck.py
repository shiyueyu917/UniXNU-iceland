import json
import os
import pathlib
import sys
import tarfile
import traceback

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from cloud_common import (
    log, run, upload_private, sha256_file, CACHE_RELEASE,
)


def main():
    ws = pathlib.Path(os.environ["GITHUB_WORKSPACE"]).resolve()
    core = ws / "app" / "UniXNU"
    device = ws / "app" / "UniXNU-iceland"
    art = ws / "cloud-artifacts"
    art.mkdir(parents=True, exist_ok=True)

    results = {}

    def check(name, cmd, log_name, cwd=core):
        log(f"=== precheck {name} ===")
        lp = art / log_name
        rc, _ = run(cmd, cwd=cwd, log_file=lp, check=False)
        results[name] = ("OK" if rc == 0 else f"FAIL(rc={rc})")
        return rc

    # 1. defconfig
    check("defconfig", ["python3", "./unixnu", "defconfig", "iceland_macos_defconfig", "-D", str(device)], "defconfig.log")

    # 2. release --check (fetch all modules & refs, plan patches)
    check("release_check", ["python3", "./unixnu", "release", "--check", "-D", str(device)], "release-check.log")

    # 3. status json
    rc, out = run(["python3", "./unixnu", "status", "--json", "-D", str(device)], cwd=core, check=False)
    if rc == 0:
        try:
            s = json.loads(out[out.index("{"):])
            (art / "status.json").write_text(json.dumps(s, indent=2), encoding="utf-8")
            results["status_json"] = "OK"
            log(f"modules={len(s.get('modules', []))} patch_order={len(s.get('patch_order', []))} output={s.get('output')}")
        except Exception as e:
            results["status_json"] = f"PARSE_FAIL {e}"
    else:
        results["status_json"] = "FAIL"

    # 4. ipsw info & fetch (small components + kernelcache hash pin check)
    check("ipsw_info", ["python3", "./unixnu", "ipsw", "info", "-D", str(device)], "ipsw-info.log")
    check("ipsw_fetch", ["python3", "./unixnu", "ipsw", "fetch", "-D", str(device)], "ipsw-fetch.log")

    # 5. Ath12k Wifi kernel objects prebuild
    ath_out = ws / "ath12k-wifi-macos27"
    ath_log = art / "ath12k-build.log"
    ath_cmd = [
        "python3",
        str(ws / "checkouts" / "UniXNU-sheng" / "scripts" / "build-ath12k-wifi.py"),
        str(ws / "checkouts" / "UniXNU-sheng" / "drivers" / "Ath12kWifi"),
        str(ath_out),
    ]
    ath_env = {
        "PYTHONPATH": str(core / "scripts"),
        "UNIXNU_XNU_ARCH": "arm64e",
        "UNIXNU_IOS_VERSION": "27.0",
    }
    rc, _ = run(ath_cmd, cwd=core, env=ath_env, log_file=ath_log, check=False)
    objs = list(ath_out.glob("*.o")) if ath_out.is_dir() else []
    if rc == 0 and objs:
        results["ath12k_objs"] = f"OK ({len(objs)} objects)"
        tar_p = art / "ath12k-wifi-macos27.tar.gz"
        with tarfile.open(tar_p, "w:gz") as tf:
            for o in sorted(objs):
                tf.add(o, arcname=o.name)
        upload_private(CACHE_RELEASE, [tar_p], title="iceland cloud cache")
        log(f"uploaded ath12k objects archive ({tar_p.stat().st_size} bytes, {len(objs)} objects)")
    else:
        results["ath12k_objs"] = f"FAIL(rc={rc}, objs={len(objs)})"

    (art / "precheck-summary.json").write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log("PRECHECK SUMMARY: " + json.dumps(results, ensure_ascii=False))
    upload_private(CACHE_RELEASE, [art / "precheck-summary.json"], title="iceland cloud cache")

    failed = [k for k, v in results.items() if not v.startswith("OK")]
    if failed:
        raise RuntimeError(f"precheck failed steps: {failed}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        traceback.print_exc()
        log(f"PRECHECK ERROR: {e}")
        sys.exit(1)
