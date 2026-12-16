# Translate Bundle (`penguintechinc.waddles.translate` v1.1.0)

Translates chat messages on Twitch and Discord via `!translate <target-language> <text>`.

## How It Works

1. **Platform-Code Masking**: Usernames (`{user:<uuid>}`, `@mentions`), `#channels`, Discord/Slack structured tags, bot commands, `:shortcodes:`, custom BTTV/FFZ/7TV/Twitch emotes, ASCII emoticons, URLs, emails, and code spans are replaced locally with `[[PH_0]]`, `[[PH_1]]`, ... before any text leaves this bundle.
2. **Service Delegation (`penguintechinc.waddles.translate-service`)**:
   - **`free_compare` (default)**: Compares self-hosted **LibreTranslate** and free **GoogleTrans** when paid Google Cloud Translation is not chosen.
   - **`google_cloud` (paid)**: Optional Google Cloud Translation v2 via host-side `GOOGLE_TRANSLATE_API_KEY`.
   - **`enable_translategemma` (opt-in, strongly recommended)**: Sends placeholder-masked text (plus explicit placeholder category descriptions) and the library translation outputs to self-hosted **TranslateGemma (`translategemma:4b`)** for superior natural translation quality while keeping platform codes intact.
3. **Output Sanitization & Restoration**: Untrusted provider output is sanitized with `sanitize_user_text` before valid placeholders are restored.
