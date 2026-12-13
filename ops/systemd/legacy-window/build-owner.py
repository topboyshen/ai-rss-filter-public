"""Build in a NEW private staging directory. Never install or start a service."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

BASE = Path("/opt/ai-rss-filter")
CODE = Path(__file__).resolve().parents[3]


def manifest(root):
    digest = hashlib.sha256()

    def visit(path):
        if path.is_symlink():
            raise ValueError("no links in staged tree")
        digest.update(os.fsencode(BASE / path.relative_to(root)) + b"\0")
        if path.is_dir():
            for child in sorted(path.iterdir(), key=lambda item: os.fsencode(item.name)):
                visit(child)
        else:
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())

    for part in ("owner/deps", "owner/runtime", "source"):
        visit(root / part)
    return digest.hexdigest()


def copy_tree(src, dst):
    def exclude(directory, names):
        return [n for n in names if n in ("__pycache__", "site-packages", "dist-packages", "sitecustomize.py")
                or n.startswith("config-3.11-") or n.endswith((".pyc", ".pyo", ".a"))
                or (Path(directory) / n).is_symlink()]
    shutil.copytree(src, dst, ignore=exclude, copy_function=shutil.copyfile)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", type=Path)
    parser.add_argument("python_prefix", type=Path)
    parser.add_argument("site_packages", type=Path)
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 11) or not sys.flags.isolated or not sys.dont_write_bytecode:
        parser.error("use isolated CPython 3.11 -IB")
    os.umask(0o077)
    root = args.stage.resolve()
    root.mkdir(mode=0o700)
    owner = root / "owner"
    prefix = args.python_prefix.resolve()
    lib = prefix / "lib/python3.11"
    copy_tree(lib, owner / "runtime/lib/python3.11")
    for name in ("psycopg", "psycopg_binary", "psycopg_binary.libs", "packaging"):
        copy_tree(args.site_packages / name, owner / "deps" / name)
    shutil.copyfile(args.site_packages / "typing_extensions.py", owner / "deps/typing_extensions.py")
    for package in ("scripts", "db", "services", "utils", "core"):
        target = root / "source" / package
        target.mkdir(parents=True)
        for src in (CODE / package).glob("*.py"):
            if src.is_symlink():
                raise ValueError("unexpected link in project source")
            shutil.copyfile(src, target / src.name)
    for name in ("scoring_provenance.py", "scoring_explanation.py"):
        shutil.copyfile(CODE / name, root / "source" / name)
    digest = manifest(root)
    exe = owner / "legacy-freeze-owner"
    subprocess.run(["/usr/bin/gcc", "-Wall", "-Wextra", "-Werror", "-O2", "-fstack-protector-strong",
                    "-D_FORTIFY_SOURCE=2", "-fPIE", "-pie", "-Wl,-z,relro,-z,now", "-Wl,--export-dynamic",
                    "-I" + str(prefix / "include/python3.11"), "-I" + str(prefix / "include"),
                    '-DOWNER_MANIFEST="' + digest + '"', str(Path(__file__).with_name("owner.c")),
                    str(lib / "config-3.11-x86_64-linux-gnu/libpython3.11-pic.a"),
                    "-lz", "-lexpat", "-lm", "-ldl", "-lpthread", "-lcrypto", "-o", str(exe)], check=True)
    exe.chmod(0o500)
    print(digest, hashlib.sha256(exe.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
