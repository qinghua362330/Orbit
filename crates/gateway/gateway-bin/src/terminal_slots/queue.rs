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
    collections::{HashMap, HashSet, VecDeque},
    sync::{Arc, LazyLock},
    time::Duration,
};
use tokio::{
    sync::{Notify, OnceCell},
    time::Instant,
};
use uuid::Uuid;

const CAPACITY: usize = 32;
const TIMEOUT: Duration = Duration::from_secs(8);
const DEFAULTS: Settings = Settings {
    capacity: CAPACITY,
    timeout: TIMEOUT,
};

/// Only the admission limits are shared. A terminal key remains bound to one
/// guest and never joins the pool, acquires a second account or replays a turn.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) struct Settings {
    capacity: usize,
    timeout: Duration,
}

impl Settings {
    fn checked(capacity: u64, timeout_ms: u64) -> Option<Self> {
        // Match the Anthropic scheduler registry. Zero wait disables queuing.
        ((1..=999).contains(&capacity) && timeout_ms <= 600_000).then(|| Self {
            capacity: capacity as usize,
            timeout: Duration::from_millis(timeout_ms),
        })
    }

    fn from_routing(raw: &Value) -> Option<Self> {
        let scheduler = raw.pointer("/vendors/anthropic/scheduler")?;
        let integer = |key: &str| {
            let value = scheduler.get(key)?.as_f64()?;
            (value >= 0.0 && value.fract() == 0.0).then_some(value as u64)
        };
        Self::checked(integer("queue_max")?, integer("queue_timeout_ms")?)
    }

    pub(crate) fn gateway(dp: &super::GatewayDataPlane) -> Option<Self> {
        Self::from_applied(&dp.fleet_store.routing().raw, &dp.engine.config_snapshot())
    }

    fn from_applied(
        source: &Value,
        applied: &scheduler_core::snapshot::IndexedSnapshot,
    ) -> Option<Self> {
        // An absent file still produces legacy virtual pools. Keep the
        // original terminal limits until vendor settings are configured.
        Self::from_routing(source)?;
        let pool = applied.get_pool(scheduler_proto::MainPoolKind::Anthropic.virtual_pool_id())?;
        Self::checked(u64::from(pool.queue_max), pool.queue_wait_ms)
    }

    pub(super) async fn panel(state: &super::PanelState) -> Option<Self> {
        // This is the scheduler receipt used by the settings page, not the
        // pending draft. Do not clone the whole scheduler inventory here.
        let routing = state.p5.as_ref()?.routing.as_ref()?;
        let applied = routing.hooks.loaded_routing(false).await?;
        Self::from_routing(&applied.raw)
    }
}

// Older guests and new boots start at four. A short-lived observation can
// shrink or expand that limit, never the original key's concurrency grant.
// The guest rechecks memory, session ownership and the plan at dispatch.
const GUEST_LIMIT: u32 = 4;
const MAX_TURNS: u32 = 12;
const RESOURCE_TTL: Duration = Duration::from_secs(120);

struct Resource {
    target: std::sync::Weak<super::workers::ReadySlot>,
    since: Instant,
    turns: u32,
}

pub(super) fn reported_limit(headers: &HeaderMap) -> Option<u32> {
    let mut values = headers.get_all("x-orbit-turn-limit").iter();
    let raw = values.next()?.to_str().ok()?;
    let n = raw.parse::<u32>().ok()?;
    (values.next().is_none() && (1..=MAX_TURNS).contains(&n) && n.to_string() == raw).then_some(n)
}

static QUEUES: LazyLock<Mutex<HashMap<String, Arc<Queue>>>> = LazyLock::new(Default::default);

/// A scheduled read must not create a queue, update its limit or reserve a turn.
pub(super) fn has_traffic(slot: &str) -> bool {
    let queue = QUEUES.lock().get(slot).cloned();
    queue.is_some_and(|q| {
        q.state
            .try_lock()
            .is_none_or(|s| s.running != 0 || !s.waiting.is_empty())
    })
}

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
    native: OnceCell<bool>,
}

fn native_mode(slot: &str, row: &Value) -> Option<bool> {
    if row.get("id")?.as_str()? != slot {
        return None;
    }
    match row.get("mode")?.as_str()? {
        "native" => Some(true),
        "demo" | "deepseek" => Some(false),
        _ => None,
    }
}

impl Queue {
    async fn settings(&self, slot: &str, configured: Option<Settings>) -> Settings {
        let Some(settings) = configured else {
            return DEFAULTS;
        };
        // Mode is immutable for a reserved terminal ID. This is a local
        // controller lookup only (no VM traffic), coalesced on first use.
        // An unavailable controller must not poison the cache or gate a key.
        let mode = self.native.get_or_try_init(|| async {
            let worker = super::Worker::for_id(slot)?.backend()?;
            let response = worker
                .send(
                    http::Method::GET,
                    &format!("/{slot}/v1/runtime"),
                    "",
                    None,
                    bytes::Bytes::new(),
                )
                .await?;
            let row = super::checked_json(response).await?;
            native_mode(slot, &row).ok_or_else(super::unavailable)
        });
        if let Ok(Ok(&true)) = tokio::time::timeout(Duration::from_millis(100), mode).await {
            settings
        } else {
            DEFAULTS
        }
    }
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
    resource: Option<Resource>,
    limit_revision: u64,
    running: u32,
    sessions: HashMap<SessionKey, u32>,
    waiting: VecDeque<(u64, Option<SessionKey>)>,
    next: u64,
    rejected: u64,
    timed_out: u64,
    cancelled: u64,
}

impl State {
    fn resource(&self) -> Option<&Resource> {
        self.resource
            .as_ref()
            .filter(|r| r.target.strong_count() > 0 && r.since.elapsed() < RESOURCE_TTL)
    }

    fn turns(&self) -> u32 {
        self.resource().map_or(GUEST_LIMIT, |v| v.turns)
    }

    fn limit(&self) -> u32 {
        match self.key_limit {
            0 => self.turns(),
            n => n.min(self.turns()),
        }
    }

    fn update_limit(&mut self, key_limit: u32, changed: &Notify) {
        let before = self.limit();
        if self.key_limit != key_limit {
            self.limit_revision = self.limit_revision.wrapping_add(1);
        }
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

    // Give each free position to one of the earliest independent turns.
    // Each ticket remains in the FIFO during its own read-only auth check.
    // A slow check therefore occupies only its position, and a duplicate
    // label cannot consume a second one. Anonymous turns are independent.
    fn eligible(&self, ticket: u64) -> bool {
        let free = self.limit().saturating_sub(self.running) as usize;
        if free == 0 {
            return false;
        }
        let mut selected = [None; MAX_TURNS as usize];
        let mut count = 0;
        for &(id, session) in &self.waiting {
            if session.is_some()
                && (!self.available(session) || selected[..count].contains(&session))
            {
                continue;
            }
            if id == ticket {
                return true;
            }
            selected[count] = session;
            count += 1;
            if count == free {
                return false;
            }
        }
        false
    }

    fn waiting_session(&self) -> usize {
        let mut earlier = HashSet::new();
        self.waiting
            .iter()
            .filter_map(|(_, session)| *session)
            .filter(|id| self.sessions.contains_key(id) || !earlier.insert(*id))
            .count()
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
            waited: None,
        }
    }
}

/// Accept observations from an already authenticated request or a pinned
/// background check only. A scheduled read must never allocate a queue.
pub(super) fn observe(target: &Arc<super::workers::ReadySlot>, turns: u32, since: Instant) {
    if !(1..=MAX_TURNS).contains(&turns) || since.elapsed() >= RESOURCE_TTL {
        return;
    }
    let Some(queue) = QUEUES.lock().get(&target.id).cloned() else {
        return;
    };
    let mut state = queue.state.lock();
    if state.resource().is_some_and(|r| r.since > since) {
        return;
    }
    let before = state.limit();
    state.resource = Some(Resource {
        target: Arc::downgrade(target),
        since,
        turns,
    });
    if state.limit() != before {
        state.limit_revision = state.limit_revision.wrapping_add(1);
        drop(state);
        queue.changed.notify_waiters();
    }
}

/// Dropped with the original concurrency permit at upstream EOF or cancellation.
pub(crate) struct Permit {
    queue: Arc<Queue>,
    session: Option<SessionKey>,
    bound: Option<SessionKey>,
    pub(super) waited: Option<Duration>,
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

#[derive(Clone, Copy)]
pub(super) struct Rejected(pub(super) Duration);

fn busy(proto: WireProtocol, timed_out: bool, waited: Duration) -> Response {
    let (kind, message) = if timed_out {
        ("terminal_queue_timeout", "终端槽排队超时，请稍后重试。")
    } else {
        ("terminal_queue_full", "终端槽队列已满，请稍后重试。")
    };
    let mut response = localized_error_response(proto, 429, kind, message);
    response.extensions_mut().insert(Rejected(waited));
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
    configured: Option<Settings>,
    mut refresh: impl FnMut() -> F,
) -> Reply<(ApiKeyAuthRecord, Permit)> {
    if !local_client(parts) || !inference_path(&parts.method, parts.uri.path()) {
        return Err(private());
    }
    let slot = keys::terminal_slot_id(&key.id).ok_or_else(private)?;
    let session = session_key(&parts.headers, &key)?;
    let queue = for_slot(slot);
    // Take a fresh policy per admission. Already queued turns retain their
    // own deadline and FIFO position across a settings reload.
    let settings = queue.settings(slot, configured).await;
    let started = Instant::now();
    let end = started + settings.timeout;
    let end = deadline.map_or(end, |d| d.min(end));
    let mut pending = {
        let mut state = queue.state.lock();
        state.update_limit(key.max_concurrency.unwrap_or(0), &queue.changed);
        if deadline.is_some_and(|d| Instant::now() >= d) {
            state.timed_out += 1;
            return Err(busy(proto, true, Duration::ZERO));
        }
        if state.available(session) && state.first_ready().is_none() {
            return Ok((key, state.claim(&queue, session)));
        }
        if settings.timeout.is_zero() || state.waiting.len() >= settings.capacity {
            state.rejected += 1;
            return Err(busy(proto, false, Duration::ZERO));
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
            let (revision, expiry) = {
                let state = queue.state.lock();
                (
                    state
                        .eligible(pending.ticket)
                        .then_some(state.limit_revision),
                    state.resource().map(|r| r.since + RESOURCE_TTL),
                )
            };
            let Some(revision) = revision else {
                if let Some(at) = expiry {
                    let _ = tokio::time::timeout_at(at, changed).await;
                } else {
                    changed.await;
                }
                continue;
            };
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
            // Another concurrent check or a settings update may have lowered
            // the limit. A stale result must never restore the former limit.
            if state.limit_revision != revision {
                continue;
            }
            state.update_limit(fresh.max_concurrency.unwrap_or(0), &queue.changed);
            if state.eligible(pending.ticket) {
                state.waiting.retain(|(n, _)| *n != pending.ticket);
                let mut permit = state.claim(&queue, session);
                permit.waited = Some(started.elapsed());
                return Ok((fresh, permit));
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
    Err(busy(proto, true, started.elapsed()))
}

pub(super) async fn snapshot(slot: &str, key_limit: u32, configured: Option<Settings>) -> Value {
    let queue = for_slot(slot);
    let settings = queue.settings(slot, configured).await;
    let mut state = queue.state.lock();
    state.update_limit(key_limit, &queue.changed);
    json!({
        "running": state.running,
        "waiting": state.waiting.len(),
        "waiting_session": state.waiting_session(),
        "limit": state.limit(),
        "guest_limit": state.turns(),
        "guest_measured": u8::from(state.resource().is_some()),
        "key_limit": state.key_limit,
        "capacity": settings.capacity,
        "timeout_ms": settings.timeout.as_millis(),
        "rejected": state.rejected,
        "timed_out": state.timed_out,
        "cancelled": state.cancelled,
    })
}

#[cfg(test)]
mod tests;
