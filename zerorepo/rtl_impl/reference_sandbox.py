"""Exec bubblewrap with a syscall filter for model-writable RTL directories."""

import ctypes
import errno
import os
import sys
import tempfile


def main():
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_export_bpf.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    rules = lib.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not rules:
        raise RuntimeError("Cannot initialize the RTL sandbox syscall policy")
    policy = tempfile.TemporaryFile(dir="/tmp")
    fd = policy.fileno()
    os.set_inheritable(fd, True)
    try:
        # Host verification consumes ordinary files from writable mounts.
        # Prevent creating filesystem aliases and special objects in those mounts.
        syscalls = [b"symlink", b"symlinkat", b"link", b"linkat", b"mknod", b"mknodat",
                    b"io_uring_setup", b"io_uring_enter", b"io_uring_register"]
        if sys.argv[1] == "offline":
            syscalls.extend([b"socket", b"socketpair"])
        for name in syscalls:
            number = lib.seccomp_syscall_resolve_name(name)
            if number >= 0 and lib.seccomp_rule_add(rules, 0x00050000 | errno.EPERM, number, 0):
                raise RuntimeError(f"Cannot install the RTL sandbox rule for {name.decode()}")
        if lib.seccomp_export_bpf(rules, fd):
            raise RuntimeError("Cannot export the RTL sandbox syscall policy")
    finally:
        lib.seccomp_release(rules)
    os.lseek(fd, 0, os.SEEK_SET)
    program = sys.argv[2]
    os.execv(program, [program, "--seccomp", str(fd), *sys.argv[3:]])


if __name__ == "__main__":
    main()
