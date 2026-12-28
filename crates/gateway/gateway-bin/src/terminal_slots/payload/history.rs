//! Short-lived, process-local estimates for Responses continuations.
//!
//! A terminal owns its history. Do not use the scheduler's conversation store,
//! ask the guest for messages, or treat usage.output_tokens as input. The
//! cache contains only opaque scope tags and the local estimator's subtotals.
//! Missing context is an error for counting, never a reason to block inference.
use super::super::{
    SessionHeader, Worker, keys, proxy_guard, session, session_header,
    workers::{self, ReadySlot},
};
use super::{
    ApiKeyAuthRecord, Bytes, InboundEndpointKind, Method, Parts, Upload, Value,
    estimate_calibrated_flat_input_tokens,
};
use gateway_ir::{DirectivePos, DirectiveRole, FlatBlock, NormalizedFlatRequest};
use gateway_proto::convert::parse_inbound;
use gateway_store::KeyMode;
use http::HeaderMap;
use parking_lot::Mutex;
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, VecDeque},
    sync::{Arc, LazyLock, Weak},
    time::{Duration, Instant},
};
use tokio::{
    sync::{Semaphore, SemaphorePermit},
    task::JoinHandle,
};

mod event;

const MAX_ROWS: usize = 512;
const TTL: Duration = Duration::from_secs(120);
// Bound the number of extra decoders and normalizers, not actual API traffic.
static OBSERVERS: Semaphore = Semaphore::const_new(16);
// Allow even a full-size PDF when the parser is idle. A burst of large
// attachments must not multiply that extra parsing cost by 16.
static PARSING_BYTES: Semaphore = Semaphore::const_new(super::MAX_UPLOAD);
static CACHE: LazyLock<Mutex<Cache>> = LazyLock::new(Mutex::default);
type Tag = [u8; 32];

// The worker routes both legacy "slot" and "slot1" to ordinal 1.
// Keep their owner changes independent in the history registry.
fn slot_index(id: &str) -> Option<u16> {
    if id == "slot" {
        Some(0)
    } else {
        workers::ordinal(id)
    }
}

fn tag(parts: &[&str]) -> Tag {
    static SALT: LazyLock<[u8; 16]> = LazyLock::new(|| uuid::Uuid::new_v4().into_bytes());
    let mut h = Sha256::new();
    h.update(*SALT);
    for part in parts {
        h.update(part.len().to_be_bytes());
        h.update(part.as_bytes());
    }
    h.finalize().into()
}

fn response_tag(id: &str) -> Option<Tag> {
    let hex = id.strip_prefix("resp_")?;
    (hex.len() == 32
        && hex
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()))
    .then(|| tag(&[id]))
}

#[derive(Deserialize)]
struct Reference {
    previous_response_id: Option<String>,
}

// Running after_parse() separately on each side of a tool handoff invents
// a missing result and rewrites the caller's actual result into plain text.
// Keep these two halves raw, and check their call IDs before combining costs.
pub(super) fn parse(body: &[u8], headers: &HeaderMap) -> Option<NormalizedFlatRequest> {
    let mut req = parse_inbound(
        &InboundEndpointKind::OpenAiResponsesInputTokens,
        body,
        headers,
    )
    .ok()?;
    if req.passthrough.previous_response_id.is_none() {
        req.after_parse();
    }
    Some(req)
}

fn tool_set(req: &NormalizedFlatRequest, output: bool) -> Option<Tag> {
    let mut ids = Vec::new();
    for item in &req.items {
        match &item.block {
            FlatBlock::ToolCall { call_id, .. } if output => ids.push(call_id.as_str()),
            FlatBlock::ToolResult { call_id, .. } if !output => ids.push(call_id.as_str()),
            FlatBlock::ToolCall { .. } | FlatBlock::ToolResult { .. } => return None,
            _ => {}
        }
    }
    ids.sort_unstable();
    if ids.first() == Some(&"") || ids.windows(2).any(|pair| pair[0] == pair[1]) {
        return None;
    }
    Some(tag(&ids))
}

// The wire parser trims and ignores some malformed IDs. Never silently count
// just the last turn if a caller supplied an unusable reference.
fn reference(body: &[u8], req: &NormalizedFlatRequest) -> Option<Option<Tag>> {
    let id = serde_json::from_slice::<Reference>(body)
        .ok()?
        .previous_response_id;
    if id != req.passthrough.previous_response_id {
        return None;
    }
    Some(match id {
        Some(id) => Some(response_tag(&id)?),
        None => None,
    })
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Selector {
    None,
    Label(Tag),
    Direct(Tag),
}

impl Selector {
    fn parse(headers: &HeaderMap, inference: bool) -> Option<Self> {
        Some(match session_header(headers, inference).ok()? {
            None => Self::None,
            Some(SessionHeader::Label(v)) => Self::Label(tag(&[v.to_str().ok()?])),
            Some(SessionHeader::Direct(v)) => Self::Direct(tag(&[v.to_str().ok()?])),
        })
    }
}

#[derive(Clone)]
struct Scope {
    slot: u16,
    generation: Weak<ReadySlot>,
    epoch: u64,
    owner: Tag,
    model: Tag,
    selector: Selector,
}

impl Scope {
    fn current(key: &ApiKeyAuthRecord, model: &str, selector: Selector) -> Option<Self> {
        let id = keys::terminal_slot_id(&key.id)?;
        // Snapshot only. No refresh, login check, VM query or dispatch.
        let target = proxy_guard::shared().egress_target(Worker::for_id(id).ok()?, id)?;
        let epoch = CACHE.lock().epoch(slot_index(id)?);
        Self::new(key, model, selector, &target, epoch)
    }

    fn new(
        key: &ApiKeyAuthRecord,
        model: &str,
        selector: Selector,
        target: &Arc<ReadySlot>,
        epoch: u64,
    ) -> Option<Self> {
        let id = keys::terminal_slot_id(&key.id)?;
        if key.key_mode != KeyMode::Standard
            || key.key_hash.is_empty()
            || key.status != "active"
            || key.is_expired(crate::proxy::current_time_ms())
            || !key.allows_model(model)
            || model.is_empty()
            || target.id != id
            || target.since.is_none_or(|t| t == 0)
        {
            return None;
        }
        Some(Self {
            slot: slot_index(id)?,
            epoch,
            generation: Arc::downgrade(target),
            owner: tag(&[
                &key.id,
                &key.key_hash,
                key.owner_id.as_deref().unwrap_or(""),
                key.policy_str("owner_id").unwrap_or(""),
                &key.role,
                key.created_at.as_deref().unwrap_or(""),
            ]),
            model: tag(&[model]),
            selector,
        })
    }

    fn matches(&self, old: &Row, user: Tag) -> bool {
        self.slot == old.scope.slot
            && self.epoch == old.scope.epoch
            && self.generation.ptr_eq(&old.scope.generation)
            && self.owner == old.scope.owner
            && self.model == old.scope.model
            && user == old.user
            && match self.selector {
                Selector::Direct(id) => id == old.session,
                Selector::Label(_) => self.selector == old.scope.selector,
                Selector::None => !matches!(old.scope.selector, Selector::Label(_)),
            }
    }
}

fn user_tag(req: &NormalizedFlatRequest) -> Option<Tag> {
    let fields = &req.passthrough.extra_fields;
    let metadata = fields.get("metadata").filter(|v| !v.is_null());
    if metadata.is_some_and(|v| !v.is_object()) {
        return None;
    }
    let mut names = ["", "", ""];
    for (dest, value) in names.iter_mut().zip([
        metadata.and_then(|v| v.get("user_id")),
        fields.get("user"),
        fields.get("safety_identifier"),
    ]) {
        if let Some(value) = value.filter(|v| !v.is_null()) {
            let text = value.as_str()?;
            if text.is_empty() || text.len() > 4096 {
                return None;
            }
            *dest = text;
        }
    }
    Some(tag(&names))
}

#[derive(Clone, Copy, Default)]
struct Amount {
    history: u64,
    tools: u64,
}

impl Amount {
    fn inherited_tools(self, req: &NormalizedFlatRequest) -> Option<u64> {
        if req.passthrough.responses_explicit_tools || self.tools == 0 {
            Some(0)
        } else {
            // additional_tools merges by name. Subtotals alone cannot
            // distinguish a replacement from an addition.
            req.tools.is_empty().then_some(self.tools)
        }
    }

    fn extend(self, mut req: NormalizedFlatRequest) -> Option<Self> {
        let mut tools = self.inherited_tools(&req)?;
        if !req.tools.is_empty() {
            let mut definitions = NormalizedFlatRequest::default();
            std::mem::swap(&mut definitions.tools, &mut req.tools);
            tools = estimate_calibrated_flat_input_tokens(&definitions, false);
        }
        // Keep inline directives. Top-level instructions are turn-local, as
        // in gateway-upstream::unified::response_history_directives.
        if req
            .passthrough
            .extra_fields
            .get("responses_has_instructions")
            == Some(&Value::Bool(true))
        {
            req.directives.retain(|d| {
                d.position != DirectivePos::Leading || d.role_hint != DirectiveRole::System
            });
        }
        Some(Self {
            history: self.history.checked_add(item_cost(&req)?)?,
            tools,
        })
    }

    fn estimate(self, req: &NormalizedFlatRequest) -> Option<u64> {
        if req.first_assistant_index().is_some() {
            return None;
        }
        let mut current = estimate_calibrated_flat_input_tokens(req, false);
        if req.items.is_empty() {
            // A bare reference (possibly plus tools/instructions) is valid
            // on input_tokens. Remove the empty-request floor and restore
            // the primer that the materialized nonempty history would add.
            current = if current == 1 {
                3
            } else {
                current.checked_add(3)?
            };
        }
        current
            .checked_add(self.history)?
            .checked_add(self.inherited_tools(req)?)
    }
}

// vm2api adds a single three-token reply primer per nonempty request.
// It belongs only to the current estimate, never to a saved turn.
fn item_cost(req: &NormalizedFlatRequest) -> Option<u64> {
    if req.items.is_empty() {
        return None;
    }
    estimate_calibrated_flat_input_tokens(req, false).checked_sub(3)
}

struct Row {
    scope: Scope,
    user: Tag,
    response: Tag,
    session: Tag,
    pending: Tag,
    amount: Amount,
    saved: Instant,
}

#[derive(Default)]
struct Cache {
    rows: VecDeque<Row>,
    // Only validated terminal indices (0..9999) can enter this map.
    epochs: HashMap<u16, u64>,
}

impl Cache {
    fn epoch(&self, slot: u16) -> u64 {
        self.epochs.get(&slot).copied().unwrap_or(0)
    }

    fn invalidate(&mut self, slot: u16) {
        self.epochs.insert(slot, self.epoch(slot).wrapping_add(1));
        self.rows.retain(|r| r.scope.slot != slot);
    }

    fn find(&self, scope: &Scope, user: Tag, id: Tag, now: Instant) -> Option<&Row> {
        self.rows.iter().rev().find(|row| {
            row.response == id
                && now.saturating_duration_since(row.saved) < TTL
                && row.scope.generation.strong_count() != 0
                && scope.matches(row, user)
        })
    }

    fn insert(&mut self, row: Row) {
        if row.scope.epoch != self.epoch(row.scope.slot) || row.scope.generation.strong_count() == 0
        {
            return;
        }
        // A guest only accepts the latest response_id in a session.
        self.rows.retain(|r| {
            row.saved.saturating_duration_since(r.saved) < TTL
                && r.scope.generation.strong_count() != 0
                && !(r.scope.slot == row.scope.slot && r.session == row.session)
        });
        if self.rows.len() == MAX_ROWS {
            self.rows.pop_front();
        }
        self.rows.push_back(row);
    }
}

pub(super) fn count(
    key: &ApiKeyAuthRecord,
    model: &str,
    headers: &HeaderMap,
    body: &[u8],
    req: &NormalizedFlatRequest,
) -> Option<u64> {
    estimate(body, req, &CACHE, || {
        Scope::current(key, model, Selector::parse(headers, false)?)
    })
}

fn estimate(
    body: &[u8],
    req: &NormalizedFlatRequest,
    cache: &Mutex<Cache>,
    scope: impl FnOnce() -> Option<Scope>,
) -> Option<u64> {
    let Some(id) = reference(body, req)? else {
        return Some(estimate_calibrated_flat_input_tokens(req, false));
    };
    let scope = scope()?;
    let user = user_tag(req)?;
    let results = tool_set(req, false)?;
    let prior = cache
        .lock()
        .find(&scope, user, id, Instant::now())
        .filter(|r| r.pending == results)?
        .amount;
    prior.estimate(req)
}

struct Plan {
    scope: Scope,
    user: Tag,
    amount: Amount,
    previous: Option<(Tag, Tag)>, // response and session
    full_history: bool,
}

impl Plan {
    fn parse(scope: Scope, body: &[u8], cache: &Mutex<Cache>) -> Option<Self> {
        let req = parse(body, &HeaderMap::new())?;
        let model = req.facts.requested_model.trim();
        if scope.model != tag(&[if model.is_empty() { "sonnet" } else { model }]) {
            return None;
        }
        let user = user_tag(&req)?;
        let full_history = req.first_assistant_index().is_some();
        let (amount, previous) = if let Some(id) = reference(body, &req)? {
            if full_history || matches!(scope.selector, Selector::Direct(_)) {
                return None;
            }
            let results = tool_set(&req, false)?;
            let cache = cache.lock();
            let row = cache
                .find(&scope, user, id, Instant::now())
                .filter(|r| r.pending == results)?;
            (row.amount, Some((id, row.session)))
        } else {
            (Amount::default(), None)
        };
        Some(Self {
            scope,
            user,
            amount: amount.extend(req)?,
            previous,
            full_history,
        })
    }

    fn commit(self, outcome: event::Completed, cache: &mut Cache) {
        let now = Instant::now();
        if self.scope.model != outcome.model
            || matches!(self.scope.selector, Selector::Direct(s) if s != outcome.session)
        {
            return;
        }
        if let Some((id, session)) = self.previous {
            if session != outcome.session
                || !outcome.continuation
                || id == outcome.id
                || cache.find(&self.scope, self.user, id, now).is_none()
            {
                return;
            }
        } else if outcome.continuation && !self.full_history {
            // A partial --resume request doesn't contain the omitted prefix.
            // Even if we can't estimate the new turn, the old ID was consumed.
            cache
                .rows
                .retain(|r| r.scope.slot != self.scope.slot || r.session != outcome.session);
            return;
        }
        let Some(history) = self.amount.history.checked_add(outcome.tokens) else {
            return;
        };
        cache.insert(Row {
            scope: self.scope,
            user: self.user,
            response: outcome.id,
            session: outcome.session,
            pending: outcome.pending,
            amount: Amount {
                history,
                ..self.amount
            },
            saved: now,
        });
    }
}

// Normalize concurrently with the guest. No async work or database/network
// access is added to count, and normal API dispatch never waits for this job.
pub(in super::super) struct Pending {
    plan: JoinHandle<Option<Plan>>,
    _permit: Arc<SemaphorePermit<'static>>,
}

pub(in super::super) fn begin(
    key: &ApiKeyAuthRecord,
    parts: &Parts,
    body: &Bytes,
    model: &str,
) -> Option<Pending> {
    let scope = Scope::current(key, model, Selector::parse(&parts.headers, true)?)?;
    let permit = Arc::new(OBSERVERS.try_acquire().ok()?);
    let bytes = PARSING_BYTES
        .try_acquire_many(body.len().try_into().ok()?)
        .ok()?;
    let hold = permit.clone();
    let upload = parts.extensions.get::<Upload>().cloned();
    let input = body.clone();
    let plan = tokio::task::spawn_blocking(move || {
        let _keep = (upload, hold, bytes);
        Plan::parse(scope, &input, &CACHE)
    });
    Some(Pending {
        plan,
        _permit: permit,
    })
}

pub(in super::super) struct Observer {
    pending: Pending,
    decoder: Option<event::Decoder>,
}

impl Pending {
    pub(in super::super) fn response(self, response: &reqwest::Response) -> Option<Observer> {
        Some(Observer {
            pending: self,
            decoder: Some(event::Decoder::new(response)?),
        })
    }
}

impl Observer {
    pub(in super::super) fn observe(&mut self, bytes: &[u8]) {
        if let Some(decoder) = self.decoder.as_mut()
            && decoder.push(bytes).is_none()
        {
            self.decoder = None;
        }
    }

    pub(in super::super) async fn finish(self) {
        let Some(decoder) = self.decoder else { return };
        // This is already after delivery. A saturated blocking pool must
        // never make an optional estimate keep the shutdown guard forever.
        let Ok(Ok(Some(plan))) =
            tokio::time::timeout(Duration::from_millis(100), self.pending.plan).await
        else {
            return;
        };
        if let Some(outcome) = decoder.finish() {
            plan.commit(outcome, &mut CACHE.lock());
        }
    }
}

pub(in super::super) enum PanelChange {
    Ignore,
    Mutation(u16),
    LoginPoll(u16),
}

pub(in super::super) fn panel_request(method: &Method, suffix: &str) -> PanelChange {
    let Some((slot, action)) = suffix
        .strip_prefix('/')
        .and_then(|p| p.split_once('/'))
        .and_then(|(id, action)| Some((slot_index(id)?, action)))
    else {
        return PanelChange::Ignore;
    };
    match (method.as_str(), action) {
        (
            "POST",
            "proxy" | "delete" | "restore" | "start" | "stop" | "v1/login" | "v1/login/code"
            | "v1/login/cancel",
        ) => {
            CACHE.lock().invalidate(slot);
            PanelChange::Mutation(slot)
        }
        ("GET", "v1/login") => PanelChange::LoginPoll(slot),
        _ => PanelChange::Ignore,
    }
}

impl PanelChange {
    pub(in super::super) fn observe(&self, value: &Value) {
        if let Self::LoginPoll(slot) = self
            && value["loggedIn"] == false
            && value["statusUnknown"] != true
        {
            CACHE.lock().invalidate(*slot);
        }
    }
}

impl Drop for PanelChange {
    fn drop(&mut self) {
        // Also fence requests that entered while login was changing, even
        // when the controller did not return a final acknowledgement.
        if let Self::Mutation(slot) = self {
            CACHE.lock().invalidate(*slot);
        }
    }
}

#[cfg(test)]
mod tests;
