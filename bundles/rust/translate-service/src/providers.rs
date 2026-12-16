//! Host-testable provider seams (`HttpHost`, `TranslateBackendHost`, `KvHost`)
//! and HTTP/JSON codecs for:
//! - Google Cloud Translation v2 (paid API, key injected host-side via `GOOGLE_TRANSLATE_API_KEY`)
//! - GoogleTrans (`translate.googleapis.com/translate_a/single`, free endpoint)
//! - LibreTranslate (`translate-backend::libretranslate_*`)
//! - TranslateGemma (`translate-backend::llm_refine`)

use serde::{Deserialize, Serialize};

/// Upstream response returned by [`HttpHost::send`].
#[derive(Clone, Debug)]
pub struct HttpResp {
    pub status: u16,
    pub body: Vec<u8>,
    pub truncated: bool,
}

/// Host HTTP failure variants mapped from WIT `waddle:bundle/http.error`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum HttpFail {
    Denied(String),
    Timeout,
    TooLarge,
    RateLimited(u64),
    Transport(String),
}

/// Guarded host HTTP interface (backed by `waddle:bundle/http#send` in WASM).
pub trait HttpHost: Send + Sync {
    fn send(
        &self,
        method: &str,
        url: &str,
        headers: &[(&str, &str)],
        body: Option<Vec<u8>>,
        secret_refs: &[(String, String)],
    ) -> Result<HttpResp, HttpFail>;
}

/// Detected language output from LibreTranslate.
#[derive(Clone, Debug, PartialEq)]
pub struct BackendDetect {
    pub language: String,
    pub confidence: f32,
}

/// Failure variants mapped from WIT `translate-backend.error`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum BackendFail {
    Denied(String),
    Invalid(String),
    RateLimited,
    ContentFiltered,
    Unavailable(String),
    Backend(String),
}

/// Host `translate-backend` capability interface.
pub trait TranslateBackendHost: Send + Sync {
    fn libretranslate_translate(
        &self,
        text: &str,
        source_lang: Option<&str>,
        target_lang: &str,
    ) -> Result<String, BackendFail>;

    fn libretranslate_detect(&self, text: &str) -> Result<BackendDetect, BackendFail>;

    fn llm_refine(
        &self,
        prompt: &str,
        max_tokens: Option<u32>,
        temperature: Option<f32>,
    ) -> Result<String, BackendFail>;
}

/// Community-scoped KV storage seam.
pub trait KvHost: Send + Sync {
    fn get(&self, key: &str) -> Result<Option<Vec<u8>>, String>;
    fn set(&self, key: &str, value: &[u8], ttl_seconds: u32) -> Result<(), String>;
}

/// Outcome of a single provider translation attempt.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ProviderTranslation {
    pub text: String,
    pub detected_source_lang: Option<String>,
}

/// Percent-encodes UTF-8 bytes for URL query parameters (RFC 3986 unreserved set).
pub fn percent_encode(input: &str) -> String {
    const HEX: &[u8; 16] = b"0123456789ABCDEF";
    let mut out = String::with_capacity(input.len());
    for &b in input.as_bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push('%');
            out.push(HEX[(b >> 4) as usize] as char);
            out.push(HEX[(b & 0x0f) as usize] as char);
        }
    }
    out
}

/// Paid Google Cloud Translation v2 (`https://translation.googleapis.com/language/translate/v2`).
/// Sends `secret_refs: [("?key", "GOOGLE_TRANSLATE_API_KEY")]` so credentials are injected
/// solely by the host egress guard and never enter WASM guest memory.
pub fn google_cloud_translate(
    http: &dyn HttpHost,
    text: &str,
    source_lang: Option<&str>,
    target_lang: &str,
) -> Result<ProviderTranslation, BackendFail> {
    #[derive(Serialize)]
    struct Req<'a> {
        q: &'a str,
        target: &'a str,
        #[serde(skip_serializing_if = "Option::is_none")]
        source: Option<&'a str>,
        format: &'static str,
    }
    #[derive(Deserialize)]
    #[serde(rename_all = "camelCase")]
    struct TranslationRow {
        translated_text: String,
        #[serde(default)]
        detected_source_language: Option<String>,
    }
    #[derive(Deserialize)]
    struct DataBlock {
        translations: Vec<TranslationRow>,
    }
    #[derive(Deserialize)]
    struct Resp {
        data: DataBlock,
    }

    let payload = serde_json::to_vec(&Req {
        q: text,
        target: target_lang,
        source: source_lang,
        format: "text",
    })
    .map_err(|e| BackendFail::Invalid(e.to_string()))?;

    let resp = http
        .send(
            "POST",
            "https://translation.googleapis.com/language/translate/v2",
            &[
                ("content-type", "application/json"),
                ("accept", "application/json"),
            ],
            Some(payload),
            &[("?key".to_string(), "GOOGLE_TRANSLATE_API_KEY".to_string())],
        )
        .map_err(map_http_fail)?;

    if resp.truncated {
        return Err(BackendFail::Backend(
            "google_cloud response was truncated".to_string(),
        ));
    }
    if !(200..300).contains(&resp.status) {
        return Err(map_http_status("google_cloud", resp.status));
    }
    let parsed: Resp = serde_json::from_slice(&resp.body)
        .map_err(|_| BackendFail::Backend("google_cloud returned malformed JSON".to_string()))?;
    let row = parsed
        .data
        .translations
        .into_iter()
        .next()
        .ok_or_else(|| BackendFail::Backend("google_cloud returned zero translations".to_string()))?;
    Ok(ProviderTranslation {
        text: row.translated_text,
        detected_source_lang: row.detected_source_language,
    })
}

/// Paid Google Cloud Translation v2 language detection (`/detect`).
pub fn google_cloud_detect(
    http: &dyn HttpHost,
    text: &str,
) -> Result<BackendDetect, BackendFail> {
    #[derive(Serialize)]
    struct Req<'a> {
        q: &'a str,
    }
    #[derive(Deserialize)]
    struct Entry {
        language: String,
        #[serde(default)]
        confidence: Option<f32>,
    }
    #[derive(Deserialize)]
    struct DataBlock {
        detections: Vec<Vec<Entry>>,
    }
    #[derive(Deserialize)]
    struct Resp {
        data: DataBlock,
    }

    let payload =
        serde_json::to_vec(&Req { q: text }).map_err(|e| BackendFail::Invalid(e.to_string()))?;
    let resp = http
        .send(
            "POST",
            "https://translation.googleapis.com/language/translate/v2/detect",
            &[
                ("content-type", "application/json"),
                ("accept", "application/json"),
            ],
            Some(payload),
            &[("?key".to_string(), "GOOGLE_TRANSLATE_API_KEY".to_string())],
        )
        .map_err(map_http_fail)?;

    if resp.truncated {
        return Err(BackendFail::Backend(
            "google_cloud detect response was truncated".to_string(),
        ));
    }
    if !(200..300).contains(&resp.status) {
        return Err(map_http_status("google_cloud", resp.status));
    }
    let parsed: Resp = serde_json::from_slice(&resp.body).map_err(|_| {
        BackendFail::Backend("google_cloud detect returned malformed JSON".to_string())
    })?;
    let entry = parsed
        .data
        .detections
        .into_iter()
        .flatten()
        .next()
        .ok_or_else(|| BackendFail::Backend("google_cloud detect returned empty".to_string()))?;
    Ok(BackendDetect {
        language: entry.language,
        confidence: entry.confidence.unwrap_or(1.0).clamp(0.0, 1.0),
    })
}

/// Free GoogleTrans endpoint (`translate.googleapis.com/translate_a/single?client=gtx`).
pub fn googletrans_translate(
    http: &dyn HttpHost,
    text: &str,
    source_lang: Option<&str>,
    target_lang: &str,
) -> Result<ProviderTranslation, BackendFail> {
    let sl = source_lang.unwrap_or("auto");
    let url = format!(
        "https://translate.googleapis.com/translate_a/single?client=gtx&sl={}&tl={}&dt=t&q={}",
        percent_encode(sl),
        percent_encode(target_lang),
        percent_encode(text),
    );
    let resp = http
        .send("GET", &url, &[("accept", "application/json")], None, &[])
        .map_err(map_http_fail)?;
    if resp.truncated {
        return Err(BackendFail::Backend(
            "googletrans response was truncated".to_string(),
        ));
    }
    if !(200..300).contains(&resp.status) {
        return Err(map_http_status("googletrans", resp.status));
    }
    parse_googletrans_payload(&resp.body)
}

/// Parses GoogleTrans `translate_a/single` array payload (`[[[translated, ...]], ..., detected]`).
pub fn parse_googletrans_payload(raw: &[u8]) -> Result<ProviderTranslation, BackendFail> {
    let root: serde_json::Value = serde_json::from_slice(raw)
        .map_err(|_| BackendFail::Backend("googletrans returned malformed JSON".to_string()))?;
    let arr = root
        .as_array()
        .ok_or_else(|| BackendFail::Backend("googletrans root is not an array".to_string()))?;
    let segments = arr
        .first()
        .and_then(|v| v.as_array())
        .ok_or_else(|| BackendFail::Backend("googletrans missing translation segments".to_string()))?;
    let mut joined = String::new();
    for seg in segments {
        if let Some(piece) = seg.as_array().and_then(|pair| pair.first()).and_then(|s| s.as_str())
        {
            joined.push_str(piece);
        }
    }
    if joined.trim().is_empty() {
        return Err(BackendFail::Backend(
            "googletrans returned empty translation".to_string(),
        ));
    }
    let detected = arr
        .get(2)
        .and_then(|v| v.as_str())
        .map(ToString::to_string);
    Ok(ProviderTranslation {
        text: joined,
        detected_source_lang: detected,
    })
}

fn map_http_fail(err: HttpFail) -> BackendFail {
    match err {
        HttpFail::Denied(code) if code == "missing_secret" || code == "not_granted" => {
            BackendFail::Denied(code)
        }
        HttpFail::Denied(code) => BackendFail::Unavailable(format!("http denied: {code}")),
        HttpFail::Timeout => BackendFail::Unavailable("http timeout".to_string()),
        HttpFail::RateLimited(_) => BackendFail::RateLimited,
        HttpFail::TooLarge => BackendFail::Backend("http response too large".to_string()),
        HttpFail::Transport(msg) => BackendFail::Unavailable(msg),
    }
}

fn map_http_status(provider: &str, status: u16) -> BackendFail {
    match status {
        401 | 403 => BackendFail::Denied(format!("{provider}_unauthorized")),
        429 => BackendFail::RateLimited,
        404 | 500..=599 => BackendFail::Unavailable(format!("{provider} returned HTTP {status}")),
        _ => BackendFail::Backend(format!("{provider} returned HTTP {status}")),
    }
}
