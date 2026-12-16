//! Prompt builder and placeholder integrity verification for TranslateGemma.
//!
//! When TranslateGemma is opted in, we send:
//! 1. Clear explanation of protected placeholder tokens (`[[PH_0]]`, `{user:...}`, ...)
//!    and their semantic kinds (`mention`, `emote`, `emoticon`, `url`, `code`, `command`),
//!    without ever exposing raw usernames or platform codes;
//! 2. The placeholder-masked original text;
//! 3. All available translation library candidates (`LibreTranslate`, `GoogleTrans`,
//!    or `Google Cloud`) to compare and reconcile.

use serde::{Deserialize, Serialize};

/// Safe metadata describing one masked platform code (never contains the original text).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlaceholderSpec {
    /// Deterministic token embedded inside `masked_text`, e.g. `[[PH_0]]`.
    pub token: String,
    /// Kind label (`mention`, `emote`, `emoticon`, `url`, `email`, `command`, `code`, `user_token`).
    pub kind: String,
}

/// One candidate translation produced by an upstream translation library.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct TranslationCandidate {
    /// Upstream provider id (`libretranslate`, `googletrans`, `google_cloud`).
    pub provider: String,
    /// Candidate translated text (should preserve every placeholder token).
    pub text: String,
}

/// Builds the reconciliation prompt passed to `translate-backend::llm_refine`.
pub fn build_refine_prompt(
    masked_original: &str,
    source_lang: Option<&str>,
    target_lang: &str,
    placeholders: &[PlaceholderSpec],
    candidates: &[TranslationCandidate],
) -> String {
    let mut out = String::new();
    out.push_str("Task: Translate the masked original message into target language '");
    out.push_str(target_lang);
    out.push('\'');
    if let Some(src) = source_lang {
        out.push_str(" (source language: '");
        out.push_str(src);
        out.push_str("')");
    }
    out.push_str(".\n\n");
    out.push_str(
        "Important placeholder rule:\n\
         - Tokens such as [[PH_0]], [[PH_1]], or {user:<uuid>} are opaque PLACEHOLDER tokens \
         standing in for platform-specific elements (usernames, mentions, custom emotes, ASCII \
         emoticons, commands, URLs, or code snippets).\n\
         - Each listed placeholder token MUST appear verbatim in your translation, spelled \
         character-for-character identically, with the exact same count as in the original text.\n\
         - NEVER translate, explain, bracket-alter, or remove any placeholder token.\n\n",
    );

    if !placeholders.is_empty() {
        out.push_str("Placeholder glossary (token -> platform code category):\n");
        for ph in placeholders {
            out.push_str("- ");
            out.push_str(&ph.token);
            out.push_str(": placeholder for a platform ");
            out.push_str(&ph.kind);
            out.push('\n');
        }
        out.push('\n');
    }

    out.push_str("Masked original message:\n");
    out.push_str(masked_original);
    out.push_str("\n\nCandidate library translations to compare:\n");
    for cand in candidates {
        out.push_str("- [");
        out.push_str(&cand.provider);
        out.push_str("]: ");
        out.push_str(&cand.text);
        out.push('\n');
    }
    out.push_str(
        "\nCompare the candidate translations against the masked original meaning, fix awkward \
         phrasing or mistranslations, and output ONLY the final translated text.",
    );
    out
}

/// Verifies every declared placeholder token occurs in `refined` at least as many
/// times as in `masked_original` (exact preservation). Fails loud on dropped/mangled placeholders
/// so corrupted LLM outputs never silently leak to chat.
pub fn verify_placeholders_preserved(
    masked_original: &str,
    refined: &str,
    placeholders: &[PlaceholderSpec],
) -> Result<(), String> {
    for ph in placeholders {
        let expected = masked_original.matches(&ph.token).count();
        if expected == 0 {
            continue;
        }
        let actual = refined.matches(&ph.token).count();
        if actual != expected {
            return Err(format!(
                "TranslateGemma failed placeholder integrity check for {} (expected {expected}, found {actual})",
                ph.token
            ));
        }
    }
    Ok(())
}
