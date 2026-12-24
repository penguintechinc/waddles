//! Real-socket tests: fake ffmpeg -> loopback forwarder -> fake platform (both RTMP, both on
//! loopback; the dial guard's loopback allowance exists only under `cfg(test)`).

use super::*;
use crate::relay_keys::DestinationSecret;
use std::sync::atomic::AtomicUsize;

const STREAM_KEY: &str = "live_sk_forwarder_test_0001";

#[derive(Default)]
struct Platform {
    keys: StdMutex<Vec<String>>,
    media_bytes: AtomicU64,
    closed: AtomicUsize,
}

async fn spawn_platform() -> (SocketAddr, Arc<Platform>) {
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .unwrap_or_else(|e| panic!("{e}"));
    let addr = listener.local_addr().unwrap_or_else(|e| panic!("{e}"));
    let state = Arc::new(Platform::default());
    let st = Arc::clone(&state);
    tokio::spawn(async move {
        loop {
            let Ok((mut sock, _)) = listener.accept().await else {
                return;
            };
            let st = Arc::clone(&st);
            tokio::spawn(async move {
                let _ = platform_conn(&mut sock, &st).await;
                st.closed.fetch_add(1, Ordering::SeqCst);
            });
        }
    });
    (addr, state)
}

async fn platform_conn(sock: &mut TcpStream, st: &Platform) -> anyhow::Result<()> {
    let leftover = server_handshake(sock).await?;
    let (mut session, initial) = ServerSession::new(ServerSessionConfig::new())?;
    let mut queue: VecDeque<ServerSessionResult> = initial.into();
    queue.extend(session.handle_input(&leftover)?);
    let mut buf = vec![0u8; 8192];
    loop {
        while let Some(r) = queue.pop_front() {
            match r {
                ServerSessionResult::OutboundResponse(p) => sock.write_all(&p.bytes).await?,
                ServerSessionResult::RaisedEvent(ServerSessionEvent::ConnectionRequested {
                    request_id,
                    ..
                }) => queue.extend(session.accept_request(request_id)?),
                ServerSessionResult::RaisedEvent(ServerSessionEvent::PublishStreamRequested {
                    request_id,
                    stream_key,
                    ..
                }) => {
                    lock(&st.keys).push(stream_key);
                    queue.extend(session.accept_request(request_id)?);
                }
                ServerSessionResult::RaisedEvent(ServerSessionEvent::VideoDataReceived {
                    data,
                    ..
                }) => {
                    st.media_bytes
                        .fetch_add(data.len() as u64, Ordering::SeqCst);
                }
                _ => {}
            }
        }
        let n = sock.read(&mut buf).await?;
        if n == 0 {
            return Ok(());
        }
        queue.extend(session.handle_input(&buf[..n])?);
    }
}

fn opened(id: i32, server_url: String) -> OpenedDestination {
    OpenedDestination {
        id,
        destination_uuid: format!("dest-{id}"),
        platform_code: 1,
        secret: DestinationSecret::new(server_url, STREAM_KEY.to_string()),
    }
}

/// A fake ffmpeg: publishes to the loopback URL and sends `frames` video packets.
async fn fake_ffmpeg(
    loopback_url: &str,
    frames: usize,
) -> Result<(Box<dyn Io>, ClientSession), (RelayResultCode, &'static str)> {
    let (_, rest) = loopback_url
        .split_once("127.0.0.1:")
        .expect("loopback URL missing 127.0.0.1:");
    let (port, path) = rest.split_once('/').expect("loopback URL missing path");
    let (app, token) = path
        .split_once('/')
        .expect("loopback URL missing app/token");
    let dest = ValidatedDestination {
        scheme: DialScheme::Rtmp,
        host: "127.0.0.1".into(),
        addr: format!("127.0.0.1:{port}")
            .parse()
            .unwrap_or_else(|e| panic!("{e}")),
        app: app.into(),
        tc_url: format!("rtmp://127.0.0.1:{port}/{app}"),
    };
    let tls = Arc::new(default_tls_config().unwrap_or_else(|e| panic!("{e}")));
    let mut io = connect_upstream(&tls, &dest).await?;
    let mut session = client_publish(&mut io, &dest, token).await?;
    for i in 0..frames {
        let frame = vec![0x17u8, 0x01, 0, 0, 0, i as u8, 1, 2, 3, 4, 5, 6, 7, 8];
        if let Ok(ClientSessionResult::OutboundResponse(p)) = session.publish_video_data(
            frame.into(),
            rml_rtmp::time::RtmpTimestamp::new(i as u32 * 33),
            false,
        ) {
            io.write_all(&p.bytes)
                .await
                .map_err(|_| (RelayResultCode::UpstreamLost, "write"))?;
        }
    }
    Ok((io, session))
}

async fn forwarder(
    guard: DialGuard,
) -> (Arc<LoopbackForwarder>, mpsc::UnboundedReceiver<RelayEvent>) {
    let (tx, rx) = mpsc::unbounded_channel();
    let f = LoopbackForwarder::bind(
        guard,
        RelayTelemetry::shared(),
        Some(tx),
        default_tls_config().unwrap_or_else(|e| panic!("{e}")),
    )
    .await
    .unwrap_or_else(|e| panic!("{e}"));
    (f, rx)
}

async fn wait_until(mut cond: impl FnMut() -> bool) -> bool {
    for _ in 0..200 {
        if cond() {
            return true;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    false
}

#[tokio::test]
async fn loopback_url_carries_no_credential_and_media_reaches_the_platform_with_the_real_key() {
    let (platform_addr, platform) = spawn_platform().await;
    let (fwd, mut events) = forwarder(DialGuard::allow_loopback_for_tests()).await;
    let pid = uuid::Uuid::new_v4();
    let reg = fwd.register(
        pid,
        opened(1, format!("rtmp://127.0.0.1:{}/app", platform_addr.port())),
    );
    assert!(reg.loopback_url.starts_with("rtmp://127.0.0.1:"));
    assert!(!reg.loopback_url.contains(STREAM_KEY));
    assert!(!reg.loopback_url.contains("/app"));

    let (_io, _s) = fake_ffmpeg(&reg.loopback_url, 5)
        .await
        .unwrap_or_else(|e| panic!("{e:?}"));
    assert!(wait_until(|| platform.media_bytes.load(Ordering::SeqCst) > 0).await);
    assert_eq!(lock(&platform.keys).as_slice(), [STREAM_KEY.to_string()]);
    assert!(
        reg.slot.bytes() > 0,
        "egress bytes are counted per destination"
    );
    let ev = events.recv().await.unwrap_or_else(|| panic!("event"));
    assert_eq!(ev.code, RelayResultCode::Ok);
    assert_eq!(ev.destination_uuid, "dest-1");
}

#[tokio::test]
async fn stopping_one_destination_cuts_only_it_and_refuses_reconnect() {
    let (platform_addr, platform) = spawn_platform().await;
    let (fwd, mut events) = forwarder(DialGuard::allow_loopback_for_tests()).await;
    let pid = uuid::Uuid::new_v4();
    let url = format!("rtmp://127.0.0.1:{}/app", platform_addr.port());
    let a = fwd.register(pid, opened(1, url.clone()));
    let b = fwd.register(pid, opened(2, url));
    let (_ia, _sa) = fake_ffmpeg(&a.loopback_url, 2)
        .await
        .unwrap_or_else(|e| panic!("{e:?}"));
    let (mut ib, mut sb) = fake_ffmpeg(&b.loopback_url, 2)
        .await
        .unwrap_or_else(|e| panic!("{e:?}"));
    assert!(wait_until(|| lock(&platform.keys).len() == 2).await);
    let _ = events.recv().await;
    let _ = events.recv().await;

    fwd.stop_destination(&a.slot, RelayResultCode::TokensExhausted);
    let ev = events.recv().await.unwrap_or_else(|| panic!("event"));
    assert_eq!(
        (ev.destination_id, ev.code),
        (1, RelayResultCode::TokensExhausted)
    );
    assert!(wait_until(|| platform.closed.load(Ordering::SeqCst) >= 1).await);
    assert!(a.slot.is_stopped() && !b.slot.is_stopped());

    // B keeps forwarding.
    let before = b.slot.bytes();
    if let Ok(ClientSessionResult::OutboundResponse(p)) = sb.publish_video_data(
        vec![0x17u8, 1, 0, 0, 0, 9, 9].into(),
        rml_rtmp::time::RtmpTimestamp::new(999),
        false,
    ) {
        ib.write_all(&p.bytes)
            .await
            .unwrap_or_else(|e| panic!("{e}"));
    }
    assert!(wait_until(|| b.slot.bytes() > before).await);

    // A reconnect for the stopped destination never reaches the platform.
    let _ = fake_ffmpeg(&a.loopback_url, 1).await;
    tokio::time::sleep(Duration::from_millis(100)).await;
    assert_eq!(lock(&platform.keys).len(), 2);
}

#[tokio::test]
async fn unknown_token_is_refused() {
    let (fwd, _events) = forwarder(DialGuard::allow_loopback_for_tests()).await;
    let url = format!(
        "rtmp://127.0.0.1:{}/relay/{}",
        fwd.local_addr().port(),
        "0".repeat(64)
    );
    assert!(fake_ffmpeg(&url, 1).await.is_err());
}

#[tokio::test]
async fn non_global_destination_is_rejected_at_dial_time_without_connecting() {
    let (platform_addr, platform) = spawn_platform().await;
    // Production guard: a loopback / private destination is refused even though it is live.
    let (fwd, mut events) = forwarder(DialGuard::system()).await;
    let pid = uuid::Uuid::new_v4();
    let reg = fwd.register(
        pid,
        opened(3, format!("rtmp://127.0.0.1:{}/app", platform_addr.port())),
    );
    let _ = fake_ffmpeg(&reg.loopback_url, 1).await;
    let ev = events.recv().await.unwrap_or_else(|| panic!("event"));
    assert_eq!(ev.code, RelayResultCode::DestinationRejected);
    assert!(lock(&platform.keys).is_empty());
}

#[tokio::test]
async fn probe_reports_ok_against_a_live_platform_and_sends_no_media() {
    let (platform_addr, platform) = spawn_platform().await;
    let tls = Arc::new(default_tls_config().unwrap_or_else(|e| panic!("{e}")));
    let d = opened(4, format!("rtmp://127.0.0.1:{}/app", platform_addr.port()));
    let (code, _) = probe_destination(&DialGuard::allow_loopback_for_tests(), &tls, &d).await;
    assert_eq!(code, RelayResultCode::Ok);
    assert_eq!(platform.media_bytes.load(Ordering::SeqCst), 0);
    let (code, _) = probe_destination(&DialGuard::system(), &tls, &d).await;
    assert_eq!(code, RelayResultCode::DestinationRejected);
    let dead = opened(5, "rtmp://127.0.0.1:1/app".into());
    let (code, _) = probe_destination(&DialGuard::allow_loopback_for_tests(), &tls, &dead).await;
    assert_eq!(code, RelayResultCode::ConnectFailed);
}

#[test]
fn tokens_are_random_hex_and_unique() {
    let a = mint_token();
    let b = mint_token();
    assert_eq!(a.len(), 64);
    assert!(a.bytes().all(|c| c.is_ascii_hexdigit()));
    assert_ne!(a, b);
}
