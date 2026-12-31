interface Props {
  appId: string;
  draft: Record<string, unknown>;
  canEdit: boolean;
  onEnable: () => void;
}

const TRANSLATE_APP_ID = 'penguintechinc.waddles.translate';

/**
 * Strongly-recommended, explicitly opt-in callout encouraging TranslateGemma AI
 * refinement whenever the Translate bundle is using the free comparison / single
 * library modes and TranslateGemma is not yet enabled.
 */
export default function TranslateGemmaCallout({ appId, draft, canEdit, onEnable }: Props) {
  if (appId !== TRANSLATE_APP_ID) return null;
  if (draft.translation_provider === 'google_cloud') return null;
  if (draft.enable_translategemma === true) return null;

  return (
    <aside
      role="region"
      aria-label="TranslateGemma AI refinement recommendation"
      data-testid="translategemma-callout"
      className="mb-4 rounded border border-indigo-500/40 bg-indigo-950/30 p-3 text-sm"
    >
      <div className="mb-1 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="font-semibold text-indigo-200">TranslateGemma AI Refinement</span>
          <span className="rounded bg-indigo-500/20 px-2 py-0.5 text-xs font-medium text-indigo-200">
            Strongly Recommended · Opt-in
          </span>
        </div>
        {canEdit && (
          <button
            type="button"
            onClick={onEnable}
            data-testid="translategemma-enable-btn"
            className="rounded border border-indigo-400/50 bg-indigo-600/30 px-2.5 py-1 text-xs font-medium text-indigo-100 hover:bg-indigo-600/50"
          >
            Enable TranslateGemma
          </button>
        )}
      </div>
      <p className="text-fg-muted">
        Free mode compares self-hosted LibreTranslate and GoogleTrans side by side. Opt in to
        TranslateGemma (<code className="text-xs">translategemma:4b</code>) to send
        placeholder-masked text (without usernames, mentions, emotes, or commands) alongside the
        library translations for noticeably higher accuracy while keeping platform codes intact.
      </p>
    </aside>
  );
}
