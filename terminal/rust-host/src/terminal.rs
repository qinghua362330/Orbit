use std::env;
use std::fs::{self, File};
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::thread::sleep;
use std::time::{Duration, Instant};

use nix::fcntl::{fcntl, FcntlArg, FdFlag, OFlag};
use nix::libc;
use nix::pty::{openpty, Winsize};
use nix::sys::signal::{killpg, Signal};
use nix::unistd::{setsid, Pid};

pub fn size(cols: u16, rows: u16) -> Option<Winsize> {
    ((2..=500).contains(&cols) && (1..=250).contains(&rows)).then_some(Winsize {
        ws_col: cols,
        ws_row: rows,
        ws_xpixel: 0,
        ws_ypixel: 0,
    })
}

fn valid_slot(id: &str) -> bool {
    id.strip_prefix("slot").is_some_and(|suffix| {
        suffix.len() <= 4 && !suffix.starts_with('0') && suffix.bytes().all(|c| c.is_ascii_digit())
    })
}

// Use the worker's actual interpreter, never PATH or an executable argument.
#[cfg(target_os = "macos")]
fn parent_path(parent: Pid) -> io::Result<PathBuf> {
    use std::ffi::OsStr;
    use std::os::unix::ffi::OsStrExt;
    let mut path = [0_u8; libc::PROC_PIDPATHINFO_MAXSIZE as usize];
    // SAFETY: path is a writable byte array of the exact supplied length.
    let n =
        unsafe { libc::proc_pidpath(parent.as_raw(), path.as_mut_ptr().cast(), path.len() as u32) };
    if n <= 0 {
        return Err(io::Error::last_os_error());
    }
    let end = path.iter().position(|b| *b == 0).unwrap_or(path.len());
    Ok(PathBuf::from(OsStr::from_bytes(&path[..end])))
}

#[cfg(target_os = "linux")]
fn parent_path(parent: Pid) -> io::Result<PathBuf> {
    fs::read_link(format!("/proc/{parent}/exe"))
}

fn attachment(parent: Pid) -> io::Result<Command> {
    let denied = || io::Error::from(io::ErrorKind::PermissionDenied);
    let instance = env::var("SLOT_INSTANCE").map_err(|_| denied())?;
    let state = PathBuf::from(env::var_os("SLOT_VM_HOME").ok_or_else(denied)?);
    if !valid_slot(&instance) || !state.is_absolute() {
        return Err(denied());
    }
    let interpreter = parent_path(parent)?;
    let name = interpreter
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or_else(denied)?;
    if !interpreter.is_absolute()
        || !(name == "Python"
            || name.strip_prefix("python").is_some_and(|v| {
                v.trim_end_matches('t')
                    .bytes()
                    .all(|b| b == b'.' || b.is_ascii_digit())
            }))
    {
        return Err(denied());
    }

    let exe = env::current_exe()?;
    let base = exe
        .parent()
        .and_then(|p| p.parent())
        .ok_or_else(denied)?
        .join("terminal");
    let script = base.join("vm.py");
    if env::current_dir()? != base || !fs::symlink_metadata(&script)?.is_file() {
        return Err(denied());
    }
    let mut command = Command::new(interpreter);
    command
        .arg("-I")
        .arg("-B")
        .arg(script)
        .arg("attach")
        .current_dir(base)
        .env_clear()
        .env("SLOT_INSTANCE", instance)
        .env("SLOT_VM_HOME", state)
        .env("PATH", "/usr/bin:/bin:/usr/sbin:/sbin");
    for key in ["HOME", "USER", "LANG", "LOGNAME", "TMPDIR"] {
        if let Some(value) = env::var_os(key) {
            command.env(key, value);
        }
    }
    Ok(command)
}

pub struct Terminal {
    pub master: File,
    child: Option<Child>,
    group: Pid,
}

impl Terminal {
    pub fn attach(parent: Pid, size: Winsize) -> io::Result<Self> {
        let mut command = attachment(parent)?;
        let pair = openpty(&size, None)?;
        for fd in [&pair.master, &pair.slave] {
            fcntl(fd, FcntlArg::F_SETFD(FdFlag::FD_CLOEXEC))?;
        }
        fcntl(&pair.master, FcntlArg::F_SETFL(OFlag::O_NONBLOCK))?;
        command
            .stdin(Stdio::from(pair.slave.try_clone()?))
            .stdout(Stdio::from(pair.slave.try_clone()?))
            .stderr(Stdio::from(pair.slave));
        // SAFETY: the only post-fork operation is the async-signal-safe setsid.
        // vm.py attach takes ownership of the controlling TTY before execing ssh.
        unsafe {
            command.pre_exec(|| setsid().map(|_| ()).map_err(io::Error::from));
        }
        let child = command.spawn()?;
        Ok(Self {
            master: File::from(pair.master),
            group: Pid::from_raw(child.id() as i32),
            child: Some(child),
        })
    }

    pub fn resize(&self, size: Winsize) -> io::Result<()> {
        // SAFETY: the live PTY master accepts a pointer to winsize for TIOCSWINSZ.
        if unsafe { libc::ioctl(self.master.as_raw_fd(), libc::TIOCSWINSZ, &size) } < 0 {
            return Err(io::Error::last_os_error());
        }
        let _ = killpg(self.group, Signal::SIGWINCH);
        Ok(())
    }

    pub fn exited(&self) -> io::Result<bool> {
        // Keep the PID reserved through process-group cleanup even if an
        // inherited slave descriptor prevents the master from seeing EOF.
        // SAFETY: waitid fills siginfo_t or returns zero with no state change.
        unsafe {
            let mut info: libc::siginfo_t = std::mem::zeroed();
            if libc::waitid(
                libc::P_PID,
                self.group.as_raw() as libc::id_t,
                &mut info,
                libc::WEXITED | libc::WNOHANG | libc::WNOWAIT,
            ) < 0
            {
                return Err(io::Error::last_os_error());
            }
            Ok(info.si_pid() != 0)
        }
    }

    pub fn finish(&mut self, graceful: bool) -> io::Result<i32> {
        let Some(mut child) = self.child.take() else {
            return Ok(1);
        };
        if graceful {
            let deadline = Instant::now() + Duration::from_secs(1);
            while matches!(self.exited(), Ok(false)) && Instant::now() < deadline {
                sleep(Duration::from_millis(10));
            }
        }
        // Nobody else waits on this child. Never signal after wait() frees its PID.
        if killpg(self.group, Signal::SIGTERM).is_ok() {
            sleep(Duration::from_millis(200));
            let _ = killpg(self.group, Signal::SIGKILL);
        }
        let status = child.wait()?;
        Ok(status
            .code()
            .unwrap_or_else(|| -status.signal().unwrap_or(1)))
    }
}

impl Drop for Terminal {
    fn drop(&mut self) {
        let _ = self.finish(false);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strict_slot_names_and_dimensions() {
        for id in ["slot", "slot1", "slot9999"] {
            assert!(valid_slot(id));
        }
        for id in [
            "",
            "slot0",
            "slot01",
            "slot10000",
            "slot../x",
            "slot1\n",
            "slot1;sh",
        ] {
            assert!(!valid_slot(id));
        }
        assert!(size(2, 1).is_some() && size(500, 250).is_some());
        for (x, y) in [(1, 5), (80, 0), (501, 24), (80, 251)] {
            assert!(size(x, y).is_none());
        }
    }
}
