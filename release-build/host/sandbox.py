"""bubblewrap command lines, which share nothing of the host but what the caller lists."""


def isolated(binds, env, chdir):
    """A bwrap command line without a network that shares only binds.

    binds: (option, source, target) tuples, such as ("--bind", path, "/build").
    """
    command = [
        "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--proc", "/proc",
        "--dev", "/dev",
    ]
    for bind in binds:
        command += bind
    command.append("--clearenv")
    for name, value in env.items():
        command += ["--setenv", name, value]
    return command + ["--chdir", chdir]


def bwrap(binds, env, chdir="/", network=False):
    """A command line for a tool of the host, which also needs /usr and, optionally, the network."""
    command = isolated([("--ro-bind", "/usr", "/usr"), *binds], {"PATH": "/usr/bin", "HOME": "/tmp", **env}, chdir)
    command += [
        "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/bin", "/sbin",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib", "/lib64",
        "--tmpfs", "/tmp",
    ]
    return command + ["--share-net"] if network else command
