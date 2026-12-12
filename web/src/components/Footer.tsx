import { COPY } from '../data/i18n'
import type { Lang } from '../types'

export function Footer({ lang }: { lang: Lang }) {
  const t = COPY[lang].footer
  return (
    <footer className="mt-auto border-t border-border bg-background">
      <div className="mx-auto flex max-w-6xl flex-col gap-2 px-4 py-8 text-xs text-muted-foreground sm:flex-row sm:items-center sm:justify-between sm:px-6">
        <p className="font-mono">{t.left}</p>
        {t.right && <p>{t.right}</p>}
      </div>
    </footer>
  )
}
