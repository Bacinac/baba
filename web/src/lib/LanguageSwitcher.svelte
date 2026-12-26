<script lang="ts">
  import { Button, i18n, type Locale } from "#lib/kit/index.js";
  import { t } from "#lib/i18n/index.js";
  import { auth } from "#lib/auth.svelte.js";
  import { api } from "#lib/api/index.js";

  const NEXT: Record<Locale, Locale> = { hr: "en", en: "hr" };

  function cycle() {
    const next = NEXT[i18n.locale];
    i18n.set(next);
    if (auth.user) {
      api.patchPreferences({ locale: next }).catch(() => {
        // the choice already applies in this browser; storing it is best effort
      });
    }
  }
</script>

<Button
  square
  size="small"
  onclick={cycle}
  label={t("language_label")}
  title="{t('language_label')} ({i18n.locale.toUpperCase()})"
>
  <span class="text-xs font-semibold tracking-wider">{i18n.locale.toUpperCase()}</span>
</Button>
