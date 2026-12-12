import { useId, useLayoutEffect, useRef, useState, type PointerEvent } from 'react'
import { formatCost } from '../data/modelCosts'
import type { Lang, ModelFamily } from '../types'
import { FamilyDot, familyColor } from './Icons'
import type { AxisScale, ScoredEntry, LeaderboardInteraction, ScatterXAxis } from './LeaderboardSection'

type ParetoScatterChartProps = LeaderboardInteraction & {
  entries: readonly ScoredEntry[]
  lang: Lang
  xAxis: ScatterXAxis
  xScale: AxisScale
  yScale: AxisScale
  onXAxisChange: (axis: ScatterXAxis) => void
}

type XY = { x: number; y: number }
type Rect = XY & { w: number; h: number }
type Connector = { from: XY; to: XY }

type CostEndpoint = XY & { value: number }
type Mark = ScoredEntry & { anchor: XY; dot: XY; index: number; costRange?: readonly [CostEndpoint, CostEndpoint] }
type Inspection = { id: string; endpoint?: 0 | 1 }

const W = 900
const H = 390
const DEPTH_TICKS = [1, 1.5, 2, 2.5, 3, 3.5, 4]
const FAMILIES: readonly ModelFamily[] = ['openai', 'deepseek', 'qwen', 'glm', 'anthropic', 'google', 'stepfun', 'reference']
const FAMILY_LABELS: Record<ModelFamily, Record<Lang, string>> = {
  openai: { en: 'OpenAI', zh: 'OpenAI' },
  deepseek: { en: 'DeepSeek', zh: 'DeepSeek' },
  qwen: { en: 'Qwen', zh: '通义千问' },
  glm: { en: 'GLM', zh: '智谱 GLM' },
  anthropic: { en: 'Anthropic', zh: 'Anthropic' },
  google: { en: 'Google', zh: 'Google' },
  stepfun: { en: 'StepFun', zh: '阶跃星辰' },
  reference: { en: 'Reference', zh: '参考基线' },
}
const COPY = {
  en: {
    timeTitle: 'Score vs. solve time', tokensTitle: 'Score vs. token usage', depthTitle: 'Score vs. gate depth', costTitle: 'Score vs. cost',
    score: 'Score', time: 'Solve time', meanTime: 'Mean solve time', tokens: 'Avg tokens', meanTokens: 'Mean tokens per item', depth: 'Gate depth', gates: 'Gates exercised',
    cost: 'Cost', frontier: 'Pareto frontier', direction: '← faster · higher ↑', tokenDirection: '← fewer tokens · higher ↑', costDirection: '← lower cost · higher ↑',
    guide: 'Hover, focus, or select a run to inspect it.', families: 'Model families',
    details: 'Run details', empty: 'No runs with a score in this view.', emptyTokens: 'Token usage data is recorded starting with v2026.12.0.', unavailable: 'Not applicable',
    offPeak: 'Off-peak cost', peak: 'Peak cost', usageCoverage: 'Usage recorded',
  },
  zh: {
    timeTitle: '得分与解题用时', tokensTitle: '得分与 Token 消耗', depthTitle: '得分与验证深度', costTitle: '得分与成本',
    score: '得分', time: '解题用时', meanTime: '平均解题用时', tokens: '题均 Token', meanTokens: '每项平均 Token 消耗', depth: '验证深度', gates: '平均触发门禁数',
    cost: '成本', frontier: '帕累托前沿', direction: '← 更快 · 更高 ↑', tokenDirection: '← 更省 Token · 更高 ↑', costDirection: '← 成本更低 · 更高 ↑',
    guide: '悬停、聚焦或选择一个评测结果查看详情。', families: '模型家族',
    details: '评测详情', empty: '当前视图没有可用的评测分数。', emptyTokens: '精确 Token 消耗统计自 v2026.12.0 起提供。', unavailable: '不适用',
    offPeak: '闲时成本', peak: '忙时成本', usageCoverage: '用量覆盖',
  },
} as const

function tickStep(span: number, compact: boolean): number {
  const target = span / (compact ? 4 : 5)
  const magnitude = 10 ** Math.floor(Math.log10(target))
  return ([1, 2, 2.5, 5, 10].find((size) => size * magnitude >= target) ?? 10) * magnitude
}

function niceTicks(maxVal: number, compact: boolean): number[] {
  const max = Math.max(maxVal, 1)
  const step = Math.max(1, tickStep(max, compact))
  return Array.from({ length: Math.ceil(max / step) + 1 }, (_, i) => i * step)
}

function logTicks(values: readonly number[], compact: boolean): number[] {
  const positive = values.filter((value) => value > 0)
  if (positive.length === 0) return [0]

  const low = Math.min(...positive)
  const high = Math.max(...positive)
  const firstPower = Math.floor(Math.log10(low))
  const lastPower = Math.ceil(Math.log10(high))
  const factors = lastPower - firstPower > (compact ? 2 : 3) ? [1] : [1, 2, 5]
  const candidates = Array.from({ length: lastPower - firstPower + 1 }, (_, index) =>
    factors.map((factor) => Number(`${factor}e${firstPower + index}`)),
  ).flat()
  const start = candidates.filter((tick) => tick <= low).length - 1
  const end = candidates.findIndex((tick) => tick >= high)
  return candidates.slice(start, Math.max(start + 2, end + 1))
}

function scoreTicks(scores: readonly number[], scale: AxisScale, compact: boolean): number[] {
  const logarithmic = scale === 'log'
  const visible = logarithmic ? scores.filter((score) => score > 0) : scores
  if (visible.length === 0) return [0]

  const low = Math.min(...visible)
  const high = Math.max(...visible)
  let ticks: number[]
  if (logarithmic && high / low >= 10) {
    ticks = logTicks(visible, compact).filter((tick) => tick <= 100)
  } else {
    const padding = Math.max(2, (high - low) * 0.12)
    const lower = Math.max(logarithmic ? low / 2 : 0, low - padding)
    const upper = Math.min(100, high + padding)
    const step = tickStep(upper - lower, compact)
    const first = Math.floor(lower / step)
    const last = Math.ceil(upper / step)
    ticks = Array.from({ length: last - first + 1 }, (_, index) =>
      Math.min(100, Number(((first + index) * step).toFixed(8))),
    )
    if (logarithmic && ticks[0] === 0) ticks[0] = logTicks([lower], compact)[0]
  }
  return logarithmic && scores.includes(0) ? [0, ...ticks] : ticks
}

function axisFraction(ticks: readonly number[], scale: AxisScale) {
  const logarithmic = scale === 'log'
  const separateZero = logarithmic && ticks[0] === 0 && ticks.length > 1
  const transform = logarithmic ? Math.log10 : (value: number) => value
  const start = transform(ticks[separateZero ? 1 : 0] || (logarithmic ? 1 : 0))
  const span = transform(ticks[ticks.length - 1] || (logarithmic ? 1 : 0)) - start || 1
  const inset = separateZero ? 0.12 : 0
  // Keep zero visible in a separate slot; positive values use a true log scale.
  return (value: number) => logarithmic && value === 0
    ? 0
    : inset + (transform(value) - start) / span * (1 - inset)
}

function frontierCoordinates(marks: readonly Mark[], getX: (m: Mark) => number): XY[] {
  const competitors = marks.filter(({ entry }) => entry.family !== 'reference')
  const frontier = competitors.filter((item) => !competitors.some((other) => (
    getX(other) <= getX(item) && other.score >= item.score &&
    (getX(other) < getX(item) || other.score > item.score)
  )))
  return frontier.sort((a, b) => a.anchor.x - b.anchor.x).map(({ anchor }) => anchor)
    .filter((point, i, points) => i === 0 || point.x !== points[i - 1].x || point.y !== points[i - 1].y)
}

function separateDots(marks: readonly Mark[], plot: Rect, compact: boolean): Mark[] {
  // Move a marker only when the visible circles actually overlap.
  const diameter = compact ? 18 : 15
  const offsets: XY[] = [{ x: 0, y: 0 }]
  for (const spacing of [diameter, diameter * 2, diameter * 3]) {
    for (const [dx, dy] of [[-1, 0], [1, 0], [0, 1], [0, -1], [-1, 1], [1, 1], [-1, -1], [1, -1]]) {
      offsets.push({ x: spacing * dx, y: spacing * dy })
    }
  }
  const placed: Mark[] = []
  for (const mark of marks) {
    const dot = offsets.map((offset) => ({ x: mark.anchor.x + offset.x, y: mark.anchor.y + offset.y }))
      .find((point, index) => (
        point.x >= plot.x && point.x <= plot.x + plot.w &&
        point.y >= plot.y && point.y <= plot.y + plot.h &&
        placed.every((other) => Math.hypot(point.x - other.dot.x, point.y - other.dot.y) >= diameter) &&
        (index === 0 || marks.every((other) => (
          other === mark || Math.hypot(point.x - other.anchor.x, point.y - other.anchor.y) >= diameter
        )))
      ))
    placed.push({ ...mark, dot: dot ?? mark.anchor })
  }
  return placed
}

function overlaps(a: Rect, b: Rect, gap = 3): boolean {
  return a.x < b.x + b.w + gap && b.x < a.x + a.w + gap &&
    a.y < b.y + b.h + gap && b.y < a.y + a.h + gap
}

function connectorTo(dot: XY, box: Rect): Connector {
  return {
    from: dot,
    to: {
      x: Math.max(box.x, Math.min(dot.x, box.x + box.w)),
      y: Math.max(box.y, Math.min(dot.y, box.y + box.h)),
    },
  }
}

function crossesBox({ from, to }: Connector, box: Rect): boolean {
  let start = 0
  let end = 1
  for (const [origin, target, low, high] of [
    [from.x, to.x, box.x, box.x + box.w],
    [from.y, to.y, box.y, box.y + box.h],
  ]) {
    const delta = target - origin
    if (delta === 0) {
      if (origin < low || origin > high) return false
      continue
    }
    const enter = (low - origin) / delta
    const exit = (high - origin) / delta
    start = Math.max(start, Math.min(enter, exit))
    end = Math.min(end, Math.max(enter, exit))
  }
  return start <= end
}

function labelBox(
  dot: XY, w: number, h: number, bounds: Rect, taken: readonly Rect[],
  obstacles: readonly Rect[], connectors: readonly Connector[],
): Rect | undefined {
  const clamp = (x: number, y: number): Rect => ({
    x: Math.max(bounds.x, Math.min(x, bounds.x + bounds.w - w)),
    y: Math.max(bounds.y, Math.min(y, bounds.y + bounds.h - h)),
    w, h,
  })
  const free = (box: Rect) => {
    if (taken.some((other) => overlaps(box, other)) || connectors.some((line) => crossesBox(line, box))) return false
    const line = connectorTo(dot, box)
    return obstacles.every((other) => !crossesBox(line, other))
  }
  const { x, y } = dot
  for (const gap of [16, 24, 36]) {
    const positions = [
      [x + gap, y - h / 2], [x - gap - w, y - h / 2],
      [x - w / 2, y - gap - h], [x - w / 2, y + gap],
      [x + gap, y - gap - h], [x - gap - w, y - gap - h],
      [x + gap, y + gap], [x - gap - w, y + gap],
    ]
    for (const [lx, ly] of positions) {
      const box = clamp(lx, ly)
      if (free(box)) return box
    }
  }
  // If the nearby space is crowded, dock the callout in the nearest free part of the plot.
  let closest: Rect | undefined
  let distance = Infinity
  for (let ly = bounds.y; ly + h <= bounds.y + bounds.h; ly += 8) {
    for (let lx = bounds.x; lx + w <= bounds.x + bounds.w; lx += 8) {
      const d = Math.hypot(lx + w / 2 - x, ly + h / 2 - y)
      const box = { x: lx, y: ly, w, h }
      if (d < distance && free(box)) {
        closest = box
        distance = d
      }
    }
  }
  return closest
}

function makeLabels(marks: readonly Mark[], plot: Rect, compact: boolean) {
  const markerBoxes = marks.map(({ dot, costRange }) => [dot, ...(costRange ?? [])].map(
    ({ x, y }) => ({ x: x - 8, y: y - 8, w: 16, h: 16 }),
  ))
  const labelBoxes: Rect[] = []
  const connectors: Connector[] = []
  const taken = markerBoxes.flat()
  const top = compact ? 44 : 33
  const bounds = { x: plot.x - 3, y: top, w: W - plot.x - 5, h: (compact ? 325 : 332) - top }
  return marks.map(({ dot, entry }, index) => {
    // Keep the v1.0 slice qualifier on its own line, rather than truncating the model name.
    const parts = /^(.*?) (\(.+\))$/.exec(entry.model)
    const name = parts?.[1] ?? entry.model
    const qualifier = parts?.[2]
    // Reserve width for the proportional sans label and the separately drawn mono effort chip.
    const nameWidth = Math.ceil(Array.from(name).reduce((width, char) => (
      width + (/[ilI .]/.test(char) ? 4.5 : /[MW@mw]/.test(char) ? 13.5 : /[-ftjr]/.test(char) ? 6.5 : /[A-Z0-9]/.test(char) ? 10 : 8.5)
    ), 0))
    const chipWidth = entry.effort.length * 6.5 + 10
    const w = compact ? 40 : Math.max(nameWidth + chipWidth + 12, (qualifier?.length ?? 0) * 8 + 6)
    const h = compact ? 40 : qualifier ? 37 : 22
    const obstacles = [...markerBoxes.filter((_, i) => i !== index).flat(), ...labelBoxes]
    const box = labelBox(dot, w, h, bounds, taken, obstacles, connectors)
    const connector = box && connectorTo(dot, box)
    if (box && connector) {
      taken.push(box)
      labelBoxes.push(box)
      connectors.push(connector)
    }
    return { box, connector, name, qualifier, nameWidth, chipWidth }
  })
}

function RunTooltip({ id, mark, endpoint, lang, xAxis, xValue, visible }: {
  id: string
  mark: Mark
  endpoint?: 0 | 1
  lang: Lang
  xAxis: ScatterXAxis
  xValue: number
  visible: boolean
}) {
  const t = COPY[lang]
  const bound = endpoint === undefined ? undefined : mark.costRange?.[endpoint]
  const point = bound ?? mark.dot
  const number = new Intl.NumberFormat(lang === 'zh' ? 'zh-CN' : 'en-US', { maximumFractionDigits: 1 })
  const [label, value] = {
    time: [t.meanTime, `${number.format(xValue)} s`],
    tokens: [t.tokens, number.format(xValue * 1000)],
    cost: [bound ? (endpoint === 0 ? t.offPeak : t.peak) : t.cost, formatCost([bound?.value ?? xValue], 'USD', lang)],
    depth: [t.depth, number.format(xValue)],
  }[xAxis]
  const position = {
    left: `clamp(0px, calc(${point.x / W * 100}% - 6.5rem), calc(100% - min(13rem, 100%)))`,
    top: `${point.y / H * 100}%`,
    transform: point.y > H / 2 ? 'translateY(calc(-100% - 12px))' : 'translateY(12px)',
  }

  return (
    <div
      id={id}
      role="tooltip"
      aria-hidden={!visible}
      data-visible={visible}
      style={position}
      className="pointer-events-none absolute z-10 w-52 max-w-full translate-y-1 rounded-xl border border-border bg-card px-3 py-2 text-xs opacity-0 shadow-lg transition-[opacity,translate,transform,left,top] duration-150 ease-out data-[visible=true]:translate-y-0 data-[visible=true]:opacity-100 motion-reduce:transition-none"
    >
      <dl className="space-y-1">
        <div className="flex justify-between gap-3">
          <dt className="text-muted-foreground">{label}</dt>
          <dd className="whitespace-nowrap font-mono tabular-nums">{value}</dd>
        </div>
        {xAxis === 'cost' && mark.cost && mark.cost.covered < mark.cost.total && (
          <div className="flex justify-between gap-3">
            <dt className="text-muted-foreground">{t.usageCoverage}</dt>
            <dd className="font-mono tabular-nums">{mark.cost.covered}/{mark.cost.total}</dd>
          </div>
        )}
        <div className="flex justify-between gap-3">
          <dt className="text-muted-foreground">{t.score}</dt>
          <dd className="whitespace-nowrap font-mono tabular-nums">
            {number.format(mark.score)}%
            {mark.ci && <span className="ml-1 text-[10px] text-muted-foreground">±{mark.ci.halfWidth.toFixed(1)}</span>}
          </dd>
        </div>
      </dl>
    </div>
  )
}

export function ParetoScatterChart({ entries, lang, xAxis, xScale, yScale, onXAxisChange, activeId, selectedId, onSelectId, onHoverId, onFocusId }: ParetoScatterChartProps) {
  const t = COPY[lang]
  const id = useId()
  const chartRef = useRef<SVGSVGElement>(null)
  const [compact, setCompact] = useState(false)
  const [hoveredPoint, setHoveredPoint] = useState<Inspection | null>(null)
  const [focusedPoint, setFocusedPoint] = useState<string | null>(null)
  const [lastInspection, setLastInspection] = useState<Inspection | null>(null)
  const inspectedId = hoveredPoint?.id ?? focusedPoint
  const inspectedEndpoint = hoveredPoint?.endpoint
  useLayoutEffect(() => {
    if (inspectedId) setLastInspection({ id: inspectedId, endpoint: inspectedEndpoint })
  }, [inspectedId, inspectedEndpoint])
  const hasRuns = entries.length > 0
  const isTime = xAxis === 'time'
  const isTokens = xAxis === 'tokens'
  const isCost = xAxis === 'cost'
  const plottedEntries = entries.filter(({ entry, cost }) => {
    if (isTokens) return entry.avgTokens != null
    if (isCost) return cost?.usd != null
    return true
  })
  const hasPlotted = plottedEntries.length > 0
  useLayoutEffect(() => {
    const svg = chartRef.current
    if (!svg) return
    const resize = () => setCompact(svg.getBoundingClientRect().width < 620)
    resize()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(resize)
    observer.observe(svg)
    return () => observer.disconnect()
  }, [hasPlotted])

  const title = { time: t.timeTitle, tokens: t.tokensTitle, cost: t.costTitle, depth: t.depthTitle }[xAxis]
  const xLabel = { time: `${t.meanTime} (s)`, tokens: `${t.meanTokens} (k)`, cost: `${t.cost} (USD)`, depth: t.gates }[xAxis]
  const xValue = ({ entry, cost }: ScoredEntry) => {
    if (isTime) return entry.avgSolveSeconds
    if (isTokens) return (entry.avgTokens ?? 0) / 1000
    if (isCost && cost?.usd) return (Math.min(...cost.usd) + Math.max(...cost.usd)) / 2
    return entry.avgGateDepth
  }
  const xValues = plottedEntries.flatMap((item) => isCost ? item.cost?.usd ?? [] : [xValue(item)])
  const baseTicks = xAxis === 'depth'
    ? DEPTH_TICKS
    : xScale === 'log' ? logTicks(xValues, compact) : niceTicks(Math.max(...xValues, 1), compact)
  const xTicks = baseTicks[0] > 0 && xValues.includes(0) ? [0, ...baseTicks] : baseTicks
  const yTicks = scoreTicks(plottedEntries.map(({ score }) => score), yScale, compact)
  const xFraction = axisFraction(xTicks, xScale)
  const yFraction = axisFraction(yTicks, yScale)
  const plot = compact ? { x: 102, y: 58, w: 746, h: 241 } : { x: 60, y: 51, w: 799, h: 267 }
  const plotRight = plot.x + plot.w
  const plotBottom = plot.y + plot.h
  const px = (value: number) => plot.x + xFraction(value) * plot.w
  const py = (score: number) => plotBottom - yFraction(score) * plot.h
  const marks = separateDots(plottedEntries.map((item, index) => {
    const anchor = { x: px(xValue(item)), y: py(item.score) }
    const amounts = isCost ? item.cost?.usd : null
    const low = amounts && Math.min(...amounts)
    const high = amounts && Math.max(...amounts)
    const costRange = low != null && high != null && low < high
      ? [{ x: px(low), y: anchor.y, value: low }, { x: px(high), y: anchor.y, value: high }] as const
      : undefined
    return { ...item, anchor, dot: anchor, index: index + 1, costRange }
  }), plot, compact)
  const labels = makeLabels(marks, plot, compact)
  const comparableMarks = isCost ? marks.filter(({ cost }) => cost?.covered === cost?.total) : marks
  const frontier = xAxis === 'depth' ? [] : frontierCoordinates(comparableMarks, xValue)
  const families = FAMILIES.filter((family) => plottedEntries.some(({ entry }) => entry.family === family))
  const axisSize = compact ? 29 : 13
  const inspectedMark = marks.find(({ entry }) => entry.id === inspectedId)
  const tooltipMark = inspectedMark ?? marks.find(({ entry }) => entry.id === lastInspection?.id) ?? marks[0]
  const detailId = `${id}-details`

  function inspectPointer(point: Inspection | null) {
    if (point?.id === hoveredPoint?.id && point?.endpoint === hoveredPoint?.endpoint) return
    setHoveredPoint(point)
    onHoverId(point?.id ?? null)
  }

  function inspectChart(event: PointerEvent<SVGSVGElement>) {
    if (event.pointerType === 'touch') return
    const bounds = event.currentTarget.getBoundingClientRect()
    const scale = W / bounds.width
    const x = (event.clientX - bounds.left) * scale
    const y = (event.clientY - bounds.top) * scale
    const labelIndex = labels.findIndex(({ box }) => box && (
      x >= box.x && x <= box.x + box.w && y >= box.y && y <= box.y + box.h
    ))
    if (labelIndex !== -1) {
      inspectPointer({ id: marks[labelIndex].entry.id })
      return
    }
    let nearest: Inspection | null = null
    let bestDistance = 20 * scale
    marks.forEach(({ entry, dot, costRange }) => {
      const points = [dot, ...(costRange ?? [])]
      points.forEach((point, index) => {
        const distance = Math.hypot(x - point.x, y - point.y)
        if (distance < bestDistance) {
          bestDistance = distance
          nearest = { id: entry.id, endpoint: index === 0 ? undefined : index === 1 ? 0 : 1 }
        }
      })
    })
    inspectPointer(nearest)
  }

  function inspectFocus(entryId: string | null, focusVisible = true) {
    onFocusId(entryId)
    setFocusedPoint(focusVisible ? entryId : null)
  }

  return (
    <figure
      className="ds-card @container min-w-0 p-5 font-sans text-foreground sm:p-6"
      onKeyDown={(event) => {
        if (event.key === 'Escape') {
          inspectPointer(null)
          setFocusedPoint(null)
        }
      }}
    >
      <figcaption className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2.5">
        <div className="flex flex-wrap items-center gap-3">
          <h3 id={`${id}-title`} className="font-display text-[15px] font-semibold">{title}</h3>
          <div role="group" aria-label={lang === 'zh' ? '横轴指标' : 'X-axis'} className="inline-flex flex-wrap items-center gap-1 text-xs">
            {(
              [
                { value: 'time' as const, label: lang === 'zh' ? '耗时' : 'Time' },
                { value: 'tokens' as const, label: 'Tokens' },
                { value: 'cost' as const, label: t.cost },
                { value: 'depth' as const, label: lang === 'zh' ? '深度' : 'Depth' },
              ]
            ).map((opt) => {
              const active = xAxis === opt.value
              return (
                <button
                  key={opt.value}
                  type="button"
                  aria-pressed={active}
                  onClick={() => onXAxisChange(opt.value)}
                  className={`cursor-pointer rounded-full px-2.5 py-0.5 transition-colors ${
                    active
                      ? 'bg-secondary font-medium text-foreground'
                      : 'text-muted-foreground hover:text-foreground'
                  }`}
                >
                  {opt.label}
                </button>
              )
            })}
          </div>
        </div>
        <ul aria-label={t.families} className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground">
          {families.map((family) => (
            <li key={family} className="inline-flex items-center gap-1.5">
              <FamilyDot family={family} className="size-2" />{FAMILY_LABELS[family][lang]}
            </li>
          ))}
        </ul>
      </figcaption>
      {!hasPlotted ? <p className="mt-3 text-sm text-muted-foreground">{isTokens && hasRuns ? t.emptyTokens : t.empty}</p> : (
        <>
          {compact && frontier.length > 0 && (
            <p className="mt-3 flex items-center gap-2 font-mono text-[11px] text-muted-foreground">
              <span className="w-4 border-t border-dashed border-muted-foreground" aria-hidden="true" />{t.frontier} ↗
            </p>
          )}
          <div className="relative">
            <svg
              ref={chartRef}
              viewBox="0 0 900 390"
              className="w-full h-auto"
              role="group"
              aria-labelledby={`${id}-title`}
              aria-describedby={`${id}-guide`}
              onPointerMove={inspectChart}
              onPointerLeave={() => inspectPointer(null)}
            >
              <desc id={`${id}-guide`}>{t.guide}</desc>
              <g aria-hidden="true" fill="var(--muted-foreground)" fontSize={axisSize}>
                <text x={plot.x} y={compact ? 32 : 25}>{t.score}</text>
                <text x={(plot.x + plotRight) / 2} y={compact ? 383 : H - 11} textAnchor="middle">{xLabel}</text>
                <g className="font-mono tabular-nums">
                  {yTicks.map((tick) => (
                    <g key={tick}>
                      <line x1={plot.x} x2={plotRight} y1={py(tick)} y2={py(tick)} stroke="var(--border)" strokeDasharray="2 4" vectorEffect="non-scaling-stroke" />
                      <text x={plot.x - (compact ? 12 : 10)} y={py(tick)} dy="0.34em" textAnchor="end">{tick}%</text>
                    </g>
                  ))}
                  {xTicks.map((tick) => (
                    <g key={tick}>
                      <line x1={px(tick)} x2={px(tick)} y1={plot.y} y2={plotBottom} stroke="var(--border)" strokeDasharray="2 4" vectorEffect="non-scaling-stroke" />
                      <text x={px(tick)} y={plotBottom + (compact ? 45 : 25)} textAnchor="middle">
                        {isTime ? `${tick}s` : isTokens ? `${tick}k` : isCost ? `$${tick}` : tick.toFixed(1)}
                      </text>
                    </g>
                  ))}
                  {!compact && frontier.length > 0 && (
                    <text x={plotRight} y={25} textAnchor="end" fontSize={12}>
                      {t.frontier} ↗ · {isCost ? t.costDirection : isTokens ? t.tokenDirection : t.direction}
                    </text>
                  )}
                </g>
              </g>
              {frontier.length > 0 && (
                <g aria-hidden="true" fill="none" stroke="var(--muted-foreground)" opacity={0.7} strokeWidth={1.4} strokeDasharray="5 5">
                  {frontier.length > 1 ? (
                    <polyline points={frontier.map(({ x, y }) => `${x},${y}`).join(' ')} vectorEffect="non-scaling-stroke" />
                  ) : (
                    <circle cx={frontier[0].x} cy={frontier[0].y} r={compact ? 18 : 14} vectorEffect="non-scaling-stroke" />
                  )}
                </g>
              )}
              <g aria-hidden="true" opacity={0.55} pointerEvents="none">
                {marks.map(({ entry, anchor, dot }, i) => {
                  const leader = labels[i].connector
                  const moved = dot.x !== anchor.x || dot.y !== anchor.y
                  const color = familyColor(entry.family)
                  return (
                    <g key={entry.id} stroke={color} fill={color}>
                      {moved && <><line x1={anchor.x} y1={anchor.y} x2={dot.x} y2={dot.y} strokeDasharray="2 3" /><circle cx={anchor.x} cy={anchor.y} r={1.5} /></>}
                      {leader && (
                        <line x1={dot.x} y1={dot.y} x2={leader.to.x} y2={leader.to.y} vectorEffect="non-scaling-stroke" />
                      )}
                    </g>
                  )
                })}
              </g>
              {marks.map(({ entry, dot, score, cost, index, costRange }, i) => {
                const pressed = selectedId === entry.id
                const emphasized = activeId === entry.id || pressed
                const { box, name, qualifier, nameWidth, chipWidth } = labels[i]
                const amounts = isCost ? cost?.usd : null
                const costLabel = amounts && formatCost(amounts, 'USD', lang)
                const color = familyColor(entry.family)
                return (
                  <g
                    key={entry.id}
                    role={compact ? undefined : 'button'}
                    aria-hidden={compact || undefined}
                    aria-pressed={compact ? undefined : pressed}
                    aria-describedby={compact || inspectedMark?.entry.id !== entry.id ? undefined : detailId}
                    aria-label={compact ? undefined : `${entry.model}, ${FAMILY_LABELS[entry.family][lang]}, ${entry.effort}, ${t.score} ${score}%${costLabel ? `, ${t.cost} ${costLabel}` : `, ${t.time} ${entry.avgSolveSeconds} s, ${t.depth} ${entry.avgGateDepth.toFixed(1)}`}`}
                    tabIndex={compact ? undefined : 0}
                    className="group cursor-pointer outline-none"
                    onFocus={(event) => inspectFocus(entry.id, event.currentTarget.matches(':focus-visible'))}
                    onBlur={() => inspectFocus(null)}
                    onClick={() => onSelectId(entry.id)}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault()
                        if (!event.repeat) onSelectId(entry.id)
                      }
                    }}
                  >
                    {costRange && (
                      <g aria-hidden="true">
                        <line x1={costRange[0].x} x2={costRange[1].x} y1={costRange[0].y} y2={costRange[1].y}
                          stroke={color} strokeWidth={1.5} strokeDasharray="4 4" pointerEvents="none" vectorEffect="non-scaling-stroke" />
                        {([0, 1] as const).map((endpoint) => {
                          const point = costRange[endpoint]
                          return (
                            <g key={endpoint}>
                              <circle cx={point.x} cy={point.y} r={compact ? 15 : 9} fill="transparent" />
                              <circle cx={point.x} cy={point.y} r={compact ? 7 : 4} fill="var(--card)"
                                stroke={color} strokeWidth={1.5} pointerEvents="none" vectorEffect="non-scaling-stroke" />
                            </g>
                          )
                        })}
                      </g>
                    )}
                    <circle cx={dot.x} cy={dot.y} r={compact ? 22 : 13} fill="transparent" />
                    <circle cx={dot.x} cy={dot.y} r={12} fill="none" stroke="var(--foreground)" strokeWidth={1.4} pointerEvents="none" className={emphasized ? '' : 'opacity-0 group-focus-visible:opacity-100'} />
                    <circle cx={dot.x} cy={dot.y} r={emphasized ? 9 : 7} fill={color} stroke="var(--card)" strokeWidth={2} pointerEvents="none" />
                    {box && (compact ? (
                      <g aria-hidden="true" className="font-mono tabular-nums">
                        <rect x={box.x} y={box.y} width={box.w} height={box.h} rx={10} fill={emphasized ? 'var(--secondary)' : 'var(--card)'} stroke={emphasized ? 'var(--foreground)' : 'var(--border)'} />
                        <text x={box.x + box.w / 2} y={box.y + box.h / 2} dy="0.34em" textAnchor="middle" fontSize={27} fill="var(--foreground)">{index}</text>
                      </g>
                    ) : (
                      <g aria-hidden="true">
                        <rect x={box.x} y={box.y} width={box.w} height={box.h} rx={4} fill={emphasized ? 'var(--secondary)' : 'var(--card)'} />
                        <text x={box.x + 3} y={box.y + 16} fill="var(--foreground)" fontSize={14} fontWeight={emphasized ? 700 : 500}>{name}</text>
                        {qualifier && <text x={box.x + 3} y={box.y + 32} fill="var(--muted-foreground)" fontSize={13}>{qualifier}</text>}
                        <rect x={box.x + nameWidth + 6} y={box.y + 3} width={chipWidth} height={16} rx={3} fill="var(--secondary)" stroke="var(--border)" />
                        <text x={box.x + nameWidth + 6 + chipWidth / 2} y={box.y + 14.5} textAnchor="middle" className="font-mono uppercase tabular-nums" fontSize={10} fill="var(--muted-foreground)">{entry.effort.toUpperCase()}</text>
                      </g>
                    ))}
                  </g>
                )
              })}
            </svg>
            {tooltipMark && (
              <RunTooltip
                id={detailId}
                mark={tooltipMark}
                endpoint={inspectedMark ? inspectedEndpoint : lastInspection?.endpoint}
                lang={lang}
                xAxis={xAxis}
                xValue={xValue(tooltipMark)}
                visible={inspectedMark !== undefined}
              />
            )}
          </div>
          {/* On a narrow chart, map numbered SVG callouts to readable native buttons. */}
          {compact && (
            <ol aria-label={title} className="mt-2 grid gap-1 @[34rem]:grid-cols-2">
              {marks.map(({ entry, index, score, cost }) => (
                <li key={entry.id} className="min-w-0">
                  <button
                    type="button"
                    aria-pressed={selectedId === entry.id}
                    aria-describedby={inspectedMark?.entry.id === entry.id ? detailId : undefined}
                    className={`flex min-h-9 w-full items-center gap-2 border px-2 py-1 text-start text-xs focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-foreground ${activeId === entry.id || selectedId === entry.id ? 'border-border bg-secondary' : 'border-transparent'}`}
                    onPointerEnter={(event) => { if (event.pointerType !== 'touch') inspectPointer({ id: entry.id }) }}
                    onPointerLeave={(event) => { if (event.pointerType !== 'touch') inspectPointer(null) }}
                    onFocus={(event) => inspectFocus(entry.id, event.currentTarget.matches(':focus-visible'))}
                    onBlur={() => inspectFocus(null)}
                    onClick={() => onSelectId(entry.id)}
                  >
                    <span className="font-mono tabular-nums text-muted-foreground">{index}</span>
                    <FamilyDot family={entry.family} className="size-2" />
                    <span className="min-w-0 wrap-anywhere">
                      {entry.model}{' '}
                      <span className="inline-block border border-border bg-card px-1 font-mono text-[9px] uppercase tabular-nums text-muted-foreground">{entry.effort}</span>
                    </span>
                    <span className="ml-auto shrink-0 text-right font-mono tabular-nums text-muted-foreground">
                      {isCost && cost?.usd && <span className="block">{formatCost(cost.usd, 'USD', lang)}</span>}
                      {score}%
                    </span>
                  </button>
                </li>
              ))}
            </ol>
          )}
        </>
      )}
    </figure>
  )
}
