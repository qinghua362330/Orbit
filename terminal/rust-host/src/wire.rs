use std::collections::VecDeque;
use std::io::{self, Read, Write};
use std::net::TcpStream;
use std::os::fd::AsFd;
use std::time::{Duration, Instant};

use nix::errno::Errno;
use nix::poll::{poll, PollFd, PollFlags};
use nix::unistd::Pid;
use serde::Deserialize;
use tungstenite::protocol::{frame::coding::CloseCode, CloseFrame, Role, WebSocketConfig};
use tungstenite::{Error, Message, WebSocket};

use crate::terminal::{size, Terminal};
use crate::{stopping, Ordering, STOP};

const CHUNK: usize = 16 * 1024;
const MAX_MESSAGE: usize = 64 * 1024;
const MAX_PENDING: usize = 256 * 1024;
type Socket = WebSocket<TcpStream>;

#[derive(Deserialize)]
#[serde(tag = "t", deny_unknown_fields)]
enum Input {
    #[serde(rename = "ping")]
    Ping {},
    #[serde(rename = "d")]
    Data { d: String },
    #[serde(rename = "r")]
    Resize { c: u16, r: u16 },
}

pub fn socket(stream: TcpStream) -> Socket {
    let config = WebSocketConfig::default()
        .read_buffer_size(CHUNK)
        .write_buffer_size(0)
        .max_write_buffer_size(MAX_PENDING)
        .max_frame_size(Some(MAX_MESSAGE))
        .max_message_size(Some(MAX_MESSAGE));
    WebSocket::from_raw_socket(stream, Role::Server, Some(config))
}

fn wait(fds: &mut [PollFd<'_>], ms: u16) -> io::Result<()> {
    match poll(fds, ms) {
        Ok(_) | Err(Errno::EINTR) => Ok(()),
        Err(err) => Err(err.into()),
    }
}

// On WouldBlock tungstenite already owns the pending frame. Flush instead of
// resending it, and bound how long a browser that has stopped reading can stall us.
fn send(ws: &mut Socket, message: Option<Message>) -> Result<(), Error> {
    let mut result = match message {
        Some(message) => ws.send(message),
        None => ws.flush(),
    };
    let deadline = Instant::now() + Duration::from_secs(5);
    while matches!(result, Err(Error::Io(ref err)) if err.kind() == io::ErrorKind::WouldBlock) {
        if STOP.load(Ordering::Relaxed) || Instant::now() >= deadline {
            return Err(io::Error::from(io::ErrorKind::TimedOut).into());
        }
        wait(
            &mut [PollFd::new(ws.get_ref().as_fd(), PollFlags::POLLOUT)],
            100,
        )?;
        result = ws.flush();
    }
    result
}

pub fn close(ws: &mut Socket, code: CloseCode) {
    // A client close has already queued its reply in tungstenite.
    let message = ws.can_write().then(|| {
        Message::Close(Some(CloseFrame {
            code,
            reason: "".into(),
        }))
    });
    let _ = send(ws, message);
}

pub fn pump(ws: &mut Socket, pty: &mut Terminal, idle: Duration, parent: Pid) -> CloseCode {
    match run(ws, pty, idle, parent) {
        Ok(code) => code,
        Err(Error::Capacity(_) | Error::WriteBufferFull(_)) => CloseCode::Size,
        Err(Error::Utf8(_)) => CloseCode::Invalid,
        Err(Error::Protocol(_)) => CloseCode::Protocol,
        Err(_) => CloseCode::Error,
    }
}

fn run(
    ws: &mut Socket,
    pty: &mut Terminal,
    idle: Duration,
    parent: Pid,
) -> Result<CloseCode, Error> {
    let mut input = VecDeque::new();
    let mut output = [0_u8; CHUNK];
    let mut deadline = Instant::now() + idle;
    let mut exited_at = None;
    loop {
        if stopping(parent) {
            return Ok(CloseCode::Away);
        }
        if Instant::now() >= deadline {
            send(
                ws,
                Some(Message::text(
                    r#"{"t":"error","message":"终端空闲超时，请重新连接。"}"#,
                )),
            )?;
            return Ok(CloseCode::Away);
        }

        // Service both directions once per iteration. Also drain frames that
        // tungstenite has already buffered, even if the socket isn't readable.
        let mut progressed = true;
        match ws.read() {
            Ok(Message::Text(raw)) => match serde_json::from_str(&raw) {
                Ok(Input::Ping {}) => send(ws, Some(Message::text(r#"{"t":"pong"}"#)))?,
                Ok(Input::Data { d }) => {
                    if input.len() + d.len() > MAX_PENDING {
                        return Ok(CloseCode::Size);
                    }
                    if !d.is_empty() {
                        input.extend(d.into_bytes());
                        deadline = Instant::now() + idle;
                    }
                }
                Ok(Input::Resize { c, r }) => {
                    let Some(dimensions) = size(c, r) else {
                        return Ok(CloseCode::Policy);
                    };
                    pty.resize(dimensions)?;
                }
                Err(_) => return Ok(CloseCode::Policy),
            },
            Ok(Message::Binary(_)) => return Ok(CloseCode::Unsupported),
            Ok(Message::Ping(_)) => send(ws, None)?,
            Ok(Message::Close(_)) => return Ok(CloseCode::Normal),
            Ok(_) => {}
            Err(Error::Io(err)) if err.kind() == io::ErrorKind::WouldBlock => progressed = false,
            Err(err) => return Err(err),
        }

        if !input.is_empty() {
            match pty.master.write(input.as_slices().0) {
                Ok(0) => return Ok(CloseCode::Error),
                Ok(n) => {
                    input.drain(..n);
                    progressed = true;
                }
                Err(err) if err.kind() == io::ErrorKind::WouldBlock => {}
                Err(err) => return Err(err.into()),
            }
        }

        if exited_at.is_none() && pty.exited()? {
            exited_at = Some(Instant::now());
        }
        let done = match pty.master.read(&mut output) {
            Ok(0) => true,
            Ok(n) => {
                send(ws, Some(Message::binary(output[..n].to_vec())))?;
                progressed = true;
                // Drain final output but never wait forever on an inherited slave.
                exited_at.is_some_and(|at| at.elapsed() >= Duration::from_millis(250))
            }
            Err(err) if err.kind() == io::ErrorKind::WouldBlock => exited_at.is_some(),
            Err(err) if err.raw_os_error() == Some(nix::libc::EIO) => true,
            Err(err) => return Err(err.into()),
        };
        if done {
            let code = pty.finish(true)?;
            let event = serde_json::json!({"t": "exit", "code": code});
            send(ws, Some(Message::text(event.to_string())))?;
            return Ok(CloseCode::Normal);
        }
        if !progressed {
            let mut events = PollFlags::POLLIN;
            if !input.is_empty() {
                events |= PollFlags::POLLOUT;
            }
            let mut fds = [
                PollFd::new(ws.get_ref().as_fd(), PollFlags::POLLIN),
                PollFd::new(pty.master.as_fd(), events),
            ];
            let ms = deadline
                .saturating_duration_since(Instant::now())
                .as_millis()
                .clamp(1, 100);
            wait(&mut fds, ms as u16)?;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_programs_overrides_and_ambiguous_inputs() {
        for raw in [
            r#"{"t":"shell","d":"ignored"}"#,
            r#"{"t":"d","d":"input","cmd":"ignored"}"#,
            r#"{"t":"r","c":true,"r":80}"#,
            r#"{"t":"ping","env":{}}"#,
            r#"{"t":"d","d":"1","d":"2"}"#,
        ] {
            assert!(serde_json::from_str::<Input>(raw).is_err());
        }
    }
}
