# Translate Service Bundle (`penguintechinc.waddles.translate-service`)

Always-on `kind: service` bundle (`world stage-tools-translate`) exporting `translate.text` and `translate.detect` (`bundles/contracts/translate-tools.v1.json`).

## Provider Flow

- **Paid Google Cloud Translation v2** (`google_cloud`): calls `translation.googleapis.com/language/translate/v2` via guarded host HTTP (`GOOGLE_TRANSLATE_API_KEY` injected host-side as `?key=` — never in WASM memory).
- **Free Comparison** (`free_compare`, default when Google Cloud is not selected): calls both self-hosted **LibreTranslate** (`translate-backend`) and free **GoogleTrans** (`translate.googleapis.com/translate_a/single`) so library outputs can be compared side-by-side.
- **Opt-In TranslateGemma** (`enable_translategemma: true`): reconciles the masked original text (with explicit `[[PH_n]]` placeholder kind explanations) and candidate library outputs through host-guarded `TranslateGemma` (`translategemma:4b` via Ollama/WaddleAI), failing loud if any placeholder token is dropped or altered.
