import hashlib
import os
import pathlib
import subprocess
import sys
import tarfile
import time

ASSETS_REPO = "shiyueyu917/opd2513-build-assets"
FW_RELEASE = "fw-16.0.10.500"
FW_ASSET = "opd2513-fw-16.0.10.500.tar.gz"
CACHE_RELEASE = "iceland-cloud-cache"
OUTPUT_RELEASE = "iceland-latest-output"

PINS = {
    "core": ("https://github.com/UniXNU/UniXNU", "8d507acef18c003e276199af3a72edecf27fa881"),
    "sheng": ("https://github.com/UniXNU/UniXNU-sheng", "989cd27e39b52b74dad43d1f2b20541111d936ca"),
    "soc": ("https://github.com/shiyueyu917/UniXNU-sm8850-common", "3643bfc8c5e08fa4f051ab13d1de35dbc060986a"),
    "uefi": ("https://github.com/UniXNU/uefi-iceland", "4972f097dbd28a88a7480f5cb3e0f20e0a7c6c4d"),
    "nm": ("https://github.com/zhangxucheng018/NativeMetal", "5620c1960cfd2d2fb6588a87cbf409ea61e52134"),
}

GPU_PINS = {
    "gen80200_gmu.bin": "7e2f9381dbae6ba3eda632e51e07377a90a9549e2e164a033255ab4ecd431ba8",
    "gen80200_sqe.fw": "1f1c7bae8050a9910902ec42b3d741ff3a68bc21114dea966a502ade2a9b606d",
    "gen80200_aqe.fw": "ed7916ca84e663d63fa94b0d40cc8c222e362e6cff860c539a8cca30d3721b68",
    "gen80200_zap.mbn": "36ed0f27e04909bc961286041ae918fbf9f81e7d88381b6b87a1a3ccf12cb862",
}


def log(msg):
    print(f"[cloud {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd, cwd=None, env=None, input_text=None, check=True, log_file=None):
    cmd = [str(c) for c in cmd]
    log("RUN: " + " ".join(cmd[:14]) + (" ..." if len(cmd) > 14 else ""))
    e = dict(os.environ)
    if env:
        e.update({str(k): str(v) for k, v in env.items()})
    tail = []
    lf = open(log_file, "a", encoding="utf-8") if log_file else None
    try:
        p = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=e,
            stdin=subprocess.PIPE if input_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        if input_text is not None:
            try:
                p.stdin.write(input_text)
            except BrokenPipeError:
                pass
            try:
                p.stdin.close()
            except Exception:
                pass
        for line in p.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            tail.append(line)
            if len(tail) > 120:
                tail.pop(0)
            if lf:
                lf.write(line)
        rc = p.wait()
    finally:
        if lf:
            lf.close()
    if check and rc != 0:
        raise RuntimeError(f"Command failed rc={rc}: {' '.join(cmd[:8])}\n--- tail ---\n{''.join(tail[-60:])}")
    return rc, "".join(tail)


def gh_api_token_env():
    tok = os.environ.get("ASSETS_TOKEN") or os.environ.get("GH_TOKEN")
    e = dict(os.environ)
    if tok:
        e["GH_TOKEN"] = tok
    return e


def run_gh(args, input_text=None, check=True):
    r = subprocess.run(
        ["gh"] + [str(a) for a in args],
        input=input_text,
        capture_output=True,
        text=True,
        timeout=300,
        env=gh_api_token_env(),
    )
    if check and r.returncode != 0:
        raise RuntimeError(f"gh {args[:4]} failed rc={r.returncode}: {r.stderr.strip()}\n{r.stdout[:400]}")
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def ensure_private_release(tag, title):
    rc, _, _ = run_gh(["release", "view", tag, "--repo", ASSETS_REPO], check=False)
    if rc != 0:
        run_gh([
            "release", "create", tag,
            "--repo", ASSETS_REPO,
            "--target", "main",
            "--title", title,
            "--notes", f"Automated build asset: {tag}. Private repository asset.",
        ], check=True)


def upload_private(tag, files, title=None):
    ensure_private_release(tag, title or tag)
    paths = [str(f) for f in files if pathlib.Path(f).exists()]
    if not paths:
        raise RuntimeError("upload_private: no existing files to upload")
    # Upload in batches of 10
    for i in range(0, len(paths), 10):
        batch = paths[i:i + 10]
        run_gh(["release", "upload", tag, *batch, "--repo", ASSETS_REPO, "--clobber"], check=True)
    log(f"uploaded {len(paths)} file(s) to private release {tag}")


def download_private(tag, patterns, dest_dir):
    dest = pathlib.Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    args = ["release", "download", tag, "--repo", ASSETS_REPO, "--dir", str(dest), "--clobber"]
    for p in patterns:
        args += ["--pattern", p]
    rc, out, err = run_gh(args, check=False)
    return rc == 0


def safe_extract_tar(tgz_path, dest_dir):
    dest = pathlib.Path(dest_dir).resolve()
    with tarfile.open(tgz_path, "r:gz") as tf:
        members = tf.getmembers()
        for m in members:
            target = (dest / m.name).resolve()
            if not str(target).startswith(str(dest) + os.sep) and target != dest:
                raise RuntimeError(f"unsafe tar member path: {m.name}")
        tf.extractall(dest, members=members)


def git_checkout(url, commit, dest, submodules=None):
    dest = pathlib.Path(dest)
    if not (dest / ".git").exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "init", "-q", str(dest)])
        run(["git", "-C", str(dest), "remote", "add", "origin", url])
        rc, _, _ = run(["git", "-C", str(dest), "fetch", "--depth", "1", "origin", commit], check=False)
        if rc != 0:
            run(["git", "-C", str(dest), "fetch", "origin", commit])
        run(["git", "-C", str(dest), "checkout", "-q", "--detach", "FETCH_HEAD"])
    if submodules == "ALL":
        rc, _, _ = run(["git", "-C", str(dest), "submodule", "update", "--init", "--recursive", "--depth", "1"], check=False)
        if rc != 0:
            run(["git", "-C", str(dest), "submodule", "update", "--init", "--recursive"])
    elif isinstance(submodules, list) and submodules:
        for sm in submodules:
            rc, _, _ = run(["git", "-C", str(dest), "submodule", "update", "--init", "--depth", "1", "--", sm], check=False)
            if rc != 0:
                run(["git", "-C", str(dest), "submodule", "update", "--init", "--", sm])
    return dest
