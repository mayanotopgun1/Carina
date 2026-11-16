#!/usr/bin/env python3
"""Install the pinned official Verus release under Carina_B/.tools only.

On Ubuntu 20.04 a private Ubuntu runtime is used; no system libraries or
default Rust toolchain are replaced. Downloads are never executed as scripts.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile

VERSION = '0.2026.11.02.8bf68ee'
ARCHIVE_SHA256 = 'f3a0119292df8855e4435da8130bee1873b0e6a60c306accf81a08ea687bba3c'
RELEASE = f'https://github.com/verus-lang/verus/releases/download/release/{VERSION}/verus-{VERSION}-x86-linux.zip'
LIBC = 'https://archive.ubuntu.com/ubuntu/pool/main/g/glibc/libc6_2.39-0ubuntu8.9_amd64.deb'
TOOLS = Path(__file__).resolve().parents[1] / '.tools'


def run(args, **kwargs):
    subprocess.run([str(x) for x in args], check=True, **kwargs)


def download(url, target):
    run(['curl', '-fL', '--retry', '2', '--connect-timeout', '15', '--max-time', '300', '-o', target, url])


def main():
    if platform.system() != 'Linux' or platform.machine() != 'x86_64':
        raise RuntimeError('此本地安装脚本适用于 Linux x86_64；其他系统请配置 CARINA_VERUS_CMD。')
    TOOLS.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='carina_b_verus_') as temporary:
        temporary = Path(temporary)
        archive = temporary / 'verus.zip'
        download(RELEASE, archive)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != ARCHIVE_SHA256:
            raise RuntimeError('Verus 下载文件校验失败')
        with ZipFile(archive) as zipped:
            for member in zipped.infolist():
                target = (TOOLS / member.filename).resolve()
                target.relative_to(TOOLS.resolve())
            zipped.extractall(TOOLS)
        release_dir = TOOLS / 'verus-x86-linux'
        version_info = json.loads((release_dir / 'version.json').read_text())
        toolchain = version_info['verus']['toolchain'].split()[0]
        environment = dict(os.environ, RUSTUP_HOME=str(TOOLS / 'rustup'),
                           CARGO_HOME=str(TOOLS / 'cargo'), RUSTUP_AUTO_INSTALL='0')
        run(['rustup', 'set', 'auto-self-update', 'disable'], env=environment)
        run(['rustup', 'toolchain', 'install', toolchain, '--profile', 'minimal', '--no-self-update'], env=environment)
        binaries = [release_dir / name for name in ('verus', 'rust_verify', 'cargo-verus', 'z3')]
        for binary in binaries:
            binary.chmod(binary.stat().st_mode | 0o111)
        libc_name, libc_version = platform.libc_ver()
        private_runtime = False
        if libc_name == 'glibc' and tuple(int(x) for x in libc_version.split('.')) < (2, 39):
            package = temporary / 'libc6.deb'
            download(LIBC, package)
            run(['dpkg-deb', '-x', package, TOOLS / 'runtime'])
            run([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
                 '--no-input', '--target', TOOLS / 'python', 'patchelf==0.19.3.0'])
            patcher = TOOLS / 'python/bin/patchelf'
            libraries = TOOLS / 'runtime/usr/lib/x86_64-linux-gnu'
            for binary in binaries:
                run([patcher, '--set-interpreter', libraries / 'ld-linux-x86-64.so.2',
                     '--force-rpath', '--set-rpath', str(libraries) + ':$ORIGIN', binary])
            for library in (TOOLS / 'rustup/toolchains' / toolchain).rglob('*.so*'):
                if not library.is_file():
                    continue
                with library.open('rb') as source:
                    if source.read(4) != b'\x7fELF':
                        continue
                original_rpath = subprocess.check_output([str(patcher), '--print-rpath', str(library)], text=True).strip()
                run([patcher, '--force-rpath', '--set-rpath', str(libraries) + ':$ORIGIN:' + original_rpath, library])
            private_runtime = True
        wrapper = TOOLS / 'verus'
        wrapper.write_text('''#!/usr/bin/env bash
set -euo pipefail
CARINA_B_TOOLS="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
export RUSTUP_HOME="$CARINA_B_TOOLS/rustup"
export CARGO_HOME="$CARINA_B_TOOLS/cargo"
export RUSTUP_AUTO_INSTALL=0
exec "$CARINA_B_TOOLS/verus-x86-linux/verus" "$@"
''', encoding='utf-8')
        wrapper.chmod(0o755)
        run([wrapper, '--version'])
        (TOOLS / 'setup.json').write_text(json.dumps({
            'verus_version': VERSION, 'archive_url': RELEASE, 'archive_sha256': ARCHIVE_SHA256,
            'rust_toolchain': toolchain, 'private_glibc_runtime': private_runtime,
            'command': str(wrapper),
        }, indent=2) + '\n', encoding='utf-8')
        print('Verus 已安装到', TOOLS)


if __name__ == '__main__':
    main()
