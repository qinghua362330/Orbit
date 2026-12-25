//! One local backend per gateway. Only canonical, authenticated slot IDs reach
//! this registry (at most 10,000). Neither tokens nor request bodies enter it.
use super::{
    ApiKeyAuthRecord, Parts, Reply, Response, SessionHeader, Value, WireProtocol, inference_path,
    invalid, keys, local_client, private, session_header,
};
use crate::proxy::localized_error_response;
use http::{HeaderMap, HeaderValue, header};
use parking_lot::Mutex;
use serde_json::json;
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, VecDeque},
    sync::{Arc, LazyLock},
    time::Duration,
};
use tokio::{sync::Notify, time::Instant};
use uuid::Uuid;

const CAPACITY: usize = 32;
const TIMEOUT: Duration = Duration::from_secs(8);
// The guest enforces four simultaneous turns per owner. A tool awaiting
// client input releases its turn, so the follow-up can use a free place.
const GUEST_LIMIT: u32 = 4;

static QUEUES: LazyLock<Mutex<HashMap<String, Arc<Queue>>>> = LazyLock::new(Default::default);

fn for_slot(id: &str) -> Arc<Queue> {
    let mut queues = QUEUES.lock();
    if let Some(queue) = queues.get(id) {
        return queue.clone();
    }
    queues.entry(id.to_owned()).or_default().clone()
}

#[derive(Default)]
struct Queue {
    state: Mutex<State>,
    changed: Notify,
}

/// Never store an external label in the queue or confuse it with a guest UUID.
#[derive(Clone, Copy, Eq, Hash, PartialEq)]
enum SessionKey {
    Direct(Uuid),
    Label([u8; 32]),
}

fn session_key(headers: &HeaderMap, key: &ApiKeyAuthRecord) -> Reply<Option<SessionKey>> {
    Ok(match session_header(headers, true)? {
        Some(SessionHeader::Direct(value)) => Some(SessionKey::Direct(
            Uuid::try_parse_ascii(value.as_bytes()).map_err(|_| invalid())?,
        )),
        Some(SessionHeader::Label(value)) => Some(SessionKey::Label(
            Sha256::new()
                .chain_update(b"terminal-label-v1\0")
                .chain_update(key.key_hash.as_bytes())
                .chain_update(b"\0")
                .chain_update(value.as_bytes())
                .finalize()
                .into(),
        )),
        None => None,
    })
}

#[derive(Default)]
struct State {
    key_limit: u32,
    running: u32,
    sessions: HashMap<SessionKey, u32>,
    waiting: VecDeque<(u64, Option<SessionKey>)>,
    next: u64,
    rejected: u64,
    timed_out: u64,
    cancelled: u64,
}

impl State {
    fn limit(&self) -> u32 {
        match self.key_limit {
            0 => GUEST_LIMIT,
            n => n.min(GUEST_LIMIT),
        }
    }

    fn update_limit(&mut self, key_limit: u32, changed: &Notify) {
        let before = self.limit();
        self.key_limit = key_limit;
        if self.limit() > before && !self.waiting.is_empty() {
            changed.notify_waiters();
        }
    }

    fn available(&self, session: Option<SessionKey>) -> bool {
        self.running < self.limit() && !session.is_some_and(|s| self.sessions.contains_key(&s))
    }

    // FIFO among runnable turns. A busy session cannot block other sessions
    // or skip ahead of an earlier writer for the same session.
    fn first_ready(&self) -> Option<u64> {
        self.waiting
            .iter()
            .find(|(_, s)| self.available(*s))
            .map(|(id, _)| *id)
    }

    fn claim(&mut self, queue: &Arc<Queue>, session: Option<SessionKey>) -> Permit {
        self.running += 1;
        if let Some(id) = session {
            *self.sessions.entry(id).or_default() += 1;
        }
        Permit {
            queue: queue.clone(),
            session,
            bound: None,
        }
    }
}

/// Dropped with the original concurrency permit at upstream EOF or cancellation.
pub(crate) struct Permit {
    queue: Arc<Queue>,
    session: Option<SessionKey>,
    bound: Option<SessionKey>,
}

impl Permit {
    /// A first streaming turn can expose its new session ID before EOF.
    /// Bind that ID before the client sees response headers. Keep the label
    /// locked too, since a continuation may use either form until EOF.
    pub(super) fn bind_response(&mut self, headers: &HeaderMap) {
        if self.bound.is_none()
            && !matches!(self.session, Some(SessionKey::Direct(_)))
            && let Ok(Some(SessionHeader::Direct(value))) = session_header(headers, false)
            && let Ok(id) = Uuid::try_parse_ascii(value.as_bytes())
        {
            let mut state = self.queue.state.lock();
            let id = SessionKey::Direct(id);
            *state.sessions.entry(id).or_default() += 1;
            self.bound = Some(id);
        }
    }
}

impl Drop for Permit {
    fn drop(&mut self) {
        let mut state = self.queue.state.lock();
        state.running -= 1;
        for id in [self.session, self.bound].into_iter().flatten() {
            if let Some(count) = state.sessions.get_mut(&id) {
                *count -= 1;
                if *count == 0 {
                    state.sessions.remove(&id);
                }
            }
        }
        drop(state);
        self.queue.changed.notify_waiters();
    }
}

enum Outcome {
    Cancelled,
    TimedOut,
    Finished,
}

struct Pending {
    queue: Arc<Queue>,
    ticket: u64,
    outcome: Outcome,
}

impl Drop for Pending {
    fn drop(&mut self) {
        let mut state = self.queue.state.lock();
        state.waiting.retain(|(n, _)| *n != self.ticket);
        match self.outcome {
            Outcome::Cancelled => state.cancelled += 1,
            Outcome::TimedOut => state.timed_out += 1,
            Outcome::Finished => {}
        }
        drop(state);
        self.queue.changed.notify_waiters();
    }
}

fn busy(proto: WireProtocol, timed_out: bool) -> Response {
    let (kind, message) = if timed_out {
        ("terminal_queue_timeout", "终端槽排队超时，请稍后重试。")
    } else {
        ("terminal_queue_full", "终端槽队列已满，请稍后重试。")
    };
    let mut response = localized_error_response(proto, 429, kind, message);
    response
        .headers_mut()
        .insert(header::RETRY_AFTER, HeaderValue::from_static("1"));
    response
}

pub(crate) async fn admit<F: Future<Output = Reply<ApiKeyAuthRecord>>>(
    key: ApiKeyAuthRecord,
    parts: &Parts,
    proto: WireProtocol,
    deadline: Option<Instant>,
    mut refresh: impl FnMut() -> F,
) -> Reply<(ApiKeyAuthRecord, Permit)> {
    if !local_client(parts) || !inference_path(&parts.method, parts.uri.path()) {
        return Err(private());
    }
    let slot = keys::terminal_slot_id(&key.id).ok_or_else(private)?;
    let session = session_key(&parts.headers, &key)?;
    let queue = for_slot(slot);
    let end = Instant::now() + TIMEOUT;
    let end = deadline.map_or(end, |d| d.min(end));
    let mut pending = {
        let mut state = queue.state.lock();
        state.update_limit(key.max_concurrency.unwrap_or(0), &queue.changed);
        if Instant::now() >= end {
            state.timed_out += 1;
            return Err(busy(proto, true));
        }
        if state.available(session) && state.first_ready().is_none() {
            return Ok((key, state.claim(&queue, session)));
        }
        if state.waiting.len() >= CAPACITY {
            state.rejected += 1;
            return Err(busy(proto, false));
        }
        state.next = state.next.wrapping_add(1);
        let ticket = state.next;
        state.waiting.push_back((ticket, session));
        Pending {
            queue: queue.clone(),
            ticket,
            outcome: Outcome::Cancelled,
        }
    };

    let turn = async {
        loop {
            // Subscribe before checking, so release/cancel cannot be missed.
            let changed = queue.changed.notified();
            tokio::pin!(changed);
            changed.as_mut().enable();
            if queue.state.lock().first_ready() != Some(pending.ticket) {
                changed.await;
                continue;
            }
            // Keep the ticket in place while rechecking the original token.
            // This repeats only the read-only preflight, never RPM or dispatch.
            let fresh = refresh().await?;
            if fresh.id != key.id || fresh.key_hash != key.key_hash {
                return Err(localized_error_response(
                    proto,
                    401,
                    "authentication_error",
                    "Invalid API key",
                ));
            }
            let mut state = queue.state.lock();
            state.update_limit(fresh.max_concurrency.unwrap_or(0), &queue.changed);
            // A limit change or another session becoming idle can move the
            // eligible head while the credential check is in progress.
            if state.first_ready() == Some(pending.ticket) {
                state.waiting.retain(|(n, _)| *n != pending.ticket);
                return Ok((fresh, state.claim(&queue, session)));
            }
        }
    };
    let result = tokio::time::timeout_at(end, turn).await;
    if let Ok(result) = result
        && Instant::now() < end
    {
        pending.outcome = Outcome::Finished;
        return result;
    }
    pending.outcome = Outcome::TimedOut;
    Err(busy(proto, true))
}

pub(super) fn snapshot(slot: &str, key_limit: u32) -> Value {
    let queue = for_slot(slot);
    let mut state = queue.state.lock();
    state.update_limit(key_limit, &queue.changed);
    json!({
        "running": state.running,
        "waiting": state.waiting.len(),
        "limit": state.limit(),
        "key_limit": state.key_limit,
        "capacity": CAPACITY,
        "timeout_ms": TIMEOUT.as_millis(),
        "rejected": state.rejected,
        "timed_out": state.timed_out,
        "cancelled": state.cancelled,
    })
}

#[cfg(test)]
mod tests;
