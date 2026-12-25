//! One authenticated loopback connection, one PTY, one fixed VM attachment.
//! The caller supplies only dimensions and an idle limit. No ticket, request
//! URL, custom command or user message is accepted through the command line.
mod terminal;
mod wire;

use std::env;
use std::io;
use std::net::TcpStream;
use std::os::fd::AsFd;
use std::process::ExitCode;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use nix::sys::signal::{self, SigAction, SigHandler, SigSet, Signal};
use nix::unistd::{getppid, Pid};
use tungstenite::protocol::frame::coding::CloseCode;

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn stop(_: i32) {
    STOP.store(true, Ordering::Relaxed);
}

fn stopping(parent: Pid) -> bool {
    STOP.load(Ordering::Relaxed) || getppid() != parent
}

fn run() -> io::Result<()> {
    let parent = getppid();
    let mut args = env::args().skip(1);
    let invalid = || io::Error::from(io::ErrorKind::InvalidInput);
    let cols = args
        .next()
        .and_then(|s| s.parse().ok())
        .ok_or_else(invalid)?;
    let rows = args
        .next()
        .and_then(|s| s.parse().ok())
        .ok_or_else(invalid)?;
    let millis: u64 = args
        .next()
        .and_then(|s| s.parse().ok())
        .ok_or_else(invalid)?;
    if args.next().is_some() || !(1..=1_800_000).contains(&millis) || parent.as_raw() <= 1 {
        return Err(invalid());
    }
    let size = terminal::size(cols, rows).ok_or_else(invalid)?;
    let stream = TcpStream::from(io::stdin().as_fd().try_clone_to_owned()?);
    if !stream.local_addr()?.ip().is_loopback() || !stream.peer_addr()?.ip().is_loopback() {
        return Err(invalid());
    }
    stream.set_nonblocking(true)?;
    stream.set_nodelay(true)?;
    let action = SigAction::new(
        SigHandler::Handler(stop),
        signal::SaFlags::empty(),
        SigSet::empty(),
    );
    for sig in [Signal::SIGTERM, Signal::SIGINT, Signal::SIGHUP] {
        // SAFETY: this single-threaded host installs only a lock-free atomic store.
        unsafe { signal::sigaction(sig, &action) }?;
    }
    let mut ws = wire::socket(stream);
    if stopping(parent) {
        return Ok(());
    }
    let mut pty = match terminal::Terminal::attach(parent, size) {
        Ok(pty) => pty,
        Err(error) => {
            wire::close(&mut ws, CloseCode::Error);
            return Err(error);
        }
    };
    let code = wire::pump(&mut ws, &mut pty, Duration::from_millis(millis), parent);
    wire::close(&mut ws, code);
    Ok(())
}

fn main() -> ExitCode {
    // Neither PTY output nor parser/transport errors belong in panel logs.
    if run().is_ok() {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}
