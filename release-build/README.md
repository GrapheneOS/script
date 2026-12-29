# Release builds

[build](build) makes a release of an app, or of the grapheneos.org web site, in
two Firecracker VMs, as your own user, without root. The code that runs during
the build, such as Gradle plugins, dependencies and npm packages, cannot reach
the files of the host. The VM that makes the release has no network and uses
only the dependencies that the project's source pins by hash.

## Building a release

```sh
release-build/build ~/src/Backup 1.2.3
```

The first argument is a git checkout of the project, whose directory name
selects its entry in [projects.toml](projects.toml). The second is any tag,
branch or commit in it. Uncommitted changes, untracked files, submodules and
the content of Git LFS files are not part of the build.

The outputs go to a new directory, by default `./<project>-<rev>`. The build
prints the commit it built and the sha256 of each output file. It does not
check tag signatures, so check that the commit is the one you meant. The APK
is not signed.

A release of Backup takes 5 to 10 minutes. It downloads about 860 MB of
dependencies, because no build keeps them for the next one. The first build
takes several minutes more, because it downloads another 650 MB and builds the
guest kernel. `build --help` lists the options.

## Building the web site

```sh
rm -rf ~/grapheneos.org-build
release-build/build ~/src/grapheneos.org main --out ~/grapheneos.org-build
(cd ~/src/grapheneos.org && ./deploy-static ~/grapheneos.org-build)
```

`deploy-static` uploads the build and needs the SSH keys, so it runs on the
host. It takes the nginx configuration and `mirrors` from the checkout, so have
the same commit checked out, without uncommitted changes.

The site shows the numbers of the current OS releases. The host downloads them
for each build and keeps them in `os-releases.txt` with the outputs, so build
the site again after an OS release.

A malicious package that the lock files pin cannot reach the SSH keys, but it
can still change every file of the site.

## Requirements

Builds run only on x86_64 Arch Linux and need:

- these packages:

  ```sh
  sudo pacman -S --needed python git bubblewrap arch-install-scripts e2fsprogs base-devel bc libelf
  ```

- `/dev/kvm` readable and writable by you, as it is on Arch by default;
- unprivileged user namespaces. The `linux-hardened` kernel needs
  `kernel.unprivileged_userns_clone=1` for them;
- a systemd user session, as a normal login starts it. It ends when you log
  out, and stops the build, unless you run `loginctl enable-linger`;
- subordinate user and group ids. If
  `grep "^$USER:" /etc/subuid /etc/subgid` does not print a line for each
  file, add a range that no other user has, for example:

  ```sh
  sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 "$USER"
  ```

- memory for one VM at a time, up to 24 GiB each. Backup uses about 15 GiB.
  `--mem-mib` lowers the limit;
- 22 GiB free on the disk of the cache, for each build that runs at the same
  time. Backup uses about 5 GiB of it.

## How it works

1. The host prepares Firecracker, a minimal guest kernel
   ([kernel/guest.config](kernel/guest.config)), a root file system of Arch
   packages and an image with the JDK and the Android SDK, and keeps them in
   the cache. [toolchain.toml](toolchain.toml) pins the downloads by sha256;
   the host's pacman keyring checks the Arch packages.
2. The **fetch VM** gets the source at the revision and runs the release tasks
   with a fresh Gradle home, so that Gradle downloads what it needs in the
   usual way. Its only network access is a proxy on the host,
   [host/proxy.py](host/proxy.py), which connects only to port 443 of the hosts
   in [allowed-hosts.txt](allowed-hosts.txt). Some of them are on CDNs that
   also serve other sites, and the proxy does not check which site is asked
   for. Nothing from this VM is trusted.
3. The **build VM** has no network. First,
   [guest/depfilter.py](guest/depfilter.py) keeps only the downloads whose
   hash the source pins and drops everything else. Then Gradle runs the same
   tasks offline with strict dependency verification.

   For a project without Gradle, both VMs run its setup script instead, and the
   build VM then runs its build script. The hashes are those in
   `package-lock.json` and `requirements.txt`.
4. The host unpacks the outputs that [projects.toml](projects.toml) lists. It
   accepts only regular files and directories with plain names.

Each Firecracker process runs in bubblewrap, with nothing of the host but
`/dev/kvm` and the files of its VM. The comments at the top of the files in
[host/](host/) and [guest/](guest/) describe the details.

## Logs and the cache

The cache is `~/.cache/release-build` by default. `--cache` takes a new directory
or the cache of earlier builds. Each build cleans up what it no longer needs
there, and removes the disks of its VMs when it ends.

The logs stay in `runs/<time>` until you remove them: `fetch.log` and
`build.log` are the consoles of the VMs, and `proxy.log` lists every request of
the fetch VM. Code in a VM can write anything to its console, so only the last
lines that the build prints, without `[fetch]` or `[build]` before them, are
the result.

## Adding a project

A project with Gradle needs:

- to build with the JDK that [toolchain.toml](toolchain.toml) pins, now 25. The
  VMs have no other one, and Gradle does not download any there;
- dependency verification enabled, with a sha256 or sha512 in
  `gradle/verification-metadata.xml` for every artifact that the release
  tasks use. [scripts/README.md](https://github.com/GrapheneOS/app-docs/blob/main/scripts/README.md)
  in app-docs says how to generate it;
- `distributionSha256Sum` in `gradle/wrapper/gradle-wrapper.properties`;
- for Kotlin/Wasm or Kotlin/JS, its `yarn.lock` in `kotlin-js-store`. If an
  entry has no integrity hash, add one to
  [guest/npm-pins.txt](guest/npm-pins.txt);
- the Android SDK packages it uses in [toolchain.toml](toolchain.toml), with
  the NDK if it sets `ndkVersion`. AGP does not download SDK packages in the
  VMs. Without the NDK it cannot build C or C++ code, and packs prebuilt
  native libraries unstripped with only a warning.

A project without Gradle needs:

- a `package-lock.json` whose packages all come from registry.npmjs.org;
- a `requirements.txt` with the sha256 of every wheel;
- a setup script that installs both, and a build script that makes the outputs
  and downloads nothing;
- the programs that these scripts run in the packages of
  [toolchain.toml](toolchain.toml).

Add an entry for it to [projects.toml](projects.toml) and run a build. If the
fetch step fails because the proxy denied a host, the build prints its name.
Add it to [allowed-hosts.txt](allowed-hosts.txt) only if you expect the build
to download from it. If a VM runs out of disk space, raise its sizes in
[host/steps.py](host/steps.py).

## Tests

The tests need `python-pytest`. Run them from this directory:

```sh
python3 -B -m pytest -q -p no:cacheprovider tests
```
