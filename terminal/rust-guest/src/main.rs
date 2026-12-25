//! One process per structured Claude Code session. The JSON pipes go straight
//! to the CLI; no prompt, response, or diagnostic data goes over the control fd.
use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::net::UnixStream;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::process::{self, Child, Command, ExitStatus, Stdio};
use std::ptr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

static STOP: AtomicBool = AtomicBool::new(false);
static INTERRUPT: AtomicBool = AtomicBool::new(false);

extern "C" fn signal_handler(sig: libc::c_int) {
    if sig == libc::SIGINT {
        INTERRUPT.store(true, Ordering::Relaxed);
    } else {
        STOP.store(true, Ordering::Relaxed);
    }
}

fn check(n: libc::c_int) -> io::Result<()> {
    if n < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

fn cloexec(fd: RawFd) -> io::Result<()> {
    // All three private descriptors must disappear on exec, especially the
    // control socket whose EOF indicates that the owning API process is gone.
    unsafe { check(libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC)) }
}

fn open_terminal() -> io::Result<(OwnedFd, OwnedFd)> {
    let (mut master, mut slave) = (-1, -1);
    let mut size = libc::winsize {
        ws_row: 30,
        ws_col: 120,
        ws_xpixel: 0,
        ws_ypixel: 0,
    };
    // SAFETY: openpty initializes two fresh fds on success. Nobody else owns them.
    let (master, slave) = unsafe {
        check(libc::openpty(
            &mut master,
            &mut slave,
            ptr::null_mut(),
            ptr::null_mut(),
            // Darwin takes *mut winsize, Linux accepts *const winsize.
            &raw mut size,
        ))?;
        (OwnedFd::from_raw_fd(master), OwnedFd::from_raw_fd(slave))
    };
    cloexec(master.as_raw_fd())?;
    cloexec(slave.as_raw_fd())?;
    unsafe {
        check(libc::fcntl(
            master.as_raw_fd(),
            libc::F_SETFL,
            libc::O_NONBLOCK,
        ))?;
    }
    Ok((master, slave))
}

// runtime.py constructs these options. No command name, prompt, shell, or
// free-form argument is accepted by this executable.
fn valid_options(args: &[String]) -> bool {
    let mut it = args.iter().map(String::as_str);
    let mut input = false;
    let mut output = false;
    while let Some(arg) = it.next() {
        match arg {
            "--restricted"
            | "-p"
            | "--strict-mcp-config"
            | "--disable-slash-commands"
            | "--verbose"
            | "--include-partial-messages" => {}
            "--input-format" if it.next() == Some("stream-json") => input = true,
            "--output-format" if it.next() == Some("stream-json") => output = true,
            "--tools" if it.next() == Some("") => {}
            "--settings"
                if it.next() == Some(r#"{"disableAllHooks":true,"autoMemoryEnabled":false}"#) => {}
            "--model"
            | "--session-id"
            | "--resume"
            | "--max-turns"
            | "--effort"
            | "--system-prompt-file"
            | "--mcp-config"
            | "--allowedTools" => {
                if !it
                    .next()
                    .is_some_and(|s| !s.is_empty() && !s.starts_with('-'))
                {
                    return false;
                }
            }
            _ => return false,
        }
    }
    input
        && output
        && ["--restricted", "-p", "--tools", "--strict-mcp-config"]
            .iter()
            .all(|flag| args.iter().any(|s| s == flag))
}

// Managed guests hand over the same open ELF file the supervisor's parent
// checked against the release digest. Never resolve it again using PATH.
#[cfg(target_os = "linux")]
fn pinned_cli(fd: RawFd, control_fd: RawFd) -> io::Result<(Command, Option<OwnedFd>)> {
    use std::os::unix::fs::MetadataExt;
    const CLI: &str = "/home/slot/.local/bin/claude";
    if fd <= 2 || fd == control_fd {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    cloexec(fd)?;
    // SAFETY: this inherited descriptor belongs to us alone. The fcntl call
    // above confirms that it is open and we excluded the private socket.
    let file = unsafe { OwnedFd::from_raw_fd(fd) };
    let path = format!("/proc/self/fd/{fd}");
    let expected = std::fs::symlink_metadata(CLI)?;
    let actual = std::fs::metadata(&path)?;
    if !expected.is_file() || expected.dev() != actual.dev() || expected.ino() != actual.ino() {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let mut command = Command::new(path);
    command.arg0(CLI);
    Ok((command, Some(file)))
}

fn spawn_cli(mut command: Command, slave: OwnedFd, options: &[String]) -> io::Result<Child> {
    command
        .args(options)
        .stdin(Stdio::inherit())
        .stdout(Stdio::inherit())
        .stderr(Stdio::from(slave));
    #[cfg(target_os = "linux")]
    let supervisor = unsafe { libc::getpid() };
    // SAFETY: the forked child uses only async-signal-safe syscalls before exec.
    // FD 2 is already the slave. The CLI becomes leader of a new session/group.
    unsafe {
        command.pre_exec(move || {
            for sig in [libc::SIGINT, libc::SIGTERM, libc::SIGHUP, libc::SIGPIPE] {
                libc::signal(sig, libc::SIG_DFL);
            }
            #[cfg(target_os = "linux")]
            {
                check(libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL, 0, 0, 0))?;
                if libc::getppid() != supervisor {
                    return Err(io::Error::from_raw_os_error(libc::EPIPE));
                }
            }
            check(libc::setsid())?;
            check(libc::ioctl(libc::STDERR_FILENO, libc::TIOCSCTTY as _, 0))
        });
    }
    command.spawn()
}

fn signal_group(pid: libc::pid_t, sig: libc::c_int) -> bool {
    // setsid in pre_exec guarantees that the child's pid is also its pgid.
    unsafe { libc::kill(-pid, sig) == 0 }
}

// After the session leader exits, Linux reparents orphaned descendants to
// this subreaper. Reap zombies and catch MCP helpers with their own groups.
#[cfg(target_os = "linux")]
fn adopted_children(sig: libc::c_int) -> bool {
    loop {
        match unsafe { libc::waitpid(-1, ptr::null_mut(), libc::WNOHANG) } {
            -1 if io::Error::last_os_error().kind() == io::ErrorKind::Interrupted => continue,
            -1 => return false,
            0 => break,
            _ => {}
        }
    }
    let path = format!("/proc/self/task/{}/children", process::id());
    if let Ok(children) = std::fs::read_to_string(path) {
        for child in children
            .split_whitespace()
            .filter_map(|s| s.parse::<libc::pid_t>().ok())
        {
            if child > 1 {
                unsafe {
                    libc::kill(child, sig);
                }
            }
        }
    }
    true
}

#[cfg(not(target_os = "linux"))]
fn adopted_children(_: libc::c_int) -> bool {
    false
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Shutdown {
    Idle,
    Abort,
}

fn shutdown(child: &mut Child, mode: Shutdown) -> io::Result<ExitStatus> {
    let pid = child.id() as libc::pid_t;
    let start = Instant::now();
    // A group-wide TERM can stop MCP before Claude. A live CLI then interprets
    // the broken tool connection as a tool_result and submits another turn.
    // Only a completed, explicitly idle CLI may flush gracefully. On control
    // loss, never let the leader react to the termination of its own tools.
    if mode == Shutdown::Idle && child.try_wait()?.is_none() {
        // SAFETY: this is the unreaped child we own, not the process group.
        unsafe { libc::kill(pid, libc::SIGTERM) };
        while start.elapsed() < Duration::from_millis(500) && child.try_wait()?.is_none() {
            std::thread::sleep(Duration::from_millis(10));
        }
    }
    if child.try_wait()?.is_none() {
        let _ = child.kill();
    }
    let status = child.wait()?;
    loop {
        let force = mode == Shutdown::Abort || start.elapsed() >= Duration::from_millis(500);
        let sig = if force { libc::SIGKILL } else { libc::SIGTERM };
        signal_group(pid, sig);
        if !adopted_children(sig) && !signal_group(pid, 0) {
            return Ok(status);
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}

fn monitor(child: &mut Child, control: &mut UnixStream, master: RawFd) -> io::Result<Shutdown> {
    let pid = child.id() as libc::pid_t;
    control.write_all(&child.id().to_be_bytes())?;
    let mut events = [
        libc::pollfd {
            fd: control.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        },
        libc::pollfd {
            fd: master,
            events: libc::POLLIN,
            revents: 0,
        },
    ];
    let mut discard = [0u8; 65536];
    while !STOP.load(Ordering::Relaxed) && child.try_wait()?.is_none() {
        if INTERRUPT.swap(false, Ordering::Relaxed) {
            signal_group(pid, libc::SIGINT);
        }
        let ready = unsafe { libc::poll(events.as_mut_ptr(), 2, 75) };
        if ready < 0 {
            if io::Error::last_os_error().kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(io::Error::last_os_error());
        }
        if events[0].revents != 0 {
            let mut command = [0; 1];
            if control.read(&mut command)? != 1 {
                break;
            }
            match command[0] {
                b'Q' => return Ok(Shutdown::Idle),
                b'I' => {
                    signal_group(pid, libc::SIGINT);
                }
                _ => break,
            }
        }
        // Drain one bounded chunk per iteration so a noisy /dev/tty cannot
        // starve shutdown or interrupt handling. Never log or forward it.
        if events[1].revents != 0 {
            let n = unsafe { libc::read(master, discard.as_mut_ptr().cast(), discard.len()) };
            if n == 0
                || (n < 0
                    && !matches!(
                        io::Error::last_os_error().kind(),
                        io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                    ))
            {
                events[1].fd = -1;
            }
        }
    }
    Ok(Shutdown::Abort)
}

fn run() -> io::Result<ExitStatus> {
    let invalid = || io::Error::from(io::ErrorKind::InvalidInput);
    let mut args = std::env::args().skip(1);
    let fd = args
        .next()
        .and_then(|s| s.parse::<RawFd>().ok())
        .filter(|&fd| fd > 2)
        .ok_or_else(invalid)?;
    let mut args = args.peekable();
    let pinned = args.next_if(|s| s.starts_with("--cli-fd="));
    let (command, executable): (Command, Option<OwnedFd>) = match pinned {
        #[cfg(target_os = "linux")]
        Some(value) => pinned_cli(
            value["--cli-fd=".len()..].parse().map_err(|_| invalid())?,
            fd,
        )?,
        #[cfg(not(target_os = "linux"))]
        Some(_) => return Err(invalid()),
        // Standalone development and the PTY integration fixtures.
        None => (Command::new("claude"), None),
    };
    let options: Vec<_> = args.collect();
    if !valid_options(&options) {
        return Err(invalid());
    }
    cloexec(fd)?;
    // SAFETY: terminal.py transfers this open socket with pass_fds. No other
    // handle to it exists in this process. Confirm it is connected before use.
    let mut control = unsafe { UnixStream::from_raw_fd(fd) };
    control.peer_addr()?;
    unsafe {
        for sig in [libc::SIGINT, libc::SIGTERM, libc::SIGHUP] {
            libc::signal(sig, signal_handler as *const () as libc::sighandler_t);
        }
        #[cfg(target_os = "linux")]
        check(libc::prctl(libc::PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0))?;
    }
    let (master, slave) = open_terminal()?;
    let mut child = spawn_cli(command, slave, &options)?;
    drop(executable);
    // No extra copy of a pipe end may delay EOF for the gateway or CLI.
    unsafe {
        libc::close(libc::STDIN_FILENO);
        libc::close(libc::STDOUT_FILENO);
    }
    // A lost owner, malformed control packet and normal exit all reap the group.
    let mode = monitor(&mut child, &mut control, master.as_raw_fd()).unwrap_or(Shutdown::Abort);
    shutdown(&mut child, mode)
}

fn main() {
    // Never print child arguments, the environment or raw backend errors.
    let Ok(status) = run() else {
        process::exit(125);
    };
    if let Some(signal) = status.signal() {
        // Preserve Popen's negative return codes, including SIGINT and SIGKILL.
        unsafe {
            libc::signal(signal, libc::SIG_DFL);
            libc::raise(signal);
        }
    }
    process::exit(status.code().unwrap_or(125));
}
