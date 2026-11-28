"""
Device self-management for Vasili: self-update from git + clone the running
card to another disk (NVMe / USB / SATA).

This backs the web UI's **System** page. It runs inside the root vasili process
(the service is ``User=root``), so every privileged command here is invoked
directly — there is no sudo/pkexec wrapper, matching the rest of the codebase.

Design notes
------------
* The codebase has no streamed-subprocess helper, so this module provides one
  (:func:`run_streaming`): it line-buffers a child's combined stdout/stderr and
  calls back per line, which is how we feed live progress to the browser.
* All long operations run on a ``threading.Thread`` (the Flask-SocketIO server
  is in threading mode — no eventlet/gevent), and push progress through an
  injected ``emit`` callback that vasili.py wires to
  ``socketio.emit('system_progress', payload)``.
* Only ONE system job (update or clone) may run at a time; a lock enforces it.

Nothing here writes ``config.yaml`` (treated as immutable boot config elsewhere).
"""

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)


class SystemTaskError(Exception):
    """A system task (update/clone) failed."""


class SystemBusyError(Exception):
    """Another system job is already running."""


def run_streaming(argv, on_line: Callable[[str], None],
                  cwd: Optional[str] = None,
                  env: Optional[dict] = None,
                  check: bool = True,
                  input_text: Optional[str] = None) -> int:
    """Run ``argv``, streaming combined stdout+stderr line-by-line to ``on_line``.

    Returns the exit code. Raises :class:`SystemTaskError` if ``check`` and the
    command exits non-zero. ``input_text`` (if given) is written to stdin, which
    lets us pipe e.g. an ``sfdisk`` dump into ``sfdisk`` on the target.
    """
    on_line('$ ' + ' '.join(argv))
    proc = subprocess.Popen(
        argv, cwd=cwd, env=env, text=True, bufsize=1,
        stdin=(subprocess.PIPE if input_text is not None else None),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    if input_text is not None:
        try:
            proc.stdin.write(input_text)
            proc.stdin.close()
        except BrokenPipeError:
            pass
    assert proc.stdout is not None
    for line in proc.stdout:
        on_line(line.rstrip('\n'))
    rc = proc.wait()
    if check and rc != 0:
        raise SystemTaskError(f'`{argv[0]}` exited {rc}')
    return rc


def _run(argv, timeout: int = 15) -> subprocess.CompletedProcess:
    """Quick capture of a short command (no streaming). Never raises on rc."""
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


# ---------------------------------------------------------------------------
# Pure parsing helpers (unit-testable without hardware / a real git checkout)
# ---------------------------------------------------------------------------
def parse_lsblk_disks(lsblk_json: str, source_disk: Optional[str]) -> list:
    """Turn ``lsblk -J -b -o ...`` JSON into a list of candidate target disks.

    The source/root disk is included but flagged ``is_source`` so the UI can
    show-but-disable it. Loop/ram/zram devices are dropped.
    """
    try:
        data = json.loads(lsblk_json)
    except (ValueError, TypeError):
        return []
    out = []
    for dev in data.get('blockdevices', []):
        if dev.get('type') != 'disk':
            continue
        name = dev.get('name', '')
        path = dev.get('path') or (f'/dev/{name}' if name else '')
        if not path or name.startswith(('loop', 'ram', 'zram')):
            continue
        try:
            size = int(dev.get('size') or 0)
        except (ValueError, TypeError):
            size = 0
        out.append({
            'path': path,
            'name': name,
            'size': size,
            'size_h': _human_bytes(size),
            'model': (dev.get('model') or '').strip() or 'unknown',
            'tran': (dev.get('tran') or '').strip() or 'unknown',
            'removable': bool(dev.get('rm')),
            'readonly': bool(dev.get('ro')),
            'mountpoints': [m for m in (dev.get('mountpoints') or []) if m],
            'is_source': bool(source_disk) and path == source_disk,
        })
    out.sort(key=lambda d: d['path'])
    return out


def _human_bytes(n: int) -> str:
    step = 1024.0
    units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
    f = float(n)
    for u in units:
        if f < step or u == units[-1]:
            return f'{f:.0f} {u}' if u == 'B' else f'{f:.1f} {u}'
        f /= step
    return f'{n} B'


def rewrite_root_partuuid(cmdline: str, new_partuuid: str) -> str:
    """Rewrite ``root=PARTUUID=...`` in a Pi ``cmdline.txt`` to ``new_partuuid``."""
    if re.search(r'root=PARTUUID=\S+', cmdline):
        return re.sub(r'root=PARTUUID=\S+', f'root=PARTUUID={new_partuuid}', cmdline)
    if re.search(r'root=\S+', cmdline):
        return re.sub(r'root=\S+', f'root=PARTUUID={new_partuuid}', cmdline)
    return cmdline


def rewrite_fstab_partuuids(fstab: str, boot_partuuid: str, root_partuuid: str) -> str:
    """Point an fstab's ``/`` and ``/boot/firmware`` entries at new PARTUUIDs.

    Only the PARTUUID= device field of those two mount lines is changed; all
    other lines, options and comments are preserved verbatim.
    """
    out = []
    for line in fstab.splitlines():
        s = line.strip()
        if not s or s.startswith('#'):
            out.append(line)
            continue
        fields = line.split()
        if len(fields) >= 2 and fields[0].startswith('PARTUUID='):
            mnt = fields[1]
            if mnt == '/':
                fields[0] = f'PARTUUID={root_partuuid}'
                line = _rejoin_fstab(line, fields[0])
            elif mnt in ('/boot/firmware', '/boot'):
                fields[0] = f'PARTUUID={boot_partuuid}'
                line = _rejoin_fstab(line, fields[0])
        out.append(line)
    tail = '\n' if fstab.endswith('\n') else ''
    return '\n'.join(out) + tail


def _rejoin_fstab(original: str, new_first_field: str) -> str:
    """Replace only the first whitespace-delimited field, keeping spacing."""
    m = re.match(r'(\s*)(\S+)(\s.*)$', original)
    if not m:
        return new_first_field
    return f'{m.group(1)}{new_first_field}{m.group(3)}'


# ---------------------------------------------------------------------------
class SystemManager:
    """Owns the update + clone operations and the single-job lifecycle."""

    CLONE_MNT = '/mnt/vasili-clone'

    def __init__(self, install_dir: str = '/opt/vasili',
                 git_remote: str = 'https://github.com/metahertz/vasili.git',
                 git_branch: str = 'main',
                 emit: Optional[Callable[[dict], None]] = None):
        self.install_dir = install_dir
        self.git_remote = git_remote
        self.git_branch = git_branch
        self._emit = emit or (lambda payload: None)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._job: Optional[dict] = None   # current/last job state
        self._cancel = threading.Event()

    # -- emit / job state ---------------------------------------------------
    def set_emit(self, emit: Callable[[dict], None]) -> None:
        self._emit = emit

    def _progress(self, job: str, phase: str = '', line: str = '',
                  pct: Optional[float] = None, done: bool = False,
                  error: Optional[str] = None) -> None:
        if self._job is not None:
            if phase:
                self._job['phase'] = phase
            if pct is not None:
                self._job['pct'] = pct
            if done:
                self._job['running'] = False
            if error:
                self._job['error'] = error
        payload = {'job': job, 'phase': phase, 'pct': pct,
                   'line': line, 'done': done, 'error': error,
                   'ts': time.time()}
        try:
            self._emit(payload)
        except Exception as e:   # never let a dead socket kill the worker
            logger.debug(f'system_progress emit failed: {e}')

    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def job_status(self) -> dict:
        return dict(self._job) if self._job else {'running': False}

    def _start(self, job: str, target_fn, *args) -> dict:
        if self.busy():
            raise SystemBusyError('another system task is running')
        self._cancel.clear()
        self._job = {'job': job, 'phase': 'starting', 'pct': None,
                     'running': True, 'error': None, 'started': time.time()}

        def runner():
            try:
                target_fn(*args)
            except Exception as e:   # noqa: BLE001 - surface everything to UI
                logger.exception(f'system task {job} failed')
                self._progress(job, phase='error', line=str(e),
                               done=True, error=str(e))
            else:
                if not (self._job and self._job.get('error')):
                    self._progress(job, phase='done', done=True)

        self._thread = threading.Thread(target=runner, name=f'system-{job}',
                                        daemon=True)
        self._thread.start()
        return self.job_status()

    def cancel(self) -> None:
        self._cancel.set()

    def _check_cancelled(self) -> None:
        if self._cancel.is_set():
            raise SystemTaskError('cancelled by user')

    # -- info ---------------------------------------------------------------
    def _git(self, *args, timeout: int = 60) -> subprocess.CompletedProcess:
        return _run(['git', '-C', self.install_dir, *args], timeout=timeout)

    def has_git(self) -> bool:
        return os.path.isdir(os.path.join(self.install_dir, '.git'))

    def root_disk(self) -> Optional[str]:
        """The whole-disk device backing ``/`` (e.g. /dev/mmcblk0, /dev/sda)."""
        r = _run(['findmnt', '-no', 'SOURCE', '/'])
        part = (r.stdout or '').strip()
        if not part:
            return None
        pk = _run(['lsblk', '-no', 'PKNAME', part])
        parent = (pk.stdout or '').strip().splitlines()
        if parent and parent[0]:
            return f'/dev/{parent[0]}'
        return part

    def info(self) -> dict:
        has_git = self.has_git()
        branch = sha = sha_full = ''
        dirty = False
        if has_git:
            branch = (self._git('rev-parse', '--abbrev-ref', 'HEAD').stdout or '').strip()
            sha_full = (self._git('rev-parse', 'HEAD').stdout or '').strip()
            sha = sha_full[:9]
            dirty = bool((self._git('status', '--porcelain').stdout or '').strip())
        svc = (_run(['systemctl', 'is-active', 'vasili']).stdout or '').strip() or 'unknown'
        up = _run(['uptime', '-p'])
        root = self.root_disk()
        root_used = ''
        df = _run(['df', '-h', '--output=pcent', '/'])
        lines = [l.strip() for l in (df.stdout or '').splitlines() if l.strip()]
        if len(lines) >= 2:
            root_used = lines[1]
        return {
            'has_git': has_git,
            'branch': branch,
            'tracking_branch': self.git_branch,
            'sha': sha,
            'sha_full': sha_full,
            'dirty': dirty,
            'remote': self.git_remote,
            'service': svc,
            'uptime': (up.stdout or '').strip(),
            'install_dir': self.install_dir,
            'root_disk': root,
            'root_used': root_used,
        }

    # -- update -------------------------------------------------------------
    def check_update(self) -> dict:
        """Fetch and report how far behind origin/<branch> the checkout is."""
        if not self.has_git():
            return {'has_git': False, 'behind': 0, 'changelog': [],
                    'remote_sha': '', 'error': None}
        f = self._git('fetch', '--prune', 'origin', self.git_branch, timeout=120)
        if f.returncode != 0:
            return {'has_git': True, 'behind': 0, 'changelog': [],
                    'remote_sha': '', 'error': (f.stderr or 'git fetch failed').strip()}
        rng = f'HEAD..origin/{self.git_branch}'
        log = self._git('log', '--oneline', '--no-decorate', rng)
        changelog = [l for l in (log.stdout or '').splitlines() if l.strip()]
        remote_sha = (self._git('rev-parse', f'origin/{self.git_branch}').stdout or '').strip()
        return {'has_git': True, 'behind': len(changelog),
                'changelog': changelog, 'remote_sha': remote_sha[:9], 'error': None}

    def start_update(self) -> dict:
        return self._start('update', self._do_update)

    def _do_update(self) -> None:
        job = 'update'
        em = lambda line, **kw: self._progress(job, line=line, **kw)
        venv_pip = os.path.join(self.install_dir, 'venv', 'bin', 'pip')
        req = os.path.join(self.install_dir, 'requirements.txt')

        # git must trust this dir (we run as root; the checkout may be owned by
        # another user when deployed).
        _run(['git', 'config', '--global', '--add', 'safe.directory', self.install_dir])

        if not self.has_git():
            em('No git checkout found — bootstrapping from ' + self.git_remote,
               phase='bootstrap')
            run_streaming(['git', 'init'], em, cwd=self.install_dir)
            run_streaming(['git', 'remote', 'add', 'origin', self.git_remote],
                          em, cwd=self.install_dir, check=False)
        self._check_cancelled()

        em('Fetching origin/' + self.git_branch, phase='fetch')
        run_streaming(['git', '-C', self.install_dir, 'fetch', '--prune',
                       'origin', self.git_branch], em)
        self._check_cancelled()

        em('Resetting to origin/' + self.git_branch, phase='reset')
        run_streaming(['git', '-C', self.install_dir, 'reset', '--hard',
                       f'origin/{self.git_branch}'], em)
        # Make sure HEAD is on the branch (not detached) for future `git status`.
        run_streaming(['git', '-C', self.install_dir, 'checkout', '-B',
                       self.git_branch, f'origin/{self.git_branch}'], em, check=False)
        self._check_cancelled()

        if os.path.exists(venv_pip) and os.path.exists(req):
            em('Installing Python dependencies', phase='pip')
            run_streaming([venv_pip, 'install', '--no-cache-dir', '--no-compile',
                           '-r', req], em)
        else:
            em('venv pip or requirements.txt missing — skipping pip install',
               phase='pip')

        new_sha = (self._git('rev-parse', '--short', 'HEAD').stdout or '').strip()
        em(f'Updated to {new_sha}. Restarting service…', phase='restarting')
        self._schedule_restart()
        self._progress(job, phase='restarting', line='Service restart scheduled',
                       done=True)

    def _schedule_restart(self, reboot: bool = False) -> None:
        """Restart the service (or reboot) a couple of seconds from now, in a way
        that survives this process exiting mid-call."""
        cmd = 'reboot' if reboot else 'systemctl restart vasili'
        # Prefer a transient systemd timer (clean, detached from us).
        if shutil.which('systemd-run'):
            r = _run(['systemd-run', '--on-active=2', '--unit',
                      'vasili-selfrestart', 'bash', '-c', cmd])
            if r.returncode == 0:
                return
        # Fallback: fully detached shell.
        subprocess.Popen(['setsid', 'bash', '-c', f'sleep 2; {cmd}'],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def restart_service(self, reboot: bool = False) -> None:
        self._schedule_restart(reboot=reboot)

    # -- disks / clone ------------------------------------------------------
    def list_disks(self) -> list:
        r = _run(['lsblk', '-J', '-b', '-o',
                  'NAME,PATH,TYPE,SIZE,MODEL,TRAN,RM,RO,MOUNTPOINTS'])
        return parse_lsblk_disks(r.stdout or '{}', self.root_disk())

    def start_clone(self, target: str, confirm: str) -> dict:
        self._validate_clone_target(target, confirm)
        return self._start('clone', self._do_clone, target)

    def _validate_clone_target(self, target: str, confirm: str) -> None:
        if not target or not target.startswith('/dev/'):
            raise SystemTaskError('invalid target device')
        if not os.path.exists(target):
            raise SystemTaskError(f'{target} does not exist')
        src = self.root_disk()
        if src and os.path.realpath(target) == os.path.realpath(src):
            raise SystemTaskError('refusing to clone onto the running system disk')
        if confirm.strip() != os.path.basename(target):
            raise SystemTaskError(
                f"confirmation '{confirm}' does not match '{os.path.basename(target)}'")
        disks = {d['path']: d for d in self.list_disks()}
        info = disks.get(target)
        if info is None:
            raise SystemTaskError(f'{target} is not a whole disk')
        if info['is_source']:
            raise SystemTaskError('refusing to clone onto the running system disk')
        if info['mountpoints']:
            raise SystemTaskError(
                f'{target} has mounted partitions ({info["mountpoints"]}); unmount first')
        used = self._root_used_bytes()
        if used and info['size'] and info['size'] < used:
            raise SystemTaskError(
                f'target too small: {info["size_h"]} < {_human_bytes(used)} in use')

    def _root_used_bytes(self) -> int:
        r = _run(['df', '-B1', '--output=used', '/'])
        lines = [l.strip() for l in (r.stdout or '').splitlines() if l.strip()]
        if len(lines) >= 2 and lines[1].isdigit():
            return int(lines[1])
        return 0

    def _part(self, disk: str, n: int) -> str:
        """Partition path: /dev/sdaN vs /dev/nvme0n1pN / /dev/mmcblk0pN."""
        return f'{disk}p{n}' if disk[-1].isdigit() else f'{disk}{n}'

    def _do_clone(self, target: str) -> None:
        job = 'clone'
        em = lambda line, **kw: self._progress(job, line=line, **kw)
        src = self.root_disk()
        if not src:
            raise SystemTaskError('could not determine source disk')
        src_boot = self._boot_source()
        tgt_p1 = self._part(target, 1)
        tgt_p2 = self._part(target, 2)
        boot_mnt = os.path.join(self.CLONE_MNT, 'boot', 'firmware')

        try:
            em(f'Cloning {src} → {target}', phase='partition', pct=0)
            # 1. Replicate the MBR partition table, then give the clone a fresh
            #    disk identifier so its PARTUUIDs differ from the source (no
            #    duplicate-root ambiguity when both disks are attached).
            dump = _run(['sfdisk', '--dump', src]).stdout or ''
            run_streaming(['sfdisk', target], em, input_text=dump)
            new_id = '0x' + os.urandom(4).hex()
            run_streaming(['sfdisk', '--disk-id', target, new_id], em, check=False)
            run_streaming(['partprobe', target], em, check=False)
            self._check_cancelled()

            # 2. Grow partition 2 to fill the (larger) target disk.
            em('Expanding root partition', phase='partition', pct=5)
            run_streaming(['growpart', target, '2'], em, check=False)
            run_streaming(['partprobe', target], em, check=False)

            # 3. Fresh filesystems (new UUIDs).
            em('Creating filesystems', phase='mkfs', pct=10)
            run_streaming(['mkfs.vfat', '-F', '32', tgt_p1], em)
            run_streaming(['mkfs.ext4', '-F', tgt_p2], em)
            self._check_cancelled()

            # 4. Mount + rsync.
            em('Mounting target', phase='copy', pct=12)
            os.makedirs(self.CLONE_MNT, exist_ok=True)
            run_streaming(['mount', tgt_p2, self.CLONE_MNT], em)
            os.makedirs(boot_mnt, exist_ok=True)
            run_streaming(['mount', tgt_p1, boot_mnt], em)

            em('Copying root filesystem (this takes a while)', phase='copy', pct=15)
            self._rsync_with_progress(
                '/', self.CLONE_MNT + '/', em, base_pct=15, span_pct=70,
                extra_excludes=['/boot/firmware/*'])
            self._check_cancelled()

            em('Copying boot partition', phase='copy', pct=86)
            src_boot_path = src_boot if src_boot.endswith('/') else src_boot + '/'
            self._rsync_with_progress(src_boot_path, boot_mnt + '/', em,
                                      base_pct=86, span_pct=6)

            # 5. Fixups.
            em('Rewriting PARTUUIDs + machine-id', phase='fixup', pct=94)
            self._apply_fixups(tgt_p1, tgt_p2, boot_mnt, em)

            em('Flushing writes', phase='fixup', pct=98)
            run_streaming(['sync'], em, check=False)
            em(f'Clone complete → {target}. You can now boot from it.',
               phase='done', pct=100)
        finally:
            run_streaming(['umount', boot_mnt], em, check=False)
            run_streaming(['umount', self.CLONE_MNT], em, check=False)

    def _boot_source(self) -> str:
        """Mountpoint of the boot/firmware partition on the running system."""
        for cand in ('/boot/firmware', '/boot'):
            if os.path.ismount(cand):
                return cand
        return '/boot/firmware'

    def _rsync_with_progress(self, src: str, dst: str, em, base_pct: float,
                             span_pct: float, extra_excludes=None) -> None:
        excludes = ['/proc/*', '/sys/*', '/dev/*', '/run/*', '/mnt/*',
                    '/media/*', '/tmp/*', '/lost+found',
                    self.CLONE_MNT + '/*']
        if extra_excludes:
            excludes += extra_excludes
        argv = ['rsync', '-aHAXx', '--delete', '--info=progress2',
                '--no-inc-recursive']
        for ex in excludes:
            argv += ['--exclude', ex]
        argv += [src, dst]
        argv0 = argv
        # Stream rsync, mapping its overall % into [base, base+span].
        proc = subprocess.Popen(argv0, text=True, bufsize=1,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        em('$ ' + ' '.join(argv0))
        assert proc.stdout is not None
        last_emit = 0.0
        for raw in iter(proc.stdout.readline, ''):
            line = raw.rstrip('\n')
            m = re.search(r'(\d+)%', line)
            if m:
                now = time.time()
                if now - last_emit >= 0.5:   # throttle chatty progress
                    pct = base_pct + span_pct * (int(m.group(1)) / 100.0)
                    self._progress('clone', phase='copy', line=line, pct=round(pct, 1))
                    last_emit = now
            elif line:
                em(line)
            if self._cancel.is_set():
                proc.terminate()
                break
        rc = proc.wait()
        if self._cancel.is_set():
            raise SystemTaskError('cancelled by user')
        # rsync rc 24 = "some files vanished during transfer" — benign on a live FS.
        if rc not in (0, 24):
            raise SystemTaskError(f'rsync exited {rc}')

    def _partuuid(self, part: str) -> str:
        return (_run(['blkid', '-s', 'PARTUUID', '-o', 'value', part]).stdout or '').strip()

    def _apply_fixups(self, tgt_p1: str, tgt_p2: str, boot_mnt: str, em) -> None:
        boot_uuid = self._partuuid(tgt_p1)
        root_uuid = self._partuuid(tgt_p2)
        em(f'target PARTUUIDs: boot={boot_uuid or "?"} root={root_uuid or "?"}')

        cmdline_path = os.path.join(boot_mnt, 'cmdline.txt')
        if root_uuid and os.path.exists(cmdline_path):
            with open(cmdline_path) as f:
                cmdline = f.read()
            new = rewrite_root_partuuid(cmdline, root_uuid)
            with open(cmdline_path, 'w') as f:
                f.write(new)
            em('updated boot/firmware/cmdline.txt')

        fstab_path = os.path.join(self.CLONE_MNT, 'etc', 'fstab')
        if boot_uuid and root_uuid and os.path.exists(fstab_path):
            with open(fstab_path) as f:
                fstab = f.read()
            with open(fstab_path, 'w') as f:
                f.write(rewrite_fstab_partuuids(fstab, boot_uuid, root_uuid))
            em('updated etc/fstab')

        # Fresh identity on the clone's first boot.
        mid = os.path.join(self.CLONE_MNT, 'etc', 'machine-id')
        try:
            if os.path.exists(mid):
                with open(mid, 'w') as f:
                    f.write('')
                em('cleared etc/machine-id (regenerated on first boot)')
        except OSError as e:
            em(f'machine-id reset skipped: {e}')

        # Best-effort note: on Raspberry Pi, booting from NVMe/USB may require a
        # one-time EEPROM boot-order change (Ubuntu images often lack the
        # rpi-eeprom tools), so we only advise rather than fail.
        em('NOTE: if the Pi will not boot from this disk, set the firmware boot '
           'order to prefer NVMe/USB (raspi-config / rpi-eeprom-config on '
           'Raspberry Pi OS, or the bootloader menu).')
