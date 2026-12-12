import { useEffect, useState } from 'react'
import { Footer } from './components/Footer'
import { Header } from './components/Header'
import { TaskDrawer } from './components/TaskDrawer'
import rawBank from './data/tasks.json'
import { BlogPage } from './pages/BlogPage'
import { DataPage } from './pages/DataPage'
import { HomePage } from './pages/HomePage'
import { RunPage } from './pages/RunPage'
import type { Lang, RouteId, TaskBankData, TaskItem } from './types'

const TASK_BANK = rawBank as TaskBankData

function parseHashRoute(): { route: RouteId; anchor?: string } {
  const hash = window.location.hash.replace(/^#\/?/, '')
  if (hash.startsWith('data')) return { route: 'data' }
  if (hash.startsWith('run')) return { route: 'run' }
  if (hash.startsWith('blog')) {
    const [, anchor] = hash.split('#')
    return { route: 'blog', anchor }
  }
  return { route: 'home' }
}

export function App() {
  const initial = parseHashRoute()
  const [route, setRoute] = useState<RouteId>(initial.route)
  const [blogAnchor, setBlogAnchor] = useState<string | undefined>(initial.anchor)
  const [selectedTask, setSelectedTask] = useState<TaskItem | null>(null)
  const [theme, setTheme] = useState<'light' | 'dark'>(() =>
    document.documentElement.classList.contains('dark') ? 'dark' : 'light',
  )
  const [lang, setLang] = useState<Lang>(() => {
    const saved = localStorage.getItem('slb-lang')
    return saved === 'zh' ? 'zh' : 'en'
  })

  useEffect(() => {
    document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en'
  }, [lang])

  useEffect(() => {
    const onHashChange = () => {
      const parsed = parseHashRoute()
      setRoute(parsed.route)
      setBlogAnchor(parsed.anchor)
    }
    window.addEventListener('hashchange', onHashChange)
    return () => window.removeEventListener('hashchange', onHashChange)
  }, [])

  const handleNavigate = (next: RouteId, anchor?: string) => {
    setRoute(next)
    setBlogAnchor(anchor)
    const targetHash =
      next === 'home'
        ? '#/'
        : next === 'data'
          ? '#/data'
          : next === 'run'
            ? '#/run'
            : anchor
              ? `#/blog#${anchor}`
              : '#/blog'
    if (window.location.hash !== targetHash) {
      window.location.hash = targetHash
    }
    if (!anchor) {
      window.scrollTo({ top: 0, behavior: 'smooth' })
    }
  }

  const toggleTheme = () => {
    setTheme((prev) => {
      const next = prev === 'dark' ? 'light' : 'dark'
      document.documentElement.classList.remove('light', 'dark')
      document.documentElement.classList.add(next)
      localStorage.setItem('slb-theme', next)
      return next
    })
  }

  const toggleLang = () => {
    setLang((prev) => {
      const next: Lang = prev === 'en' ? 'zh' : 'en'
      localStorage.setItem('slb-lang', next)
      return next
    })
  }

  return (
    <div className="flex min-h-screen flex-col bg-background text-foreground">
      <Header
        route={route}
        snapshot={TASK_BANK.snapshot}
        onNavigate={handleNavigate}
        theme={theme}
        onToggleTheme={toggleTheme}
        lang={lang}
        onToggleLang={toggleLang}
      />

      <main className="flex-1">
        {route === 'home' && (
          <HomePage
            bank={TASK_BANK}
            lang={lang}
            onNavigate={handleNavigate}
            onSelectTask={setSelectedTask}
          />
        )}
        {route === 'data' && (
          <DataPage
            bank={TASK_BANK}
            lang={lang}
            onSelectTask={setSelectedTask}
          />
        )}
        {route === 'run' && <RunPage lang={lang} />}
        {route === 'blog' && (
          <BlogPage lang={lang} initialAnchor={blogAnchor} onNavigate={handleNavigate} />
        )}
      </main>

      <Footer lang={lang} />

      <TaskDrawer
        task={selectedTask}
        snapshot={TASK_BANK.snapshot}
        onClose={() => setSelectedTask(null)}
        lang={lang}
      />
    </div>
  )
}

export default App
