//! Dial-time destination validation for the loopback relay forwarder (anti DNS-rebinding).
//!
//! hub-api validates a destination when the owner saves it, but DNS can change afterwards.
//! [`DialGuard::resolve`] therefore re-resolves the host immediately before the forwarder
//! dials, refuses the destination unless EVERY resolved address is globally routable, and
//! returns the validated socket address the forwarder must connect to (it never re-resolves).
//! `rtmps://` keeps the hostname only as the TLS server name; the TCP connection still goes
//! to the validated IP.
//!
//! Address policy ([`is_dialable`]): IPv4 must be global unicast (no private, loopback,
//! link-local, CGNAT, multicast, broadcast, unspecified, documentation, benchmarking, reserved).
//! IPv6 must be global unicast `2000::/3` minus special-purpose carve-outs; IPv4-mapped
//! (`::ffff:0:0/96`) and IPv4-compatible (`::/96`) are refused outright, and for the
//! translation forms -- NAT64 `64:ff9b::/96` and `64:ff9b:1::/48`, Teredo `2001::/32`, 6to4
//! `2002::/16` -- the EMBEDDED IPv4 is extracted and must itself be global.
//!
//! Errors never contain the URL, host, path or stream key: only a fixed reason label.

use std::future::Future;
use std::io;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};
use std::pin::Pin;
use std::sync::Arc;

type LookupFuture = Pin<Box<dyn Future<Output = io::Result<Vec<IpAddr>>> + Send>>;
type LookupFn = Arc<dyn Fn(String, u16) -> LookupFuture + Send + Sync>;

/// Destination transport scheme. Only RTMP and RTMPS are relayable.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DialScheme {
    /// Plain `rtmp://` (default port 1935).
    Rtmp,
    /// `rtmps://` (RTMP over TLS, default port 443).
    Rtmps,
}

/// Why a destination was refused at dial time. Labels are stable metric values.
#[derive(Debug, Clone, Copy, PartialEq, Eq, thiserror::Error)]
pub enum DialReject {
    /// Scheme other than `rtmp`/`rtmps`.
    #[error("unsupported scheme")]
    Scheme,
    /// The URL could not be parsed unambiguously (userinfo, control chars, bad port...).
    #[error("malformed destination url")]
    Malformed,
    /// DNS lookup failed or returned no addresses.
    #[error("destination did not resolve")]
    Unresolved,
    /// A literal or resolved address is not globally routable.
    #[error("destination address is not globally routable")]
    NonGlobal,
}

impl DialReject {
    /// Stable, low-cardinality metric/log label.
    #[must_use]
    pub fn label(self) -> &'static str {
        match self {
            Self::Scheme => "scheme",
            Self::Malformed => "malformed",
            Self::Unresolved => "unresolved",
            Self::NonGlobal => "non_global",
        }
    }
}

/// A destination that passed dial-time validation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ValidatedDestination {
    /// Transport scheme.
    pub scheme: DialScheme,
    /// The hostname as written (TLS server name for `rtmps`; never logged).
    pub host: String,
    /// The validated address to connect to -- never re-resolved.
    pub addr: SocketAddr,
    /// RTMP application path (`/app/sub` -> `app/sub`), may be empty.
    pub app: String,
    /// The `tcUrl` to present upstream (scheme://host[:port]/app).
    pub tc_url: String,
}

/// Resolves and validates relay destinations at dial time; see the module docs.
#[derive(Clone)]
pub struct DialGuard {
    lookup: LookupFn,
    /// Test-only escape hatch so forwarder tests can dial a loopback fake platform. Never
    /// settable outside `cfg(test)`.
    allow_non_global: bool,
}

impl std::fmt::Debug for DialGuard {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("DialGuard").finish_non_exhaustive()
    }
}

impl Default for DialGuard {
    fn default() -> Self {
        Self::system()
    }
}

impl DialGuard {
    /// Production guard over the system resolver.
    #[must_use]
    pub fn system() -> Self {
        Self {
            lookup: Arc::new(|host, port| {
                Box::pin(async move {
                    let addrs = tokio::net::lookup_host((host.as_str(), port)).await?;
                    Ok(addrs.map(|a| a.ip()).collect())
                })
            }),
            allow_non_global: false,
        }
    }

    /// Guard with an injected resolver (tests simulate rebinding answers).
    pub fn with_lookup<F>(lookup: F) -> Self
    where
        F: Fn(String, u16) -> LookupFuture + Send + Sync + 'static,
    {
        Self {
            lookup: Arc::new(lookup),
            allow_non_global: false,
        }
    }

    /// Test-only guard that accepts loopback (fake platform servers).
    #[cfg(test)]
    pub(crate) fn allow_loopback_for_tests() -> Self {
        let mut g = Self::system();
        g.allow_non_global = true;
        g
    }

    /// Parses `server_url`, resolves it NOW and validates every answer.
    pub async fn resolve(&self, server_url: &str) -> Result<ValidatedDestination, DialReject> {
        let parsed = parse(server_url)?;
        let ip = if let Ok(literal) = parsed.host.parse::<IpAddr>() {
            literal
        } else {
            let addrs = (self.lookup)(parsed.host.clone(), parsed.port)
                .await
                .map_err(|_| DialReject::Unresolved)?;
            if addrs.is_empty() {
                return Err(DialReject::Unresolved);
            }
            if !self.allow_non_global && !addrs.iter().all(|a| is_dialable(*a)) {
                return Err(DialReject::NonGlobal);
            }
            addrs[0]
        };
        if !self.allow_non_global && !is_dialable(ip) {
            return Err(DialReject::NonGlobal);
        }
        Ok(ValidatedDestination {
            scheme: parsed.scheme,
            addr: SocketAddr::new(ip, parsed.port),
            tc_url: parsed.tc_url,
            app: parsed.app,
            host: parsed.host,
        })
    }
}

struct Parsed {
    scheme: DialScheme,
    host: String,
    port: u16,
    app: String,
    tc_url: String,
}

fn parse(raw: &str) -> Result<Parsed, DialReject> {
    if raw.chars().any(|c| c.is_whitespace() || c.is_control()) || raw.contains(['@', '\\', '#']) {
        return Err(DialReject::Malformed);
    }
    let (scheme_raw, _) = raw.split_once("://").ok_or(DialReject::Malformed)?;
    let scheme = match scheme_raw.to_ascii_lowercase().as_str() {
        "rtmp" => DialScheme::Rtmp,
        "rtmps" => DialScheme::Rtmps,
        _ => return Err(DialReject::Scheme),
    };
    let url = url::Url::parse(raw).map_err(|_| DialReject::Malformed)?;
    if !url.username().is_empty() || url.password().is_some() {
        return Err(DialReject::Malformed);
    }
    let host = match url.host() {
        Some(url::Host::Domain(d)) if !d.is_empty() => {
            // Non-special schemes keep IP literals as opaque domains; normalise them.
            d.trim_start_matches('[')
                .trim_end_matches(']')
                .to_ascii_lowercase()
        }
        Some(url::Host::Ipv4(v)) => v.to_string(),
        Some(url::Host::Ipv6(v)) => v.to_string(),
        _ => return Err(DialReject::Malformed),
    };
    let port = url.port().unwrap_or(match scheme {
        DialScheme::Rtmp => 1935,
        DialScheme::Rtmps => 443,
    });
    let app = url.path().trim_matches('/').to_string();
    let host_for_tc = if host.contains(':') {
        format!("[{host}]")
    } else {
        host.clone()
    };
    let port_part = url.port().map_or_else(String::new, |p| format!(":{p}"));
    let tc_url = format!(
        "{}://{host_for_tc}{port_part}/{app}",
        scheme_raw.to_ascii_lowercase()
    );
    Ok(Parsed {
        scheme,
        host,
        port,
        app,
        tc_url,
    })
}

/// `true` only for a globally routable unicast address; see the module docs.
#[must_use]
pub fn is_dialable(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => global_v4(v4),
        IpAddr::V6(v6) => global_v6(v6),
    }
}

fn global_v4(ip: Ipv4Addr) -> bool {
    let o = ip.octets();
    !(ip.is_unspecified()
        || ip.is_loopback()
        || ip.is_private()
        || ip.is_link_local()
        || ip.is_broadcast()
        || ip.is_multicast()
        || ip.is_documentation()
        || o[0] == 0 // 0.0.0.0/8
        || (o[0] == 100 && (64..=127).contains(&o[1])) // CGNAT 100.64/10
        || (o[0] == 198 && (18..=19).contains(&o[1])) // benchmarking 198.18/15
        || (o[0] == 192 && o[1] == 0 && o[2] == 0) // IETF protocol assignments
        || (o[0] == 192 && o[1] == 88 && o[2] == 99) // deprecated 6to4 relay anycast
        || o[0] >= 240) // reserved + broadcast
}

fn v4_from(hi: u16, lo: u16) -> Ipv4Addr {
    let [a, b] = hi.to_be_bytes();
    let [c, d] = lo.to_be_bytes();
    Ipv4Addr::new(a, b, c, d)
}

fn global_v6(ip: Ipv6Addr) -> bool {
    let s = ip.segments();
    // IPv4-mapped ::ffff:0:0/96 and IPv4-compatible ::/96 (incl. :: and ::1): refused outright.
    if s[0..5] == [0, 0, 0, 0, 0] && (s[5] == 0 || s[5] == 0xffff) {
        return false;
    }
    // NAT64 well-known prefix 64:ff9b::/96: embedded IPv4 in the low 32 bits.
    if s[0..6] == [0x0064, 0xff9b, 0, 0, 0, 0] {
        return global_v4(v4_from(s[6], s[7]));
    }
    // NAT64 local-use 64:ff9b:1::/48 (RFC 8215), RFC 6052 /48 layout: v4 octets 1-2 in bits
    // 48..64, bits 64..72 are the reserved `u` octet (must be 0), octets 3-4 in bits 72..88.
    if s[0..3] == [0x0064, 0xff9b, 0x0001] {
        let [u, c] = s[4].to_be_bytes();
        let [d, _] = s[5].to_be_bytes();
        if u != 0 {
            return false;
        }
        let [a, b] = s[3].to_be_bytes();
        return global_v4(Ipv4Addr::new(a, b, c, d));
    }
    // Teredo 2001:0000::/32: server v4 in bits 32..64, client v4 = !(low 32 bits).
    if s[0] == 0x2001 && s[1] == 0 {
        let server = v4_from(s[2], s[3]);
        let client = v4_from(!s[6], !s[7]);
        return global_v4(server) && global_v4(client);
    }
    // 6to4 2002::/16: embedded v4 in bits 16..48.
    if s[0] == 0x2002 {
        return global_v4(v4_from(s[1], s[2]));
    }
    // Everything else must be global unicast 2000::/3 ...
    if (s[0] & 0xe000) != 0x2000 {
        return false;
    }
    // ... minus special-purpose blocks inside it.
    !((s[0] == 0x2001 && s[1] < 0x0200) // IETF protocol assignments 2001::/23 (non-Teredo)
        || (s[0] == 0x2001 && s[1] == 0x0db8) // documentation
        || (s[0] == 0x3fff && s[1] < 0x1000)) // documentation 3fff::/20
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ip(s: &str) -> IpAddr {
        s.parse().unwrap_or_else(|e| panic!("{s}: {e}"))
    }

    #[test]
    fn ipv4_forms() {
        for bad in [
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "127.0.0.1",
            "169.254.169.254",
            "100.64.0.1",
            "100.127.255.255",
            "224.0.0.1",
            "255.255.255.255",
            "0.0.0.0",
            "0.1.2.3",
            "192.0.2.1",
            "198.18.0.1",
            "240.0.0.1",
        ] {
            assert!(!is_dialable(ip(bad)), "{bad} must be refused");
        }
        for good in ["8.8.8.8", "1.1.1.1", "52.223.0.1", "100.128.0.1"] {
            assert!(is_dialable(ip(good)), "{good} must be allowed");
        }
    }

    #[test]
    fn ipv6_plain_forms() {
        for bad in [
            "::",
            "::1",
            "fe80::1",
            "fc00::1",
            "fd12:3456::1",
            "ff02::1",
            "fec0::1",
            "2001:db8::1",
            "2001:10::1",
            "3fff::1",
        ] {
            assert!(!is_dialable(ip(bad)), "{bad} must be refused");
        }
        for good in ["2001:4860:4860::8888", "2606:4700::1111", "2a00:1450::1"] {
            assert!(is_dialable(ip(good)), "{good} must be allowed");
        }
    }

    #[test]
    fn ipv4_mapped_and_compatible_are_refused_even_with_global_v4() {
        assert!(!is_dialable(ip("::ffff:8.8.8.8")));
        assert!(!is_dialable(ip("::ffff:127.0.0.1")));
        assert!(!is_dialable(ip("::8.8.8.8")));
        assert!(!is_dialable(ip("::10.0.0.1")));
    }

    #[test]
    fn nat64_well_known_judges_embedded_v4() {
        assert!(is_dialable(ip("64:ff9b::808:808")));
        assert!(!is_dialable(ip("64:ff9b::7f00:1")));
        assert!(!is_dialable(ip("64:ff9b::a9fe:a9fe")));
        assert!(!is_dialable(ip("64:ff9b::6440:1")));
    }

    #[test]
    fn nat64_local_use_judges_embedded_v4() {
        // 8.8.8.8 -> 64:ff9b:1:808:8:800:: (u octet zero)
        assert!(is_dialable(ip("64:ff9b:1:808:8:800::")));
        // 10.0.0.1 -> 64:ff9b:1:a00:1:100::
        assert!(!is_dialable(ip("64:ff9b:1:a00:1:100::")));
        // non-zero u octet is malformed
        assert!(!is_dialable(ip("64:ff9b:1:808:ff08:800::")));
    }

    #[test]
    fn teredo_judges_server_and_client_v4() {
        // server 65.54.227.120, client 192.0.2.45 (documentation) -> refused
        assert!(!is_dialable(ip("2001:0:4136:e378:8000:63bf:3fff:fdd2")));
        // server 65.54.227.120, client 8.8.8.8 (!0808:0808 = f7f7:f7f7) -> allowed
        assert!(is_dialable(ip("2001:0:4136:e378:8000:63bf:f7f7:f7f7")));
        // client loopback 127.0.0.1 (!7f00:0001 = 80ff:fffe) -> refused
        assert!(!is_dialable(ip("2001:0:4136:e378:8000:63bf:80ff:fffe")));
        // server private
        assert!(!is_dialable(ip("2001:0:a00:1:8000:63bf:f7f7:f7f7")));
    }

    #[test]
    fn six_to_four_judges_embedded_v4() {
        assert!(is_dialable(ip("2002:808:808::1")));
        assert!(!is_dialable(ip("2002:a00:1::1")));
        assert!(!is_dialable(ip("2002:7f00:1::1")));
    }

    fn guard_answering(answers: &'static [&'static str]) -> DialGuard {
        DialGuard::with_lookup(move |_h, _p| {
            Box::pin(async move { Ok(answers.iter().map(|a| ip(a)).collect()) })
        })
    }

    #[tokio::test]
    async fn resolve_connects_to_validated_ip_and_keeps_app() {
        let g = guard_answering(&["52.223.0.1"]);
        let v = g
            .resolve("rtmp://live.example.net/app")
            .await
            .unwrap_or_else(|e| panic!("{e}"));
        assert_eq!(
            v.addr,
            "52.223.0.1:1935"
                .parse::<SocketAddr>()
                .unwrap_or_else(|e| panic!("{e}"))
        );
        assert_eq!(v.app, "app");
        assert_eq!(v.tc_url, "rtmp://live.example.net/app");
        assert_eq!(v.scheme, DialScheme::Rtmp);
        let v = g
            .resolve("rtmps://live.example.net:4443/live2")
            .await
            .unwrap_or_else(|e| panic!("{e}"));
        assert_eq!(v.addr.port(), 4443);
        assert_eq!(v.host, "live.example.net");
        assert_eq!(v.scheme, DialScheme::Rtmps);
    }

    #[tokio::test]
    async fn rebinding_to_any_private_answer_is_refused() {
        let g = guard_answering(&["52.223.0.1", "10.0.0.5"]);
        assert_eq!(
            g.resolve("rtmp://evil.example/app").await,
            Err(DialReject::NonGlobal)
        );
        let g = guard_answering(&["::ffff:8.8.8.8"]);
        assert_eq!(
            g.resolve("rtmp://evil.example/app").await,
            Err(DialReject::NonGlobal)
        );
    }

    #[tokio::test]
    async fn schemes_literals_and_malformed_urls() {
        let g = guard_answering(&["8.8.8.8"]);
        for (url, want) in [
            ("srt://h:9000", DialReject::Scheme),
            ("http://h/app", DialReject::Scheme),
            ("rtmp://user:pw@h/app", DialReject::Malformed),
            ("rtmp://h/app#frag", DialReject::Malformed),
            ("rtmp://h /app", DialReject::Malformed),
            ("rtmp://127.0.0.1/app", DialReject::NonGlobal),
            ("rtmp://[::1]/app", DialReject::NonGlobal),
            ("rtmp://[64:ff9b::a00:1]/app", DialReject::NonGlobal),
        ] {
            assert_eq!(g.resolve(url).await, Err(want), "{url}");
        }
        let empty = DialGuard::with_lookup(|_h, _p| Box::pin(async { Ok(Vec::new()) }));
        assert_eq!(
            empty.resolve("rtmp://h/app").await,
            Err(DialReject::Unresolved)
        );
        assert!(g.resolve("rtmp://[2606:4700::1111]/app").await.is_ok());
    }

    #[test]
    fn reject_labels_are_stable() {
        assert_eq!(DialReject::NonGlobal.label(), "non_global");
        assert_eq!(DialReject::Scheme.to_string(), "unsupported scheme");
    }
}
