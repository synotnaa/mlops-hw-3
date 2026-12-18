"""Здесь можно запустить те же команды, что и через Make"""

import hashlib
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
import init_env


def docker(*args):
    subprocess.run(["docker", "compose", *args], check=True)


def execute(*args):
    docker("exec", "-T", "api", "python", *args)


def local():
    path = Path("models/qwen.gguf")
    checksum = "6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e"
    if not path.exists():
        url = "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf"
        tmp = path.with_suffix(".part")
        urllib.request.urlretrieve(url, tmp)
        tmp.replace(path)
    with path.open("rb") as f:
        h = hashlib.sha256()
        for block in iter(lambda: f.read(1024**2), b""):
            h.update(block)
    if h.hexdigest() != checksum:
        raise ValueError("Контрольная сумма не совпала. Проверь файл models/qwen.gguf")
    docker("--profile", "local", "up", "-d", "model")
    docker("exec", "-T", "model", "ollama", "create", "nimbus-qwen", "-f", "/Modelfile")


if __name__ == "__main__":
    cmd, *args = sys.argv[1:]
    if cmd == "up":
        os.environ["CONFIG"] = args[0] if args else "baseline"
        assert os.environ["CONFIG"] in ("baseline", "candidate")
        docker("up", "-d", "--build", "api", "domain", "traces")
        execute("store.py")
    elif cmd == "model":
        local()
    elif cmd == "seed":
        execute("store.py")
    elif cmd == "test":
        execute("tools/validate_data.py")
        execute("-m", "pytest", "-q", *args)
    elif cmd in ("eval", "load", "dev"):
        execute("bench.py", cmd, *args)
    elif cmd == "health":
        docker("ps")
        execute("cli.py", "health")
    elif cmd in ("down", "clean"):
        docker("--profile", "local", "down", *(["-v"] if cmd == "clean" else []))
    else:
        execute("cli.py", cmd, *args)
