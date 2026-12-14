# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""ファイルシステムの透過圧縮を、OS とファイルシステムごとに扱う（HANDOFF-compress.md 3.3・3.4）。

初回に実行まで対応するのは **Windows・NTFS の LZNT1（FSCTL_SET_COMPRESSION）だけ**。
それ以外（Linux の btrfs、ext4、macOS など）は、実行できない理由を返して情報表示に留める。

実行は必ず「開いたハンドル」に対して行う:
    1. CreateFileW で開く（他のプロセスには読み取りだけを許し、書き込み・名前の変更・削除を共有しない）
    2. そのハンドルで、実体 ID・種別・属性・最終パス（走査ルートの中か）を確かめる
    3. そのハンドルで全体ハッシュを取る
    4. その同じハンドルに DeviceIoControl(FSCTL_SET_COMPRESSION) だけを呼ぶ
パスを引数に取る外部コマンド（compact.exe、btrfs）は使わない。
"""
from __future__ import annotations

import hashlib
import os
import stat
import sys
from pathlib import Path

CHUNK = 1024 * 1024
NTFS_MAX_SIZE = 30 * 1024 ** 3      # NTFS 圧縮が保証されるのは 30 GB まで（Microsoft Learn）
NTFS_MAX_CLUSTER = 4096             # これを超えるクラスタサイズでは NTFS 圧縮を使わない（保守的に判定）

# Windows のファイル属性（stat.FILE_ATTRIBUTE_* にないものも含む）
FA_READONLY = 0x1
FA_SYSTEM = 0x4
FA_SPARSE = 0x200
FA_REPARSE = 0x400
FA_COMPRESSED = 0x800
FA_OFFLINE = 0x1000
FA_ENCRYPTED = 0x4000
FA_RECALL_ON_OPEN = 0x40000
FA_PINNED = 0x80000
FA_UNPINNED = 0x100000
FA_RECALL_ON_DATA_ACCESS = 0x400000

ATTR_REASONS = [
    (FA_COMPRESSED, "既に NTFS 圧縮されている"),
    (FA_REPARSE, "再解析ポイント（WOF 圧縮、シンボリックリンク、クラウドのファイルなど）"),
    (FA_SPARSE, "スパースファイル"),
    (FA_ENCRYPTED, "暗号化（EFS）されている"),
    (FA_OFFLINE, "オフライン（データが手元にない）"),
    (FA_RECALL_ON_OPEN | FA_RECALL_ON_DATA_ACCESS | FA_PINNED | FA_UNPINNED,
     "クラウドのファイル（OneDrive などのプレースホルダー）"),
    (FA_SYSTEM, "システムファイル"),
    (FA_READONLY, "読み取り専用"),
]


def attr_reason(attrs: int) -> str | None:
    for bit, why in ATTR_REASONS:
        if attrs & bit:
            return why
    return None


def _norm(p: str) -> str:
    if p.startswith("\\\\?\\UNC\\"):
        p = "\\\\" + p[8:]
    elif p.startswith("\\\\?\\"):
        p = p[4:]
    return os.path.normcase(os.path.abspath(p))


class Handle:
    """開いたファイル。fd は os.fstat と読み取りに使い、閉じるとハンドルも閉じる。"""

    def __init__(self, fd: int, path: Path):
        self.fd = fd
        self.path = path

    def stat(self) -> os.stat_result:
        return os.fstat(self.fd)

    def final_path(self) -> str | None:
        """開いた実体の、リンクを解決した最終パス。取れなければ None。"""
        return None

    def hash(self) -> str:
        h = hashlib.blake2b(digest_size=32)
        os.lseek(self.fd, 0, os.SEEK_SET)
        while chunk := os.read(self.fd, CHUNK):
            h.update(chunk)
        return h.hexdigest()

    def attributes(self) -> int:
        return getattr(self.stat(), "st_file_attributes", 0)

    def is_compressed(self) -> bool | None:
        """圧縮されているか。確かめられなければ None（成功扱いにしない）。"""
        return None

    def set_compressed(self, on: bool) -> None:
        raise OSError("この環境では透過圧縮を実行できません")

    def freeze_times(self) -> None:
        """このハンドルによる操作で更新日時が変わらないようにする（できる環境だけ）。"""

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Backend:
    """透過圧縮の実装の共通の形。既定は「この環境では実行しない」。"""

    name = "none"
    method: str | None = None
    label = "なし"

    def __init__(self, reason: str = "この環境では透過圧縮の実行に対応していません"):
        self.reason = reason

    def unsupported_reason(self, root: Path) -> str | None:
        """root で実行できなければ理由を返す。"""
        return self.reason

    def probe(self, path: Path, st: os.stat_result | None = None) -> str | None:
        """読み取りだけで、このファイルを圧縮の対象から外す理由を返す（なければ None）。"""
        st = st or os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode):
            return "通常のファイルではない"
        if st.st_nlink > 1:
            return "ハードリンクが複数ある（他の場所からも同じ実体を使っている）"
        why = attr_reason(getattr(st, "st_file_attributes", 0))
        if why:
            return why
        return None

    def open(self, path: Path) -> Handle:
        raise OSError(self.reason)

    def allocated(self, path: Path) -> int | None:
        """ディスク上で実際に使っているサイズ（ファイル単位の指標）。測れなければ None。"""
        try:
            st = os.stat(path, follow_symlinks=False)
        except OSError:
            return None
        blocks = getattr(st, "st_blocks", None)
        return None if blocks is None else blocks * 512

    def free_space(self, path: Path) -> int | None:
        try:
            import shutil
            return shutil.disk_usage(path).free
        except OSError:
            return None


# ---------------------------------------------------------------- Linux（情報表示だけ）

def linux_fstype(path: Path) -> str | None:
    """/proc/self/mountinfo から、path を含むマウントのファイルシステム名を返す。"""
    try:
        lines = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return None
    target = os.path.realpath(path)
    best, fstype = "", None
    for line in lines:
        left, _, right = line.partition(" - ")
        f = left.split()
        if len(f) < 5 or not right:
            continue
        mnt = f[4].replace("\\040", " ")
        if (target == mnt or target.startswith(mnt.rstrip("/") + "/")) and len(mnt) >= len(best):
            best, fstype = mnt, right.split()[0]
    return fstype


def _linux_backend(root: Path) -> Backend:
    fs = linux_fstype(root)
    if fs == "btrfs":
        return Backend("btrfs は情報表示だけです（defragment で reflink やスナップショットとの共有が外れ、"
                       "ボリューム全体では容量が増えることがあるため。共有の有無を安全に判定できるまで実行しません）")
    return Backend(f"このファイルシステム（{fs or '不明'}）は、Compacter が対応する透過圧縮を持っていません")


# ---------------------------------------------------------------- Windows・NTFS（LZNT1）

if sys.platform == "win32":  # pragma: no cover - Windows の実機でだけ動く
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_READ_ATTRIBUTES = 0x80
    FILE_SHARE_READ = 0x1
    FILE_SHARE_WRITE = 0x2
    FILE_SHARE_DELETE = 0x4
    OPEN_EXISTING = 3
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000  # ディレクトリを開くのに必要
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    FSCTL_GET_COMPRESSION = 0x0009003C
    FSCTL_SET_COMPRESSION = 0x0009C040
    COMPRESSION_FORMAT_NONE = 0
    COMPRESSION_FORMAT_DEFAULT = 1
    FILE_FILE_COMPRESSION = 0x10

    _k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                 wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                     wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                     wintypes.LPVOID]
    _k32.DeviceIoControl.restype = wintypes.BOOL
    _k32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    _k32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    _PFT = ctypes.POINTER(ctypes.c_ulonglong)  # FILETIME（64 ビット）へのポインタ
    _k32.SetFileTime.argtypes = [wintypes.HANDLE, _PFT, _PFT, _PFT]
    _k32.SetFileTime.restype = wintypes.BOOL
    _k32.GetCompressedFileSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    _k32.GetCompressedFileSizeW.restype = wintypes.DWORD
    _k32.GetVolumeInformationByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD,
                                                  ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                                                  ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD]
    _k32.GetVolumeInformationByHandleW.restype = wintypes.BOOL
    _k32.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    _k32.GetVolumePathNameW.restype = wintypes.BOOL
    _k32.GetDiskFreeSpaceW.argtypes = [wintypes.LPCWSTR] + [ctypes.POINTER(wintypes.DWORD)] * 4
    _k32.GetDiskFreeSpaceW.restype = wintypes.BOOL

    def _err() -> OSError:
        code = ctypes.get_last_error()
        return ctypes.WinError(code)

    def _create(path: str, access: int, share: int, flags: int = FILE_FLAG_SEQUENTIAL_SCAN) -> int:
        h = _k32.CreateFileW(path, access, share, None, OPEN_EXISTING,
                             FILE_FLAG_OPEN_REPARSE_POINT | flags, None)
        if h is None or h == INVALID_HANDLE_VALUE:
            raise _err()
        return h

    def _volume_info(h) -> tuple[str, int]:
        fsname = ctypes.create_unicode_buffer(64)
        flags = wintypes.DWORD()
        if not _k32.GetVolumeInformationByHandleW(h, None, 0, None, None, ctypes.byref(flags), fsname, 64):
            raise _err()
        return fsname.value, flags.value

    def _cluster_size(path: str) -> int | None:
        vol = ctypes.create_unicode_buffer(1024)
        if not _k32.GetVolumePathNameW(path, vol, 1024):
            return None
        spc, bps, free, total = (wintypes.DWORD() for _ in range(4))
        if not _k32.GetDiskFreeSpaceW(vol.value, ctypes.byref(spc), ctypes.byref(bps),
                                      ctypes.byref(free), ctypes.byref(total)):
            return None
        return spc.value * bps.value

    class NtfsHandle(Handle):
        def __init__(self, fd: int, path: Path):
            super().__init__(fd, path)
            self.h = msvcrt.get_osfhandle(fd)

        def final_path(self) -> str | None:
            buf = ctypes.create_unicode_buffer(32768)
            n = _k32.GetFinalPathNameByHandleW(self.h, buf, 32768, 0)
            return buf.value if 0 < n < 32768 else None

        def is_compressed(self) -> bool | None:
            fmt = wintypes.USHORT()
            ret = wintypes.DWORD()
            if not _k32.DeviceIoControl(self.h, FSCTL_GET_COMPRESSION, None, 0, ctypes.byref(fmt),
                                        ctypes.sizeof(fmt), ctypes.byref(ret), None):
                return None
            return fmt.value != COMPRESSION_FORMAT_NONE

        def set_compressed(self, on: bool) -> None:
            fmt = wintypes.USHORT(COMPRESSION_FORMAT_DEFAULT if on else COMPRESSION_FORMAT_NONE)
            ret = wintypes.DWORD()
            if not _k32.DeviceIoControl(self.h, FSCTL_SET_COMPRESSION, ctypes.byref(fmt), ctypes.sizeof(fmt),
                                        None, 0, ctypes.byref(ret), None):
                raise _err()

        def freeze_times(self) -> None:
            # 0xFFFFFFFF を渡すと、このハンドルによる操作で最終書き込み日時などが更新されなくなる（SetFileTime）
            keep = ctypes.c_ulonglong(0xFFFFFFFFFFFFFFFF)
            _k32.SetFileTime(self.h, None, ctypes.byref(keep), ctypes.byref(keep))

    class NtfsBackend(Backend):
        name = "ntfs"
        method = "lznt1"
        label = "NTFS 圧縮（LZNT1）"

        def __init__(self):
            super().__init__("")

        def unsupported_reason(self, root: Path) -> str | None:
            try:
                h = _create(str(root), FILE_READ_ATTRIBUTES, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                            FILE_FLAG_BACKUP_SEMANTICS)
            except OSError as e:
                return f"走査ルートを開けないため、ファイルシステムを確かめられません（{e}）"
            try:
                fs, flags = _volume_info(h)
            except OSError as e:
                return f"ファイルシステムを確かめられません（{e}）"
            finally:
                _k32.CloseHandle(h)
            if fs.upper() != "NTFS":
                return f"このドライブのファイルシステム（{fs}）は NTFS ではありません"
            if not flags & FILE_FILE_COMPRESSION:
                return "このドライブはファイル単位の圧縮に対応していません"
            cl = _cluster_size(str(root))
            if cl is None:
                return "クラスタサイズを確かめられません"
            if cl > NTFS_MAX_CLUSTER:
                return f"クラスタサイズが {cl // 1024} KB のため、NTFS 圧縮を使いません（4 KB まで）"
            return None

        def probe(self, path: Path, st: os.stat_result | None = None) -> str | None:
            st = st or os.stat(path, follow_symlinks=False)
            why = super().probe(path, st)
            if why:
                return why
            if st.st_size > NTFS_MAX_SIZE:
                return "30 GB を超えるため、NTFS 圧縮が成功しないことがある"
            return None

        def open(self, path: Path) -> Handle:
            # 他のプロセスには読み取りだけを許す（書き込み・名前の変更・削除はできない）
            h = _create(str(path), GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ)
            try:
                fs, flags = _volume_info(h)
                if fs.upper() != "NTFS" or not flags & FILE_FILE_COMPRESSION:
                    raise OSError(f"NTFS 圧縮に対応していないボリューム（{fs}）")
                fd = msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY)
            except BaseException:
                _k32.CloseHandle(h)
                raise
            return NtfsHandle(fd, Path(path))

        def allocated(self, path: Path) -> int | None:
            high = wintypes.DWORD()
            ctypes.set_last_error(0)
            low = _k32.GetCompressedFileSizeW(str(path), ctypes.byref(high))
            if low == 0xFFFFFFFF and ctypes.get_last_error() != 0:
                return None
            return (high.value << 32) + low


def get_backend(root: Path) -> Backend:
    """root のある環境で使う透過圧縮の実装を返す。対応しなければ、理由を持つ Backend を返す。"""
    if sys.platform == "win32":  # pragma: no cover
        return NtfsBackend()
    if sys.platform.startswith("linux"):
        return _linux_backend(root)
    if sys.platform == "darwin":
        return Backend("macOS（APFS）の透過圧縮には、まだ対応していません")
    return Backend("この OS では透過圧縮に対応していません")


def same_path(a: str, b: str | Path) -> bool:
    return _norm(a) == _norm(str(b))
