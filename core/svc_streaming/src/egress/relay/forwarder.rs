//! In-process loopback RTMP forwarder: the ONLY place a relay destination's URL and stream key
//! are used (WP3, owner decision Q3).
//!
//! ffmpeg never sees a destination credential. For each destination the orchestrator registers
//! a [`RelaySlot`] here and hands ffmpeg `rtmp://127.0.0.1:<port>/relay/<token>` instead, where
//! `<token>` is 32 random bytes (hex) minted per session. ffmpeg publishes FLV to that loopback
//! endpoint; this forwarder accepts it (loopback peers only), maps the token to the slot,
//! re-validates the destination at DIAL time ([`DialGuard`]: every resolved address must be
//! globally routable; it connects to the validated IP, never re-resolving), dials it (`rtmp://`
//! plain, `rtmps://` over rustls with the hostname as SNI), performs the RTMP client handshake,
//! `connect(app)` + `publish(stream_key)`, and then forwards audio/video/metadata, counting the
//! bytes written upstream per destination (the metering input).
//!
//! Failure is per destination and loud: a refused dial, connect, publish or a lost upstream
//! closes only that loopback connection (ffmpeg's tee slave is `onfail=ignore`, so HLS and the
//! other destinations keep running), logs ERROR with the destination UUID and a reason label
//! (never URL/host/key), counts `streaming_relay_refusals_total{reason}` and reports a
//! [`RelayEvent`] so `last_result_code` is persisted. [`LoopbackForwarder::stop_destination`]
//! (cap / token refusal) cuts one destination the same way and refuses any reconnect.

use std::collections::{HashMap, VecDeque};
use std::net::SocketAddr;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex as StdMutex};
use std::time::{Duration, Instant};

use rml_rtmp::handshake::{Handshake, HandshakeProcessResult, PeerType};
use rml_rtmp::sessions::{
    ClientSession, ClientSessionConfig, ClientSessionEvent, ClientSessionResult,
    PublishRequestType, ServerSession, ServerSessionConfig, ServerSessionEvent,
    ServerSessionResult,
};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{mpsc, watch};
use tracing::Instrument as _;

use super::dial::{DialGuard, DialScheme, ValidatedDestination};
use crate::pipeline::model::PipelineId;
use crate::relay_keys::{OpenedDestination, RelayResultCode};
use crate::telemetry::relay::RelayTelemetry;

/// RTMP application name ffmpeg publishes to on the loopback endpoint.
pub const LOOPBACK_APP: &str = "relay";
/// Bound on the upstream TCP/TLS connect.
const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
/// Bound on the upstream RTMP handshake + connect + publish exchange.
const PUBLISH_TIMEOUT: Duration = Duration::from_secs(15);
/// Bound on the loopback (ffmpeg-side) handshake + publish request.
const INBOUND_SETUP_TIMEOUT: Duration = Duration::from_secs(15);
const READ_BUF: usize = 64 * 1024;

/// A relay outcome for the orchestrator to persist (`last_result_code`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RelayEvent {
    /// `streaming_destinations.id`.
    pub destination_id: i32,
    /// `streaming_destinations.public_id`.
    pub destination_uuid: String,
    /// The outcome.
    pub code: RelayResultCode,
}

/// One registered destination for one pipeline run.
pub struct RelaySlot {
    /// Owning pipeline.
    pub pipeline_id: PipelineId,
    /// `streaming_destinations.id`.
    pub destination_id: i32,
    /// `streaming_destinations.public_id`.
    pub destination_uuid: String,
    /// `platform_code` (metric label).
    pub platform_code: i16,
    destination: OpenedDestination,
    bytes: AtomicU64,
    stopped: AtomicBool,
    stop_tx: watch::Sender<bool>,
}

impl std::fmt::Debug for RelaySlot {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("RelaySlot")
            .field("pipeline_id", &self.pipeline_id)
            .field("destination_uuid", &self.destination_uuid)
            .field("bytes", &self.bytes())
            .field("stopped", &self.is_stopped())
            .finish_non_exhaustive()
    }
}

impl RelaySlot {
    /// Bytes written to the upstream destination so far.
    #[must_use]
    pub fn bytes(&self) -> u64 {
        self.bytes.load(Ordering::Relaxed)
    }

    /// True once the destination was stopped (it never restarts within this run).
    #[must_use]
    pub fn is_stopped(&self) -> bool {
        self.stopped.load(Ordering::SeqCst)
    }
}

/// What [`LoopbackForwarder::register`] hands the orchestrator.
#[derive(Debug, Clone)]
pub struct Registration {
    /// The loopback URL ffmpeg publishes to (no destination credential in it).
    pub loopback_url: String,
    /// The slot (metering reads its byte counter).
    pub slot: Arc<RelaySlot>,
}

/// The loopback RTMP forwarder; see the module docs.
pub struct LoopbackForwarder {
    addr: SocketAddr,
    slots: StdMutex<HashMap<String, Arc<RelaySlot>>>,
    guard: DialGuard,
    telemetry: RelayTelemetry,
    events: Option<mpsc::UnboundedSender<RelayEvent>>,
    tls: Arc<rustls::ClientConfig>,
}

impl std::fmt::Debug for LoopbackForwarder {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("LoopbackForwarder")
            .field("addr", &self.addr)
            .finish_non_exhaustive()
    }
}

fn lock<T>(m: &StdMutex<T>) -> std::sync::MutexGuard<'_, T> {
    m.lock().unwrap_or_else(std::sync::PoisonError::into_inner)
}

/// Default upstream TLS config: Mozilla roots, ring provider, TLS 1.2+.
pub fn default_tls_config() -> anyhow::Result<rustls::ClientConfig> {
    let mut roots = rustls::RootCertStore::empty();
    roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
    Ok(rustls::ClientConfig::builder_with_provider(Arc::new(
        rustls::crypto::ring::default_provider(),
    ))
    .with_safe_default_protocol_versions()?
    .with_root_certificates(roots)
    .with_no_client_auth())
}

/// 32 CSPRNG bytes, hex: the per-session loopback token.
fn mint_token() -> String {
    use std::fmt::Write as _;
    let mut raw = [0u8; 32];
    getrandom_fill(&mut raw);
    raw.iter().fold(String::with_capacity(64), |mut s, b| {
        let _ = write!(s, "{b:02x}");
        s
    })
}

/// Fills `buf` from the OS CSPRNG via `uuid`'s v4 generator (already a dependency; each v4
/// UUID carries 122 random bits from `getrandom`).
fn getrandom_fill(buf: &mut [u8]) {
    for chunk in buf.chunks_mut(16) {
        let u = uuid::Uuid::new_v4();
        chunk.copy_from_slice(&u.as_bytes()[..chunk.len()]);
    }
}

trait Io: AsyncRead + AsyncWrite + Unpin + Send {}
impl<T: AsyncRead + AsyncWrite + Unpin + Send> Io for T {}

impl LoopbackForwarder {
    /// Binds `127.0.0.1:0` and spawns the accept loop.
    pub async fn bind(
        guard: DialGuard,
        telemetry: RelayTelemetry,
        events: Option<mpsc::UnboundedSender<RelayEvent>>,
        tls: rustls::ClientConfig,
    ) -> anyhow::Result<Arc<Self>> {
        let listener = TcpListener::bind(("127.0.0.1", 0)).await?;
        let addr = listener.local_addr()?;
        let this = Arc::new(Self {
            addr,
            slots: StdMutex::new(HashMap::new()),
            guard,
            telemetry,
            events,
            tls: Arc::new(tls),
        });
        let weak = Arc::downgrade(&this);
        tokio::spawn(async move {
            loop {
                let (socket, peer) = match listener.accept().await {
                    Ok(pair) => pair,
                    Err(err) => {
                        tracing::warn!(error = %err, "relay forwarder: accept failed");
                        tokio::time::sleep(Duration::from_millis(50)).await;
                        continue;
                    }
                };
                let Some(this) = weak.upgrade() else {
                    return;
                };
                if !peer.ip().is_loopback() {
                    tracing::error!("relay forwarder: refused a non-loopback peer");
                    continue;
                }
                let span =
                    tracing::info_span!("relay.forward", destination_uuid = tracing::field::Empty);
                tokio::spawn(async move { this.handle_inbound(socket).await }.instrument(span));
            }
        });
        tracing::info!(
            port = addr.port(),
            "relay forwarder: loopback listener bound"
        );
        Ok(this)
    }

    /// The loopback listener address.
    #[must_use]
    pub fn local_addr(&self) -> SocketAddr {
        self.addr
    }

    /// Registers one opened destination for `pipeline_id` and returns the loopback URL ffmpeg
    /// must publish to.
    pub fn register(
        &self,
        pipeline_id: PipelineId,
        destination: OpenedDestination,
    ) -> Registration {
        let token = mint_token();
        let (stop_tx, _rx) = watch::channel(false);
        let slot = Arc::new(RelaySlot {
            pipeline_id,
            destination_id: destination.id,
            destination_uuid: destination.destination_uuid.clone(),
            platform_code: destination.platform_code,
            destination,
            bytes: AtomicU64::new(0),
            stopped: AtomicBool::new(false),
            stop_tx,
        });
        let loopback_url = format!(
            "rtmp://127.0.0.1:{}/{LOOPBACK_APP}/{token}",
            self.addr.port()
        );
        lock(&self.slots).insert(token, Arc::clone(&slot));
        Registration { loopback_url, slot }
    }

    /// Every slot registered for `pipeline_id`.
    #[must_use]
    pub fn slots_for(&self, pipeline_id: PipelineId) -> Vec<Arc<RelaySlot>> {
        lock(&self.slots)
            .values()
            .filter(|s| s.pipeline_id == pipeline_id)
            .cloned()
            .collect()
    }

    /// Stops ONE destination loudly (cap / token refusal): its connection closes, a reconnect
    /// is refused, `code` is reported. Ingest and every other destination are untouched.
    pub fn stop_destination(&self, slot: &RelaySlot, code: RelayResultCode) {
        if slot.stopped.swap(true, Ordering::SeqCst) {
            return;
        }
        let _ = slot.stop_tx.send(true);
        tracing::error!(
            destination_uuid = %slot.destination_uuid,
            reason = code.label(),
            "relay: destination stopped (ingest and other destinations continue)"
        );
        self.telemetry.refusal(code);
        self.report(slot, code);
    }

    /// Drops every slot of `pipeline_id` (teardown): connections close, tokens die.
    pub fn remove_pipeline(&self, pipeline_id: PipelineId) {
        let removed: Vec<Arc<RelaySlot>> = {
            let mut slots = lock(&self.slots);
            let tokens: Vec<String> = slots
                .iter()
                .filter(|(_, s)| s.pipeline_id == pipeline_id)
                .map(|(t, _)| t.clone())
                .collect();
            tokens.iter().filter_map(|t| slots.remove(t)).collect()
        };
        for slot in removed {
            slot.stopped.store(true, Ordering::SeqCst);
            let _ = slot.stop_tx.send(true);
        }
    }

    fn report(&self, slot: &RelaySlot, code: RelayResultCode) {
        if let Some(tx) = &self.events {
            let _ = tx.send(RelayEvent {
                destination_id: slot.destination_id,
                destination_uuid: slot.destination_uuid.clone(),
                code,
            });
        }
    }

    fn fail(&self, slot: &RelaySlot, code: RelayResultCode, why: &str, started: Instant) {
        tracing::error!(
            destination_uuid = %slot.destination_uuid,
            reason = code.label(),
            detail = why,
            "relay: destination failed (ingest and other destinations continue)"
        );
        self.telemetry.refusal(code);
        self.telemetry.start_latency(code, started.elapsed());
        self.report(slot, code);
    }

    async fn handle_inbound(self: Arc<Self>, mut socket: TcpStream) {
        let setup = tokio::time::timeout(INBOUND_SETUP_TIMEOUT, inbound_setup(&mut socket)).await;
        let (mut session, request_id, mut queue, token) = match setup {
            Ok(Ok(v)) => v,
            Ok(Err(err)) => {
                tracing::warn!(error = %err, "relay forwarder: loopback publish setup failed");
                return;
            }
            Err(_) => {
                tracing::warn!("relay forwarder: loopback publish setup timed out");
                return;
            }
        };
        let Some(slot) = lock(&self.slots).get(&token).cloned() else {
            tracing::error!("relay forwarder: unknown or expired loopback token, refusing publish");
            return;
        };
        tracing::Span::current().record(
            "destination_uuid",
            tracing::field::display(&slot.destination_uuid),
        );
        if slot.is_stopped() {
            tracing::warn!(destination_uuid = %slot.destination_uuid, "relay forwarder: destination is stopped, refusing reconnect");
            return;
        }
        let pending =
            match accept_inbound_publish(&mut socket, &mut session, request_id, &mut queue).await {
                Ok(p) => p,
                Err(err) => {
                    tracing::warn!(
                        destination_uuid = %slot.destination_uuid,
                        error = %err,
                        "relay forwarder: failed to accept loopback publish"
                    );
                    return;
                }
            };
        let started = Instant::now();
        let validated = match self
            .guard
            .resolve(slot.destination.secret.server_url_unredacted())
            .await
        {
            Ok(v) => v,
            Err(reject) => {
                self.fail(
                    &slot,
                    RelayResultCode::DestinationRejected,
                    reject.label(),
                    started,
                );
                return;
            }
        };
        let upstream = match self.dial_and_publish(&slot, &validated).await {
            Ok(u) => u,
            Err((code, why)) => {
                self.fail(&slot, code, why, started);
                return;
            }
        };
        tracing::info!(destination_uuid = %slot.destination_uuid, "relay: destination publishing");
        self.telemetry
            .start_latency(RelayResultCode::Ok, started.elapsed());
        self.report(&slot, RelayResultCode::Ok);
        let code = self.pump(socket, session, pending, upstream, &slot).await;
        if let Some(code) = code {
            if !slot.is_stopped() {
                self.fail(&slot, code, "upstream connection ended", started);
            }
        }
    }

    /// Connects to the validated address (TLS for rtmps), handshakes and publishes.
    async fn dial_and_publish(
        &self,
        slot: &RelaySlot,
        dest: &ValidatedDestination,
    ) -> Result<Upstream, (RelayResultCode, &'static str)> {
        let mut io = connect_upstream(&self.tls, dest).await?;
        let session = tokio::time::timeout(
            PUBLISH_TIMEOUT,
            client_publish(
                &mut io,
                dest,
                slot.destination.secret.stream_key_unredacted(),
            ),
        )
        .await
        .map_err(|_| (RelayResultCode::Timeout, "publish timed out"))??;
        Ok(Upstream { io, session })
    }

    /// Forwards media until ffmpeg disconnects, the upstream drops, or the slot is stopped.
    /// Returns the failure code to report, or `None` for a clean end/stop.
    async fn pump(
        &self,
        mut inbound: TcpStream,
        mut server: ServerSession,
        pending: Vec<ServerSessionResult>,
        mut upstream: Upstream,
        slot: &RelaySlot,
    ) -> Option<RelayResultCode> {
        let mut stop_rx = slot.stop_tx.subscribe();
        if *stop_rx.borrow() {
            return None;
        }
        if let Err(code) = self
            .handle_server_results(&mut inbound, &mut server, pending, &mut upstream, slot)
            .await
        {
            return code;
        }
        let mut in_buf = vec![0u8; READ_BUF];
        let mut up_buf = vec![0u8; READ_BUF];
        loop {
            tokio::select! {
                changed = stop_rx.changed() => {
                    if changed.is_err() || *stop_rx.borrow() {
                        return None;
                    }
                }
                read = inbound.read(&mut in_buf) => {
                    let n = match read {
                        Ok(0) | Err(_) => return None,
                        Ok(n) => n,
                    };
                    let results = match server.handle_input(&in_buf[..n]) {
                        Ok(r) => r,
                        Err(_) => return None,
                    };
                    if let Err(code) = self
                        .handle_server_results(&mut inbound, &mut server, results, &mut upstream, slot)
                        .await
                    {
                        return code;
                    }
                }
                read = upstream.io.read(&mut up_buf) => {
                    let n = match read {
                        Ok(0) | Err(_) => return Some(RelayResultCode::UpstreamLost),
                        Ok(n) => n,
                    };
                    let results = match upstream.session.handle_input(&up_buf[..n]) {
                        Ok(r) => r,
                        Err(_) => return Some(RelayResultCode::UpstreamLost),
                    };
                    for r in results {
                        if let ClientSessionResult::OutboundResponse(p) = r {
                            if upstream.io.write_all(&p.bytes).await.is_err() {
                                return Some(RelayResultCode::UpstreamLost);
                            }
                        }
                    }
                }
            }
        }
    }

    /// Writes server responses back to ffmpeg and forwards media events upstream.
    /// `Err(None)` = clean end, `Err(Some(code))` = upstream failure.
    async fn handle_server_results(
        &self,
        inbound: &mut TcpStream,
        server: &mut ServerSession,
        results: Vec<ServerSessionResult>,
        upstream: &mut Upstream,
        slot: &RelaySlot,
    ) -> Result<(), Option<RelayResultCode>> {
        let mut queue: VecDeque<ServerSessionResult> = results.into();
        while let Some(result) = queue.pop_front() {
            match result {
                ServerSessionResult::OutboundResponse(p) => {
                    inbound.write_all(&p.bytes).await.map_err(|_| None)?;
                }
                ServerSessionResult::UnhandleableMessageReceived(_) => {}
                ServerSessionResult::RaisedEvent(event) => {
                    let out = match event {
                        ServerSessionEvent::AudioDataReceived {
                            data, timestamp, ..
                        } => upstream.session.publish_audio_data(data, timestamp, false),
                        ServerSessionEvent::VideoDataReceived {
                            data, timestamp, ..
                        } => upstream.session.publish_video_data(data, timestamp, false),
                        ServerSessionEvent::StreamMetadataChanged { metadata, .. } => {
                            upstream.session.publish_metadata(&metadata)
                        }
                        ServerSessionEvent::PublishStreamFinished { .. } => return Err(None),
                        ServerSessionEvent::ConnectionRequested { request_id, .. } => {
                            for r in server.accept_request(request_id).map_err(|_| None)? {
                                queue.push_back(r);
                            }
                            continue;
                        }
                        _ => continue,
                    };
                    let ClientSessionResult::OutboundResponse(packet) =
                        out.map_err(|_| Some(RelayResultCode::UpstreamLost))?
                    else {
                        continue;
                    };
                    upstream
                        .io
                        .write_all(&packet.bytes)
                        .await
                        .map_err(|_| Some(RelayResultCode::UpstreamLost))?;
                    let n = packet.bytes.len() as u64;
                    slot.bytes.fetch_add(n, Ordering::Relaxed);
                    self.telemetry.bytes(slot.platform_code, n);
                }
            }
        }
        Ok(())
    }
}

struct Upstream {
    io: Box<dyn Io>,
    session: ClientSession,
}

/// ffmpeg side: server handshake, accept `connect`, wait for `publish(relay/<token>)`.
/// Returns the session, the pending publish `request_id`, any remaining queued results, and the
/// token — without accepting the publish yet so the caller can validate the token first.
async fn inbound_setup(
    socket: &mut TcpStream,
) -> anyhow::Result<(ServerSession, u32, VecDeque<ServerSessionResult>, String)> {
    let leftover = server_handshake(socket).await?;
    let (mut session, initial) = ServerSession::new(ServerSessionConfig::new())?;
    let mut queue: VecDeque<ServerSessionResult> = initial.into();
    for r in session.handle_input(&leftover)? {
        queue.push_back(r);
    }
    let mut buf = vec![0u8; 8192];
    loop {
        while let Some(result) = queue.pop_front() {
            match result {
                ServerSessionResult::OutboundResponse(p) => socket.write_all(&p.bytes).await?,
                ServerSessionResult::UnhandleableMessageReceived(_) => {}
                ServerSessionResult::RaisedEvent(ServerSessionEvent::ConnectionRequested {
                    request_id,
                    app_name,
                }) => {
                    if app_name.trim_matches('/') != LOOPBACK_APP {
                        anyhow::bail!("loopback connect to an unexpected app");
                    }
                    queue.extend(session.accept_request(request_id)?);
                }
                ServerSessionResult::RaisedEvent(ServerSessionEvent::PublishStreamRequested {
                    request_id,
                    app_name,
                    stream_key,
                    ..
                }) => {
                    if app_name.trim_matches('/') != LOOPBACK_APP {
                        anyhow::bail!("loopback publish to an unexpected app");
                    }
                    return Ok((session, request_id, queue, stream_key));
                }
                ServerSessionResult::RaisedEvent(_) => {}
            }
        }
        let n = socket.read(&mut buf).await?;
        if n == 0 {
            anyhow::bail!("loopback peer closed before publishing");
        }
        queue.extend(session.handle_input(&buf[..n])?);
    }
}

async fn accept_inbound_publish(
    socket: &mut TcpStream,
    session: &mut ServerSession,
    request_id: u32,
    queue: &mut VecDeque<ServerSessionResult>,
) -> anyhow::Result<Vec<ServerSessionResult>> {
    let mut rest: Vec<ServerSessionResult> = session.accept_request(request_id)?;
    rest.extend(queue.drain(..));
    // Write the accept responses now; media follows in the pump.
    let mut pending = Vec::new();
    for r in rest {
        match r {
            ServerSessionResult::OutboundResponse(p) => {
                socket.write_all(&p.bytes).await?;
            }
            other => pending.push(other),
        }
    }
    Ok(pending)
}

async fn server_handshake(socket: &mut TcpStream) -> anyhow::Result<Vec<u8>> {
    let mut handshake = Handshake::new(PeerType::Server);
    let mut buf = [0u8; 4096];
    loop {
        let n = socket.read(&mut buf).await?;
        if n == 0 {
            anyhow::bail!("peer closed during rtmp handshake");
        }
        match handshake.process_bytes(&buf[..n])? {
            HandshakeProcessResult::InProgress { response_bytes } => {
                socket.write_all(&response_bytes).await?;
            }
            HandshakeProcessResult::Completed {
                response_bytes,
                remaining_bytes,
            } => {
                socket.write_all(&response_bytes).await?;
                return Ok(remaining_bytes);
            }
        }
    }
}

/// Upstream side: client handshake, `connect(app)`, `publish(stream_key, live)`.
async fn client_publish(
    io: &mut Box<dyn Io>,
    dest: &ValidatedDestination,
    stream_key: &str,
) -> Result<ClientSession, (RelayResultCode, &'static str)> {
    let hs_err = |_| (RelayResultCode::PublishRejected, "rtmp handshake failed");
    let mut handshake = Handshake::new(PeerType::Client);
    let p0p1 = handshake
        .generate_outbound_p0_and_p1()
        .map_err(|_| (RelayResultCode::PublishRejected, "rtmp handshake failed"))?;
    io.write_all(&p0p1).await.map_err(hs_err)?;
    let mut buf = vec![0u8; 8192];
    let leftover = loop {
        let n = io.read(&mut buf).await.map_err(hs_err)?;
        if n == 0 {
            return Err((
                RelayResultCode::PublishRejected,
                "upstream closed during handshake",
            ));
        }
        match handshake
            .process_bytes(&buf[..n])
            .map_err(|_| (RelayResultCode::PublishRejected, "rtmp handshake failed"))?
        {
            HandshakeProcessResult::InProgress { response_bytes } => {
                io.write_all(&response_bytes).await.map_err(hs_err)?;
            }
            HandshakeProcessResult::Completed {
                response_bytes,
                remaining_bytes,
            } => {
                io.write_all(&response_bytes).await.map_err(hs_err)?;
                break remaining_bytes;
            }
        }
    };
    let mut config = ClientSessionConfig::new();
    config.tc_url = Some(dest.tc_url.clone());
    let rej = |_| (RelayResultCode::PublishRejected, "rtmp session error");
    let (mut session, initial) = ClientSession::new(config).map_err(rej)?;
    let mut queue: VecDeque<ClientSessionResult> = initial.into();
    queue.push_back(session.request_connection(dest.app.clone()).map_err(rej)?);
    queue.extend(session.handle_input(&leftover).map_err(rej)?);
    loop {
        while let Some(result) = queue.pop_front() {
            match result {
                ClientSessionResult::OutboundResponse(p) => {
                    io.write_all(&p.bytes).await.map_err(hs_err)?;
                }
                ClientSessionResult::RaisedEvent(ClientSessionEvent::ConnectionRequestAccepted) => {
                    queue.push_back(
                        session
                            .request_publishing(stream_key.to_string(), PublishRequestType::Live)
                            .map_err(rej)?,
                    );
                }
                ClientSessionResult::RaisedEvent(ClientSessionEvent::PublishRequestAccepted) => {
                    for r in queue.drain(..) {
                        if let ClientSessionResult::OutboundResponse(p) = r {
                            io.write_all(&p.bytes).await.map_err(hs_err)?;
                        }
                    }
                    return Ok(session);
                }
                ClientSessionResult::RaisedEvent(
                    ClientSessionEvent::ConnectionRequestRejected { .. },
                ) => {
                    return Err((
                        RelayResultCode::PublishRejected,
                        "connect rejected by platform",
                    ));
                }
                _ => {}
            }
        }
        let n = io.read(&mut buf).await.map_err(hs_err)?;
        if n == 0 {
            return Err((
                RelayResultCode::PublishRejected,
                "upstream closed before publish accepted",
            ));
        }
        queue.extend(session.handle_input(&buf[..n]).map_err(rej)?);
    }
}

/// TCP (and for rtmps, TLS with the hostname as SNI) to the VALIDATED address -- never a
/// second DNS lookup.
async fn connect_upstream(
    tls: &Arc<rustls::ClientConfig>,
    dest: &ValidatedDestination,
) -> Result<Box<dyn Io>, (RelayResultCode, &'static str)> {
    let tcp = tokio::time::timeout(CONNECT_TIMEOUT, TcpStream::connect(dest.addr))
        .await
        .map_err(|_| (RelayResultCode::Timeout, "connect timed out"))?
        .map_err(|_| (RelayResultCode::ConnectFailed, "connect refused"))?;
    let _ = tcp.set_nodelay(true);
    match dest.scheme {
        DialScheme::Rtmp => Ok(Box::new(tcp)),
        DialScheme::Rtmps => {
            let name = rustls_pki_types::ServerName::try_from(dest.host.clone()).map_err(|_| {
                (
                    RelayResultCode::DestinationRejected,
                    "invalid tls server name",
                )
            })?;
            let stream = tokio::time::timeout(
                CONNECT_TIMEOUT,
                tokio_rustls::TlsConnector::from(Arc::clone(tls)).connect(name, tcp),
            )
            .await
            .map_err(|_| (RelayResultCode::Timeout, "tls handshake timed out"))?
            .map_err(|_| (RelayResultCode::ConnectFailed, "tls handshake failed"))?;
            Ok(Box::new(stream))
        }
    }
}

/// One-shot destination probe for `TestDestination`: dial-time validation, connect, RTMP
/// handshake + connect + publish request, then unpublish and disconnect. No media is sent.
pub async fn probe_destination(
    guard: &DialGuard,
    tls: &Arc<rustls::ClientConfig>,
    destination: &OpenedDestination,
) -> (RelayResultCode, &'static str) {
    let dest = match guard
        .resolve(destination.secret.server_url_unredacted())
        .await
    {
        Ok(d) => d,
        Err(r) => return (RelayResultCode::DestinationRejected, r.label()),
    };
    let mut io = match connect_upstream(tls, &dest).await {
        Ok(io) => io,
        Err(e) => return e,
    };
    let published = tokio::time::timeout(
        PUBLISH_TIMEOUT,
        client_publish(&mut io, &dest, destination.secret.stream_key_unredacted()),
    )
    .await;
    match published {
        Ok(Ok(mut session)) => {
            if let Ok(results) = session.stop_publishing() {
                for r in results {
                    if let ClientSessionResult::OutboundResponse(p) = r {
                        let _ = io.write_all(&p.bytes).await;
                    }
                }
            }
            let _ = io.shutdown().await;
            (RelayResultCode::Ok, "ok")
        }
        Ok(Err(e)) => e,
        Err(_) => (RelayResultCode::Timeout, "publish timed out"),
    }
}

#[cfg(test)]
mod tests;
