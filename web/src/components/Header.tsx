import { Menu, Moon, Sun, X } from 'lucide-react'
import { useEffect, useState } from 'react'
import { COPY, PROJECT_URL } from '../data/i18n'
import type { Lang, RouteId } from '../types'
import { GitHubIcon, SLBLogo } from './Icons'

interface HeaderProps {
  route: RouteId
  snapshot: string
  onNavigate: (route: RouteId, anchor?: string) => void
  theme: 'light' | 'dark'
  onToggleTheme: () => void
  lang: Lang
  onToggleLang: () => void
}

const MERGE_AT = 112
const SPLIT_AT = 72

export function Header({ route, onNavigate, theme, onToggleTheme, lang, onToggleLang }: HeaderProps) {
  const [mobileOpen, setMobileOpen] = useState(false)
  const [merged, setMerged] = useState(() => window.scrollY >= MERGE_AT)
  const t = COPY[lang].nav

  useEffect(() => {
    let current = window.scrollY >= MERGE_AT
    const sync = () => {
      const next = window.scrollY >= (current ? SPLIT_AT : MERGE_AT)
      if (next === current) return
      current = next
      setMerged(next)
    }
    setMerged(current)
    window.addEventListener('scroll', sync, { passive: true })
    return () => window.removeEventListener('scroll', sync)
  }, [])

  const navItems: Array<{ id: RouteId; label: string }> = [
    { id: 'blog', label: t.blog },
    { id: 'run', label: t.run },
    { id: 'data', label: t.data },
  ]

  const go = (id: RouteId) => {
    setMobileOpen(false)
    onNavigate(id)
  }

  return (
    <header className="pointer-events-none fixed inset-x-0 top-3.5 z-50 px-3 sm:px-6">
      <div
        data-merged={merged}
        className="group relative mx-auto flex h-13 w-full max-w-6xl items-center justify-between gap-2 rounded-full px-1.5 transition-[width,max-width] duration-[440ms] ease-[cubic-bezier(0.22,1,0.36,1)] data-[merged=true]:w-[calc(100%_-_0.5rem)] data-[merged=true]:max-w-5xl motion-reduce:transition-none min-[380px]:px-4 sm:h-14 sm:px-5"
      >
        <div
          aria-hidden="true"
          className="pointer-events-none absolute inset-0 scale-x-[0.97] rounded-full border border-white/85 bg-white/74 opacity-0 shadow-[0_0_0_1px_rgba(18,32,56,0.06),0_6px_24px_rgba(18,32,56,0.06)] backdrop-blur-xl transition-[opacity,scale] duration-[380ms] ease-[cubic-bezier(0.22,1,0.36,1)] group-data-[merged=true]:scale-x-100 group-data-[merged=true]:opacity-100 motion-reduce:transition-none dark:border-white/12 dark:bg-[#11151f]/78 dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.08),0_10px_30px_rgba(0,0,0,0.45)]"
        />
        {/* Brand lockup — crisp solid mark + cobalt wordmark + DSH-style micro V1 badge */}
        <button
          type="button"
          onClick={() => go('home')}
          className="pointer-events-auto relative flex shrink-0 cursor-pointer items-center gap-1.5 text-foreground transition-opacity hover:opacity-85 sm:gap-2.5"
          aria-label="StateLogic-Bench home"
        >
          <SLBLogo className="size-5 shrink-0 sm:size-6" />
          <span className="font-display text-sm font-semibold tracking-[-0.025em] leading-none text-[#2c52e8] min-[380px]:text-base sm:text-[17px] dark:text-white">
            StateLogic-Bench
          </span>
          <span className="hidden rounded-[4px] bg-[#122038] px-1.5 py-[3px] font-mono text-[9.5px] font-semibold leading-none tracking-wider text-white dark:bg-white dark:text-[#090c12] sm:inline-flex">
            V3
          </span>
        </button>

        {/* Desktop nav */}
        <nav className="pointer-events-auto relative hidden items-center gap-1 text-[13.5px] sm:flex">
          {navItems.map((item) => {
            const active = route === item.id
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => go(item.id)}
                className={`inline-flex h-8 cursor-pointer items-center rounded-full px-3.5 transition-colors ${
                  active
                    ? 'bg-foreground/8 font-medium text-foreground dark:bg-white/12'
                    : 'text-foreground/72 hover:bg-foreground/5 hover:text-foreground dark:text-white/72 dark:hover:bg-white/8 dark:hover:text-white'
                }`}
              >
                {item.label}
              </button>
            )
          })}
          <a
            href={PROJECT_URL}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex h-8 items-center gap-1.5 rounded-full px-3 text-foreground/72 transition-colors hover:bg-foreground/5 hover:text-foreground dark:text-white/72 dark:hover:bg-white/8 dark:hover:text-white"
            aria-label="GitHub repository"
          >
            <GitHubIcon className="size-3.5" />
            <span>{t.github}</span>
          </a>

          {/* DeepSeek / DSH signature dual-pill [ 中文 | EN ] language switcher */}
          <button
            type="button"
            onClick={onToggleLang}
            className="ml-1.5 inline-flex h-8 cursor-pointer items-center rounded-full border border-foreground/12 bg-foreground/[0.03] p-0.5 text-[12px] transition-colors hover:border-foreground/22 dark:border-white/15 dark:bg-white/[0.06]"
            title={lang === 'en' ? '切换为中文' : 'Switch to English'}
            aria-label={lang === 'en' ? 'Switch to Chinese' : 'Switch to English'}
          >
            <span
              className={`inline-flex h-full items-center rounded-full px-2.5 transition-all ${
                lang === 'zh'
                  ? 'bg-white font-medium text-[#122038] shadow-[0_1px_3px_rgba(18,32,56,0.12)] dark:bg-white/18 dark:text-white'
                  : 'text-foreground/55 dark:text-white/55'
              }`}
            >
              中文
            </span>
            <span
              className={`inline-flex h-full items-center rounded-full px-2.5 transition-all ${
                lang === 'en'
                  ? 'bg-white font-medium text-[#122038] shadow-[0_1px_3px_rgba(18,32,56,0.12)] dark:bg-white/18 dark:text-white'
                  : 'text-foreground/55 dark:text-white/55'
              }`}
            >
              EN
            </span>
          </button>

          <button
            type="button"
            onClick={onToggleTheme}
            className="ml-0.5 inline-flex size-8 cursor-pointer items-center justify-center rounded-full text-foreground/65 transition-colors hover:bg-foreground/6 hover:text-foreground dark:text-white/65 dark:hover:bg-white/10 dark:hover:text-white"
            aria-label="Toggle theme"
          >
            {theme === 'dark' ? <Sun className="size-4" /> : <Moon className="size-4" />}
          </button>
        </nav>

        {/* Mobile controls */}
        <div className="pointer-events-auto relative flex items-center gap-1 sm:hidden">
          <button
            type="button"
            onClick={onToggleLang}
            className="inline-flex h-7 cursor-pointer items-center rounded-full border border-foreground/15 bg-white/80 px-2.5 text-[11px] font-medium text-foreground dark:border-white/15 dark:bg-white/10 dark:text-white"
          >
            {lang === 'en' ? '中文' : 'EN'}
          </button>
          <button
            type="button"
            onClick={onToggleTheme}
            className="inline-flex size-8 cursor-pointer items-center justify-center rounded-full text-foreground/70 hover:bg-foreground/6 dark:text-white/70"
            aria-label="Toggle theme"
          >
            {theme === 'dark' ? <Sun className="size-4" /> : <Moon className="size-4" />}
          </button>
          <button
            type="button"
            onClick={() => setMobileOpen((v) => !v)}
            className="inline-flex size-8 cursor-pointer items-center justify-center rounded-full text-foreground/70 hover:bg-foreground/6 dark:text-white/70"
            aria-label="Toggle menu"
          >
            {mobileOpen ? <X className="size-4" /> : <Menu className="size-4" />}
          </button>
        </div>
      </div>

      {/* Mobile menu dropdown */}
      {mobileOpen && (
        <div className="pointer-events-auto mx-auto mt-2 max-w-5xl rounded-2xl border border-border bg-card/95 p-3 shadow-lg backdrop-blur-xl sm:hidden">
          <div className="flex flex-col gap-1 text-sm">
            <button
              type="button"
              onClick={() => go('home')}
              className={`rounded-xl px-3 py-2 text-left ${
                route === 'home' ? 'bg-secondary font-medium text-foreground' : 'text-muted-foreground'
              }`}
            >
              {lang === 'en' ? 'Overview' : '首页'}
            </button>
            {navItems.map((item) => (
              <button
                key={item.id}
                type="button"
                onClick={() => go(item.id)}
                className={`rounded-xl px-3 py-2 text-left ${
                  route === item.id ? 'bg-secondary font-medium text-foreground' : 'text-muted-foreground'
                }`}
              >
                {item.label}
              </button>
            ))}
            <a
              href={PROJECT_URL}
              target="_blank"
              rel="noopener noreferrer"
              className="flex items-center gap-2 rounded-xl px-3 py-2 text-muted-foreground"
            >
              <GitHubIcon className="size-4" />
              <span>{t.github}</span>
            </a>
          </div>
        </div>
      )}
    </header>
  )
}
