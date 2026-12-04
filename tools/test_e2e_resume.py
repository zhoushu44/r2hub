#!/usr/bin/env python3
"""
端到端验证：客户端下载器(robust_dl.py) ↔ 服务端 /f/ Range
用本地假 R2（tools/fake_r2_server.py），走真实 HTTP，不连云端。

验证三件事：
  1. 完整下载成功且 SHA256 正确
  2. 中途断掉后，第二次请求发 Range，服务端回 206，客户端无缝续上
  3. 低速熔断后仍能续传收尾（不从头重来）

    python tools/test_e2e_resume.py
"""
import hashlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 8124
URL = f"http://127.0.0.1:{PORT}/f/test/big.png"
PY = sys.executable
OUT = tempfile.mkdtemp(prefix="e2e_dl_")
REFDIR = tempfile.mkdtemp(prefix="e2e_ref_")

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✅ " if cond else "  ❌ ") + name + ("" if cond else f"  {extra}"))


def wait_port(port, timeout=30):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def run_dl(extra=(), url=None, retries="4"):
    cmd = [PY, os.path.join(ROOT, "tools", "robust_dl.py"), url or URL, "--out", OUT,
           "--retries", retries, "--min-speed", "1"] + list(extra)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    return r.returncode, r.stdout + r.stderr


def main():
    print("=" * 70)
    print("启动本地假 R2 服务器 ...")
    print("=" * 70)
    srv = subprocess.Popen([PY, os.path.join(ROOT, "tools", "fake_r2_server.py")],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        if not wait_port(PORT):
            print("服务器没起来，输出如下：")
            print(srv.stdout.read() if srv.stdout else "")
            return 1
        time.sleep(1.0)
        print(f"  ready: {URL}")

        # 取一份基准 SHA（直接用 curl 拉全量）
        ref = os.path.join(REFDIR, "reference.bin")
        subprocess.run(["curl.exe", "-s", "-o", ref, URL], check=True, timeout=120)
        ref_sha = sha(ref)
        ref_size = os.path.getsize(ref)
        print(f"  基准: {ref_size} bytes  sha256={ref_sha[:16]}...")

        print()
        print("=" * 70)
        print("1) 完整下载")
        print("=" * 70)
        shutil.rmtree(OUT, ignore_errors=True)
        os.makedirs(OUT, exist_ok=True)
        code, out = run_dl()
        print("\n".join("  " + l for l in out.strip().splitlines()[-6:]))
        dst = os.path.join(OUT, "big.png")
        check("下载成功 (exit=0)", code == 0, code)
        check("文件存在", os.path.exists(dst))
        check("大小一致", os.path.exists(dst) and os.path.getsize(dst) == ref_size)
        check("SHA256 一致", os.path.exists(dst) and sha(dst) == ref_sha)

        print()
        print("=" * 70)
        print("2) 断点续传：预先放一个断了 3MB 的 .part")
        print("=" * 70)
        shutil.rmtree(OUT, ignore_errors=True)
        os.makedirs(OUT, exist_ok=True)
        dst = os.path.join(OUT, "big.png")
        part = dst + ".part"
        with open(ref, "rb") as f:
            head = f.read(3 * 1024 * 1024)
        with open(part, "wb") as f:
            f.write(head)
        code, out = run_dl()
        print("\n".join("  " + l for l in out.strip().splitlines()[-6:]))
        resumed = "HTTP 206" in out
        check("服务端返回 206（不是 200 重下）", resumed, "未见 206")
        check("从 3145728 处开始", "start@3145728" in out, "起点不对")
        check("只补了剩余部分 (5MB)", "本次 5.0MB" in out or "本次 5120" in out, out[-200:])
        check("最终 SHA256 一致", os.path.exists(dst) and sha(dst) == ref_sha)
        check(".part 已清理", not os.path.exists(part))

        print()
        print("=" * 70)
        print("3) 熔断续传：阈值拉到 999999KB/s，必然熔断，靠续传收尾")
        print("=" * 70)
        shutil.rmtree(OUT, ignore_errors=True)
        os.makedirs(OUT, exist_ok=True)
        dst = os.path.join(OUT, "slow.png")
        code, out = run_dl(["--min-speed", "999999"], url=f"http://127.0.0.1:{PORT}/f/test/slow.png", retries="6")
        lines = [l for l in out.strip().splitlines() if l.strip()]
        print("\n".join("  " + l for l in lines[-8:]))
        check("出现熔断记录", "低速熔断" in out, "未见熔断")
        check("重试时用了 206 续传", "HTTP 206" in out, "未见 206")
        check("最终下载成功", code == 0, code)
        check("SHA256 一致", os.path.exists(dst) and sha(dst) == ref_sha)

    finally:
        srv.terminate()
        try:
            srv.wait(timeout=10)
        except subprocess.TimeoutExpired:
            srv.kill()
        shutil.rmtree(OUT, ignore_errors=True)
        shutil.rmtree(REFDIR, ignore_errors=True)

    print()
    print("=" * 70)
    print(f"结果: {len(PASS)} 通过 / {len(FAIL)} 失败")
    for f in FAIL:
        print("  -", f)
    print("=" * 70)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())



